import itertools
import io
import math
import os
import random
import gc
import subprocess
import sys
import tempfile
import threading
import time
from time import perf_counter
import unicodedata
from contextlib import ExitStack, contextmanager, redirect_stdout
from functools import lru_cache
from typing import Any, Callable, List
from loguru import logger
import numpy as np
from moviepy import (
    AudioFileClip,
    ColorClip,
    CompositeAudioClip,
    CompositeVideoClip,
    ImageClip,
    TextClip,
    VideoFileClip,
    afx,
    concatenate_videoclips,
)
from moviepy.video.tools.subtitles import SubtitlesClip
from PIL import Image, ImageDraw, ImageFont, ImageColor

from app.config import config
from app.models import const
from app.models.schema import (
    MaterialInfo,
    VideoAspect,
    VideoConcatMode,
    VideoFitMode,
    VideoParams,
    VideoTransitionMode,
)
from app.services import bgm as bgm_service
from app.services.media_quality import probe_media
from app.services.utils import video_effects
from app.utils import file_security, logging_utils, utils

class SceneRenderError(RuntimeError):
    """Exceção levantada quando a renderização de uma cena falha criticamente."""
    def __init__(self, message: str, reason_code: str = "SCENE_RENDER_FAILURE"):
        super().__init__(message)
        self.reason_code = reason_code


class SubClippedVideoClip:
    def __init__(
        self,
        file_path,
        start_time=None,
        end_time=None,
        width=None,
        height=None,
        duration=None,
        source_file_path=None,
        scene_index=None,
    ):
        self.file_path = file_path
        self.start_time = start_time
        self.end_time = end_time
        self.width = width
        self.height = height
        self.source_file_path = source_file_path or file_path
        self.scene_index = scene_index
        if duration is None:
            self.duration = end_time - start_time
        else:
            self.duration = duration

    def __str__(self):
        return f"SubClippedVideoClip(file_path={self.file_path}, start_time={self.start_time}, end_time={self.end_time}, duration={self.duration}, width={self.width}, height={self.height})"


audio_codec = "aac"
# Docker 里的 ffmpeg/AAC 组合在默认配置下更容易出现音频质量波动，
# 这里显式抬高音频码率，避免成片阶段因为默认值过低而引入明显失真。
audio_bitrate = "192k"
fps = 30
# FFmpeg 按帧率拼接/转码时，最终时长可能比 MoviePy 读到的理论时长短几十毫秒。
# 这里给视频素材多留一个很小的安全余量，避免音频末尾因为帧舍入出现黑屏、
# 卡顿或最后一小段旁白没有画面的情况。
_VIDEO_DURATION_SAFETY_MARGIN = 0.1
_MIN_MATERIAL_DIMENSION = 480
# 消息类应用和部分编码器会把画面尺寸向下取整，例如 WhatsApp 会把 9:16 的
# 素材压成 478x850，比 480 少两个像素。直接按 480 硬卡会让这类素材全部被
# 丢弃，最终以 "no valid materials found" 整体失败。这里留一个很小的容差，
# 既能放行仅仅因为取整而略低于阈值的素材，也仍然能挡住真正的低清素材。
_MIN_DIMENSION_TOLERANCE = 10
_CLIP_PROCESSING_CONCURRENCY = 1


def _get_clip_processing_concurrency() -> int:
    try:
        concurrency = int(config.app.get("video_clip_concurrency", _CLIP_PROCESSING_CONCURRENCY))
    except (TypeError, ValueError):
        concurrency = _CLIP_PROCESSING_CONCURRENCY
    return max(1, min(8, concurrency))


_DEFAULT_VIDEO_CODEC = "libx264"
# ffmpeg 串联片段期间没有阶段日志，`subprocess.run` 又阻塞到进程退出，耗时拼接在
# 日志上表现为“无输出”。这里按间隔记录存活信息，便于区分编码中与已经卡死。
_FFMPEG_CONCAT_HEARTBEAT_SECONDS = 30.0
_STAGE_HEARTBEAT_SECONDS = 30.0
_DEFAULT_FFMPEG_CONCAT_TIMEOUT_SECONDS = 3600
_SUBTITLE_SPRING_DURATION_SECONDS = 0.18
_MIN_SUBTITLE_SPRING_SCALE = 0.05
_MAX_SUBTITLE_SPRING_SCALE = 1.35
_SUPPORTED_VIDEO_CODECS = (
    "libx264",
    "h264_nvenc",
    "h264_amf",
    "h264_qsv",
    "h264_mf",
    "h264_videotoolbox",
)
_runtime_disabled_video_codecs = set()
# MoviePy pipes sRGB frames, and ffmpeg's default RGB→YUV matrix is BT.601 with no color tags,
# while players and YouTube decode untagged HD as BT.709 and shift the colors. Convert with the
# BT.709 matrix and tag the stream; setparams writes the tags the -color_* flags alone do not.
# The pixel format stays the encoder's choice: MoviePy leaves odd-sized frames to libx264.
_BT709_VIDEO_FILTER = (
    "scale=out_color_matrix=bt709:out_range=tv,"
    "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv"
)
_BT709_FFMPEG_PARAMS = ["-vf", _BT709_VIDEO_FILTER]


def _get_subtitle_spring_scale(time_seconds: float, duration_seconds: float) -> float:
    """返回字幕弹跳动画在指定时间点使用的缩放比例。"""
    if duration_seconds <= 0 or time_seconds >= duration_seconds:
        return 1.0

    progress = max(0.0, min(time_seconds / duration_seconds, 1.0))
    scale = 1.0 - math.exp(-6.0 * progress) * math.cos(2.5 * math.pi * progress)
    return max(
        _MIN_SUBTITLE_SPRING_SCALE,
        min(scale, _MAX_SUBTITLE_SPRING_SCALE),
    )


def _scale_subtitle_frame_on_canvas(frame: np.ndarray, scale: float) -> np.ndarray:
    """
    在保持画布尺寸不变的前提下，围绕中心缩放字幕画面或透明蒙版。

    MoviePy 将字幕颜色帧和透明蒙版分开保存。弹跳动画必须对二者使用完全
    相同的缩放与裁剪，否则动画首帧会把透明区域当成黑色文字轮廓合成到视频
    上。二维数组表示取值为 0～1 的蒙版，三维数组表示 RGB/RGBA 颜色帧。
    """
    if frame.ndim not in (2, 3):
        raise ValueError("subtitle frame must be a 2D mask or 3D color frame")

    height, width = frame.shape[:2]
    scaled_width = max(1, int(round(width * scale)))
    scaled_height = max(1, int(round(height * scale)))
    offset = ((width - scaled_width) // 2, (height - scaled_height) // 2)

    if frame.ndim == 2:
        # MoviePy 蒙版使用 0～1 浮点数，Pillow 的 L 模式使用 0～255；转换后
        # 再恢复原始类型和范围，确保 CompositeVideoClip 的透明度语义不变。
        mask_image = Image.fromarray(
            np.clip(frame * 255.0, 0, 255).astype(np.uint8)
        )
        resized_mask = mask_image.resize(
            (scaled_width, scaled_height),
            Image.Resampling.BILINEAR,
        )
        mask_canvas = Image.new("L", (width, height), 0)
        mask_canvas.paste(resized_mask, offset)
        return (np.asarray(mask_canvas) / 255.0).astype(frame.dtype, copy=False)

    if frame.shape[2] not in (3, 4):
        raise ValueError("subtitle color frame must use RGB or RGBA channels")
    color_image = Image.fromarray(frame)
    resized_color = color_image.resize(
        (scaled_width, scaled_height),
        Image.Resampling.BILINEAR,
    )
    background = (0, 0, 0, 0) if frame.shape[2] == 4 else (0, 0, 0)
    color_canvas = Image.new(color_image.mode, (width, height), background)
    color_canvas.paste(resized_color, offset)
    return np.asarray(color_canvas).astype(frame.dtype, copy=False)


def _apply_subtitle_spring_animation(clip, subtitle_duration: float):
    """同时缩放字幕颜色帧与蒙版，避免弹跳动画出现黑色首帧。"""
    animation_duration = min(
        _SUBTITLE_SPRING_DURATION_SECONDS,
        max(0.0, subtitle_duration),
    )
    if animation_duration <= 0:
        return clip

    def transform_frame(get_frame, time_seconds):
        frame = get_frame(time_seconds)
        scale = _get_subtitle_spring_scale(time_seconds, animation_duration)
        if scale == 1.0:
            return frame
        return _scale_subtitle_frame_on_canvas(frame, scale)

    # apply_to=["mask"] 是修复的关键：MoviePy 默认只处理颜色帧，旧实现因此
    # 在每条字幕出现时短暂保留原尺寸蒙版，并显示黑色文字轮廓。
    return clip.transform(transform_frame, apply_to=["mask"])


def _get_required_video_duration(audio_duration: float) -> float:
    """
    返回视频素材拼接的目标时长。

    使用场景：合成视频时需要素材时长覆盖旁白音频。只做到“刚好等于”
    音频时长时，FFmpeg 可能因为帧率舍入让最终视频略短，因此统一加一个
    轻量余量。函数独立出来，便于测试和后续按实际反馈调整余量大小。
    """
    return max(0.0, float(audio_duration) + _VIDEO_DURATION_SAFETY_MARGIN)


def is_material_resolution_acceptable(width: int, height: int) -> bool:
    """
    判断素材分辨率是否足够用于合成。

    标称最小值是 480x480，但允许比它低 `_MIN_DIMENSION_TOLERANCE` 个像素，
    以兼容编码器/消息应用向下取整导致的尺寸（例如 WhatsApp 的 478x850）。
    """
    min_dimension = _MIN_MATERIAL_DIMENSION - _MIN_DIMENSION_TOLERANCE
    return width >= min_dimension and height >= min_dimension


def _prioritize_unique_source_clips(
    subclipped_items: List[SubClippedVideoClip],
    concat_mode: VideoConcatMode,
    source_usage: dict[str, int] | None = None,
    source_groups: dict[str, str] | None = None,
) -> List[SubClippedVideoClip]:
    """
    优先让每个源素材只出现一次，降低成片里同一素材反复出现的概率。

    线上素材经常会遇到“一个长视频被切成多个短片段”的情况。旧逻辑在
    random 模式下直接打乱所有短片段，导致同一个源视频的多个切片可能
    分布在开头和中间，用户会感知为素材重复。本函数只调整片段顺序：
    先放每个源文件里最长的一个片段，剩余片段作为兜底；当素材总时长不足时，
    仍然允许后续片段补齐音频长度，避免破坏视频生成成功率。优先选择最长
    片段是为了避免随机选中视频尾部的零碎短片段，导致明明有足够素材却过早复用。
    """
    if not subclipped_items:
        return []

    concat_mode_value = getattr(concat_mode, "value", concat_mode)
    if concat_mode_value != VideoConcatMode.random.value:
        if source_usage is None:
            return subclipped_items
        if not source_groups:
            return sorted(
                subclipped_items,
                key=lambda item: source_usage.get(item.source_file_path, 0),
            )
        # Keep keyword rounds in order while rotating candidates within each keyword.
        groups = {}
        for item in subclipped_items:
            key = source_groups.get(item.source_file_path, item.source_file_path)
            groups.setdefault(key, []).append(item)
        for items in groups.values():
            items.sort(key=lambda item: source_usage.get(item.source_file_path, 0))
        return [
            item
            for row in itertools.zip_longest(*groups.values())
            for item in row
            if item is not None
        ]

    grouped_items: dict[str, list[SubClippedVideoClip]] = {}
    for item in subclipped_items:
        grouped_items.setdefault(item.source_file_path, []).append(item)

    primary_items = []
    overflow_items = []
    for items in grouped_items.values():
        primary_item = max(items, key=lambda item: item.duration)
        primary_items.append(primary_item)
        overflow_items.extend(item for item in items if item is not primary_item)

    random.shuffle(primary_items)
    random.shuffle(overflow_items)
    if source_usage is not None:
        # Stable sorting retains randomness among equally used sources.
        primary_items.sort(key=lambda item: source_usage.get(item.source_file_path, 0))
        overflow_items.sort(key=lambda item: source_usage.get(item.source_file_path, 0))
    logger.info(
        "prioritized unique video materials, "
        f"sources: {len(grouped_items)}, "
        f"primary clips: {len(primary_items)}, "
        f"fallback clips: {len(overflow_items)}"
    )
    return primary_items + overflow_items


def get_ffmpeg_binary():
    """
    兼容历史上直接从 video 服务读取 FFmpeg 路径的调用方。

    真正的解析逻辑已经抽到 `app.utils.utils.get_ffmpeg_binary()`，视频、语音
    和后续新增链路都应复用同一套优先级；这里保留薄包装，避免外部脚本或
    旧测试直接导入 `app.services.video.get_ffmpeg_binary` 时出现 AttributeError。
    """
    return utils.get_ffmpeg_binary()


def _get_configured_video_codec() -> str:
    """
    读取用户配置的视频编码器。

    该配置面向高级用户，用于尝试启用 NVENC/AMF/QSV/VideoToolbox 等硬件
    编码。这里刻意只允许固定白名单，避免开放任意 FFmpeg 参数后，用户填错
    参数导致输出格式不可控，甚至让生成任务在后续阶段才失败。
    """
    configured_codec = str(
        config.app.get("video_codec", _DEFAULT_VIDEO_CODEC) or _DEFAULT_VIDEO_CODEC
    ).strip()
    if configured_codec not in _SUPPORTED_VIDEO_CODECS:
        logger.warning(
            f"unsupported video codec configured: {configured_codec}, "
            f"fallback to {_DEFAULT_VIDEO_CODEC}"
        )
        return _DEFAULT_VIDEO_CODEC
    return configured_codec


@lru_cache(maxsize=16)
def _ffmpeg_encoder_exists(ffmpeg_binary: str, codec: str) -> bool:
    """
    检查当前 FFmpeg 是否声明支持指定编码器。

    这只能证明 FFmpeg 编译时包含该 encoder，不能证明当前机器硬件和驱动
    一定可用。因此实际编码失败时仍会再回退到 libx264。
    """
    try:
        result = subprocess.run(
            [ffmpeg_binary, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning(
            "failed to inspect ffmpeg encoders, "
            f"fallback to {_DEFAULT_VIDEO_CODEC}: {str(exc)}"
        )
        return False

    if result.returncode != 0:
        logger.warning(
            "failed to inspect ffmpeg encoders, "
            f"fallback to {_DEFAULT_VIDEO_CODEC}: {(result.stderr or result.stdout or '').strip()}"
        )
        return False
    return codec in result.stdout


def _get_effective_video_codec(preferred_codec: str | None = None) -> str:
    """
    返回本次实际使用的视频编码器。

    用户选择硬件编码器时，先做 FFmpeg encoder 列表检测；如果本进程里已经
    实际编码失败过，也直接回退，避免一个任务里每个片段都重复失败。
    """
    selected_codec = preferred_codec or _get_configured_video_codec()
    if selected_codec == _DEFAULT_VIDEO_CODEC:
        return _DEFAULT_VIDEO_CODEC

    if selected_codec in _runtime_disabled_video_codecs:
        logger.warning(
            f"video codec {selected_codec} was disabled after a runtime failure, "
            f"fallback to {_DEFAULT_VIDEO_CODEC}"
        )
        return _DEFAULT_VIDEO_CODEC

    ffmpeg_binary = utils.get_ffmpeg_binary()
    if not _ffmpeg_encoder_exists(ffmpeg_binary, selected_codec):
        logger.warning(
            f"ffmpeg encoder {selected_codec} is not available, "
            f"fallback to {_DEFAULT_VIDEO_CODEC}"
        )
        return _DEFAULT_VIDEO_CODEC

    return selected_codec


def _disable_runtime_video_codec(codec: str, reason: str):
    if codec == _DEFAULT_VIDEO_CODEC:
        return
    _runtime_disabled_video_codecs.add(codec)
    logger.warning(
        f"video codec {codec} failed, fallback to {_DEFAULT_VIDEO_CODEC}. "
        f"reason: {reason}"
    )


def _get_temp_audio_dir(output_dir: str) -> str:
    """
    Return the directory to use for MoviePy's temporary audio file.

    On Windows, Windows Defender can lock files written to the task output
    directory while scanning them, causing MoviePy to fail with a
    PermissionError (WinError 32) on the TEMP_MPY_wvf_snd temp file and
    leaving the final MP4 at 0 bytes.  Using the system temp directory
    sidesteps the scan without changing behaviour on other platforms.

    On Linux/macOS/Docker the output directory is returned unchanged so
    existing behaviour is preserved.
    """
    if sys.platform == "win32":
        return tempfile.gettempdir()
    return output_dir


def _fallback_write_videofile(clip, output_file: str, failed_codec: str, reason: str, **kwargs):
    """
    硬件编码失败后用 libx264 重试，只有重试成功才禁用该硬件编码器。

    Windows 上 FFmpeg 失败原因比较复杂：可能是显卡/驱动不支持，也可能是输出
    文件被占用、目录权限、杀软拦截等通用 IO 问题。只有 libx264 能成功写出时，
    才能判断原始失败大概率来自硬件编码器本身，避免误伤后续任务。
    """
    clip.write_videofile(output_file, codec=_DEFAULT_VIDEO_CODEC, **kwargs)
    _disable_runtime_video_codec(failed_codec, reason)
    return _DEFAULT_VIDEO_CODEC


def _write_videofile_with_codec_fallback(
    clip, output_file: str, codec: str, atomic_output: bool = False, **kwargs
):
    """
    使用指定编码器写出视频，失败时自动用 libx264 重试一次。

    硬件编码器是否可用不仅取决于 FFmpeg，还取决于显卡、驱动和当前运行环境。
    生成任务不能因为高级编码器不可用而整体失败，所以这里把回退集中处理。
    """
    kwargs.setdefault("ffmpeg_params", _BT709_FFMPEG_PARAMS)
    if atomic_output:
        # Final videos can be downloaded by path while they are being rendered.
        # Keep both failed encodes and in-progress writes away from that path.
        output_dir = os.path.dirname(os.path.abspath(output_file))
        descriptor, temp_output = tempfile.mkstemp(
            prefix=f".{os.path.basename(output_file)}.",
            suffix=os.path.splitext(output_file)[1] or ".mp4",
            dir=output_dir,
        )
        os.close(descriptor)
        try:
            os.unlink(temp_output)
        except OSError:
            pass
        try:
            used_codec = _write_videofile_with_codec_fallback(
                clip, temp_output, codec, **kwargs
            )
            if not os.path.exists(temp_output) or os.path.getsize(temp_output) == 0:
                raise RuntimeError("ffmpeg encode produced no output")
            os.replace(temp_output, output_file)
            return used_codec
        finally:
            try:
                os.unlink(temp_output)
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.warning(
                    f"failed to remove temporary final video: {temp_output}, "
                    f"error: {exc}"
                )

    effective_codec = _get_effective_video_codec(codec)
    try:
        clip.write_videofile(output_file, codec=effective_codec, **kwargs)
        return effective_codec
    except Exception as exc:
        if effective_codec == _DEFAULT_VIDEO_CODEC:
            raise
        return _fallback_write_videofile(
            clip,
            output_file,
            failed_codec=effective_codec,
            reason=str(exc),
            **kwargs,
        )


def _escape_ffmpeg_concat_path(file_path: str) -> str:
    # concat demuxer 使用单引号包裹路径，路径中的单引号需要先转义。
    return file_path.replace("'", "'\\''")


def _format_ffmpeg_concat_path(file_path: str) -> str:
    """
    生成 concat demuxer 文件列表中的路径。

    FFmpeg 官方文档要求 concat list 中的特殊字符和空格需要转义；Windows
    绝对路径里的反斜杠也容易被解析成转义字符。这里统一转成正斜杠形式，
    让 `C:\\Users\\...` 变成 `C:/Users/...`，再处理单引号，兼容 macOS/Linux。
    """
    absolute_path = os.path.abspath(file_path)
    return _escape_ffmpeg_concat_path(absolute_path.replace("\\", "/"))


def _describe_concat_output_progress(output_file: str) -> str:
    """返回输出文件当前大小的可读描述，用于拼接心跳日志。"""
    try:
        size = os.path.getsize(output_file)
    except OSError:
        # 输出文件尚未创建时同样要安全降级，不能影响拼接本身。
        return "output size not available"
    return f"output size: {size / (1024 * 1024):.2f} MB"


@contextmanager
def _stage_heartbeat(description: str):
    """
    在一个没有自身日志的耗时阶段期间，按间隔记录存活日志。

    心跳线程绑定到进入该阶段的线程，日志才会出现在所属任务的 WebUI 面板。
    阶段结束或抛出异常时停止并等待心跳线程退出，避免阶段已经结束后仍然
    写出“still running”。
    """
    started_at = time.monotonic()
    stop_event = threading.Event()

    def log_heartbeat() -> None:
        while not stop_event.wait(_STAGE_HEARTBEAT_SECONDS):
            logger.info(
                f"{description} still running: "
                f"elapsed={time.monotonic() - started_at:.0f}s"
            )

    reporter = threading.Thread(
        target=logging_utils.bind_log_scope(log_heartbeat), daemon=True
    )
    reporter.start()
    try:
        yield
    finally:
        stop_event.set()
        reporter.join(timeout=1)


def _report_clip_progress(
    progress_callback: Callable[[float], None] | None,
    covered_duration: float,
    required_duration: float,
) -> None:
    """把已覆盖的成片时长换算成 0~1 的比例并通知调用方。"""
    if progress_callback is None:
        return
    fraction = 1.0
    if required_duration > 0:
        fraction = min(1.0, covered_duration / required_duration)
    try:
        progress_callback(fraction)
    except Exception as exc:
        # 进度只是展示信息。回调失败（例如状态后端暂时不可用）不能让已经
        # 处理好的片段作废。
        logger.warning(
            "failed to report clip processing progress: "
            f"error={type(exc).__name__}, detail={exc}"
        )


def _run_concat_with_heartbeat(command: list[str], output_file: str):
    """
    阻塞等待 ffmpeg 完成，期间按间隔记录存活日志。

    ffmpeg 串联片段时没有阶段日志，`subprocess.run` 又把输出缓冲到进程退出，耗时拼接
    在日志上表现为“无输出”。记录已等待时长与输出文件大小，便于区分仍在编码与已经卡死。
    """
    started_at = time.monotonic()
    stop_event = threading.Event()

    def log_heartbeat() -> None:
        while not stop_event.wait(_FFMPEG_CONCAT_HEARTBEAT_SECONDS):
            logger.info(
                "ffmpeg concat still running: "
                f"elapsed={time.monotonic() - started_at:.0f}s, "
                f"{_describe_concat_output_progress(output_file)}"
            )

    reporter = threading.Thread(
        target=logging_utils.bind_log_scope(log_heartbeat), daemon=True
    )
    reporter.start()
    try:
        configured_timeout = config.app.get(
            "ffmpeg_concat_timeout_seconds", _DEFAULT_FFMPEG_CONCAT_TIMEOUT_SECONDS
        )
        try:
            timeout_seconds = float(configured_timeout)
        except (TypeError, ValueError) as exc:
            raise ValueError("ffmpeg_concat_timeout_seconds must be positive") from exc
        if (
            isinstance(configured_timeout, bool)
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("ffmpeg_concat_timeout_seconds must be positive")

        try:
            # subprocess.run kills and waits for FFmpeg on timeout, so a stalled
            # encoder cannot leave an orphaned child or a permanently active task.
            return subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(
                f"ffmpeg concat exceeded {timeout_seconds:g} seconds"
            ) from exc
    finally:
        stop_event.set()
        reporter.join(timeout=1)


def concat_video_clips_with_ffmpeg(
    clip_files: List[str],
    output_file: str,
    threads: int,
    output_dir: str,
    max_duration: float | None = None,
    allow_stream_copy: bool = False,
):
    # Separate renders may share a directory. Each FFmpeg process must keep its
    # own manifest until all codec attempts finish, without overwriting or
    # deleting another render's list.
    concat_list_file = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="ffmpeg-concat-",
            suffix=".txt",
            dir=output_dir,
            delete=False,
        ) as fp:
            concat_list_file = fp.name
            for clip_file in clip_files:
                fp.write(f"file '{_format_ffmpeg_concat_path(clip_file)}'\n")
    except Exception:
        if concat_list_file:
            delete_files(concat_list_file)
        raise

    staged_output = None

    def build_stream_copy_command() -> list[str]:
        command = [
            utils.get_ffmpeg_binary(),
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            concat_list_file,
            "-c",
            "copy",
        ]
        if max_duration is not None and max_duration > 0:
            command.extend(["-t", f"{max_duration:.3f}"])
        command.append(staged_output)
        return command

    def validate_stream_copy_output(target_file: str) -> bool:
        if not os.path.exists(target_file):
            return False
        try:
            if os.path.getsize(target_file) <= 0:
                return False
        except OSError:
            return False

        try:
            probe_info = probe_media(target_file)
            if not probe_info or not probe_info.get("valid"):
                return False
            video_streams = probe_info.get("video_streams") or []
            if not video_streams:
                return False
            return True
        except Exception as probe_exc:
            logger.warning(f"failed to probe stream copy output {target_file}: {probe_exc}")
            return False

    def build_command(codec: str) -> list[str]:
        command = [
            utils.get_ffmpeg_binary(),
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            concat_list_file,
            "-c:v",
            codec,
            "-threads",
            str(threads or 2),
            "-vf",
            _BT709_VIDEO_FILTER,
            "-pix_fmt",
            "yuv420p",
        ]
        if max_duration is not None and max_duration > 0:
            command.extend(["-t", f"{max_duration:.3f}"])
        command.append(staged_output)
        return command

    def run_concat(codec: str):
        command = build_command(codec)
        # 使用 ffmpeg 只做一次串联与编码，避免 MoviePy 逐段合并时反复重编码，
        # 从而降低画质劣化与颜色偏移风险。阻塞等待期间由心跳日志体现任务仍在运行。
        result = _run_concat_with_heartbeat(command, staged_output)
        if result.returncode != 0:
            error_message = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(error_message or "ffmpeg concat failed")
        return codec

    try:
        descriptor, staged_output = tempfile.mkstemp(
            prefix=".ffmpeg-concat-",
            suffix=os.path.splitext(output_file)[1] or ".mp4",
            dir=os.path.dirname(os.path.abspath(output_file)),
        )
        os.close(descriptor)

        if allow_stream_copy:
            try:
                stream_copy_cmd = build_stream_copy_command()
                res = _run_concat_with_heartbeat(stream_copy_cmd, staged_output)
                if res.returncode == 0 and validate_stream_copy_output(staged_output):
                    logger.info("[SCENE_RENDER] CONCAT_MODE=STREAM_COPY")
                    os.replace(staged_output, output_file)
                    return "copy"
                err_msg = (res.stderr or res.stdout or "stream-copy output validation failed").strip()
                logger.warning(
                    f"[SCENE_RENDER] CONCAT_MODE=TRANSCODE_FALLBACK (stream-copy failed: rc={res.returncode}, error={err_msg})"
                )
            except Exception as stream_exc:
                logger.warning(
                    f"[SCENE_RENDER] CONCAT_MODE=TRANSCODE_FALLBACK (stream-copy exception: {stream_exc})"
                )

        effective_codec = _get_effective_video_codec()
        try:
            result_codec = run_concat(effective_codec)
        except TimeoutError:
            # A hung encoder is not evidence that another codec will work. Do
            # not spend a second timeout period retrying the same input.
            raise
        except Exception as exc:
            if effective_codec == _DEFAULT_VIDEO_CODEC:
                raise
            result_codec = run_concat(_DEFAULT_VIDEO_CODEC)
            _disable_runtime_video_codec(effective_codec, str(exc))

        if not os.path.exists(staged_output) or os.path.getsize(staged_output) == 0:
            raise RuntimeError("ffmpeg concat produced no output")
        os.replace(staged_output, output_file)
        return result_codec
    finally:
        delete_files([concat_list_file, staged_output])


def _sanitize_image_file(image_path: str) -> str:
    # 某些本地图片虽然能被 Pillow 打开，但会因为损坏的 EXIF/eXIf 元数据导致
    # ImageClip 在解析阶段直接抛异常。这里重新导出一份“干净图片”，把坏元数据剥离掉。
    image_root, _ = os.path.splitext(image_path)
    sanitized_path = f"{image_root}.sanitized.png"

    with Image.open(image_path) as image:
        image.load()
        # 统一导出为 PNG，避免 JPEG/PNG 不同元数据路径继续把坏块带过去。
        cleaned_image = Image.new(image.mode, image.size)
        cleaned_image.putdata(list(image.getdata()))
        cleaned_image.save(sanitized_path)

    return sanitized_path


def _open_image_clip_with_fallback(image_path: str):
    # 优先直接打开原始图片；如果因为损坏元数据失败，再尝试生成无元数据副本。
    try:
        return ImageClip(image_path), image_path
    except Exception as exc:
        logger.warning(
            f"failed to open image directly, trying sanitized copy: {image_path}, error: {str(exc)}"
        )
        sanitized_path = _sanitize_image_file(image_path)
        return ImageClip(sanitized_path), sanitized_path


def _open_video_clip_quietly(video_path: str, audio: bool = False):
    """
    Abre o arquivo de mídia de forma silenciosa para o MoviePy.
    Suporta imagens estáticas (.jpg, .png, etc.) convertendo-as em ImageClip com segurança.
    """
    ext = os.path.splitext(video_path)[1].lower()
    if ext in (".jpg", ".jpeg", ".png", ".webp", ".bmp"):
        return ImageClip(video_path)

    captured_stdout = io.StringIO()
    with redirect_stdout(captured_stdout):
        clip = VideoFileClip(video_path, audio=audio)

    moviepy_stdout = captured_stdout.getvalue().strip()
    if moviepy_stdout:
        logger.debug(
            "suppressed MoviePy video reader stdout for "
            f"{video_path}, chars: {len(moviepy_stdout)}"
        )

    return clip


def close_clip(clip, *, collect_garbage: bool = True):
    if clip is None:
        return
        
    try:
        # close main resources
        if hasattr(clip, 'reader') and clip.reader is not None:
            clip.reader.close()
            
        # close audio resources
        if hasattr(clip, 'audio') and clip.audio is not None:
            if hasattr(clip.audio, 'reader') and clip.audio.reader is not None:
                clip.audio.reader.close()
            del clip.audio
            
        # close mask resources
        if hasattr(clip, 'mask') and clip.mask is not None:
            if hasattr(clip.mask, 'reader') and clip.mask.reader is not None:
                clip.mask.reader.close()
            del clip.mask
            
        # handle child clips in composite clips
        if hasattr(clip, 'clips') and clip.clips:
            for child_clip in clip.clips:
                if child_clip is not clip:  # avoid possible circular references
                    close_clip(child_clip, collect_garbage=False)
            
        # clear clip list
        if hasattr(clip, 'clips'):
            clip.clips = []
            
    except Exception as e:
        logger.error(f"failed to close clip: {str(e)}")
    
    del clip
    if collect_garbage:
        gc.collect()

def delete_files(files: List[str] | str):
    if isinstance(files, str):
        files = [files]

    # 循环补足视频时，同一个临时片段路径会在 FFmpeg 拼接列表中出现多次。
    # 拼接必须保留重复项，但清理只能删除一次；这里按原顺序统一去重，让所有
    # 调用方都获得幂等行为，也避免首次删除成功后连续输出 FileNotFoundError。
    unique_files = dict.fromkeys(file for file in files if file)
    for file in unique_files:
        try:
            os.remove(file)
        except FileNotFoundError:
            # 清理动作允许文件已经不存在，例如 FFmpeg 失败路径或并发清理已经
            # 回收文件；这不是需要用户处理的问题，不应污染生成日志。
            continue
        except OSError as e:
            # 权限、只读文件系统或磁盘异常会留下真实临时文件，保留 warning
            # 便于根据具体路径和系统错误定位环境问题。
            logger.warning(f"failed to delete temporary file {file}: {str(e)}")


def get_bgm_file(bgm_type: str = "random", bgm_file: str = ""):
    if not bgm_type:
        return ""

    if bgm_file:
        try:
            resolved_bgm_file = bgm_service.resolve_bgm_file(bgm_file)
        except ValueError as exc:
            # API 请求里的 bgm_file 来自用户输入，只允许解析到用户 BGM 或内置
            # 歌曲目录，阻止 MoviePy 读取配置、密钥等任意服务器文件。
            logger.warning(
                f"reject unsafe bgm file: {bgm_file}, error: {str(exc)}"
            )
            return ""
        return resolved_bgm_file

    if bgm_type == "random":
        files = bgm_service.list_bgm_files()
        # 当背景音乐目录为空时，直接回退为“不使用 BGM”，避免 random.choice([]) 抛异常。
        if not files:
            logger.warning("no background music files found")
            return ""
        return random.choice(files)

    return ""


def _fit_clip_to_canvas(
    clip,
    *,
    target_width: int,
    target_height: int,
    fit_mode: VideoFitMode | str = VideoFitMode.cover,
):
    """Resize a clip to an exact canvas using cover/crop or contain/letterbox."""
    source_width, source_height = (int(value) for value in clip.size)
    target_width = int(target_width)
    target_height = int(target_height)
    if min(source_width, source_height, target_width, target_height) <= 0:
        raise ValueError(
            "video dimensions must be positive: "
            f"source={source_width}x{source_height}, "
            f"target={target_width}x{target_height}"
        )

    mode = VideoFitMode(fit_mode)
    if (source_width, source_height) == (target_width, target_height):
        return clip

    # Exact aspect-ratio matches do not need either a crop or a background.
    if source_width * target_height == source_height * target_width:
        return clip.resized(new_size=(target_width, target_height))

    width_scale = target_width / source_width
    height_scale = target_height / source_height

    if mode == VideoFitMode.cover:
        # ceil guarantees the resized clip covers the complete canvas despite
        # floating-point rounding. Any excess is removed symmetrically.
        scale_factor = max(width_scale, height_scale)
        resized_width = max(target_width, math.ceil(source_width * scale_factor))
        resized_height = max(target_height, math.ceil(source_height * scale_factor))
        resized_clip = clip.resized(new_size=(resized_width, resized_height))
        crop_x = max(0, (resized_width - target_width) // 2)
        crop_y = max(0, (resized_height - target_height) // 2)
        return resized_clip.cropped(
            x1=crop_x,
            y1=crop_y,
            width=target_width,
            height=target_height,
        )

    # contain preserves the legacy behavior: show the complete source frame,
    # centered over a black canvas when the aspect ratios differ.
    scale_factor = min(width_scale, height_scale)
    resized_width = max(1, min(target_width, int(source_width * scale_factor)))
    resized_height = max(1, min(target_height, int(source_height * scale_factor)))
    background = ColorClip(
        size=(target_width, target_height), color=(0, 0, 0)
    ).with_duration(clip.duration)
    resized_clip = clip.resized(
        new_size=(resized_width, resized_height)
    ).with_position("center")
    return CompositeVideoClip(
        [background, resized_clip], size=(target_width, target_height)
    ).with_duration(clip.duration)


def combine_videos(
    combined_video_path: str,
    video_paths: List[str],
    audio_file: str,
    video_aspect: VideoAspect = VideoAspect.portrait,
    video_concat_mode: VideoConcatMode = VideoConcatMode.random,
    video_transition_mode: VideoTransitionMode = None,
    max_clip_duration: int = 5,
    threads: int = 2,
    clip_speed: float = 1.0,
    video_fit_mode: VideoFitMode = VideoFitMode.cover,
    source_usage: dict[str, int] | None = None,
    source_groups: dict[str, str] | None = None,
    used_video_paths: List[str] | None = None,
    scene_clip_instructions: List[Any] | None = None,
    render_timings: dict[str, float] | None = None,
    progress_callback: Callable[[float], None] | None = None,
    stage_callback: Callable[[str], None] | None = None,
) -> str:
    if stage_callback:
        stage_callback("SCENE_RENDER_PREP")
    t_prep_start = perf_counter()
    audio_clip = AudioFileClip(audio_file)
    try:
        # 这里只需要读取旁白音频时长来决定素材视频拼接长度；后续不会再使用
        # audio_clip。读取完成后立即关闭，避免早退或异常路径泄漏文件句柄。
        audio_duration = audio_clip.duration
    finally:
        close_clip(audio_clip, collect_garbage=False)
    logger.info(f"audio duration: {audio_duration} seconds")
    logger.info(f"maximum clip duration: {max_clip_duration} seconds")
    required_video_duration = _get_required_video_duration(audio_duration)
    logger.info(
        f"required video duration: {required_video_duration:.2f} seconds "
        f"(audio duration + {_VIDEO_DURATION_SAFETY_MARGIN:.2f}s safety margin)"
    )

    # 兼容 API 直接调用时未传转场模式的情况，避免后续访问 .value 时崩溃。
    transition_value = getattr(video_transition_mode, "value", video_transition_mode)
    normalized_clip_speed = utils.normalize_clip_speed(clip_speed)
    if normalized_clip_speed != 1.0:
        # 只记录一次最终生效值，既方便定位 API 越界参数被归一化的问题，
        # 也避免在逐片段热路径中重复输出相同日志。
        logger.info(f"clip playback speed: {normalized_clip_speed:.2f}x")
    # max_clip_duration 约束的是成片里的最终播放时长，而不是源视频读取时长。
    # MoviePy 以 0.5 倍速播放 1.5 秒源画面会得到 3 秒片段，以 2 倍速播放
    # 6 秒源画面同样会得到 3 秒片段。因此切片前必须按速度反推源时长；如果
    # 仍固定读取 3 秒再慢放、裁剪，下一段却从源视频第 3 秒开始，会跳过中间
    # 1.5 秒画面。该计算同时保证不同速度下的源时间线连续且无重叠。
    source_clip_duration = max_clip_duration * normalized_clip_speed
    output_dir = os.path.dirname(combined_video_path)

    aspect = VideoAspect(video_aspect)
    fit_mode = VideoFitMode(video_fit_mode)
    video_width, video_height = aspect.to_resolution()

    processed_clips = []
    video_duration = 0

    if scene_clip_instructions:
        # Modo baseado em cenas (V16.4): cada cena tem duração exata e ordem estrita
        sorted_instructions = sorted(
            scene_clip_instructions,
            key=lambda x: getattr(x, "scene_index", x.get("scene_index", 0) if isinstance(x, dict) else 0),
        )
        total_instructions_duration = sum(
            float(getattr(x, "duration_seconds", x.get("duration_seconds", 0.0) if isinstance(x, dict) else 0.0))
            for x in sorted_instructions
        )
        # Residual de segurança: se a soma das instruções for menor que required_video_duration,
        # apenas a ÚLTIMA cena absorve o residual para garantir cobertura completa do áudio.
        residual_margin = max(0.0, required_video_duration - total_instructions_duration)

        scene_render_prep_seconds = perf_counter() - t_prep_start
        logger.info(f"[SCENE_RENDER][TIMING] SCENE_RENDER_PREP_SECONDS={scene_render_prep_seconds:.3f}")
        if render_timings is not None:
            render_timings["SCENE_RENDER_PREP_SECONDS"] = scene_render_prep_seconds

        t_clips_start = perf_counter()
        if stage_callback:
            stage_callback("SCENE_RENDER_CLIPS")
        for idx, inst in enumerate(sorted_instructions):
            scene_idx = getattr(inst, "scene_index", inst.get("scene_index", idx + 1) if isinstance(inst, dict) else idx + 1)
            mat_path = getattr(inst, "material_path", inst.get("material_path", "") if isinstance(inst, dict) else "")
            base_dur = float(getattr(inst, "duration_seconds", inst.get("duration_seconds", max_clip_duration) if isinstance(inst, dict) else max_clip_duration))

            if not mat_path or not os.path.exists(mat_path):
                logger.error(f"[SCENE_RENDER][BLOCK] material path '{mat_path}' for scene {scene_idx} does not exist")
                raise SceneRenderError(
                    f"SCENE_RENDER_FAILURE: material path '{mat_path}' for scene {scene_idx} does not exist",
                    reason_code="SCENE_RENDER_FAILURE",
                )

            # Apenas a última cena pode absorver o residual controlado
            if idx == len(sorted_instructions) - 1 and residual_margin > 0.0:
                scene_target_duration = round(base_dur + residual_margin, 3)
            else:
                scene_target_duration = base_dur

            logger.info(f"[SCENE_RENDER][SCENE_START] scene={scene_idx}")
            try:
                raw_clip = _open_video_clip_quietly(mat_path)
                clip = None
                try:
                    needed_source_dur = scene_target_duration * normalized_clip_speed
                    if isinstance(raw_clip, ImageClip) or raw_clip.duration is None:
                        raw_clip = raw_clip.with_duration(needed_source_dur)

                    source_dur = raw_clip.duration
                    if source_dur is None or source_dur <= 0:
                        raise SceneRenderError(
                            f"SCENE_RENDER_FAILURE: source clip duration <= 0 for scene {scene_idx}",
                            reason_code="SCENE_RENDER_FAILURE",
                        )

                    if source_dur >= needed_source_dur:
                        clip = raw_clip.subclipped(0, needed_source_dur)
                    else:
                        # Source curto: repete internamente A MESMA cena se necessário
                        loops = math.ceil(needed_source_dur / max(0.1, source_dur))
                        clip = concatenate_videoclips([raw_clip] * loops).subclipped(0, needed_source_dur)

                    if normalized_clip_speed != 1.0:
                        clip = clip.with_speed_scaled(normalized_clip_speed)

                    inst_fit = getattr(inst, "fit_mode", None)
                    if isinstance(inst, dict):
                        inst_fit = inst.get("fit_mode")
                    effective_fit = VideoFitMode(inst_fit) if inst_fit else fit_mode

                    clip_w, clip_h = clip.size
                    if clip_w != video_width or clip_h != video_height:
                        clip = _fit_clip_to_canvas(
                            clip,
                            target_width=video_width,
                            target_height=video_height,
                            fit_mode=effective_fit,
                        )

                    # Transições
                    if transition_value in (None, VideoTransitionMode.none.value):
                        pass
                    elif transition_value == VideoTransitionMode.fade_in.value:
                        clip = video_effects.fadein_transition(clip, 1)
                    elif transition_value == VideoTransitionMode.fade_out.value:
                        clip = video_effects.fadeout_transition(clip, 1)
                    elif transition_value == VideoTransitionMode.slide_in.value:
                        clip = video_effects.slidein_transition(clip, 1, "left")
                    elif transition_value == VideoTransitionMode.slide_out.value:
                        clip = video_effects.slideout_transition(clip, 1, "left")
                    elif transition_value == VideoTransitionMode.zoom_in.value:
                        clip = video_effects.zoomin_transition(clip, 1)
                    elif transition_value == VideoTransitionMode.zoom_out.value:
                        clip = video_effects.zoomout_transition(clip, 1)

                    if clip.duration > scene_target_duration:
                        clip = clip.subclipped(0, scene_target_duration)

                    clip_file = f"{output_dir}/temp-clip-scene-{scene_idx}.mp4"
                    _write_videofile_with_codec_fallback(
                        clip,
                        clip_file,
                        codec=_get_configured_video_codec(),
                        logger=None,
                        fps=fps,
                        threads=threads or 2,
                    )
                    logger.info(f"[SCENE_RENDER][SCENE_WRITTEN] scene={scene_idx}")
                    clip_duration_saved = clip.duration
                    close_clip(clip, collect_garbage=False)
                    clip = None

                    processed_clips.append(
                        SubClippedVideoClip(
                            file_path=clip_file,
                            duration=clip_duration_saved,
                            width=video_width,
                            height=video_height,
                            source_file_path=mat_path,
                            scene_index=scene_idx,
                        )
                    )
                    video_duration += clip_duration_saved
                    logger.info(
                        f"processed scene clip {len(processed_clips)}: "
                        f"{video_duration:.1f} of {required_video_duration:.1f}s covered"
                    )
                    _report_clip_progress(
                        progress_callback, video_duration, required_video_duration
                    )
                finally:
                    if clip is not None:
                        close_clip(clip, collect_garbage=False)
                    close_clip(raw_clip, collect_garbage=False)
                    logger.info(f"[SCENE_RENDER][SCENE_CLOSED] scene={scene_idx}")
            except Exception as e:
                logger.error(f"[SCENE_RENDER][BLOCK] failed to process scene clip {scene_idx}: {str(e)}")
                if isinstance(e, SceneRenderError):
                    raise
                raise SceneRenderError(
                    f"SCENE_RENDER_FAILURE: failed to render scene {scene_idx}: {str(e)}",
                    reason_code="SCENE_RENDER_FAILURE",
                ) from e

        t_gc_start = perf_counter()
        logger.info("[SCENE_RENDER][GC_START]")
        gc_collected = gc.collect()
        gc_duration = perf_counter() - t_gc_start
        logger.info(f"[SCENE_RENDER][GC_DONE] collected={gc_collected} duration={gc_duration:.3f}")

        # Validações mandatórias antes da concatenação da timeline de cenas
        if len(processed_clips) != len(scene_clip_instructions):
            logger.error(
                f"[SCENE_RENDER][BLOCK] processed_clips count ({len(processed_clips)}) != "
                f"instructions count ({len(scene_clip_instructions)})"
            )
            raise SceneRenderError(
                f"SCENE_RENDER_FAILURE: processed {len(processed_clips)} clips but expected {len(scene_clip_instructions)}",
                reason_code="SCENE_RENDER_FAILURE",
            )

        processed_indexes = [c.scene_index for c in processed_clips]
        expected_indexes = list(range(1, len(scene_clip_instructions) + 1))
        if processed_indexes != expected_indexes:
            logger.error(
                f"[SCENE_RENDER][BLOCK] scene indexes mismatch: got {processed_indexes}, expected {expected_indexes}"
            )
            raise SceneRenderError(
                f"SCENE_RENDER_FAILURE: processed scene indexes {processed_indexes} do not match expected {expected_indexes}",
                reason_code="SCENE_RENDER_FAILURE",
            )

        scene_render_clips_seconds = perf_counter() - t_clips_start
        logger.info(f"[SCENE_RENDER][TIMING] SCENE_RENDER_CLIPS_SECONDS={scene_render_clips_seconds:.3f}")
        if render_timings is not None:
            render_timings["SCENE_RENDER_CLIPS_SECONDS"] = scene_render_clips_seconds
        t_pre_concat_start = perf_counter()
    else:
        # Fluxo legado (inalterado)
        subclipped_items = []
        for video_path in video_paths:
            clip = _open_video_clip_quietly(video_path)
            clip_duration = clip.duration
            clip_w, clip_h = clip.size
            close_clip(clip)

            start_time = 0

            while start_time < clip_duration:
                end_time = min(start_time + source_clip_duration, clip_duration)

                # 保留所有有效分段。
                # 这样既不会丢掉“整段视频本身就短于 max_clip_duration”的素材，
                # 也不会吞掉长视频最后剩下的一小段尾部内容。
                if end_time > start_time:
                    subclipped_items.append(
                        SubClippedVideoClip(
                            file_path=video_path,
                            start_time=start_time,
                            end_time=end_time,
                            width=clip_w,
                            height=clip_h,
                            source_file_path=video_path,
                        )
                    )

                start_time = end_time
                if video_concat_mode.value == VideoConcatMode.sequential.value:
                    break

        subclipped_items = _prioritize_unique_source_clips(
            subclipped_items=subclipped_items,
            concat_mode=video_concat_mode,
            **({"source_usage": source_usage, "source_groups": source_groups}
               if source_usage is not None else {}),
        )

        logger.debug(f"total subclipped items: {len(subclipped_items)}")

        # Add downloaded clips over and over until the duration of the audio (max_duration) has been reached
        if stage_callback:
            stage_callback("SCENE_RENDER_CLIPS")
        for i, subclipped_item in enumerate(subclipped_items):
            if video_duration >= required_video_duration:
                break

            logger.debug(
                f"processing clip {i+1}: {subclipped_item.width}x{subclipped_item.height}, "
                f"source: {os.path.basename(subclipped_item.source_file_path)}, "
                f"current duration: {video_duration:.2f}s, "
                f"remaining: {required_video_duration - video_duration:.2f}s"
            )
            try:
                clip = _open_video_clip_quietly(subclipped_item.file_path).subclipped(
                    subclipped_item.start_time, subclipped_item.end_time
                )
                # 播放速度属于素材本身属性，应在转场前应用。这样 Fade/Slide 等一秒转场
                # 不会跟随素材速度变成 0.5 秒或 2 秒；后续最大时长裁剪继续作为
                # 浮点误差或异常素材时长的安全兜底，保证最终片段不突破配置上限。
                if normalized_clip_speed != 1.0:
                    clip = clip.with_speed_scaled(normalized_clip_speed)
                # Normalize every source clip before transitions are applied. In cover mode
                # the clip fills the canvas and the excess edges are cropped; contain keeps
                # the complete source frame and uses black bars for the unused area.
                clip_w, clip_h = clip.size
                if clip_w != video_width or clip_h != video_height:
                    clip_ratio = clip.w / clip.h
                    video_ratio = video_width / video_height
                    logger.debug(
                        "resizing clip, "
                        f"source: {clip_w}x{clip_h}, ratio: {clip_ratio:.2f}, "
                        f"target: {video_width}x{video_height}, ratio: {video_ratio:.2f}, "
                        f"fit_mode: {fit_mode.value}"
                    )
                    clip = _fit_clip_to_canvas(
                        clip,
                        target_width=video_width,
                        target_height=video_height,
                        fit_mode=fit_mode,
                    )

                shuffle_side = random.choice(["left", "right", "top", "bottom"])
                if transition_value in (None, VideoTransitionMode.none.value):
                    clip = clip
                elif transition_value == VideoTransitionMode.fade_in.value:
                    clip = video_effects.fadein_transition(clip, 1)
                elif transition_value == VideoTransitionMode.fade_out.value:
                    clip = video_effects.fadeout_transition(clip, 1)
                elif transition_value == VideoTransitionMode.slide_in.value:
                    clip = video_effects.slidein_transition(clip, 1, shuffle_side)
                elif transition_value == VideoTransitionMode.slide_out.value:
                    clip = video_effects.slideout_transition(clip, 1, shuffle_side)
                elif transition_value == VideoTransitionMode.zoom_in.value:
                    clip = video_effects.zoomin_transition(clip, 1)
                elif transition_value == VideoTransitionMode.zoom_out.value:
                    clip = video_effects.zoomout_transition(clip, 1)
                elif transition_value == VideoTransitionMode.shuffle.value:
                    transition_funcs = [
                        lambda c: video_effects.fadein_transition(c, 1),
                        lambda c: video_effects.fadeout_transition(c, 1),
                        lambda c: video_effects.slidein_transition(c, 1, shuffle_side),
                        lambda c: video_effects.slideout_transition(c, 1, shuffle_side),
                        lambda c: video_effects.zoomin_transition(c, 1),
                        lambda c: video_effects.zoomout_transition(c, 1),
                    ]
                    shuffle_transition = random.choice(transition_funcs)
                    clip = shuffle_transition(clip)

                if clip.duration > max_clip_duration:
                    clip = clip.subclipped(0, max_clip_duration)

                # wirte clip to temp file
                clip_file = f"{output_dir}/temp-clip-{i+1}.mp4"
                _write_videofile_with_codec_fallback(
                    clip,
                    clip_file,
                    codec=_get_configured_video_codec(),
                    logger=None,
                    fps=fps,
                )

                # Store clip duration before closing
                clip_duration_saved = clip.duration
                close_clip(clip)

                processed_clips.append(
                    SubClippedVideoClip(
                        file_path=clip_file,
                        duration=clip_duration_saved,
                        width=clip_w,
                        height=clip_h,
                        source_file_path=subclipped_item.source_file_path,
                    )
                )
                video_duration += clip_duration_saved
                logger.info(
                    f"processed clip {len(processed_clips)}: "
                    f"{video_duration:.1f} of {required_video_duration:.1f}s covered"
                )
                _report_clip_progress(
                    progress_callback, video_duration, required_video_duration
                )

            except Exception as e:
                logger.error(f"failed to process clip: {str(e)}")

        # loop processed clips until the video duration covers the audio duration and the small safety margin.
        if video_duration < required_video_duration:
            logger.warning(
                f"video duration ({video_duration:.2f}s) is shorter than required duration "
                f"({required_video_duration:.2f}s), looping clips to match audio length."
            )
            base_clips = processed_clips.copy()
            for clip in itertools.cycle(base_clips):
                if video_duration >= required_video_duration:
                    break
                processed_clips.append(clip)
                video_duration += clip.duration
            logger.info(
                f"video duration: {video_duration:.2f}s, audio duration: {audio_duration:.2f}s, "
                f"required duration: {required_video_duration:.2f}s, "
                f"looped {len(processed_clips)-len(base_clips)} clips"
            )

    # merge video clips progressively, avoid loading all videos at once to avoid memory overflow
    logger.info("starting clip merging process")
    scene_pre_concat_seconds = 0.0
    if scene_clip_instructions:
        if len(processed_clips) != len(scene_clip_instructions):
            raise SceneRenderError(
                f"SCENE_RENDER_FAILURE: partial timeline blocked before concat ({len(processed_clips)}/{len(scene_clip_instructions)})",
                reason_code="SCENE_RENDER_FAILURE",
            )
        processed_indexes = [c.scene_index for c in processed_clips]
        expected_indexes = list(range(1, len(scene_clip_instructions) + 1))
        if processed_indexes != expected_indexes:
            raise SceneRenderError(
                f"SCENE_RENDER_FAILURE: processed scene indexes {processed_indexes} do not match expected {expected_indexes}",
                reason_code="SCENE_RENDER_FAILURE",
            )
        scene_pre_concat_seconds = perf_counter() - t_pre_concat_start
        if render_timings is not None:
            render_timings["SCENE_RENDER_PRE_CONCAT_SECONDS"] = scene_pre_concat_seconds

    if not processed_clips:
        logger.warning("no clips available for merging")
        return combined_video_path

    clip_files = [clip.file_path for clip in processed_clips]
    logger.info(f"concatenating {len(clip_files)} clips with ffmpeg")
    if stage_callback:
        stage_callback("CONCAT")
    t_concat_start = perf_counter()
    try:
        concat_video_clips_with_ffmpeg(
            clip_files=clip_files,
            output_file=combined_video_path,
            threads=threads,
            output_dir=output_dir,
            max_duration=audio_duration,
            allow_stream_copy=bool(scene_clip_instructions),
        )
        concat_seconds = perf_counter() - t_concat_start
        if scene_clip_instructions:
            logger.info(f"[SCENE_RENDER][TIMING] CONCAT_SECONDS={concat_seconds:.3f}")
            if render_timings is not None:
                render_timings["CONCAT_SECONDS"] = concat_seconds

        t_post_concat_start = perf_counter()
        if used_video_paths is not None:
            # Exclude safety-margin clips that FFmpeg trims entirely from the output.
            elapsed = 0.0
            for clip in processed_clips:
                if elapsed >= audio_duration:
                    break
                used_video_paths.append(clip.source_file_path)
                elapsed += clip.duration
    finally:
        # clean temp files
        delete_files(clip_files)
    scene_post_concat_seconds = perf_counter() - t_post_concat_start
    if scene_clip_instructions and render_timings is not None:
        render_timings["SCENE_RENDER_POST_CONCAT_SECONDS"] = scene_post_concat_seconds

    combine_videos_seconds = perf_counter() - t_prep_start
    if render_timings is not None:
        render_timings["COMBINE_VIDEOS_SECONDS"] = combine_videos_seconds
        if scene_clip_instructions:
            combine_accounted = (
                scene_render_prep_seconds
                + scene_render_clips_seconds
                + scene_pre_concat_seconds
                + concat_seconds
                + scene_post_concat_seconds
            )
            combine_unaccounted = max(0.0, combine_videos_seconds - combine_accounted)
            render_timings["COMBINE_VIDEOS_UNACCOUNTED_SECONDS"] = combine_unaccounted
            if combine_unaccounted > 1.0:
                logger.warning(
                    f"[SCENE_RENDER][TIMING_GAP] COMBINE_VIDEOS_UNACCOUNTED_SECONDS={combine_unaccounted:.3f}s exceeds threshold"
                )

    logger.info("video combining completed")
    return combined_video_path


def wrap_text(text, max_width, font="Arial", fontsize=60):
    # 字幕换行必须在真正创建 TextClip 前完成，否则 MoviePy 只会按原始文本
    # 计算渲染区域。这里用 PIL 按当前字体和字号测量宽度，确保每一行都尽量
    # 控制在视频可用宽度内，避免大字号或中文长句直接溢出画面。
    font = ImageFont.truetype(font, fontsize)
    max_width = int(max_width)

    # getbbox() 返回的是“当前字形的可见墨迹高度”，并不是字体行高。例如只含
    # A、m、n 等无下伸部字符的英文会缺少 descent，多行时这个误差会逐行累积，
    # 最终让 TextClip 的最后一行被画布裁掉。ascent + descent 来自字体自身，
    # 不受具体语种和字符组合影响，也与 MoviePy 的 baseline 绘制模型一致。
    ascent, descent = font.getmetrics()
    line_height = int(ascent + descent)
    if line_height <= 0:
        # 正常 TrueType/OpenType 字体不会进入这里；保留可诊断日志和字号兜底，
        # 避免损坏或非常规字体返回异常 metrics 后生成零高度字幕。
        logger.warning(
            "invalid subtitle font metrics, fallback to font size: "
            f"ascent={ascent}, descent={descent}, fontsize={fontsize}"
        )
        line_height = max(1, int(fontsize))

    def get_text_size(inner_text):
        inner_text = inner_text.strip()
        if not inner_text:
            return 0, line_height
        left, top, right, bottom = font.getbbox(inner_text)
        # bbox 仍适合测量换行所需的实际宽度；高度必须始终使用稳定字体行高。
        return right - left, line_height

    width, height = get_text_size(text)
    if width <= max_width:
        # SRT 条目允许作者手工换行。即使整段文本在宽度上不需要再次折行，
        # 画布高度仍必须按现有行数计算，否则第二行及后续行会被裁掉。
        return text, (text.count("\n") + 1) * line_height

    def split_long_token(token):
        # 当一个 token 本身就超宽时（常见于中文无空格长句，或英文超长单词），
        # 退化为字符级拆分。关键点是：检测到 candidate 超宽时，先提交上一个
        # 仍然合法的 current，再把当前字符放入下一行，不能把超宽字符塞回上一行。
        lines = []
        current = ""
        for char in token:
            candidate = f"{current}{char}"
            candidate_width, _ = get_text_size(candidate)
            if candidate_width <= max_width or not current:
                current = candidate
                continue
            lines.append(current)
            current = char
        if current:
            lines.append(current)
        return lines

    lines = []
    current = ""
    words = text.split(" ")
    for word in words:
        candidate = f"{current} {word}".strip() if current else word
        candidate_width, _ = get_text_size(candidate)
        if candidate_width <= max_width:
            current = candidate
            continue

        if current:
            lines.append(current)

        word_width, _ = get_text_size(word)
        if word_width <= max_width:
            current = word
        else:
            lines.extend(split_long_token(word))
            current = ""

    if current:
        lines.append(current)

    line_start_punctuation = "，。！？；：、,.!?;:)]}）】》」』”’"
    for index in range(1, len(lines)):
        # 中文长句按字符拆分时，最后一个句号、逗号等闭合标点可能被单独
        # 放到下一行，导致字幕背景被异常撑高，视觉上像一个小点掉在正文
        # 下方。这里在不重新设计换行算法的前提下，把上一行最后一个字
        # 移到标点行前面，让标点跟随文字显示，兼容中英文常见闭合标点。
        if not lines[index] or lines[index][0] not in line_start_punctuation:
            continue
        if len(lines[index - 1]) <= 1:
            continue

        candidate = f"{lines[index - 1][-1]}{lines[index]}"
        candidate_width, _ = get_text_size(candidate)
        if candidate_width <= max_width:
            lines[index] = candidate
            lines[index - 1] = lines[index - 1][:-1]

    result = "\n".join(line.strip() for line in lines if line.strip()).strip()
    # 高度以最终结果为准。原文本中的显式换行可能保留在某个 token 内，
    # 此时临时 lines 列表的长度不等于 MoviePy 实际渲染的行数。
    height = (result.count("\n") + 1) * line_height
    return result, height


def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    # 字幕背景色来自 API/WebUI 参数，可能为空或格式不规范。这里统一只接受
    # #RRGGBB 形式，非法值回退为黑色，避免 PIL 渲染阶段抛出异常中断任务。
    if isinstance(color, str) and color.startswith("#") and len(color) == 7:
        try:
            return (int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16))
        except ValueError:
            pass
    return (0, 0, 0)


def _rounded_subtitle_background_clip(
    width: int,
    height: int,
    color: str,
    alpha: int = 140,
    radius: int = 16,
) -> ImageClip:
    # 新字幕背景仅在用户显式开启时使用：通过 RGBA 图片绘制圆角半透明底板，
    # 再交给 MoviePy 作为透明 ImageClip 参与合成。这样默认路径完全不变，
    # 同时可以低成本试验更柔和的字幕视觉效果。
    rgb = _hex_to_rgb(color)
    safe_alpha = max(0, min(255, int(alpha)))
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle(
        [0, 0, max(0, width - 1), max(0, height - 1)],
        radius=max(0, int(radius)),
        fill=(rgb[0], rgb[1], rgb[2], safe_alpha),
    )
    return ImageClip(np.array(img), transparent=True)


def _get_visible_center_position(
    text_clip: TextClip,
    container_width: int,
    container_height: int,
) -> tuple[int, int]:
    """
    按文字真实可见像素把 TextClip 放到背景容器中心。

    MoviePy 的 TextClip 会按字体行高和 baseline 创建透明画布。很多字体的
    可见字形并不在这个画布的几何中心，直接 `with_position("center")`
    会把整块透明画布居中，导致字幕看起来偏上或偏下。这里读取 TextClip
    的透明 mask，只根据实际有像素的 bbox 计算偏移，让用户看到的文字
    在字幕背景里视觉居中。
    """
    x = int(round((container_width - text_clip.w) / 2))
    y = int(round((container_height - text_clip.h) / 2))

    try:
        if text_clip.mask is None:
            return x, y

        mask_frame = text_clip.mask.get_frame(0)
        ys, _ = np.where(mask_frame > 0.01)
        if len(ys) == 0:
            return x, y

        visible_top = int(ys.min())
        visible_bottom = int(ys.max())
        visible_height = visible_bottom - visible_top + 1
        y = int(round((container_height - visible_height) / 2 - visible_top))
    except Exception as exc:
        logger.debug(f"failed to center subtitle text by visible mask: {str(exc)}")

    return x, y


def subtitle_colors_are_indistinguishable(params: VideoParams) -> bool:
    """判断字幕文字和背景是否同色，提醒用户可能无法看清字幕。"""
    if not params.subtitle_enabled or not params.text_background_color:
        return False

    def normalize_color(value):
        if isinstance(value, bool):
            return "#000000" if value else ""
        return str(value or "").strip().lower()

    text_color = normalize_color(params.text_fore_color)
    background_color = normalize_color(params.text_background_color)
    return bool(text_color and text_color == background_color)


@lru_cache(maxsize=64)
def _subtitle_font_supports_sample(font_path: str, sample: str) -> bool:
    """检查字体是否包含样本文字需要的字形，并缓存重复检查结果。"""
    try:
        font = ImageFont.truetype(font_path, 30)
        missing_mask = font.getmask("\U0010ffff")
        missing_signature = (
            missing_mask.size,
            missing_mask.getbbox(),
            bytes(missing_mask),
        )
        for char in sample:
            char_mask = font.getmask(char)
            char_signature = (
                char_mask.size,
                char_mask.getbbox(),
                bytes(char_mask),
            )
            if char_mask.getbbox() is None or char_signature == missing_signature:
                return False
        return True
    except Exception as e:
        # 字体探测失败不应阻止用户生成；保留日志供环境兼容问题排查。
        logger.warning(f"failed to inspect subtitle font glyphs: {font_path}, {e}")
        return True


def subtitle_font_supports_text(font_path: str, text: str) -> bool:
    """检查字体能否绘制文本中的字母和数字，忽略空白及标点符号。"""
    sample = "".join(
        dict.fromkeys(
            char
            for char in str(text or "")
            if unicodedata.category(char)[0] in {"L", "N"}
        )
    )[:64]
    if not sample:
        return True
    return _subtitle_font_supports_sample(font_path, sample)


def _srt_timestamp_to_ass(ts: str) -> str:
    """Converte timestamp SRT ('00:01:23,450') para formato ASS ('0:01:23.45')."""
    ts = ts.strip().replace(",", ".")
    parts = ts.split(":")
    if len(parts) == 3:
        h = int(parts[0])
        m = parts[1]
        s_ms = parts[2]
        if "." in s_ms:
            sec, ms = s_ms.split(".", 1)
            cs = ms[:2].ljust(2, "0")
            return f"{h}:{m}:{sec}.{cs}"
        return f"{h}:{m}:{s_ms}.00"
    return ts


def _hex_to_ass_color(color_str: str, default: str = "&H00FFFFFF&") -> str:
    """Converte cor hexadecimal (#RRGGBB) para o formato ASS (&HAABBGGRR&)."""
    try:
        rgb = ImageColor.getrgb(color_str)
        return f"&H00{rgb[2]:02X}{rgb[1]:02X}{rgb[0]:02X}&"
    except Exception:
        return default


def _convert_subtitles_to_ass(
    subtitle_path: str,
    ass_path: str,
    params: VideoParams,
    video_width: int,
    video_height: int,
    font_path: str,
) -> bool:
    """Converte legendas SRT para ASS preservando exatamente quebras de linha e estilo."""
    try:
        from app.services import subtitle as subtitle_service

        subtitles = subtitle_service.file_to_subtitles(subtitle_path)
        if not subtitles:
            return False

        font_family = "Arial"
        wrap_font = font_path
        if font_path and os.path.isfile(font_path):
            try:
                f = ImageFont.truetype(font_path, int(params.font_size))
                font_family = f.getname()[0]
            except Exception:
                font_family = os.path.splitext(os.path.basename(font_path))[0]
        else:
            default_font = os.path.join(utils.font_dir(), "STHeitiMedium.ttc")
            wrap_font = default_font if os.path.isfile(default_font) else "Arial"

        primary_color = _hex_to_ass_color(params.text_fore_color, "&H00FFFFFF&")
        outline_color = _hex_to_ass_color(params.stroke_color, "&H00000000&")
        outline = max(0, int(params.stroke_width))
        font_size = int(params.font_size)

        pos = getattr(params, "subtitle_position", "bottom")
        if pos in ("bottom", None, ""):
            alignment = 2
            if video_height > video_width:
                # V16.5.1 Subtitle Recovery: Região inferior segura para vídeo vertical (9:16)
                # O rodapé absoluto (5%) colide com a UI do Shorts/TikTok (nome do canal, som, botões).
                # Posicionamos a margem vertical em ~22% da altura útil (colocando o texto entre 70% e 80%).
                margin_v = max(20, int(video_height * 0.22))
            else:
                margin_v = max(10, int(video_height * 0.08))
        elif pos == "top":
            alignment = 8
            margin_v = max(10, int(video_height * 0.05))
        elif pos == "center":
            alignment = 5
            margin_v = 0
        else:
            # two_thirds e custom não devem ser convertidos para ASS
            return False

        from app.services import short_growth
        hook_cover_text = short_growth.resolve_hook_cover_text(params)
        hook_style_line = ""
        hook_dialogue_line = ""
        if hook_cover_text:
            hook_font_size = (
                max(76, int(video_height * 0.062))
                if video_height > video_width
                else max(64, int(video_height * 0.095))
            )
            hook_margin_v = (
                max(48, int(video_height * 0.13))
                if video_height > video_width
                else max(32, int(video_height * 0.10))
            )
            hook_outline = max(10, outline + 7)
            # Amarelo #FFE600 em ASS (BGR) = &H0000E6FF&, negrito (-1), contorno ultragrosso e sombra profunda, topo central seguro
            hook_style_line = (
                f"\nStyle: HookCover,{font_family},{hook_font_size},&H0000E6FF&,&H000000FF,"
                f"&H00000000&,&H90000000&,-1,0,0,0,100,100,0,0,1,{hook_outline},4,8,40,40,{hook_margin_v},1"
            )
            try:
                hook_wrapped, _ = wrap_text(
                    hook_cover_text,
                    max_width=int(video_width * 0.86),
                    font=wrap_font,
                    fontsize=hook_font_size,
                )
            except Exception:
                hook_wrapped = hook_cover_text
            hook_text_ass = hook_wrapped.replace(chr(10), r"\N")
            hook_end_ass = _srt_timestamp_to_ass("00:00:01,600")
            hook_dialogue_line = f"Dialogue: 1,0:00:00.00,{hook_end_ass},HookCover,,0,0,0,,{hook_text_ass}"

        header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {video_width}
PlayResY: {video_height}
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font_family},{font_size},{primary_color},&H000000FF,{outline_color},&H00000000,0,0,0,0,100,100,0,0,1,{outline},0,{alignment},20,20,{margin_v},1{hook_style_line}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
        # V16.5.1: Em vídeos verticais (Shorts/TikTok), margem horizontal de 85% evita sobreposição dos botões de ação na lateral direita
        max_width = int(video_width * 0.85) if video_height > video_width else int(video_width * 0.9)
        dialogue_lines = []
        if hook_dialogue_line:
            dialogue_lines.append(hook_dialogue_line)
        for _idx, times_str, text_item in subtitles:
            if "-->" not in times_str:
                continue
            start_str, end_str = times_str.split("-->", 1)
            start_ass = _srt_timestamp_to_ass(start_str)
            end_ass = _srt_timestamp_to_ass(end_str)

            try:
                wrapped_txt, _ = wrap_text(
                    text_item.strip(),
                    max_width=max_width,
                    font=wrap_font,
                    fontsize=font_size,
                )
            except Exception:
                wrapped_txt = text_item.strip()
            dialogue_text = wrapped_txt.replace(chr(10), r"\N")
            dialogue_lines.append(
                f"Dialogue: 0,{start_ass},{end_ass},Default,,0,0,0,,{dialogue_text}"
            )

        with open(ass_path, "w", encoding="utf-8") as f:
            f.write(header + "\n".join(dialogue_lines) + "\n")
        return True
    except Exception as e:
        logger.warning(f"failed to convert subtitles to ASS: {e}")
        return False


def _can_use_ffmpeg_native_final_render(
    params: VideoParams,
    subtitle_path: str | None,
    font_path: str,
) -> bool:
    """Verifica se a renderização final pode ser executada via FFmpeg nativo sem perda visual."""
    if getattr(params, "avatar_mode", const.DEFAULT_AVATAR_MODE) not in (
        const.AVATAR_MODE_NONE,
        "",
        None,
    ):
        return False

    anim_type = getattr(params, "subtitle_animation", "none")
    if anim_type in ("pop_spring", "spring", "pop"):
        return False

    bg_color = params.text_background_color
    if isinstance(bg_color, bool):
        bg_color = "#000000" if bg_color else None
    if bg_color:
        return False

    if bool(getattr(params, "rounded_subtitle_background", False)):
        return False

    # Fail-safe V16.4.1B: apenas bottom, top e center possuem equivalência direta com ASS.
    # two_thirds e custom dependem da altura renderizada do clipe (clip_height) e devem usar MoviePy.
    pos = getattr(params, "subtitle_position", "bottom")
    if pos not in ("bottom", "top", "center", None, ""):
        return False

    if params.subtitle_enabled and subtitle_path and os.path.exists(subtitle_path) and os.path.getsize(subtitle_path) > 0:
        if font_path and not os.path.exists(font_path):
            return False

    return True


def _mix_audio_ffmpeg(
    voice_file: str,
    bgm_file: str | None,
    output_audio_file: str,
    target_duration: float,
    voice_volume: float = 1.0,
    bgm_volume: float = 0.2,
    loop_bgm: bool = True,
    threads: int = 2,
) -> bool:
    """Mixagem de áudio (voz + BGM) usando FFmpeg nativo em sub-segundo."""
    ffmpeg_exe = utils.get_ffmpeg_binary()
    if not bgm_file or not os.path.exists(bgm_file) or bgm_volume <= 0:
        cmd = [
            ffmpeg_exe,
            "-y",
            "-i", os.path.abspath(voice_file),
            "-filter:a", f"volume={max(0.0, float(voice_volume)):.2f}",
            "-c:a", "aac",
            "-b:a", "192k",
            "-threads", str(threads),
            os.path.abspath(output_audio_file),
        ]
    else:
        fade_start = max(0.0, float(target_duration) - 3.0)
        v_vol = max(0.0, float(voice_volume))
        b_vol = max(0.0, float(bgm_volume))
        filter_str = (
            f"[0:a]volume={v_vol:.2f}[v];"
            f"[1:a]volume={b_vol:.2f},afade=t=out:st={fade_start:.2f}:d=3[b];"
            f"[v][b]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            f"alimiter=limit=0.95[aout]"
        )
        cmd = [ffmpeg_exe, "-y", "-i", os.path.abspath(voice_file)]
        if loop_bgm:
            cmd.extend(["-stream_loop", "-1"])
        cmd.extend([
            "-i", os.path.abspath(bgm_file),
            "-filter_complex", filter_str,
            "-map", "[aout]",
            "-c:a", "aac",
            "-b:a", "192k",
            "-t", f"{target_duration:.3f}",
            "-threads", str(threads),
            os.path.abspath(output_audio_file),
        ])

    try:
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            logger.warning(f"FFmpeg audio mix failed (rc={res.returncode}): {res.stderr[-300:]}")
            return False
        return os.path.exists(output_audio_file) and os.path.getsize(output_audio_file) > 0
    except Exception as exc:
        logger.warning(f"FFmpeg audio mix exception: {exc}")
        return False


def _render_final_stream_copy(
    video_path: str,
    audio_path: str,
    output_file: str,
    threads: int = 2,
) -> bool:
    """Muxing direto sem re-encode de vídeo quando não há legendas nem overlay."""
    ffmpeg_exe = utils.get_ffmpeg_binary()
    output_dir = os.path.dirname(os.path.abspath(output_file))
    descriptor, staged_output = tempfile.mkstemp(
        prefix=".ffmpeg-copy-",
        suffix=os.path.splitext(output_file)[1] or ".mp4",
        dir=output_dir,
    )
    os.close(descriptor)

    cmd = [
        ffmpeg_exe,
        "-y",
        "-i", os.path.abspath(video_path),
        "-i", os.path.abspath(audio_path),
        "-c:v", "copy",
        "-c:a", "copy",
        "-threads", str(threads),
        "-shortest",
    ]
    if output_file.lower().endswith(".mp4"):
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(os.path.abspath(staged_output))
    try:
        res = _run_concat_with_heartbeat(cmd, staged_output)
        if res.returncode != 0:
            logger.warning(f"FFmpeg stream copy render failed (rc={res.returncode}): {(res.stderr or '')[-300:]}")
            return False
        if not os.path.exists(staged_output) or os.path.getsize(staged_output) == 0:
            return False
        os.replace(staged_output, output_file)
        return True
    except Exception as e:
        logger.warning(f"FFmpeg stream copy render exception: {e}")
        return False
    finally:
        if os.path.exists(staged_output):
            try:
                os.unlink(staged_output)
            except OSError:
                pass


def _render_final_ffmpeg_ass(
    video_path: str,
    audio_path: str,
    ass_path: str,
    output_file: str,
    threads: int = 2,
    fps: int = 30,
) -> bool:
    """Renderização acelerada de legendas via FFmpeg libass nativo."""
    ffmpeg_exe = utils.get_ffmpeg_binary()
    output_dir = os.path.dirname(os.path.abspath(output_file))
    ass_abs = os.path.abspath(ass_path)
    try:
        ass_rel = os.path.relpath(ass_abs, os.getcwd()).replace("\\", "/")
    except ValueError:
        ass_rel = ass_abs.replace("\\", "/").replace(":", r"\\:")
    fdir_escaped = utils.font_dir().replace(os.sep, "/").replace(":", r"\\:")

    vf_filter = f"ass=filename='{ass_rel}':fontsdir={fdir_escaped},{_BT709_VIDEO_FILTER}"

    descriptor, staged_output = tempfile.mkstemp(
        prefix=".ffmpeg-ass-",
        suffix=os.path.splitext(output_file)[1] or ".mp4",
        dir=output_dir,
    )
    os.close(descriptor)

    cmd = [
        ffmpeg_exe,
        "-y",
        "-i", os.path.abspath(video_path),
        "-i", os.path.abspath(audio_path),
        "-vf", vf_filter,
        "-c:v", _get_configured_video_codec(),
        "-pix_fmt", "yuv420p",
        "-r", str(fps),
        "-c:a", "copy",
        "-threads", str(threads),
        "-shortest",
    ]
    if output_file.lower().endswith(".mp4"):
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(os.path.abspath(staged_output))
    try:
        res = _run_concat_with_heartbeat(cmd, staged_output)
        if res.returncode != 0:
            logger.warning(f"FFmpeg native ASS render failed (rc={res.returncode}): {(res.stderr or '')[-300:]}")
            return False
        if not os.path.exists(staged_output) or os.path.getsize(staged_output) == 0:
            return False
        os.replace(staged_output, output_file)
        return True
    except Exception as e:
        logger.warning(f"FFmpeg native ASS render exception: {e}")
        return False
    finally:
        if os.path.exists(staged_output):
            try:
                os.unlink(staged_output)
            except OSError:
                pass


def _validate_final_render_output(output_file: str) -> bool:
    """Valida integridade do arquivo final renderizado antes de aceitar."""
    if not os.path.exists(output_file):
        return False
    try:
        if os.path.getsize(output_file) <= 0:
            return False
    except OSError:
        return False

    try:
        probe = probe_media(output_file)
        if not probe or not probe.get("valid"):
            if os.path.exists(output_file):
                try:
                    os.remove(output_file)
                except OSError:
                    pass
            return False
        video_streams = probe.get("video_streams") or []
        audio_streams = probe.get("audio_streams") or []
        if not video_streams or not audio_streams:
            if os.path.exists(output_file):
                try:
                    os.remove(output_file)
                except OSError:
                    pass
            return False
        return True
    except Exception as e:
        logger.warning(f"failed to probe final render output: {e}")
        if os.path.exists(output_file):
            try:
                os.remove(output_file)
            except OSError:
                pass
        return False


def _cleanup_temp_files(file_paths: list[str | None]) -> None:
    """Remove arquivos temporários de forma silenciosa e segura."""
    for fp in file_paths:
        if fp and os.path.exists(fp):
            try:
                os.remove(fp)
            except OSError:
                pass



def verify_render_timing_invariants(
    timings: dict[str, Any],
    tolerance: float = 0.5,
) -> dict[str, Any]:
    """
    Verifica se os invariantes de timing do pipeline de renderização foram respeitados:
    1. FINAL_RENDER: A soma das etapas internas é próxima de FINAL_RENDER_SECONDS.
    2. TOTAL_RENDER: A soma das fases macro é próxima de TOTAL_RENDER_SECONDS.
    3. Residuals não podem ser negativos (< -1e-6).
    """
    warnings: list[str] = []
    final_render_delta = 0.0
    total_render_delta = 0.0
    valid = True

    final_render_sec = float(timings.get("FINAL_RENDER_SECONDS", 0.0))
    if final_render_sec > 0.0:
        mode = timings.get("FINAL_RENDER_MODE", "UNKNOWN")
        if mode in ("FFMPEG_NATIVE", "FFMPEG_STREAM_COPY"):
            prep = float(timings.get("FINAL_RENDER_PREP_SECONDS", 0.0))
            mode_sel = float(timings.get("FINAL_RENDER_MODE_SELECT_SECONDS", 0.0))
            audio_probe = float(timings.get("FINAL_RENDER_AUDIO_PROBE_SECONDS", 0.0))
            audio_mix = float(timings.get("FINAL_RENDER_AUDIO_MIX_SECONDS", 0.0))
            sub = float(timings.get("FINAL_RENDER_SUBTITLE_SECONDS", 0.0))
            encode = float(timings.get("FINAL_RENDER_ENCODE_SECONDS", 0.0))
            val = float(timings.get("FINAL_RENDER_VALIDATION_SECONDS", 0.0))
            post = float(timings.get("FINAL_RENDER_POST_ENCODE_SECONDS", 0.0))
            sum_internal = prep + mode_sel + audio_probe + audio_mix + sub + encode + val + post
            final_render_delta = abs(final_render_sec - sum_internal)
            if final_render_delta > tolerance:
                warnings.append(
                    f"FINAL_RENDER delta {final_render_delta:.3f}s exceeds tolerance {tolerance:.3f}s "
                    f"(expected ~{final_render_sec:.3f}s, got sum={sum_internal:.3f}s)"
                )
                valid = False
            post_state = float(timings.get("FINAL_RENDER_POST_ENCODE_STATE_SECONDS", 0.0))
            post_notify = float(timings.get("FINAL_RENDER_POST_ENCODE_NOTIFY_SECONDS", 0.0))
            post_unacc = float(timings.get("FINAL_RENDER_POST_ENCODE_UNACCOUNTED_SECONDS", 0.0))
            if post > 0.0:
                sum_post = post_state + post_notify + post_unacc
                post_delta = abs(post - sum_post)
                if post_delta > tolerance:
                    warnings.append(
                        f"POST_ENCODE delta {post_delta:.3f}s exceeds tolerance {tolerance:.3f}s "
                        f"(expected ~{post:.3f}s, got sum={sum_post:.3f}s)"
                    )
                    valid = False
            if post_unacc < -1e-6:
                warnings.append(f"FINAL_RENDER_POST_ENCODE_UNACCOUNTED_SECONDS is negative: {post_unacc:.6f}s")
                valid = False
        final_unaccounted = float(timings.get("FINAL_RENDER_UNACCOUNTED_SECONDS", 0.0))
        if final_unaccounted < -1e-6:
            warnings.append(f"FINAL_RENDER_UNACCOUNTED_SECONDS is negative: {final_unaccounted:.6f}s")
            valid = False

    total_render_sec = float(timings.get("TOTAL_RENDER_SECONDS", 0.0))
    if total_render_sec > 0.0:
        combine = float(timings.get("COMBINE_VIDEOS_CALL_SECONDS", timings.get("COMBINE_VIDEOS_SECONDS", 0.0)))
        pre_final = float(timings.get("PRE_FINAL_RENDER_SECONDS", 0.0))
        final_call = float(timings.get("FINAL_RENDER_CALL_SECONDS", timings.get("FINAL_RENDER_SECONDS", 0.0)))
        sum_total = combine + pre_final + final_call
        total_render_delta = abs(total_render_sec - sum_total)
        if total_render_delta > tolerance:
            warnings.append(
                f"TOTAL_RENDER delta {total_render_delta:.3f}s exceeds tolerance {tolerance:.3f}s "
                f"(expected ~{total_render_sec:.3f}s, got sum={sum_total:.3f}s)"
            )
            valid = False
        total_unaccounted = float(timings.get("TOTAL_RENDER_UNACCOUNTED_SECONDS", 0.0))
        if total_unaccounted < -1e-6:
            warnings.append(f"TOTAL_RENDER_UNACCOUNTED_SECONDS is negative: {total_unaccounted:.6f}s")
            valid = False

    return {
        "valid": valid,
        "final_render_delta": final_render_delta,
        "total_render_delta": total_render_delta,
        "warnings": warnings,
    }


def generate_video(
    video_path: str,
    audio_path: str,
    subtitle_path: str,
    output_file: str,
    params: VideoParams,
    bgm_file_override: str | None = None,
    render_timings: dict[str, Any] | None = None,
    stage_callback: Callable[[str], None] | None = None,
) -> bool:
    """
    合成最终视频，并返回本次背景音乐处理是否成功。

    返回值只描述 BGM 处理状态：没有请求 BGM 或成功混合时返回 True；请求了
    BGM 但加载、特效或混合失败时返回 False。即使 BGM 失败仍会继续输出只有
    旁白的视频，让任务编排层决定是否向用户展示降级警告。
    """
    t_final_start = perf_counter()
    t_prep_start = perf_counter()
    aspect = VideoAspect(params.video_aspect)
    video_width, video_height = aspect.to_resolution()

    logger.info(f"generating video: {video_width} x {video_height}")
    logger.info(f"  ① video: {video_path}")
    logger.info(f"  ② audio: {audio_path}")
    logger.info(f"  ③ subtitle: {subtitle_path}")
    logger.info(f"  ④ output: {output_file}")

    # https://github.com/harry0703/MoneyPrinterTurbo/issues/217
    # PermissionError: [WinError 32] The process cannot access the file because it is being used by another process: 'final-1.mp4.tempTEMP_MPY_wvf_snd.mp3'
    # write into the same directory as the output file
    output_dir = os.path.dirname(output_file)

    font_path = ""
    if params.subtitle_enabled:
        if not params.font_name:
            params.font_name = "STHeitiMedium.ttc"
        font_path = os.path.join(utils.font_dir(), params.font_name)
        if os.name == "nt":
            font_path = font_path.replace("\\", "/")

        logger.info(f"  ⑤ font: {font_path}")

    def resolve_subtitle_background_color():
        # 兼容历史参数：API 里 `text_background_color` 既可能是布尔值，
        # 也可能是实际颜色字符串。统一在这里归一化，避免把 True/False
        # 直接传给 TextClip 后出现不可预期的渲染结果。
        if isinstance(params.text_background_color, bool):
            return "#000000" if params.text_background_color else None
        return params.text_background_color

    prep_seconds = perf_counter() - t_prep_start

    # V16.4.1C: Instrumentação de seleção de modo e timers semanticamente separados
    t_mode_start = perf_counter()
    can_native = _can_use_ffmpeg_native_final_render(params, subtitle_path, font_path)
    temp_audio_file = os.path.join(output_dir, f"temp-audio-{os.path.basename(output_file)}.m4a")
    temp_ass_file = os.path.join(output_dir, f"temp-sub-{os.path.basename(output_file)}.ass")
    native_rendered = False
    final_render_mode = "UNKNOWN"
    bgm_mix_succeeded = True

    audio_probe_seconds = 0.0
    audio_mix_seconds = 0.0
    audio_seconds = 0.0
    subtitle_seconds = 0.0
    encode_seconds = 0.0
    validation_seconds = 0.0
    post_encode_state_seconds = 0.0
    post_encode_notify_seconds = 0.0
    post_encode_unaccounted = 0.0
    post_encode_seconds = 0.0
    mode_select_seconds = perf_counter() - t_mode_start

    if can_native:
        if stage_callback:
            stage_callback("FINAL_RENDER_AUDIO")
        t_audio_start = perf_counter()
        t_audio_probe_start = perf_counter()
        bgm_enabled = bgm_service.should_use_bgm(
            params.bgm_type, params.bgm_volume
        )
        if not bgm_enabled and params.bgm_type:
            logger.info(
                f"skipping background music because volume is not positive: "
                f"type={params.bgm_type}, volume={params.bgm_volume}"
            )

        bgm_file = ""
        if bgm_enabled:
            bgm_file = (
                bgm_file_override
                if bgm_file_override is not None
                else get_bgm_file(
                    bgm_type=params.bgm_type,
                    bgm_file=params.bgm_file,
                )
            )

        target_duration = 0.0
        try:
            probe_a = probe_media(audio_path)
            if probe_a and probe_a.get("valid"):
                target_duration = float(probe_a.get("format_duration") or 0.0)
        except Exception:
            target_duration = 0.0

        if target_duration <= 0.0:
            try:
                probe_v = probe_media(video_path)
                if probe_v and probe_v.get("valid"):
                    target_duration = float(probe_v.get("format_duration") or 0.0)
            except Exception:
                target_duration = 0.0

        audio_probe_seconds = perf_counter() - t_audio_probe_start

        t_audio_mix_start = perf_counter()
        loop_bgm = (bgm_file_override is None)
        audio_ok = _mix_audio_ffmpeg(
            voice_file=audio_path,
            bgm_file=bgm_file if bgm_file else None,
            output_audio_file=temp_audio_file,
            target_duration=target_duration if target_duration > 0 else 60.0,
            voice_volume=params.voice_volume,
            bgm_volume=params.bgm_volume,
            loop_bgm=loop_bgm,
            threads=params.n_threads or 2,
        )
        if not audio_ok and bgm_file:
            bgm_mix_succeeded = False
            audio_ok = _mix_audio_ffmpeg(
                voice_file=audio_path,
                bgm_file=None,
                output_audio_file=temp_audio_file,
                target_duration=target_duration if target_duration > 0 else 60.0,
                voice_volume=params.voice_volume,
                threads=params.n_threads or 2,
            )
        audio_mix_seconds = perf_counter() - t_audio_mix_start
        audio_seconds = perf_counter() - t_audio_start

        if audio_ok:
            if stage_callback:
                stage_callback("FINAL_RENDER_SUBTITLE")
            t_sub_start = perf_counter()
            has_subtitles = bool(
                params.subtitle_enabled
                and subtitle_path
                and os.path.exists(subtitle_path)
                and os.path.getsize(subtitle_path) > 0
            )

            ass_ok = True
            if has_subtitles:
                ass_ok = _convert_subtitles_to_ass(
                    subtitle_path=subtitle_path,
                    ass_path=temp_ass_file,
                    params=params,
                    video_width=video_width,
                    video_height=video_height,
                    font_path=font_path,
                )
            subtitle_seconds = perf_counter() - t_sub_start

            if ass_ok:
                if stage_callback:
                    stage_callback("FINAL_RENDER_ENCODE")
                t_encode_start = perf_counter()
                if not has_subtitles:
                    copy_ok = _render_final_stream_copy(
                        video_path=video_path,
                        audio_path=temp_audio_file,
                        output_file=output_file,
                        threads=params.n_threads or 2,
                    )
                    encode_seconds = perf_counter() - t_encode_start

                    t_val_start = perf_counter()
                    is_valid = copy_ok and _validate_final_render_output(output_file)
                    validation_seconds = perf_counter() - t_val_start

                    t_post_start = perf_counter()
                    t_state_start = perf_counter()
                    if is_valid:
                        native_rendered = True
                        final_render_mode = "FFMPEG_STREAM_COPY"
                        if stage_callback:
                            stage_callback("FINAL_RENDER")
                    post_encode_state_seconds = perf_counter() - t_state_start

                    t_notify_start = perf_counter()
                    if is_valid:
                        logger.info("FINAL_RENDER_MODE=FFMPEG_STREAM_COPY")
                    post_encode_notify_seconds = perf_counter() - t_notify_start

                    post_encode_seconds = perf_counter() - t_post_start
                    post_encode_unaccounted = max(
                        0.0,
                        post_encode_seconds - (post_encode_state_seconds + post_encode_notify_seconds),
                    )
                else:
                    burn_ok = _render_final_ffmpeg_ass(
                        video_path=video_path,
                        audio_path=temp_audio_file,
                        ass_path=temp_ass_file,
                        output_file=output_file,
                        threads=params.n_threads or 2,
                        fps=fps,
                    )
                    encode_seconds = perf_counter() - t_encode_start

                    t_val_start = perf_counter()
                    is_valid = burn_ok and _validate_final_render_output(output_file)
                    validation_seconds = perf_counter() - t_val_start

                    t_post_start = perf_counter()
                    t_state_start = perf_counter()
                    if is_valid:
                        native_rendered = True
                        final_render_mode = "FFMPEG_NATIVE"
                        if stage_callback:
                            stage_callback("FINAL_RENDER")
                    post_encode_state_seconds = perf_counter() - t_state_start

                    t_notify_start = perf_counter()
                    if is_valid:
                        logger.info("FINAL_RENDER_MODE=FFMPEG_NATIVE")
                    post_encode_notify_seconds = perf_counter() - t_notify_start

                    post_encode_seconds = perf_counter() - t_post_start
                    post_encode_unaccounted = max(
                        0.0,
                        post_encode_seconds - (post_encode_state_seconds + post_encode_notify_seconds),
                    )

        if not native_rendered:
            logger.warning("native FFmpeg final render failed or invalid; falling back to MoviePy")
            _cleanup_temp_files([temp_audio_file, temp_ass_file, output_file])

    if native_rendered:
        final_render_seconds = perf_counter() - t_final_start
        accounted = (
            prep_seconds
            + mode_select_seconds
            + audio_probe_seconds
            + audio_mix_seconds
            + subtitle_seconds
            + encode_seconds
            + validation_seconds
            + post_encode_seconds
        )
        final_render_unaccounted = max(0.0, final_render_seconds - accounted)

        if getattr(params, "scene_based_generation_enabled", False):
            logger.info(f"[SCENE_RENDER][TIMING] FINAL_RENDER_SECONDS={final_render_seconds:.3f}")
            logger.info(f"[SCENE_RENDER][TIMING] FINAL_RENDER_UNACCOUNTED_SECONDS={final_render_unaccounted:.3f}")

        if final_render_unaccounted > 1.0:
            logger.warning(
                f"[FINAL_RENDER][TIMING_GAP] FINAL_RENDER_UNACCOUNTED_SECONDS={final_render_unaccounted:.3f}s exceeds threshold"
            )

        t_store_start = perf_counter()
        if render_timings is not None:
            render_timings["FINAL_RENDER_MODE"] = final_render_mode
            render_timings["FINAL_RENDER_PREP_SECONDS"] = prep_seconds
            render_timings["FINAL_RENDER_MODE_SELECT_SECONDS"] = mode_select_seconds
            render_timings["FINAL_RENDER_INPUT_PROBE_SECONDS"] = audio_probe_seconds
            render_timings["FINAL_RENDER_AUDIO_PROBE_SECONDS"] = audio_probe_seconds
            render_timings["FINAL_RENDER_AUDIO_MIX_SECONDS"] = audio_mix_seconds
            render_timings["FINAL_RENDER_AUDIO_SECONDS"] = audio_seconds
            render_timings["FINAL_RENDER_SUBTITLE_SECONDS"] = subtitle_seconds
            render_timings["FINAL_RENDER_ENCODE_SECONDS"] = encode_seconds
            render_timings["FINAL_RENDER_VALIDATION_SECONDS"] = validation_seconds
            render_timings["FINAL_RENDER_OUTPUT_PROBE_SECONDS"] = validation_seconds
            render_timings["FINAL_RENDER_POST_ENCODE_STATE_SECONDS"] = post_encode_state_seconds
            render_timings["FINAL_RENDER_POST_ENCODE_NOTIFY_SECONDS"] = post_encode_notify_seconds
            render_timings["FINAL_RENDER_POST_ENCODE_UNACCOUNTED_SECONDS"] = post_encode_unaccounted
            render_timings["FINAL_RENDER_POST_ENCODE_SECONDS"] = post_encode_seconds
            render_timings["FINAL_RENDER_SECONDS"] = final_render_seconds
            render_timings["FINAL_RENDER_UNACCOUNTED_SECONDS"] = final_render_unaccounted
        post_timing_store_seconds = perf_counter() - t_store_start
        if render_timings is not None:
            render_timings["POST_RENDER_TIMING_STORE_SECONDS"] = post_timing_store_seconds

        t_cleanup_start = perf_counter()
        _cleanup_temp_files([temp_audio_file, temp_ass_file])
        post_cleanup_seconds = perf_counter() - t_cleanup_start
        if render_timings is not None:
            render_timings["POST_RENDER_CLEANUP_SECONDS"] = post_cleanup_seconds
            render_timings["_VIDEO_GENERATE_EXIT_TIMESTAMP"] = perf_counter()

        return bgm_mix_succeeded

    # Fallback MoviePy Legado
    final_render_mode = "MOVIEPY_FALLBACK"
    logger.info("FINAL_RENDER_MODE=MOVIEPY_FALLBACK")
    t_encode_start = perf_counter()

    def create_text_clip(subtitle_item):
        params.font_size = int(params.font_size)
        params.stroke_width = int(params.stroke_width)
        phrase = subtitle_item[1]
        max_width = int(video_width * 0.85) if video_height > video_width else int(video_width * 0.9)
        bg_color = resolve_subtitle_background_color()
        rounded_bg_enabled = bool(
            getattr(params, "rounded_subtitle_background", False) and bg_color
        )
        has_subtitle_background = bool(bg_color)
        # 圆角背景按文字真实宽度生成，左右留白应更克制；旧矩形背景仍保留
        # 较大的安全边距，避免历史配置中的长字幕贴边或被裁切。
        padding_ratio = 0.4 if rounded_bg_enabled else 0.6
        pad_x = int(params.font_size * padding_ratio) if has_subtitle_background else 0
        # 字幕背景需要给文字左右留出明确内边距。先从可用宽度中扣除
        # padding 再换行，避免长英文或大字号刚好撑满 90% 视频宽度后，
        # 文字贴到背景框边缘，看起来像被裁切。普通矩形背景和圆角背景
        # 都走这条逻辑；无背景字幕则保持原有最大宽度。
        text_max_width = max(1, int(max_width) - 2 * pad_x)
        wrapped_txt, txt_height = wrap_text(
            phrase,
            max_width=text_max_width,
            font=font_path,
            fontsize=params.font_size,
        )
        interline = int(params.font_size * 0.25)
        line_count = wrapped_txt.count("\n") + 1
        vertical_padding = int(params.font_size * 0.35)
        # Pillow/MoviePy 会把描边向字形上下两侧扩张，并把这部分计入每一行
        # 的行进高度。若只在整个字幕块外增加一次描边留白，粗描边多行文本
        # 仍会逐行累积误差。这里按实际行数计入双侧描边空间，默认细描边只
        # 增加少量高度，而“小字号 + 粗描边 + 多行”也能完整显示。
        stroke_padding = int(params.stroke_width * 2 * line_count)
        text_clip_margin_y = max(
            int(params.font_size * 0.3), int(params.stroke_width * 2)
        )
        # MoviePy 在 `method=label` 下会自动收缩文本框高度，遇到多行字幕、
        # 描边或背景色时，容易把最后一行的下半部分裁掉。这里显式传入
        # 一个更保守的高度，把行间距和额外上下留白一并算进去，保证字幕
        # 背景框与文字本身都能完整渲染出来。
        clip_h = int(
            txt_height
            + vertical_padding
            + (interline * line_count)
            + stroke_padding
        )

        if rounded_bg_enabled:
            # 圆角背景需要贴合文字宽度，而不是沿用 90% 视频宽度。这里先用
            # PIL 测量最长一行文字，再加水平内边距，避免短字幕出现过宽底板。
            try:
                font = ImageFont.truetype(font_path, params.font_size)
                text_w = max(
                    int(font.getbbox(line)[2] - font.getbbox(line)[0])
                    for line in wrapped_txt.split("\n")
                )
            except Exception as exc:
                logger.warning(
                    f"failed to measure subtitle text width, fallback to max width: {str(exc)}"
                )
                text_w = int(max_width)

            box_w = max(1, min(int(max_width), text_w + 2 * pad_x))
            radius = max(8, int(params.font_size * 0.4))
            text_clip = TextClip(
                text=wrapped_txt,
                font=font_path,
                font_size=params.font_size,
                color=params.text_fore_color,
                bg_color=None,
                stroke_color=params.stroke_color,
                stroke_width=params.stroke_width,
                interline=interline,
                size=(box_w, None),
                text_align="center",
                margin=(0, text_clip_margin_y),
            )
            clip_h = max(clip_h, text_clip.h)
            bg_clip = _rounded_subtitle_background_clip(
                width=box_w,
                height=clip_h,
                color=bg_color,
                alpha=140,
                radius=radius,
            )
            text_position = _get_visible_center_position(text_clip, box_w, clip_h)
            _clip = CompositeVideoClip(
                [bg_clip, text_clip.with_position(text_position)],
                size=(box_w, clip_h),
            )
        elif bg_color:
            size = (
                int(max_width),
                clip_h,
            )
            text_clip = TextClip(
                text=wrapped_txt,
                font=font_path,
                font_size=params.font_size,
                color=params.text_fore_color,
                bg_color=None,
                stroke_color=params.stroke_color,
                stroke_width=params.stroke_width,
                interline=interline,
                size=(int(max_width), None),
                text_align="center",
                margin=(0, text_clip_margin_y),
            )
            size = (size[0], max(size[1], text_clip.h))
            bg_clip = _rounded_subtitle_background_clip(
                width=size[0],
                height=size[1],
                color=bg_color,
                alpha=255,
                radius=0,
            )
            text_position = _get_visible_center_position(text_clip, size[0], size[1])
            _clip = CompositeVideoClip(
                [bg_clip, text_clip.with_position(text_position)],
                size=size,
            )
        else:
            size = (
                int(max_width),
                clip_h,
            )
            _clip = TextClip(
                text=wrapped_txt,
                font=font_path,
                font_size=params.font_size,
                color=params.text_fore_color,
                bg_color=None,
                stroke_color=params.stroke_color,
                stroke_width=params.stroke_width,
                interline=interline,
                size=size,
                text_align="center",
            )
        duration = subtitle_item[0][1] - subtitle_item[0][0]
        _clip = _clip.with_start(subtitle_item[0][0])
        _clip = _clip.with_end(subtitle_item[0][1])
        _clip = _clip.with_duration(duration)

        # 弹跳动画只在用户显式选择时启用；默认 none 完全沿用原字幕渲染路径。
        anim_type = getattr(params, "subtitle_animation", "none")
        if anim_type in ("pop_spring", "spring", "pop"):
            _clip = _apply_subtitle_spring_animation(_clip, duration)

        if params.subtitle_position == "bottom":
            if video_height > video_width:
                # V16.5.1 Subtitle Recovery: Região inferior segura para vídeo vertical (9:16)
                # O rodapé absoluto (5%) colide com a UI do Shorts/TikTok (título do som, canal, etc.).
                # Posiciona o clipe na faixa de 70% a 80% da altura útil.
                _clip = _clip.with_position(("center", video_height * 0.78 - _clip.h))
            else:
                _clip = _clip.with_position(("center", video_height * 0.92 - _clip.h))
        elif params.subtitle_position == "top":
            _clip = _clip.with_position(("center", video_height * 0.05))
        elif params.subtitle_position in ("two_thirds_bottom", "two_thirds", "2/3_bottom"):
            # V16.5.1: 2/3 da altura a partir do topo (~67% a 75%), corrigindo o bug histórico
            # que dividia por 3.0 (jogando a legenda para o terço superior a 33%).
            y_two_thirds = (video_height - _clip.h) * (2.0 / 3.0)
            _clip = _clip.with_position(("center", y_two_thirds))
        elif params.subtitle_position == "custom":
            # Ensure the subtitle is fully within the screen bounds
            margin = 10  # Additional margin, in pixels
            max_y = video_height - _clip.h - margin
            min_y = margin
            custom_y = (video_height - _clip.h) * (params.custom_position / 100)
            custom_y = max(
                min_y, min(custom_y, max_y)
            )  # Constrain the y value within the valid range
            _clip = _clip.with_position(("center", custom_y))
        else:  # center
            _clip = _clip.with_position(("center", "center"))
        return _clip

    # MoviePy 的 CompositeAudioClip.close() 不会关闭子 AudioFileClip。这里用
    # ExitStack 显式持有所有原始文件 reader，确保成功、字幕异常、混音失败和
    # 视频写入失败等路径都能释放 FFmpeg 子进程，尤其避免 Windows 文件被占用。
    if stage_callback:
        stage_callback("FINAL_RENDER_AUDIO")
    with ExitStack() as clip_stack:
        source_video_clip = clip_stack.enter_context(
            _open_video_clip_quietly(video_path)
        )
        voice_source_clip = clip_stack.enter_context(AudioFileClip(audio_path))
        video_clip = source_video_clip
        audio_clip = voice_source_clip.with_effects(
            [afx.MultiplyVolume(params.voice_volume)]
        )

        def make_textclip(text):
            return TextClip(
                text=text,
                font=font_path,
                font_size=params.font_size,
            )

        # Virtual Presenter / Character Overlay (Fase V14-C)
        presenter_clips = []
        if getattr(params, "avatar_mode", const.DEFAULT_AVATAR_MODE) not in (
            const.AVATAR_MODE_NONE,
            "",
            None,
        ):
            from app.services import presenter

            presenter_clips = presenter.build_presenter_clips(
                params=params,
                total_duration=source_video_clip.duration,
                canvas_size=(video_width, video_height),
                clip_stack=clip_stack,
                subtitle_path=subtitle_path,
            )

        text_clips = []
        if subtitle_path and os.path.exists(subtitle_path):
            if stage_callback:
                stage_callback("FINAL_RENDER_SUBTITLE")
            sub = clip_stack.enter_context(
                SubtitlesClip(
                    subtitles=subtitle_path,
                    encoding="utf-8",
                    make_textclip=make_textclip,
                )
            )
            for item in sub.subtitles:
                clip = create_text_clip(subtitle_item=item)
                text_clips.append(clip)

        from app.services import short_growth
        hook_cover_text = short_growth.resolve_hook_cover_text(params)
        if hook_cover_text:
            try:
                hook_font_size = (
                    max(76, int(video_height * 0.062))
                    if video_height > video_width
                    else max(64, int(video_height * 0.095))
                )
                hook_margin_v = (
                    max(48, int(video_height * 0.13))
                    if video_height > video_width
                    else max(32, int(video_height * 0.10))
                )
                hook_dur = min(
                    short_growth.DEFAULT_HOOK_COVER_DURATION_SECONDS,
                    float(
                        getattr(source_video_clip, "duration", short_growth.DEFAULT_HOOK_COVER_DURATION_SECONDS)
                        or short_growth.DEFAULT_HOOK_COVER_DURATION_SECONDS
                    ),
                )
                hook_wrapped, _ = wrap_text(
                    hook_cover_text,
                    max_width=int(video_width * 0.86),
                    font=font_path or "Arial",
                    fontsize=hook_font_size,
                )
                hook_clip = (
                    TextClip(
                        text=hook_wrapped,
                        font=font_path,
                        font_size=hook_font_size,
                        color="#FFE600",
                        stroke_color="#000000",
                        stroke_width=max(8, int((params.stroke_width or 2.0) * 4)),
                        text_align="center",
                    )
                    .with_start(0.0)
                    .with_duration(hook_dur)
                    .with_position(("center", hook_margin_v))
                )
                text_clips.append(hook_clip)
            except Exception as hook_exc:
                logger.warning(f"[SHORT_GROWTH] Falha ao compor Frame-Capa no fallback MoviePy: {hook_exc}")

        # Composição Z-Order: 1. B-roll (base), 2. Presenter Overlay, 3. Subtitles
        if presenter_clips or text_clips:
            video_clip = CompositeVideoClip(
                [source_video_clip, *presenter_clips, *text_clips]
            )
            clip_stack.callback(video_clip.close)

        bgm_enabled = bgm_service.should_use_bgm(
            params.bgm_type, params.bgm_volume
        )
        if not bgm_enabled and params.bgm_type:
            # 所有 BGM 来源共用这一条短路规则。音量不大于 0 时不能解析随机或
            # 自定义文件，也不能加载提供商返回的文件，避免无意义的 IO 和混音。
            logger.info(
                f"skipping background music because volume is not positive: "
                f"type={params.bgm_type}, volume={params.bgm_volume}"
            )

        # 提供商配乐可由任务编排层直接传入对应文件。None 表示沿用随机/自定义
        # BGM 解析，空字符串明确禁用本条 BGM；但任何来源都必须先通过通用音量规则。
        bgm_file = ""
        if bgm_enabled:
            bgm_file = (
                bgm_file_override
                if bgm_file_override is not None
                else get_bgm_file(
                    bgm_type=params.bgm_type,
                    bgm_file=params.bgm_file,
                )
            )
        bgm_mix_succeeded = True
        if bgm_file:
            try:
                bgm_effects = [
                    afx.MultiplyVolume(params.bgm_volume),
                    afx.AudioFadeOut(3),
                ]
                # 服务内解析的随机/自定义音乐可能比成片短，需要循环铺满；任务层
                # 通过 override 传入的文件表示提供商已经完成时长适配。这里依据
                # 文件来源决定是否循环，避免今后每增加一个提供商都修改名称白名单。
                if bgm_file_override is None:
                    bgm_effects.append(afx.AudioLoop(duration=video_clip.duration))
                bgm_source_clip = clip_stack.enter_context(AudioFileClip(bgm_file))
                bgm_clip = bgm_source_clip.with_effects(bgm_effects)
                audio_clip = CompositeAudioClip([audio_clip, bgm_clip])
            except Exception:
                bgm_mix_succeeded = False
                # 记录完整堆栈和稳定上下文，便于区分文件解码、MoviePy 特效和
                # CompositeAudioClip 失败；文件内容与 API Key 不会进入日志。
                logger.exception(
                    f"failed to mix background music: type={params.bgm_type}, "
                    f"file={bgm_file}"
                )

        final_video_clip = video_clip.with_audio(audio_clip)
        clip_stack.callback(final_video_clip.close)
        # 显式沿用输入音频的采样率；如果取不到，再回退 MoviePy 默认的 44100Hz。
        # 这样可以减少不同环境，尤其 Docker 中再次重采样带来的音质波动。
        output_audio_fps = int(getattr(audio_clip, "fps", 0) or 44100)
        if stage_callback:
            stage_callback("FINAL_RENDER_ENCODE")
        with _stage_heartbeat("final video render"):
            _write_videofile_with_codec_fallback(
                final_video_clip,
                output_file=output_file,
                codec=_get_configured_video_codec(),
                atomic_output=True,
                audio_codec=audio_codec,
                audio_fps=output_audio_fps,
                audio_bitrate=audio_bitrate,
                temp_audiofile_path=_get_temp_audio_dir(output_dir),
                threads=params.n_threads or 2,
                logger=None,
                fps=fps,
            )
        if stage_callback:
            stage_callback("FINAL_RENDER")
        final_render_seconds = perf_counter() - t_final_start
        encode_seconds = perf_counter() - t_encode_start
        accounted = prep_seconds + mode_select_seconds + encode_seconds
        final_render_unaccounted = max(0.0, final_render_seconds - accounted)
        if getattr(params, "scene_based_generation_enabled", False):
            logger.info(f"[SCENE_RENDER][TIMING] FINAL_RENDER_SECONDS={final_render_seconds:.3f}")
            logger.info(f"[SCENE_RENDER][TIMING] FINAL_RENDER_UNACCOUNTED_SECONDS={final_render_unaccounted:.3f}")

        if final_render_unaccounted > 1.0:
            logger.warning(
                f"[FINAL_RENDER][TIMING_GAP] FINAL_RENDER_UNACCOUNTED_SECONDS={final_render_unaccounted:.3f}s exceeds threshold"
            )

        t_store_start = perf_counter()
        if render_timings is not None:
            render_timings["FINAL_RENDER_MODE"] = final_render_mode
            render_timings["FINAL_RENDER_PREP_SECONDS"] = prep_seconds
            render_timings["FINAL_RENDER_MODE_SELECT_SECONDS"] = mode_select_seconds
            render_timings["FINAL_RENDER_INPUT_PROBE_SECONDS"] = 0.0
            render_timings["FINAL_RENDER_AUDIO_PROBE_SECONDS"] = 0.0
            render_timings["FINAL_RENDER_AUDIO_MIX_SECONDS"] = 0.0
            render_timings["FINAL_RENDER_AUDIO_SECONDS"] = audio_seconds
            render_timings["FINAL_RENDER_SUBTITLE_SECONDS"] = subtitle_seconds
            render_timings["FINAL_RENDER_ENCODE_SECONDS"] = encode_seconds
            render_timings["FINAL_RENDER_VALIDATION_SECONDS"] = 0.0
            render_timings["FINAL_RENDER_OUTPUT_PROBE_SECONDS"] = 0.0
            render_timings["FINAL_RENDER_POST_ENCODE_STATE_SECONDS"] = 0.0
            render_timings["FINAL_RENDER_POST_ENCODE_NOTIFY_SECONDS"] = 0.0
            render_timings["FINAL_RENDER_POST_ENCODE_UNACCOUNTED_SECONDS"] = 0.0
            render_timings["FINAL_RENDER_POST_ENCODE_SECONDS"] = 0.0
            render_timings["FINAL_RENDER_SECONDS"] = final_render_seconds
            render_timings["FINAL_RENDER_UNACCOUNTED_SECONDS"] = final_render_unaccounted
        post_timing_store_seconds = perf_counter() - t_store_start
        if render_timings is not None:
            render_timings["POST_RENDER_TIMING_STORE_SECONDS"] = post_timing_store_seconds

        t_cleanup_start = perf_counter()
        _cleanup_temp_files([temp_audio_file, temp_ass_file])
        post_cleanup_seconds = perf_counter() - t_cleanup_start
        if render_timings is not None:
            render_timings["POST_RENDER_CLEANUP_SECONDS"] = post_cleanup_seconds
            render_timings["_VIDEO_GENERATE_EXIT_TIMESTAMP"] = perf_counter()

        return bgm_mix_succeeded


def render_image_zoom_video(image_path: str, clip_duration: int = 5) -> str:
    """
    将单张本地图片渲染为带缓慢放大效果的 mp4 片段，返回输出文件路径。

    local 素材预处理和 OpenAI 兼容文生图素材共用这段"图片 → 片段"渲染
    逻辑：ImageClip 按 clip_duration 固定时长播放，并叠加每秒约 3% 的
    动态放大，避免静态画面在成片中显得呆板。渲染异常由调用方按各自
    素材源的失败约定处理。
    """
    clip = ImageClip(image_path).with_duration(clip_duration).with_position("center")
    try:
        # Apply a zoom effect using the resize method.
        # A lambda function is used to make the zoom effect dynamic over time.
        # The zoom effect starts from the original size and gradually scales up to 120%.
        # t represents the current time, and clip.duration is the total duration of the clip.
        # Note: 1 represents 100% size, so 1.2 represents 120%.
        zoom_clip = clip.resized(
            lambda t: 1 + (clip_duration * 0.03) * (t / clip.duration)
        )

        # Optionally, create a composite video clip containing the zoomed clip.
        # This is useful if you want to add other elements to the video.
        final_clip = CompositeVideoClip([zoom_clip])
        try:
            # Output the video to a file.
            video_file = f"{image_path}.mp4"
            descriptor, temp_path = tempfile.mkstemp(
                prefix=".zoom-",
                suffix=".mp4",
                dir=os.path.dirname(os.path.abspath(video_file)),
            )
            os.close(descriptor)
            try:
                final_clip.write_videofile(
                    temp_path, fps=30, logger=None, ffmpeg_params=_BT709_FFMPEG_PARAMS
                )
                os.replace(temp_path, video_file)
                return video_file
            finally:
                if os.path.exists(temp_path):
                    try:
                        os.unlink(temp_path)
                    except OSError:
                        pass
        finally:
            close_clip(final_clip)
    finally:
        close_clip(clip)


def preprocess_video(materials: List[MaterialInfo], clip_duration=4):
    # WebUI 在某些二次生成场景下可能传入空素材列表，这里直接返回空结果，避免抛出 NoneType 异常。
    if not materials:
        return []

    # 仅返回通过预处理校验的素材，避免低分辨率图片继续进入后续的视频合成流程。
    valid_materials = []
    local_videos_dir = utils.storage_dir("local_videos", create=True)

    for material in materials:
        if not material.url:
            continue

        try:
            material_source_path = file_security.resolve_path_within_directory(
                local_videos_dir, material.url
            )
        except ValueError as exc:
            # local video_source 的素材路径来自 API 参数，必须限制在专用素材目录。
            # 允许用户传文件名，也兼容历史返回的绝对路径，但不允许逃逸到系统
            # 其他目录，避免任意文件读取或通过 MoviePy 探测本地敏感文件。
            logger.warning(
                f"skip unsafe local material: {material.url}, "
                f"local_videos_dir: {local_videos_dir}, error: {str(exc)}"
            )
            continue

        ext = utils.parse_extension(material_source_path)
        try:
            # 图片素材直接按图片方式读取，避免先走 VideoFileClip 误判后触发不稳定的回退分支。
            if ext in const.FILE_TYPE_IMAGES:
                clip, material_source_path = _open_image_clip_with_fallback(
                    material_source_path
                )
            else:
                clip = _open_video_clip_quietly(material_source_path)
        except Exception:
            # 非标准扩展名或探测失败时再回退到图片模式，兼容历史上直接传本地图片路径的情况。
            try:
                clip, material_source_path = _open_image_clip_with_fallback(
                    material_source_path
                )
            except Exception as exc:
                logger.warning(
                    f"skip unreadable local material: {material.url}, error: {str(exc)}"
                )
                continue
        try:
            width = clip.size[0]
            height = clip.size[1]
            if not is_material_resolution_acceptable(width, height):
                logger.warning(
                    f"low resolution material: {width}x{height}, minimum "
                    f"{_MIN_MATERIAL_DIMENSION}x{_MIN_MATERIAL_DIMENSION} required "
                    f"(tolerance {_MIN_DIMENSION_TOLERANCE}px)"
                )
                # 探测到低分辨率素材后立即关闭资源，并且不要把该素材返回给后续流程。
                close_clip(clip)
                continue

            if ext in const.FILE_TYPE_IMAGES:
                logger.info(f"processing image: {material_source_path}")
                # 探测尺寸时已经打开过一次素材，这里先释放探测句柄，再渲染
                # 用于导出的图片片段。
                close_clip(clip)
                video_file = render_image_zoom_video(
                    material_source_path, clip_duration
                )
                material.url = video_file
                logger.success(f"image processed: {video_file}")
            else:
                # 普通视频素材只需要读取尺寸做校验，校验完成后立即释放句柄即可。
                close_clip(clip)
                # Update url to the resolved absolute path so that downstream
                # stages (combine_videos) can open the file without re-resolving.
                material.url = material_source_path
        except Exception:
            close_clip(clip)
            raise

        valid_materials.append(material)

    return valid_materials
