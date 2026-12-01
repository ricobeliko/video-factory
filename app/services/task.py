import json
import math
import os
import re
import socket
import threading
import time
from time import perf_counter
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from functools import partial
from os import path
from typing import Any
from uuid import uuid4

from loguru import logger

from app.config import config
from app.models import const
from app.models.schema import VideoConcatMode, VideoParams
from app.services import bgm as bgm_service
from app.services import (
    ambient_bgm,
    elevenlabs_music,
    llm,
    loomloom,
    material,
    media_quality,
    metaso_minimax,
    ofox,
    sonilo,
    subtitle,
    task_artifacts,
    twelvelabs,
    video,
    volcengine_seedance,
    voice,
)
from app.services import upload_post
from app.services import state as sm
from app.utils import file_security, utils


# 发布请求最长可等待数分钟，不能继续占用视频生成任务的并发名额。
# 固定大小的线程池将发布吞吐限制在可控范围内，同时让视频产物生成后
# 立即进入完成状态。
_cross_post_executor = ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="mpt-cross-post",
)
_cross_post_max_pending_tasks = max(
    1,
    int(config.app.get("upload_post_max_pending_tasks", 10)),
)
_cross_post_slots = threading.BoundedSemaphore(_cross_post_max_pending_tasks)
_cross_post_registry_lock = threading.RLock()
_cross_post_futures: dict[str, Future] = {}
_cross_post_process_owner = f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex}"
_ACTIVE_CROSS_POST_STATES = {
    const.CROSS_POST_STATE_PENDING,
    const.CROSS_POST_STATE_PROCESSING,
}
_CROSS_POST_STATE_WRITE_ATTEMPTS = 3
_CROSS_POST_STATE_RETRY_DELAY_SECONDS = 0.1
_LOOMLOOM_STATE_WRITE_ATTEMPTS = 3
_LOOMLOOM_STATE_RETRY_DELAY_SECONDS = 0.1
_INTERRUPTED_CROSS_POST_ERROR = (
    "cross-posting was interrupted before the process completed"
)
# Map upload-post platform ids to the social platform names llm.py accepts.
_CROSS_POST_SOCIAL_PLATFORMS = {
    "tiktok": "tiktok",
    "instagram": "instagram_reels",
    "facebook": "facebook_reels",
}
# 视频配乐服务只需实现 ``is_enabled`` 和 ``generate_bgm``。供应商差异集中在
# 文件扩展名、领域异常和 WebUI 警告代码；任务编排、0 音量短路及失败降级
# 全部复用同一路径，避免后续新增供应商时维护多份相似流程。
_VIDEO_MUSIC_PROVIDERS = {
    "sonilo": {
        "service": sonilo,
        "error_type": sonilo.SoniloError,
        "suffix": ".m4a",
        "warning_code": "sonilo_bgm_failed",
        "display_name": "Sonilo",
    },
    "elevenlabs": {
        "service": elevenlabs_music,
        "error_type": elevenlabs_music.ElevenLabsMusicError,
        "suffix": ".mp3",
        "warning_code": "elevenlabs_bgm_failed",
        "display_name": "ElevenLabs",
    },
    "ambient_auto": {
        "service": ambient_bgm,
        "error_type": ambient_bgm.AmbientBgmError,
        "suffix": ".wav",
        "warning_code": "ambient_bgm_failed",
        "display_name": "Ambient Sound",
    },
}

_FINAL_VIDEO_PATTERN = re.compile(
    r"^final-(?P<index>\d+)\.(?P<extension>mp4|mov|mkv|webm)$",
    re.IGNORECASE,
)


def _get_video_music_prompt(params: VideoParams) -> str:
    """
    读取当前视频配乐供应商实际使用的提示词。

    新任务统一使用供应商无关字段；旧 Sonilo CLI 参数和历史任务仍可能只有
    ``sonilo_bgm_prompt``，因此仅在 Sonilo 通用字段为空时读取旧字段。
    """
    prompt = str(params.video_music_prompt or "").strip()
    if params.bgm_type == "sonilo" and not prompt:
        prompt = str(params.sonilo_bgm_prompt or "").strip()
    return prompt


def is_task_busy(task: dict | None) -> bool:
    """判断任务是否仍在生成或发布，供所有删除入口复用。"""
    if not task:
        return False

    state = task.get("state")
    try:
        state = int(state)
    except (TypeError, ValueError):
        pass

    # 视频生成和跨平台发布都可能继续读取任务目录。统一视为忙碌状态，
    # 可以避免 API 与 WebUI 分别维护规则后出现一个允许删除、另一个禁止
    # 删除的不一致行为。
    return (
        state == const.TASK_STATE_PROCESSING
        or task.get("cross_post_state") in _ACTIVE_CROSS_POST_STATES
    )


def _register_cross_post_future(task_id: str, future: Future) -> None:
    """登记当前进程持有的发布 Future，供启动恢复和测试判断真实运行状态。"""
    with _cross_post_registry_lock:
        _cross_post_futures[task_id] = future


def _unregister_cross_post_future(task_id: str, future: Future | None = None) -> None:
    """仅移除匹配的 Future，避免旧回调误删同任务后续注册的新工作。"""
    with _cross_post_registry_lock:
        current = _cross_post_futures.get(task_id)
        if current is None or (future is not None and current is not future):
            return
        _cross_post_futures.pop(task_id, None)


def _is_cross_post_active_in_process(task_id: str) -> bool:
    """判断当前进程是否仍持有未结束的发布任务。"""
    with _cross_post_registry_lock:
        future = _cross_post_futures.get(task_id)
        return future is not None and not future.done()


def _is_windows_process_alive(process_id: int) -> bool:
    """通过只读 Win32 API 判断进程状态，避免用 os.kill 误终止进程。"""
    import ctypes

    process_query_limited_information = 0x1000
    still_active = 259
    error_access_denied = 5
    error_invalid_parameter = 87
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # ctypes 默认把未声明的返回值当作 32 位 int。Windows 64 位进程句柄可能
    # 因此被截断，必须显式声明 Win32 函数签名后再调用。
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetExitCodeProcess.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_ulong),
    ]
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    handle = kernel32.OpenProcess(
        process_query_limited_information,
        False,
        process_id,
    )
    if not handle:
        error_code = ctypes.get_last_error()
        if error_code == error_invalid_parameter:
            return False
        if error_code == error_access_denied:
            # 进程存在但当前用户无查询权限时，必须保守地视为存活，避免错误
            # 回收其它账户正在执行的发布任务。
            return True
        logger.warning(
            "failed to open cross-post owner process on Windows, "
            f"process_id: {process_id}, error_code: {error_code}"
        )
        return True

    try:
        exit_code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            error_code = ctypes.get_last_error()
            logger.warning(
                "failed to read cross-post owner process state on Windows, "
                f"process_id: {process_id}, error_code: {error_code}"
            )
            return True
        return exit_code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def _is_cross_post_owner_alive(owner: str | None) -> bool:
    """判断持久化发布任务的本机进程是否仍存在。"""
    if not owner:
        return False

    try:
        hostname, process_id_text, _ = owner.split(":", 2)
        process_id = int(process_id_text)
    except (TypeError, ValueError):
        logger.warning(f"invalid cross-post owner metadata: {owner}")
        return False

    # 无法可靠探测其它主机上的进程。共享 Redis 的多主机部署中必须保守地
    # 视为仍在运行，避免当前节点误删另一节点正在读取的视频文件。
    if hostname != socket.gethostname():
        return True

    # 当前进程内是否仍有真实发布工作，已经由 Future 注册表准确判断。运行到
    # 这里说明注册表中没有对应 Future，即使 owner 与当前进程完全一致，也应
    # 视为已中断；这可以覆盖终态写入持续失败、Future 已结束的场景。
    if process_id == os.getpid():
        return False

    # Windows 的 os.kill(pid, 0) 与 POSIX 语义不同，可能直接终止目标进程。
    # 使用只申请查询权限的 Win32 API，不向目标进程发送任何信号。
    if os.name == "nt":
        return _is_windows_process_alive(process_id)

    try:
        os.kill(process_id, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        logger.warning(
            f"failed to inspect cross-post owner process, owner: {owner}, error: {exc}"
        )
        return True
    return True


def _mark_task_failed(
    task_id: str,
    stage: str,
    error: str,
    details: dict | None = None,
) -> dict:
    """记录结构化失败信息，并保留任务失败前已经到达的进度。"""
    existing_task = None
    try:
        existing_task = sm.state.get_task(task_id)
    except Exception as exc:
        logger.warning(f"failed to read task state before failure update: {exc}")

    # 具体服务函数通常比编排层拥有更准确的错误原因。后续的空结果检查
    # 不能再用通用文案覆盖它，否则 API 调用方仍然只能看到模糊信息。
    if (
        existing_task
        and existing_task.get("state") == const.TASK_STATE_FAILED
        and existing_task.get("error")
    ):
        return existing_task

    message = str(error or "unknown task error").strip()
    progress = int((existing_task or {}).get("progress", 0) or 0)
    logger.error(f"[GEN][FAILED] task_id={task_id} stage={stage} error={message}")
    failure = {
        "task_id": task_id,
        "state": const.TASK_STATE_FAILED,
        "progress": progress,
        "failed_stage": stage,
        "stage": stage,
        "error": message,
    }
    # 某些外部任务已经创建了可用于恢复或排障的远端 ID。失败状态需要保留
    # 这些非敏感字段，但不能允许调用方覆盖统一的状态、进度和错误结构。
    failure_details = {
        key: value for key, value in dict(details or {}).items() if key not in failure
    }
    failure.update(failure_details)
    sm.state.update_task(
        task_id,
        state=failure["state"],
        progress=failure["progress"],
        failed_stage=failure["failed_stage"],
        stage=failure["stage"],
        error=failure["error"],
        **failure_details,
    )
    try:
        from app.services import quiz_safety_gate
        quiz_safety_gate.invalidate_quiz_safety_record(
            task_id=task_id,
            stage=stage,
            error=message,
        )
    except Exception as exc:
        logger.debug(f"[QuizSafetyGate] Erro ao registrar falha de tarefa {task_id}: {exc}")
    return failure


def generate_script(task_id, params):
    logger.info("\n\n## generating video script")
    video_script = params.video_script.strip()
    if not video_script:
        script_kwargs = dict(
            video_subject=params.video_subject,
            language=params.video_language,
            paragraph_number=params.paragraph_number,
            video_script_prompt=params.video_script_prompt,
            custom_system_prompt=params.custom_system_prompt,
            monetization_preset=getattr(params, "monetization_preset", ""),
            narrative_structure=getattr(params, "narrative_structure", ""),
            topic_brief=getattr(params, "topic_brief", None),
            web_search=bool(getattr(params, "web_search", False)),
        )
        if bool(getattr(params, "short_growth_mode", False)):
            script_kwargs["short_growth_mode"] = True
            script_kwargs["target_duration_seconds"] = getattr(params, "target_duration_seconds", None)
            script_kwargs["outliers_file"] = getattr(params, "outliers_file", None)
            script_kwargs["profile_id"] = getattr(params, "profile_id", None)
        video_script = llm.generate_script(**script_kwargs)
    else:
        logger.debug(f"video script: \n{video_script}")

    if not video_script:
        _mark_task_failed(task_id, "script", "failed to generate video script")
        return None

    return video_script


def generate_terms(task_id, params, video_script):
    logger.info("\n\n## generating video terms")
    video_terms = params.video_terms
    if not video_terms:
        # 开启素材按文案顺序匹配后，关键词本身也必须按脚本叙事顺序生成；
        # 否则后续即使顺序下载和顺序拼接，也只能复用一组全局主题词，
        # 无法改善“后面内容的画面提前出现”的问题。
        video_terms = llm.generate_terms(
            video_subject=params.video_subject,
            video_script=utils.remove_pause_tags(video_script),
            amount=8 if params.match_materials_to_script else 5,
            match_script_order=params.match_materials_to_script,
        )
    else:
        if isinstance(video_terms, str):
            video_terms = [term.strip() for term in re.split(r"[,，]", video_terms)]
        elif isinstance(video_terms, list):
            video_terms = [term.strip() for term in video_terms]
        else:
            raise ValueError("video_terms must be a string or a list of strings.")

        logger.debug(f"video terms: {utils.to_json(video_terms)}")

    if not video_terms:
        _mark_task_failed(
            task_id,
            "terms",
            "failed to generate video search terms",
        )
        return None

    # 可选的 TwelveLabs Marengo 语义重排：未启用时返回原顺序，无任何副作用。
    # 顺序匹配模式下关键词顺序本身就是脚本叙事顺序，必须保持原样，故跳过。
    if not params.match_materials_to_script:
        video_terms = twelvelabs.rerank_terms_by_subject(
            video_subject=params.video_subject,
            search_terms=video_terms,
        )

    return video_terms


def save_script_data(task_id, video_script, video_terms, params, scene_plan=None):
    script_data = {
        "script": video_script,
        "search_terms": video_terms,
        "params": params,
    }
    try:
        target = task_artifacts._script_file(task_id)
        if target.is_file():
            with target.open("r", encoding="utf-8") as f:
                existing = json.load(f)
            if isinstance(existing, dict):
                for k, v in existing.items():
                    if k not in script_data:
                        script_data[k] = v
    except Exception as exc:
        logger.debug(f"could not read existing script_data for preservation: {exc}")

    if scene_plan is not None:
        script_data["scene_plan"] = scene_plan

    task_artifacts.write_script_data(task_id, script_data)


def resolve_custom_audio_file(
    task_id: str,
    custom_audio_file: str | None,
    *,
    allow_server_file_input: bool = False,
) -> str:
    requested_file = (custom_audio_file or "").strip()
    if not requested_file:
        return ""

    task_dir = utils.task_dir(task_id)
    try:
        return file_security.resolve_path_within_directory(
            task_dir,
            requested_file,
        )
    except ValueError as exc:
        task_dir_error = exc

    # A missing path that otherwise stays inside the task directory is safe to
    # report precisely. Paths outside that boundary use the same generic error
    # regardless of whether they exist, so callers cannot probe the host filesystem.
    if str(task_dir_error) == "file does not exist":
        raise task_dir_error

    # HTTP requests and other untrusted callers must never turn a submitted path
    # into a server-side file read. WebUI uploads already live in the task directory;
    # only the local CLI explicitly opts into resolving files elsewhere on the host.
    if not allow_server_file_input:
        raise ValueError(
            "custom audio file must be stored within the current task directory"
        ) from task_dir_error

    server_audio_file = path.realpath(
        requested_file
        if path.isabs(requested_file)
        else path.join(utils.root_dir(), requested_file)
    )
    if not path.isabs(requested_file):
        project_root = path.realpath(utils.root_dir())
        try:
            if path.commonpath([project_root, server_audio_file]) != project_root:
                raise ValueError(
                    "relative custom audio paths must stay within the project directory"
                )
        except ValueError as exc:
            raise ValueError(
                "custom audio file must be task-local or an existing server-side file"
            ) from exc

    if not path.isfile(server_audio_file):
        raise ValueError(
            "custom audio file does not exist or is not a file"
        ) from task_dir_error

    return server_audio_file


def _resolve_reusable_voice_preview(
    task_id: str,
    params,
    video_script: str,
    voice_preview: dict | None,
) -> tuple[str, float, object] | None:
    """
    校验并解析 WebUI 提交的完整试听缓存。

    该载荷不是公开 API 参数，只能来自当前进程的 WebUI。即便如此，后台任务
    仍重新核对文案和全部配音参数，并限制音频位于当前任务目录；任何不一致都
    回退普通 TTS，不让过期试听污染正式成片。
    """
    if not voice_preview:
        return None

    expected_values = {
        "script": str(video_script or "").strip(),
        "voice_name": params.voice_name,
        "voice_rate": float(params.voice_rate),
        "voice_volume": float(params.voice_volume),
    }
    if not math.isclose(float(params.voice_volume), 1.0) or any(
        voice_preview.get(key) != value for key, value in expected_values.items()
    ):
        logger.info(
            f"skip stale voice preview cache, task_id: {task_id}, "
            "reason: voice parameters changed"
        )
        return None

    preview_file = path.realpath(str(voice_preview.get("audio_file") or ""))
    task_root = path.realpath(utils.task_dir(task_id))
    try:
        preview_is_task_local = path.commonpath([task_root, preview_file]) == task_root
    except ValueError:
        preview_is_task_local = False

    duration = voice_preview.get("duration")
    sub_maker = voice_preview.get("sub_maker")
    if (
        not preview_is_task_local
        or not path.isfile(preview_file)
        or not isinstance(duration, (int, float))
        or not math.isfinite(duration)
        or duration <= 0
        or sub_maker is None
    ):
        logger.warning(
            f"skip invalid voice preview cache, task_id: {task_id}, "
            f"audio_file: {preview_file or '<empty>'}"
        )
        return None

    logger.info(
        f"using full voice preview audio, task_id: {task_id}, duration: {duration:.2f}s"
    )
    return preview_file, math.ceil(duration), sub_maker


def generate_audio(
    task_id,
    params,
    video_script,
    voice_preview=None,
    *,
    allow_server_file_input: bool = False,
):
    """
    Generate audio for the video script.
    If a custom audio file is provided, it will be used directly.
    There will be no subtitle maker object returned in this case.
    Otherwise, TTS will be used to generate the audio.
    Returns:
        - audio_file: path to the generated or provided audio file
        - audio_duration: duration of the audio in seconds
        - sub_maker: subtitle maker object if TTS is used, None otherwise
    """
    logger.info("\n\n## generating audio")
    # /audio 和 /subtitle 请求模型不包含 custom_audio_file，
    # 这里统一做兼容读取，避免直调接口时抛属性错误。
    requested_custom_audio_file = getattr(params, "custom_audio_file", None)
    try:
        custom_audio_file = resolve_custom_audio_file(
            task_id,
            requested_custom_audio_file,
            allow_server_file_input=allow_server_file_input,
        )
    except ValueError as exc:
        _mark_task_failed(
            task_id,
            "audio",
            f"invalid custom audio file: {exc}",
        )
        return None, None, None

    if not custom_audio_file:
        reusable_preview = _resolve_reusable_voice_preview(
            task_id,
            params,
            video_script,
            voice_preview,
        )
        if reusable_preview:
            return reusable_preview

        logger.info("no custom audio file provided, using TTS to generate audio.")
        audio_file = path.join(utils.task_dir(task_id), "audio.mp3")
        sub_maker = voice.tts(
            text=video_script,
            voice_name=voice.parse_voice_name(params.voice_name),
            voice_rate=params.voice_rate,
            voice_file=audio_file,
        )
        if sub_maker is None:
            tts_diag = voice.get_last_tts_diagnostic()
            if tts_diag:
                error_msg = (
                    f"failed to synthesize audio (provider={tts_diag.get('provider')}, "
                    f"voice={tts_diag.get('voice_name')}, "
                    f"attempts={tts_diag.get('attempts')}, "
                    f"duration={tts_diag.get('total_duration_seconds')}s): "
                    f"[{tts_diag.get('last_error_type')}] {tts_diag.get('last_error_message')}"
                )
                details = {"tts_diagnostic": tts_diag}
                try:
                    task_artifacts.patch_script_data(task_id, tts_diagnostic=tts_diag)
                except Exception as patch_exc:
                    logger.debug(f"could not patch tts_diagnostic in script.json: {patch_exc}")
            else:
                error_msg = "failed to synthesize audio; verify the selected voice and TTS connectivity"
                details = None

            _mark_task_failed(
                task_id,
                "audio",
                error_msg,
                details=details,
            )
            return None, None, None
        # Measure the real written audio_file, not sub_maker.cues[-1].end:
        # the latter is the last WORD BOUNDARY, and TTS leaves a fixed tail
        # past it (Edge TTS: ~0.88s at any length - 19% of a 7-word clip but
        # 1.4% of a 153-word one, so short scripts suffer most). The
        # under-count sizes paid generate_bgm() calls, is reported as
        # audio_duration to the API/WebUI, and under-sources
        # download_videos() material, scaled by video_count.
        file_duration = voice.get_audio_duration(audio_file)
        audio_duration = math.ceil(
            file_duration if file_duration > 0 else voice.get_audio_duration(sub_maker)
        )
        if audio_duration == 0:
            _mark_task_failed(task_id, "audio", "generated audio duration is zero")
            return None, None, None
        return audio_file, audio_duration, sub_maker
    else:
        logger.info(f"using custom audio file: {custom_audio_file}")
        audio_duration = voice.get_audio_duration(custom_audio_file)
        if audio_duration == 0:
            _mark_task_failed(
                task_id,
                "audio",
                "custom audio duration is zero",
            )
            return None, None, None
        return custom_audio_file, audio_duration, None


def generate_subtitle(
    task_id,
    params,
    video_script,
    sub_maker,
    audio_file,
    required: bool | None = None,
):
    """Generate subtitle for the video script.

    If subtitle generation is disabled, it will return an empty string.
    If required=True (or params.subtitle_required=True):
        Enforces Subtitle Reliability Gate (V16.2):
        Primary: Edge subtitles -> Validate SRT
        Fallback: Whisper subtitles -> Validate SRT
        Fail-Closed: if both fail or SRT is invalid, blocks pipeline before materials/render.
    If required=False (default/manual):
        Preserves existing manual behavior (does not unexpectedly fallback to Whisper if Edge fails).
    """
    is_required = bool(required if required is not None else getattr(params, "subtitle_required", False))
    logger.info(f"\n\n## generating subtitle (required={is_required})")

    if not params.subtitle_enabled:
        if is_required:
            logger.error(f"[SUBTITLE][BLOCK] task_id={task_id} reason=subtitle_disabled_but_required")
            return ""
        return ""

    task_dir_path = utils.task_dir(task_id)
    subtitle_path = path.join(task_dir_path, "subtitle.srt")
    temp_edge_path = path.join(task_dir_path, f"subtitle.edge.tmp.{uuid4().hex[:8]}")
    temp_whisper_path = path.join(task_dir_path, f"subtitle.whisper.tmp.{uuid4().hex[:8]}")
    subtitle_provider = config.app.get("subtitle_provider", "edge").strip().lower()
    is_word_level = getattr(params, "subtitle_display_mode", "sentence") == "word_by_word"

    if not is_required:
        # ---------------------------------------------------------
        # MANUAL / LEGACY FLOW (100% PRESERVED)
        # ---------------------------------------------------------
        logger.info(f"\n\n## generating subtitle, provider: {subtitle_provider}")
        if not subtitle_provider:
            logger.info("subtitle provider is empty, skip subtitle generation")
            return ""

        if sub_maker is None and subtitle_provider != "whisper":
            logger.warning(
                "subtitle maker is missing, skip subtitle generation for provider: "
                f"{subtitle_provider}"
            )
            return ""

        if subtitle_provider == "edge":
            voice.create_subtitle(
                text=video_script,
                sub_maker=sub_maker,
                subtitle_file=subtitle_path,
                word_level=is_word_level,
            )
            if not os.path.exists(subtitle_path):
                logger.warning(
                    "edge subtitle generation did not produce a subtitle file; "
                    "skip subtitles without falling back to whisper"
                )
                return ""

        if subtitle_provider == "whisper":
            subtitle.create(
                audio_file=audio_file,
                subtitle_file=subtitle_path,
                word_level=is_word_level,
            )
            if not is_word_level:
                logger.info("\n\n## correcting subtitle")
                subtitle.correct(subtitle_file=subtitle_path, video_script=video_script)

        subtitle_lines = subtitle.file_to_subtitles(subtitle_path)
        if not subtitle_lines:
            logger.warning(f"subtitle file is invalid: {subtitle_path}")
            return ""

        return subtitle_path

    # -------------------------------------------------------------
    # AUTONOMOUS / REQUIRED SUBTITLE GATE (V16.2)
    # -------------------------------------------------------------
    logger.info(f"[SUBTITLE][START] task_id={task_id} required=True")

    # Stale SRT cleanup: must remove existing subtitle.srt. If removal fails and file still exists: FAIL CLOSED!
    if os.path.exists(subtitle_path):
        try:
            os.remove(subtitle_path)
        except Exception as rm_exc:
            logger.error(f"[SUBTITLE][STALE_ERROR] Failed to remove stale subtitle: {rm_exc}")
        if os.path.exists(subtitle_path):
            logger.error(f"[SUBTITLE][BLOCK] Stale subtitle file could not be removed: {subtitle_path}")
            return ""

    edge_succeeded = False
    # Primary: Edge (isolated atomic temp file)
    if sub_maker is not None and subtitle_provider != "whisper":
        try:
            logger.info(f"[SUBTITLE][EDGE_START] task_id={task_id}")
            if os.path.exists(temp_edge_path):
                try:
                    os.remove(temp_edge_path)
                except Exception:
                    pass

            voice.create_subtitle(
                text=video_script,
                sub_maker=sub_maker,
                subtitle_file=temp_edge_path,
                word_level=is_word_level,
            )
            if os.path.exists(temp_edge_path):
                val_edge = subtitle.validate_subtitle_file(temp_edge_path, video_script=video_script)
                if val_edge["valid"]:
                    os.replace(temp_edge_path, subtitle_path)
                    logger.info(
                        f"[SUBTITLE][EDGE_OK] task_id={task_id} cues={val_edge['cue_count']} "
                        f"chars={val_edge['text_chars']} duration={val_edge['total_duration']:.2f}s"
                    )
                    edge_succeeded = True
                    return subtitle_path
                else:
                    logger.warning(f"[SUBTITLE][EDGE_INVALID] task_id={task_id} reason={val_edge['reason']}")
            else:
                logger.warning(f"[SUBTITLE][EDGE_NO_OUTPUT] task_id={task_id}")
        except Exception as edge_exc:
            logger.warning(f"[SUBTITLE][EDGE_FAILED] task_id={task_id} error={edge_exc}")
        finally:
            if os.path.exists(temp_edge_path):
                try:
                    os.remove(temp_edge_path)
                except Exception:
                    pass
    else:
        if sub_maker is None:
            logger.warning(f"[SUBTITLE][EDGE_SKIPPED] task_id={task_id} reason=sub_maker_missing")
        elif subtitle_provider == "whisper":
            logger.info(f"[SUBTITLE][EDGE_SKIPPED] task_id={task_id} reason=whisper_explicit")

    # If Edge did not succeed, ensure no stale/partial subtitle_path exists before Whisper
    if not edge_succeeded:
        if os.path.exists(subtitle_path):
            try:
                os.remove(subtitle_path)
            except Exception:
                pass
        if os.path.exists(subtitle_path):
            logger.error("[SUBTITLE][BLOCK] Contaminated subtitle.srt could not be cleared before fallback")
            return ""

        logger.info(f"[SUBTITLE][WHISPER_FALLBACK] task_id={task_id}")
        whisper_succeeded = False
        try:
            if os.path.exists(temp_whisper_path):
                try:
                    os.remove(temp_whisper_path)
                except Exception:
                    pass

            whisper_res = subtitle.create(
                audio_file=audio_file,
                subtitle_file=temp_whisper_path,
                word_level=is_word_level,
            )
            if os.path.exists(temp_whisper_path):
                if not is_word_level and video_script:
                    logger.info(f"[SUBTITLE][WHISPER_CORRECT] task_id={task_id}")
                    subtitle.correct(subtitle_file=temp_whisper_path, video_script=video_script)

                val_whisper = subtitle.validate_subtitle_file(temp_whisper_path, video_script=video_script)
                if val_whisper["valid"]:
                    os.replace(temp_whisper_path, subtitle_path)
                    logger.info(
                        f"[SUBTITLE][WHISPER_OK] task_id={task_id} cues={val_whisper['cue_count']} "
                        f"chars={val_whisper['text_chars']} duration={val_whisper['total_duration']:.2f}s"
                    )
                    whisper_succeeded = True
                    return subtitle_path
                else:
                    logger.error(f"[SUBTITLE][WHISPER_INVALID] task_id={task_id} reason={val_whisper['reason']}")
            else:
                logger.error(f"[SUBTITLE][WHISPER_NO_OUTPUT] task_id={task_id} ret={whisper_res}")
        except Exception as whisper_exc:
            logger.error(f"[SUBTITLE][WHISPER_FAILED] task_id={task_id} error={whisper_exc}")
        finally:
            if os.path.exists(temp_whisper_path):
                try:
                    os.remove(temp_whisper_path)
                except Exception:
                    pass

        if not whisper_succeeded:
            logger.error(f"[SUBTITLE][BLOCK] task_id={task_id} reason=all_providers_failed")
            if os.path.exists(subtitle_path):
                try:
                    os.remove(subtitle_path)
                except Exception:
                    pass
            return ""

    return subtitle_path


def get_video_materials(
    task_id,
    params,
    video_terms,
    audio_duration,
    loomloom_video_request: loomloom.LoomLoomConfirmedVideoRequest | None = None,
):
    if params.video_source == "local":
        logger.info("\n\n## preprocess local materials")
        materials = video.preprocess_video(
            materials=params.video_materials, clip_duration=params.video_clip_duration
        )
        if not materials:
            _mark_task_failed(
                task_id,
                "materials",
                "no valid local video materials were found",
            )
            return None
        return [material_info.url for material_info in materials]
    elif params.video_source == "loomloom":
        if not isinstance(
            loomloom_video_request, loomloom.LoomLoomConfirmedVideoRequest
        ):
            _mark_task_failed(
                task_id,
                "materials",
                "LoomLoom video generation requires a confirmed quote",
            )
            return None

        request = loomloom_video_request
        logger.info(
            "\n\n## generating "
            f"{len(request.batch.input_rows)} video materials with LoomLoom"
        )
        run_id = ""
        try:
            request.validate()
            backend = loomloom.LoomLoomVideoBackend(request.settings)
            execution = backend.execute(
                request.batch,
                client_request_id=request.client_request_id,
                listing_version_id=request.listing_version_id,
                confirm=True,
            )
            run_id = execution.run_id
            # execute 返回即表示付费任务已经由远端接受。必须先把 run ID 写入
            # 进程日志，即使 Redis 等状态后端随后不可用，运维人员仍能凭日志
            # 在胜算云侧定位任务，不能让唯一标识只存在于局部变量中。
            logger.info(
                "LoomLoom paid video run created: "
                f"task_id={task_id}, run_id={run_id}, "
                f"listing_version_id={request.listing_version_id}"
            )
            # 付费任务一旦创建就立即记录远端 ID。即使后续轮询超时，日志和任务
            # 状态仍能帮助用户或平台支持人员定位并找回已经生成的产物。状态后端
            # 故障只能降低可观测性，不能中断已经开始计费的远端任务和产物下载。
            _record_loomloom_run_reference(
                task_id=task_id,
                run_id=run_id,
                listing_version_id=request.listing_version_id,
            )
            backend.wait_for_run(run_id)
            return list(
                backend.download_video_results(
                    run_id,
                    utils.task_dir(task_id),
                )
            )
        except (loomloom.LoomLoomError, ValueError) as exc:
            _mark_task_failed(
                task_id,
                "materials",
                str(exc),
                details={
                    "loomloom_run_id": run_id,
                    "loomloom_listing_version_id": request.listing_version_id,
                },
            )
            return None
    else:
        logger.info(f"\n\n## downloading videos from {params.video_source}")
        # 顺序匹配模式只在用户显式开启时生效。这里强制素材下载按关键词顺序
        # 轮询，避免某个早期关键词下载太多素材，把后续脚本主题挤出最终时间线。
        try:
            downloaded_videos = material.download_videos(
                task_id=task_id,
                search_terms=video_terms,
                source=params.video_source,
                video_aspect=params.video_aspect,
                video_concat_mode=(
                    VideoConcatMode.sequential
                    if params.match_materials_to_script
                    else params.video_concat_mode
                ),
                audio_duration=audio_duration * params.video_count,
                max_clip_duration=params.video_clip_duration,
                match_script_order=params.match_materials_to_script,
            )
        except volcengine_seedance.VolcEngineSeedanceError as exc:
            # 未确认状态和已生成但下载失败都对应一个可在方舟控制台恢复的远端
            # 任务。统一从异常携带的 task_id 写入失败状态，避免不同异常分支
            # 各自维护恢复信息并在后续扩展时再次遗漏。
            remote_task_id = str(getattr(exc, "task_id", "") or "").strip()
            details = (
                {"volcengine_seedance_task_id": remote_task_id}
                if remote_task_id
                else None
            )
            _mark_task_failed(
                task_id,
                "materials",
                str(exc),
                details=details,
            )
            return None
        except ofox.OFoxError as exc:
            # 与方舟同一恢复语义：未确认状态和已生成但下载失败都对应一个可在
            # OFox 控制台恢复的远端任务，统一从异常携带的 task_id 写入失败状态。
            remote_task_id = str(getattr(exc, "task_id", "") or "").strip()
            details = (
                {"ofox_task_id": remote_task_id} if remote_task_id else None
            )
            _mark_task_failed(
                task_id,
                "materials",
                str(exc),
                details=details,
            )
            return None
        except metaso_minimax.MetasoMiniMaxError as exc:
            # 秘塔任务与方舟任务使用不同的恢复入口和字段名，不能合并成一个
            # 模糊的 remote_task_id。保留明确 Provider 前缀便于 API、WebUI
            # 和运维日志直接定位对应平台。
            remote_task_id = str(getattr(exc, "task_id", "") or "").strip()
            details = (
                {"metaso_minimax_task_id": remote_task_id} if remote_task_id else None
            )
            _mark_task_failed(
                task_id,
                "materials",
                str(exc),
                details=details,
            )
            return None
        if not downloaded_videos:
            _mark_task_failed(
                task_id,
                "materials",
                f"failed to download video materials from {params.video_source}",
            )
            return None
        return downloaded_videos


def _record_loomloom_run_reference(
    *, task_id: str, run_id: str, listing_version_id: str
) -> bool | None:
    """
    尽最大努力保存已创建的付费 LoomLoom Run，不让状态故障中断远端任务。

    返回 True 表示保存成功，False 表示任务记录已经不存在，None 表示状态后端
    在有限重试后仍不可用。调用方无论得到哪种结果都应继续轮询和下载，因为
    execute 已经产生外部付费副作用，停止本地流程只会让产物更难找回。
    """
    fields = {
        "loomloom_run_id": run_id,
        "loomloom_listing_version_id": listing_version_id,
    }
    for attempt in range(1, _LOOMLOOM_STATE_WRITE_ATTEMPTS + 1):
        try:
            updated = sm.state.patch_task(task_id, **fields)
        except Exception as exc:
            if attempt >= _LOOMLOOM_STATE_WRITE_ATTEMPTS:
                logger.exception(
                    "failed to persist LoomLoom paid run after retries: "
                    f"task_id={task_id}, run_id={run_id}, attempts={attempt}, "
                    f"error={exc}"
                )
                return None
            logger.warning(
                "retry LoomLoom paid run state update: "
                f"task_id={task_id}, run_id={run_id}, attempt={attempt}, "
                f"error={exc}"
            )
            time.sleep(_LOOMLOOM_STATE_RETRY_DELAY_SECONDS)
            continue

        if updated is False:
            logger.warning(
                "could not persist LoomLoom paid run because task is missing: "
                f"task_id={task_id}, run_id={run_id}"
            )
        return updated

    return None


def _get_material_source_groups(task_id: str, video_paths: list[str]) -> dict[str, str]:
    """Recover keyword groups from the downloaded material manifest."""
    try:
        with open(path.join(utils.task_dir(task_id), "script.json"), encoding="utf-8") as file:
            payload = json.load(file)
        groups = {
            record["local_file"]: record["search_term"]
            for record in payload.get("material_sources", [])
            if isinstance(record, dict)
            and isinstance(record.get("local_file"), str)
            and isinstance(record.get("search_term"), str)
            and record["search_term"]
        }
        return {
            file: groups[path.basename(file)]
            for file in video_paths
            if path.basename(file) in groups
        }
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        logger.warning(f"Cannot read material keyword groups: task_id={task_id}, error={exc}")
        return {}


def generate_final_videos(
    task_id, params, downloaded_videos, audio_file, subtitle_path, audio_duration,
    scene_clip_instructions=None,
):
    if getattr(params, "subtitle_required", False):
        val_res = subtitle.validate_subtitle_file(subtitle_path)
        if not val_res["valid"]:
            logger.error(
                f"[RENDER][BLOCKED] Subtitle required but invalid: reason={val_res['reason']}, "
                f"task_id={task_id}"
            )
            return [], [], [{"code": "subtitle_required_invalid"}]

    final_video_paths = []
    combined_video_paths = []
    warnings = []
    allocate_batch_materials = params.video_count > 1 and params.video_source in {
        "pexels", "pixabay", "coverr", "local"
    }
    source_usage = {}
    material_selections = []
    source_groups = (
        _get_material_source_groups(task_id, downloaded_videos)
        if (allocate_batch_materials and params.match_materials_to_script
            and params.video_source != "local")
        else {}
    )
    video_music_provider = _VIDEO_MUSIC_PROVIDERS.get(params.bgm_type)
    video_music_requested = (
        video_music_provider is not None
        and bgm_service.should_use_bgm(params.bgm_type, params.bgm_volume)
    )
    # Matching preserves keyword order; batch allocation varies each keyword's candidates.
    if params.match_materials_to_script:
        video_concat_mode = VideoConcatMode.sequential
    elif params.video_count == 1:
        video_concat_mode = params.video_concat_mode
    else:
        video_concat_mode = VideoConcatMode.random
    video_transition_mode = params.video_transition_mode

    _progress = 50
    for i in range(params.video_count):
        index = i + 1
        t_total_start = perf_counter()
        scene_render_timings: dict[str, Any] = {}
        combined_video_path = path.join(
            utils.task_dir(task_id), f"combined-{index}.mp4"
        )
        logger.info(f"\n\n## combining video: {index} => {combined_video_path}")
        used_video_paths = []
        batch_options = (
            {
                "source_usage": source_usage,
                "source_groups": source_groups,
                "used_video_paths": used_video_paths,
            }
            if allocate_batch_materials else {}
        )
        def report_stage(stage_name: str):
            logger.info(f"[STAGE_PROGRESS] task_id={task_id} video_index={index} stage={stage_name}")
            try:
                sm.state.patch_task(task_id, stage=stage_name)
            except Exception as exc:
                logger.warning(f"failed to patch task stage: {exc}")

        def on_clip_progress(fraction: float):
            combine_share = (50.0 / params.video_count) / 2.0
            current_prog = _progress + (fraction * combine_share)
            try:
                sm.state.patch_task(task_id, progress=min(100, int(current_prog)))
            except Exception:
                pass

        t_combine_call_start = perf_counter()
        video.combine_videos(
            combined_video_path=combined_video_path,
            video_paths=downloaded_videos,
            audio_file=audio_file,
            video_aspect=params.video_aspect,
            video_fit_mode=params.video_fit_mode,
            video_concat_mode=video_concat_mode,
            video_transition_mode=video_transition_mode,
            max_clip_duration=params.video_clip_duration,
            threads=params.n_threads,
            clip_speed=params.video_clip_speed,
            scene_clip_instructions=scene_clip_instructions,
            render_timings=scene_render_timings,
            progress_callback=on_clip_progress,
            stage_callback=report_stage,
            **batch_options,
        )
        t_combine_call_end = perf_counter()
        combine_call_seconds = t_combine_call_end - t_combine_call_start
        scene_render_timings["COMBINE_VIDEOS_CALL_SECONDS"] = combine_call_seconds
        if "COMBINE_VIDEOS_SECONDS" not in scene_render_timings:
            scene_render_timings["COMBINE_VIDEOS_SECONDS"] = combine_call_seconds

        t_pre_final_start = perf_counter()
        t_batch_start = perf_counter()
        if allocate_batch_materials:
            selected_sources = list(dict.fromkeys(used_video_paths))
            reused_sources = [file for file in selected_sources if source_usage.get(file, 0)]
            for file in selected_sources:
                source_usage[file] = source_usage.get(file, 0) + 1
            material_selections.append({
                "video_index": index,
                "local_files": [path.basename(file) for file in used_video_paths],
                "reused_files": [path.basename(file) for file in reused_sources],
            })
            task_artifacts.patch_script_data(task_id, material_selections=material_selections)
            logger.info(
                f"Batch material allocation: video_index={index}, "
                f"sources={len(selected_sources)}, reused_sources={len(reused_sources)}"
            )
            if reused_sources:
                warnings.append({
                    "code": "batch_materials_reused",
                    "video_index": index,
                    "count": len(reused_sources),
                })
        batch_allocation_seconds = perf_counter() - t_batch_start

        _progress += 50 / params.video_count / 2
        sm.state.update_task(task_id, progress=_progress)

        final_video_path = path.join(utils.task_dir(task_id), f"final-{index}.mp4")

        # 视频配乐模式先明确禁用默认 BGM 解析，避免旧任务残留的 bgm_file 被
        # 误用。只有音量大于 0 才生成代理并调用付费 API；0 音量统一跳过。
        bgm_gen_seconds = 0.0
        bgm_file_override = "" if video_music_provider else None
        if video_music_requested:
            t_bgm_start = perf_counter()
            service = video_music_provider["service"]
            display_name = video_music_provider["display_name"]
            warning_code = video_music_provider["warning_code"]
            generated_bgm_path = path.join(
                utils.task_dir(task_id),
                (f"{params.bgm_type}-bgm-{index}{video_music_provider['suffix']}"),
            )
            try:
                service.generate_bgm(
                    video_path=combined_video_path,
                    output_path=generated_bgm_path,
                    video_duration=audio_duration,
                    prompt=_get_video_music_prompt(params),
                )
                bgm_file_override = generated_bgm_path
            except video_music_provider["error_type"] as exc:
                # 视频、旁白和字幕都已生成时，第三方配乐临时失败不应浪费整条
                # 任务。当前视频明确禁用 BGM，并把降级结果返回 WebUI 提醒用户。
                logger.warning(
                    f"{display_name} BGM generation failed: task_id={task_id}, "
                    f"video_index={index}, error={exc}"
                )
                bgm_file_override = ""
                warnings.append({"code": warning_code, "video_index": index})
            bgm_gen_seconds = perf_counter() - t_bgm_start

        sub_val_seconds = 0.0
        if getattr(params, "subtitle_required", False):
            t_sub_val_start = perf_counter()
            val_res = subtitle.validate_subtitle_file(subtitle_path)
            sub_val_seconds = perf_counter() - t_sub_val_start
            if not val_res["valid"]:
                logger.error(
                    f"[RENDER][BLOCKED] Subtitle required but invalid: reason={val_res['reason']}, "
                    f"task_id={task_id}, video_index={index}"
                )
                return [], [], [{"code": "subtitle_required_invalid"}]

        pre_final_render_seconds = perf_counter() - t_pre_final_start
        scene_render_timings["PRE_FINAL_RENDER_SECONDS"] = pre_final_render_seconds
        scene_render_timings["PRE_FINAL_RENDER_BATCH_ALLOCATION_SECONDS"] = batch_allocation_seconds
        scene_render_timings["PRE_FINAL_RENDER_BGM_GEN_SECONDS"] = bgm_gen_seconds
        scene_render_timings["PRE_FINAL_RENDER_SUBTITLE_VAL_SECONDS"] = sub_val_seconds

        logger.info(f"\n\n## generating video: {index} => {final_video_path}")
        t_final_call_start = perf_counter()
        bgm_mix_succeeded = video.generate_video(
            video_path=combined_video_path,
            audio_path=audio_file,
            subtitle_path=subtitle_path,
            output_file=final_video_path,
            params=params,
            bgm_file_override=bgm_file_override,
            render_timings=scene_render_timings,
            stage_callback=report_stage,
        )
        t_final_call_end = perf_counter()
        final_render_call_seconds = t_final_call_end - t_final_call_start
        total_render_seconds = t_final_call_end - t_total_start

        # V16.4.1B/C timing hardening:
        # 1. Preservar o FINAL_RENDER_SECONDS canônico interno produzido por video.generate_video().
        # 2. Registrar o tempo externo da chamada em FINAL_RENDER_CALL_SECONDS.
        # 3. Registrar o overhead de retorno (diferença entre saída de video.generate_video e retorno a task.py).
        # 4. Calcular TOTAL_RENDER_UNACCOUNTED_SECONDS.
        scene_render_timings["FINAL_RENDER_CALL_SECONDS"] = final_render_call_seconds
        exit_ts = scene_render_timings.pop("_VIDEO_GENERATE_EXIT_TIMESTAMP", None)
        if exit_ts is not None:
            scene_render_timings["FINAL_RENDER_RETURN_OVERHEAD_SECONDS"] = max(0.0, t_final_call_end - exit_ts)

        if "FINAL_RENDER_SECONDS" not in scene_render_timings:
            scene_render_timings["FINAL_RENDER_SECONDS"] = final_render_call_seconds

        scene_render_timings["TOTAL_RENDER_SECONDS"] = total_render_seconds

        total_accounted = combine_call_seconds + pre_final_render_seconds + final_render_call_seconds
        total_unaccounted = max(0.0, total_render_seconds - total_accounted)
        scene_render_timings["TOTAL_RENDER_UNACCOUNTED_SECONDS"] = total_unaccounted

        final_render_canonical = scene_render_timings.get("FINAL_RENDER_SECONDS", final_render_call_seconds)
        final_render_unaccounted = scene_render_timings.get("FINAL_RENDER_UNACCOUNTED_SECONDS", 0.0)

        if final_render_unaccounted > 1.0:
            logger.warning(
                f"[SCENE_RENDER][TIMING_GAP] FINAL_RENDER_UNACCOUNTED_SECONDS={final_render_unaccounted:.3f}s "
                f"exceeds diagnostic threshold (1.0s) for video {index}"
            )
        post_encode_unaccounted = scene_render_timings.get("FINAL_RENDER_POST_ENCODE_UNACCOUNTED_SECONDS", 0.0)
        if post_encode_unaccounted > 1.0:
            logger.warning(
                f"[SCENE_RENDER][TIMING_GAP] FINAL_RENDER_POST_ENCODE_UNACCOUNTED_SECONDS={post_encode_unaccounted:.3f}s "
                f"exceeds diagnostic threshold (1.0s) for video {index}"
            )
        if total_unaccounted > 1.0:
            logger.warning(
                f"[SCENE_RENDER][TIMING_GAP] TOTAL_RENDER_UNACCOUNTED_SECONDS={total_unaccounted:.3f}s "
                f"exceeds diagnostic threshold (1.0s) for video {index}"
            )

        is_scene_mode = bool(scene_clip_instructions or getattr(params, "scene_based_generation_enabled", False))
        if is_scene_mode:
            logger.info(f"[SCENE_RENDER][TIMING] FINAL_RENDER_SECONDS={final_render_canonical:.3f}")
            logger.info(f"[SCENE_RENDER][TIMING] FINAL_RENDER_CALL_SECONDS={final_render_call_seconds:.3f}")
            logger.info(f"[SCENE_RENDER][TIMING] FINAL_RENDER_UNACCOUNTED_SECONDS={final_render_unaccounted:.3f}")
            logger.info(f"[SCENE_RENDER][TIMING] COMBINE_VIDEOS_SECONDS={scene_render_timings.get('COMBINE_VIDEOS_SECONDS', 0.0):.3f}")
            logger.info(f"[SCENE_RENDER][TIMING] PRE_FINAL_RENDER_SECONDS={pre_final_render_seconds:.3f}")
            logger.info(f"[SCENE_RENDER][TIMING] TOTAL_RENDER_SECONDS={total_render_seconds:.3f}")
            logger.info(f"[SCENE_RENDER][TIMING] TOTAL_RENDER_UNACCOUNTED_SECONDS={total_unaccounted:.3f}")
            logger.info(
                f"[SCENE_RENDER][TIMING_SUMMARY] video_index={index} "
                f"FINAL_RENDER_MODE={scene_render_timings.get('FINAL_RENDER_MODE', 'UNKNOWN')} "
                f"SCENE_RENDER_PREP_SECONDS={scene_render_timings.get('SCENE_RENDER_PREP_SECONDS', 0.0):.3f}s "
                f"SCENE_RENDER_CLIPS_SECONDS={scene_render_timings.get('SCENE_RENDER_CLIPS_SECONDS', 0.0):.3f}s "
                f"SCENE_RENDER_PRE_CONCAT_SECONDS={scene_render_timings.get('SCENE_RENDER_PRE_CONCAT_SECONDS', 0.0):.3f}s "
                f"CONCAT_SECONDS={scene_render_timings.get('CONCAT_SECONDS', 0.0):.3f}s "
                f"SCENE_RENDER_POST_CONCAT_SECONDS={scene_render_timings.get('SCENE_RENDER_POST_CONCAT_SECONDS', 0.0):.3f}s "
                f"COMBINE_VIDEOS_SECONDS={scene_render_timings.get('COMBINE_VIDEOS_SECONDS', 0.0):.3f}s "
                f"PRE_FINAL_RENDER_SECONDS={pre_final_render_seconds:.3f}s "
                f"FINAL_RENDER_PREP_SECONDS={scene_render_timings.get('FINAL_RENDER_PREP_SECONDS', 0.0):.3f}s "
                f"FINAL_RENDER_MODE_SELECT_SECONDS={scene_render_timings.get('FINAL_RENDER_MODE_SELECT_SECONDS', 0.0):.3f}s "
                f"FINAL_RENDER_INPUT_PROBE_SECONDS={scene_render_timings.get('FINAL_RENDER_INPUT_PROBE_SECONDS', 0.0):.3f}s "
                f"FINAL_RENDER_AUDIO_MIX_SECONDS={scene_render_timings.get('FINAL_RENDER_AUDIO_MIX_SECONDS', 0.0):.3f}s "
                f"FINAL_RENDER_AUDIO_SECONDS={scene_render_timings.get('FINAL_RENDER_AUDIO_SECONDS', 0.0):.3f}s "
                f"FINAL_RENDER_SUBTITLE_SECONDS={scene_render_timings.get('FINAL_RENDER_SUBTITLE_SECONDS', 0.0):.3f}s "
                f"FINAL_RENDER_ENCODE_SECONDS={scene_render_timings.get('FINAL_RENDER_ENCODE_SECONDS', 0.0):.3f}s "
                f"FINAL_RENDER_VALIDATION_SECONDS={scene_render_timings.get('FINAL_RENDER_VALIDATION_SECONDS', 0.0):.3f}s "
                f"FINAL_RENDER_POST_ENCODE_SECONDS={scene_render_timings.get('FINAL_RENDER_POST_ENCODE_SECONDS', 0.0):.3f}s "
                f"FINAL_RENDER_POST_ENCODE_STATE_SECONDS={scene_render_timings.get('FINAL_RENDER_POST_ENCODE_STATE_SECONDS', 0.0):.3f}s "
                f"FINAL_RENDER_POST_ENCODE_NOTIFY_SECONDS={scene_render_timings.get('FINAL_RENDER_POST_ENCODE_NOTIFY_SECONDS', 0.0):.3f}s "
                f"FINAL_RENDER_POST_ENCODE_UNACCOUNTED_SECONDS={scene_render_timings.get('FINAL_RENDER_POST_ENCODE_UNACCOUNTED_SECONDS', 0.0):.3f}s "
                f"FINAL_RENDER_SECONDS={final_render_canonical:.3f}s "
                f"FINAL_RENDER_CALL_SECONDS={final_render_call_seconds:.3f}s "
                f"FINAL_RENDER_UNACCOUNTED_SECONDS={final_render_unaccounted:.3f}s "
                f"POST_RENDER_TIMING_STORE_SECONDS={scene_render_timings.get('POST_RENDER_TIMING_STORE_SECONDS', 0.0):.3f}s "
                f"POST_RENDER_CLEANUP_SECONDS={scene_render_timings.get('POST_RENDER_CLEANUP_SECONDS', 0.0):.3f}s "
                f"FINAL_RENDER_RETURN_OVERHEAD_SECONDS={scene_render_timings.get('FINAL_RENDER_RETURN_OVERHEAD_SECONDS', 0.0):.3f}s "
                f"TOTAL_RENDER_SECONDS={total_render_seconds:.3f}s "
                f"TOTAL_RENDER_UNACCOUNTED_SECONDS={total_unaccounted:.3f}s"
            )
            try:
                task_artifacts.patch_script_data(
                    task_id,
                    scene_render_timings=scene_render_timings,
                )
            except Exception as patch_exc:
                logger.warning(f"failed to patch scene_render_timings: {patch_exc}")
        if (
            video_music_provider is not None
            and bgm_file_override
            and not bgm_mix_succeeded
        ):
            # 第三方已成功返回并通过 FFmpeg 校验，但 MoviePy 最终混音仍可能
            # 因运行环境失败。视频服务会保留无 BGM 成片；API 生成失败时
            # override 为空，因此不会重复追加警告。
            warnings.append(
                {
                    "code": video_music_provider["warning_code"],
                    "video_index": index,
                }
            )

        _progress += 50 / params.video_count / 2
        sm.state.update_task(task_id, progress=_progress)

        final_video_paths.append(final_video_path)
        combined_video_paths.append(combined_video_path)

    return final_video_paths, combined_video_paths, warnings


def _patch_cross_post_state(task_id: str, **kwargs) -> bool | None:
    """安全更新发布字段；短暂状态后端故障时有限重试。"""
    for attempt in range(1, _CROSS_POST_STATE_WRITE_ATTEMPTS + 1):
        try:
            return sm.state.patch_task(task_id, **kwargs)
        except Exception as exc:
            # Redis 短暂断连不应让任务永久停留在 pending/processing。发布状态
            # 写入频率很低，这里使用固定次数和短等待即可覆盖瞬时故障，同时
            # 避免后台线程无限阻塞。最后一次失败保留完整堆栈便于定位。
            if attempt >= _CROSS_POST_STATE_WRITE_ATTEMPTS:
                logger.exception(
                    f"failed to update cross-post state after retries, "
                    f"task_id: {task_id}, fields: {', '.join(kwargs)}, "
                    f"attempts: {attempt}, error: {exc}"
                )
                return None

            logger.warning(
                f"retry cross-post state update, task_id: {task_id}, "
                f"fields: {', '.join(kwargs)}, attempt: {attempt}, error: {exc}"
            )
            time.sleep(_CROSS_POST_STATE_RETRY_DELAY_SECONDS)

    return None


def _record_cross_post_failure(
    task_id: str,
    error: Exception,
    results: list[dict] | None = None,
) -> None:
    """尽最大努力保存发布失败；状态后端不可用时由日志保留诊断信息。"""
    updated = _patch_cross_post_state(
        task_id,
        cross_post_state=const.CROSS_POST_STATE_FAILED,
        cross_post_results=results or None,
        cross_post_error=str(error),
        cross_post_owner=None,
    )
    if updated is False:
        logger.warning(f"discard cross-post failure for missing task: {task_id}")


def _ensure_cross_post_terminal_state(task_id: str) -> None:
    """Future 结束后把仍处于活动态的任务收敛为失败。"""
    try:
        task = sm.state.get_task(task_id)
    except Exception as exc:
        # 此处已经是 Future 的最终回调，没有后续同步调用方可以处理异常。
        # 状态后端恢复后，下一次进程启动仍会通过恢复逻辑处理遗留状态。
        logger.exception(
            f"failed to verify final cross-post state, task_id: {task_id}, error: {exc}"
        )
        return

    if not task or task.get("cross_post_state") not in _ACTIVE_CROSS_POST_STATES:
        return

    logger.warning(
        f"cross-post worker ended without terminal state, task_id: {task_id}, "
        f"state: {task.get('cross_post_state')}"
    )
    _record_cross_post_failure(
        task_id,
        RuntimeError("cross-post worker ended without persisting a terminal state"),
        task.get("cross_post_results"),
    )


def recover_interrupted_cross_posts(page_size: int = 100) -> int | None:
    """
    将进程重启后无法恢复的发布任务标记为失败。

    跨平台发布使用当前进程内的线程池，不是持久化任务队列。进程启动时，
    Redis 中残留的 pending/processing 不会自动继续执行；如果继续把它们视为
    运行中，用户将永久无法删除任务。这里分页扫描状态，只处理当前进程没有
    对应 Future 的活动记录，并保留已经生成的视频结果。
    """
    recovered = 0
    page = 1

    while True:
        try:
            tasks, total = sm.state.get_all_tasks(page, page_size)
        except Exception as exc:
            logger.exception(f"failed to recover interrupted cross-post tasks: {exc}")
            return None

        for task in tasks:
            task_id = str(task.get("task_id") or "")
            if (
                not task_id
                or task.get("cross_post_state") not in _ACTIVE_CROSS_POST_STATES
                or _is_cross_post_active_in_process(task_id)
                or _is_cross_post_owner_alive(task.get("cross_post_owner"))
            ):
                continue

            updated = _patch_cross_post_state(
                task_id,
                cross_post_state=const.CROSS_POST_STATE_FAILED,
                cross_post_error=_INTERRUPTED_CROSS_POST_ERROR,
                cross_post_owner=None,
            )
            if updated is True:
                recovered += 1

        if page * page_size >= total or not tasks:
            break
        page += 1

    if recovered:
        logger.warning(f"recovered interrupted cross-post tasks: {recovered}")
    return recovered


def are_all_task_platforms_published(task_id: str, published_platforms: list[str], db_path: str | None = None) -> bool:
    """Verifica se todas as plataformas planejadas para a task já foram publicadas."""
    try:
        from app.services import scheduler
        planned = scheduler.get_task_platforms(task_id, db_path=db_path)
        if not planned:
            task = sm.state.get_task(task_id) or {}
            planned = task.get("planned_platforms") or []
        if not planned:
            return True
        with scheduler.get_connection(db_path) as conn:
            rows = conn.execute(
                "SELECT DISTINCT platform FROM publication_events WHERE task_id = ? AND status = 'success';",
                (task_id,),
            ).fetchall()
            all_successful = {r["platform"].lower() for r in rows}
        all_successful.update(p.lower() for p in published_platforms)
        return all(p.lower() in all_successful for p in planned)
    except Exception as exc:
        logger.warning(f"failed to check all task platforms for {task_id}: {exc}")
        return True


def _run_cross_post(
    task_id: str,
    video_paths: tuple[str, ...],
    video_subject: str,
    video_script: str,
    video_language: str,
    platforms: tuple[str, ...],
    youtube_privacy_status: str,
    youtube_made_for_kids: bool = False,
    channel_id: str | None = None,
    external_profile_name: str | None = None,
    profile_id: str | None = None,
    db_path: str | None = None,
) -> None:
    """后台执行跨平台发布，并只补充发布相关的任务字段。"""
    results = []
    try:
        state_updated = _patch_cross_post_state(
            task_id,
            cross_post_state=const.CROSS_POST_STATE_PROCESSING,
            cross_post_error=None,
            cross_post_owner=_cross_post_process_owner,
        )
        if state_updated is not True:
            # False 表示任务已删除，None 表示状态后端暂时不可用。两种情况都
            # 不应继续调用第三方接口，否则用户无法查询或控制这次发布。
            if state_updated is False:
                logger.warning(f"skip cross-post for missing task: {task_id}")
            else:
                _record_cross_post_failure(
                    task_id,
                    RuntimeError("failed to persist cross-post processing state"),
                )
            return

        logger.info(
            f"cross-post started, task_id: {task_id}, platforms: {', '.join(platforms)}"
        )
        youtube_extra = None
        post_title = video_subject or "Check out this video! #shorts #viral"
        if platforms:
            has_youtube = any(platform.startswith("youtube") for platform in platforms)
            social_platform = "youtube_shorts"
            if not has_youtube:
                first = (platforms[0] or "").strip().lower()
                # llm.py resolves unknown ids to its default platform.
                social_platform = _CROSS_POST_SOCIAL_PLATFORMS.get(first, first)
            metadata = llm.generate_social_metadata(
                video_subject=video_subject,
                video_script=video_script,
                language=video_language or "",
                platform=social_platform,
            )
            if has_youtube:
                youtube_extra = {
                    "youtube_title": metadata.get("title", video_subject),
                    "youtube_description": metadata.get("caption", ""),
                    "tags": metadata.get("hashtags", []),
                    "privacyStatus": youtube_privacy_status,
                    "selfDeclaredMadeForKids": youtube_made_for_kids,
                    "containsSyntheticMedia": True,
                }
            post_title = (
                metadata.get("caption")
                or metadata.get("title")
                or video_subject
                or "Check out this video! #shorts #viral"
            )

        from app.services import youtube_publisher, post_for_me, profile_manager
        yt_provider = youtube_publisher.get_youtube_publish_provider(db_path=db_path)

        norm_platforms = [p.lower().strip() for p in platforms if p and p.strip()]
        norm_set = set(norm_platforms)

        is_pfm_dispatch = norm_set.issubset({"youtube", "tiktok"}) and (
            ("youtube" not in norm_set or yt_provider == youtube_publisher.PROVIDER_POST_FOR_ME)
        )

        recorded_platforms = set()
        for video_path in video_paths:
            if is_pfm_dispatch:
                sub_results = {}
                err_messages = []
                first_req_id = None
                first_ext_id = None
                first_ext_url = None

                # 1. Execução YouTube (se solicitado)
                if "youtube" in norm_set:
                    # Idempotência preventiva local: verificar se já publicado com sucesso
                    existing_yt_pub = None
                    try:
                        from app.services import scheduler
                        with scheduler.get_connection(db_path) as conn:
                            existing_yt_pub = conn.execute(
                                "SELECT external_id, external_url, provider_request_id, privacy_status FROM publication_events WHERE task_id = ? AND platform = 'youtube' AND status = 'success';",
                                (task_id,),
                            ).fetchone()
                    except Exception:
                        existing_yt_pub = None

                    if existing_yt_pub:
                        logger.info(f"[CROSS_POST] YouTube já publicado com sucesso para task {task_id}. Reutilizando evento local.")
                        yt_post_id = existing_yt_pub["external_id"]
                        yt_url = existing_yt_pub["external_url"]
                        yt_req = existing_yt_pub["provider_request_id"]
                        sub_results["youtube"] = {
                            "success": True,
                            "post_id": yt_post_id,
                            "url": yt_url,
                            "request_id": yt_req,
                        }
                        recorded_platforms.add("youtube")
                        if not first_req_id:
                            first_req_id = yt_req
                        if not first_ext_id:
                            first_ext_id = yt_post_id
                        if not first_ext_url:
                            first_ext_url = yt_url
                    else:
                        yt_chan = channel_id
                        if not yt_chan or yt_chan == "channel-default-tiktok":
                            yt_ch_list = profile_manager.resolve_task_channels(task_id, platforms=["youtube"], db_path=db_path)
                            yt_chan = yt_ch_list[0]["id"] if yt_ch_list else "channel-default-youtube"

                        yt_res = youtube_publisher.publish_youtube_video(
                            video_path=video_path,
                            title=metadata.get("title", video_subject),
                            caption=post_title,
                            task_id=task_id,
                            channel_id=yt_chan,
                            profile_id=profile_id,
                            privacy_status=youtube_privacy_status,
                            made_for_kids=youtube_made_for_kids,
                            tags=metadata.get("hashtags", []),
                            external_profile_name=external_profile_name,
                            db_path=db_path,
                        )
                        yt_success = bool(yt_res.get("success"))
                        yt_post_id = yt_res.get("external_id")
                        yt_url = yt_res.get("external_url")
                        yt_req = yt_res.get("request_id")
                        yt_priv = yt_res.get("privacy_status") or youtube_privacy_status

                        if yt_success:
                            sub_results["youtube"] = {
                                "success": True,
                                "post_id": yt_post_id,
                                "url": yt_url,
                                "request_id": yt_req,
                            }
                            if not first_req_id:
                                first_req_id = yt_req
                            if not first_ext_id:
                                first_ext_id = yt_post_id
                            if not first_ext_url:
                                first_ext_url = yt_url

                            # Grava publication_event somente em sucesso confirmado
                            try:
                                from app.services import scheduler
                                scheduler.record_publication_event(
                                    task_id=task_id,
                                    platform="youtube",
                                    status="success",
                                    external_id=str(yt_post_id) if yt_post_id else None,
                                    provider_request_id=str(yt_req) if yt_req else None,
                                    channel_id=yt_chan,
                                    profile_id=profile_id,
                                    external_url=str(yt_url) if yt_url else None,
                                    privacy_status=yt_priv,
                                    db_path=db_path,
                                )
                                recorded_platforms.add("youtube")
                            except Exception as ev_err:
                                logger.warning(f"failed to record youtube publication event: {ev_err}")
                        else:
                            sub_results["youtube"] = {
                                "success": False,
                                "error": yt_res.get("error") or "YouTube publication failed",
                            }
                            err_messages.append(f"YouTube: {yt_res.get('error') or 'failed'}")

                # 2. Execução TikTok (se solicitado)
                if "tiktok" in norm_set:
                    # Idempotência preventiva local: verificar se já publicado com sucesso
                    existing_tt_pub = None
                    try:
                        from app.services import scheduler
                        with scheduler.get_connection(db_path) as conn:
                            existing_tt_pub = conn.execute(
                                "SELECT external_id, external_url, provider_request_id, privacy_status FROM publication_events WHERE task_id = ? AND platform = 'tiktok' AND status = 'success';",
                                (task_id,),
                            ).fetchone()
                    except Exception:
                        existing_tt_pub = None

                    if existing_tt_pub:
                        logger.info(f"[CROSS_POST] TikTok já publicado com sucesso para task {task_id}. Reutilizando evento local.")
                        tt_post_id = existing_tt_pub["external_id"]
                        tt_url = existing_tt_pub["external_url"]
                        tt_req = existing_tt_pub["provider_request_id"]
                        sub_results["tiktok"] = {
                            "success": True,
                            "post_id": tt_post_id,
                            "url": tt_url,
                            "request_id": tt_req,
                        }
                        recorded_platforms.add("tiktok")
                        if not first_req_id:
                            first_req_id = tt_req
                        if not first_ext_id:
                            first_ext_id = tt_post_id
                        if not first_ext_url:
                            first_ext_url = tt_url
                    else:
                        effective_pid = profile_id or profile_manager.get_task_profile_id(task_id, db_path=db_path)
                        tt_ch_list = profile_manager.resolve_task_channels(task_id, platforms=["tiktok"], db_path=db_path)
                        if not tt_ch_list and (not effective_pid or effective_pid == profile_manager.DEFAULT_PROFILE_ID):
                            profile_manager.ensure_default_profile(db_path=db_path)
                            tt_ch_list = profile_manager.resolve_task_channels(task_id, platforms=["tiktok"], db_path=db_path)

                        if not tt_ch_list:
                            err_msg = f"Perfil '{effective_pid}' não possui canal TikTok habilitado nesta fase."
                            sub_results["tiktok"] = {
                                "success": False,
                                "error": err_msg,
                                "error_code": "TIKTOK_CHANNEL_NOT_AVAILABLE",
                            }
                            err_messages.append(f"TikTok: {err_msg}")
                        else:
                            tt_chan = tt_ch_list[0]["id"]
                            tt_client = post_for_me.get_client_for_channel(
                                channel_id=tt_chan,
                                platform="tiktok",
                                profile_id=effective_pid,
                                db_path=db_path,
                            )
                            tt_res = tt_client.publish_tiktok_video(
                                video_path=video_path,
                                caption=post_title,
                                task_id=task_id,
                                channel_id=tt_chan,
                                title=metadata.get("title", video_subject),
                                privacy_status="public",
                                contains_synthetic_media=True,
                                profile_id=effective_pid,
                            )
                            tt_success = bool(tt_res.get("success"))
                            tt_post_id = tt_res.get("external_id")
                            tt_url = tt_res.get("external_url")
                            tt_req = tt_res.get("request_id")
                            tt_priv = tt_res.get("privacy_status") or "public"

                            if tt_success:
                                sub_results["tiktok"] = {
                                    "success": True,
                                    "post_id": tt_post_id,
                                    "url": tt_url,
                                    "request_id": tt_req,
                                }
                                if not first_req_id:
                                    first_req_id = tt_req
                                if not first_ext_id:
                                    first_ext_id = tt_post_id
                                if not first_ext_url:
                                    first_ext_url = tt_url

                                # Grava publication_event somente em sucesso confirmado
                                try:
                                    from app.services import scheduler
                                    scheduler.record_publication_event(
                                        task_id=task_id,
                                        platform="tiktok",
                                        status="success",
                                        external_id=str(tt_post_id) if tt_post_id else None,
                                        provider_request_id=str(tt_req) if tt_req else None,
                                        channel_id=tt_chan,
                                        profile_id=effective_pid,
                                        external_url=str(tt_url) if tt_url else None,
                                        privacy_status=tt_priv,
                                        db_path=db_path,
                                    )
                                    recorded_platforms.add("tiktok")
                                except Exception as ev_err:
                                    logger.warning(f"failed to record tiktok publication event: {ev_err}")
                            else:
                                sub_results["tiktok"] = {
                                    "success": False,
                                    "error": tt_res.get("error") or "TikTok publication failed",
                                    "error_code": tt_res.get("error_code"),
                                }
                                err_messages.append(f"TikTok: {tt_res.get('error') or 'failed'}")

                overall_success = len(err_messages) == 0 and len(sub_results) == len(norm_set)
                result = {
                    "success": overall_success,
                    "request_id": first_req_id,
                    "external_id": first_ext_id,
                    "external_url": first_ext_url,
                    "results": sub_results,
                    "error": "; ".join(err_messages) if err_messages else None,
                }
            else:
                from app.services import publishing_idempotency
                pending_platforms = []
                for p in platforms:
                    is_safe, _ = publishing_idempotency.jit_provider_idempotency_guard(task_id, p, db_path=db_path)
                    if is_safe:
                        pending_platforms.append(p)
                    else:
                        logger.info(f"[CROSS_POST] Plataforma '{p}' já publicada com sucesso para task {task_id}. Ignorando no Upload-Post.")

                if not pending_platforms:
                    logger.info(f"[CROSS_POST] Todas as plataformas {platforms} já publicadas para {task_id}. Ignorando chamada ao Upload-Post.")
                    result = {"success": True, "results": {}, "skipped": True}
                else:
                    result = upload_post.cross_post_video(
                        video_path=video_path,
                        title=post_title,
                        platforms=pending_platforms,
                        youtube_extra=youtube_extra,
                        external_profile_name=external_profile_name,
                    )
            if not isinstance(result, dict):
                result = {
                    "success": False,
                    "error": "Upload-Post returned an invalid response",
                }
            results.append(result)

        failures = [result for result in results if not result.get("success")]
        if failures:
            error_messages = [
                str(
                    result.get("error")
                    or result.get("message")
                    or "unknown upload error"
                )
                for result in failures
            ]
            cross_post_state = const.CROSS_POST_STATE_FAILED
            cross_post_error = "; ".join(error_messages)
            logger.warning(
                f"cross-post completed with failures, task_id: {task_id}, "
                f"failed: {len(failures)}, total: {len(results)}"
            )
        else:
            try:
                from app.services import scheduler
                first_res = results[0] if results and isinstance(results[0], dict) else {}
                req_id = first_res.get("request_id")
                sub_results = first_res.get("results", {}) if isinstance(first_res.get("results"), dict) else {}
                for p in platforms:
                    p_clean = (p or "").lower().strip()
                    if p_clean in recorded_platforms:
                        continue
                    p_info = sub_results.get(p_clean, {}) if isinstance(sub_results.get(p_clean), dict) else {}
                    p_post_id = p_info.get("post_id") or first_res.get("external_id") or req_id
                    p_url = p_info.get("url") or first_res.get("external_url")
                    scheduler.record_publication_event(
                        task_id,
                        p,
                        status="success",
                        external_id=str(p_post_id) if p_post_id else None,
                        provider_request_id=str(req_id) if req_id else None,
                        channel_id=channel_id,
                        profile_id=profile_id,
                        external_url=str(p_url) if p_url else None,
                        privacy_status=youtube_privacy_status if p_clean == "youtube" else None,
                        db_path=db_path,
                    )
            except Exception as e:
                logger.warning(f"failed to record publication event in scheduler: {e}")

            if are_all_task_platforms_published(task_id, list(platforms), db_path=db_path):
                cross_post_state = const.CROSS_POST_STATE_COMPLETE
            else:
                cross_post_state = getattr(const, "CROSS_POST_STATE_PARTIAL", "partial")
            cross_post_error = None
            logger.success(
                f"cross-post completed, task_id: {task_id}, videos: {len(results)}, state: {cross_post_state}"
            )

        state_updated = _patch_cross_post_state(
            task_id,
            cross_post_state=cross_post_state,
            cross_post_results=results,
            cross_post_error=cross_post_error,
            cross_post_owner=None,
        )
        if state_updated is False:
            logger.warning(f"discard cross-post result for missing task: {task_id}")
        elif state_updated is None:
            # 上传已经结束但结果没有持久化时，不能继续保留 processing。
            # 失败状态写入会再次经过有限重试，至少让调用方得到明确终态。
            _record_cross_post_failure(
                task_id,
                RuntimeError("failed to persist final cross-post result"),
                results,
            )
    except Exception as exc:
        # 发布失败只影响发布状态，不能反向覆盖已经完成的视频任务。
        # 异常原文写入任务状态，API 调用方无需访问服务端日志也能定位问题。
        logger.exception(f"cross-post failed, task_id: {task_id}, error: {exc}")
        _record_cross_post_failure(task_id, exc, results)


def _run_cross_post_with_slot(*args) -> None:
    """执行发布任务，并确保成功、失败或异常时都会归还队列容量。"""
    try:
        _run_cross_post(*args)
    except Exception as exc:
        # _run_cross_post 已处理预期异常；这里是最后一道保护，避免未来新增
        # 逻辑抛出的异常只保存在无人读取的 Future 中。
        task_id = str(args[0]) if args else "unknown"
        logger.exception(f"cross-post worker crashed, task_id: {task_id}, error: {exc}")
        if args:
            _record_cross_post_failure(task_id, exc)
    finally:
        _cross_post_slots.release()


def _finalize_cross_post_future(task_id: str, future: Future) -> None:
    """清理 Future 注册，并确保取消、异常和状态写入失败都能收敛。"""
    _unregister_cross_post_future(task_id, future)

    try:
        error = future.exception()
    except CancelledError:
        logger.warning(f"cross-post future was cancelled, task_id: {task_id}")
        # Future 在开始执行前被取消时，worker 的 finally 不会运行，因此需要
        # 在回调中归还队列容量，并把持久化状态改为失败。
        _cross_post_slots.release()
        _record_cross_post_failure(
            task_id,
            RuntimeError("cross-post job was cancelled before execution"),
        )
        return
    except Exception as exc:
        logger.exception(
            f"failed to inspect cross-post future, task_id: {task_id}, error: {exc}"
        )
        _ensure_cross_post_terminal_state(task_id)
        return

    if error is not None:
        logger.error(
            f"cross-post future failed, task_id: {task_id}, "
            f"error: {type(error).__name__}: {error}"
        )

    _ensure_cross_post_terminal_state(task_id)


def _schedule_cross_post(
    task_id: str,
    video_paths: list[str],
    params: VideoParams | dict | None,
    video_script: str,
    platforms: list[str],
    youtube_privacy_status: str,
    youtube_made_for_kids: bool = False,
    channel_id: str | None = None,
    external_profile_name: str | None = None,
    profile_id: str | None = None,
    db_path: str | None = None,
) -> str | None:
    """提交后台发布任务；成功返回 None，调度失败返回可查询的错误原因。"""
    if not _cross_post_slots.acquire(blocking=False):
        error = "cross-post queue is full; publishing was skipped"
        logger.warning(
            f"skip cross-post because queue is full, task_id: {task_id}, "
            f"capacity: {_cross_post_max_pending_tasks}"
        )
        _patch_cross_post_state(
            task_id,
            cross_post_state=const.CROSS_POST_STATE_FAILED,
            cross_post_error=error,
            cross_post_owner=None,
        )
        return error

    try:
        video_subject = (
            getattr(params, "video_subject", None)
            or (params.get("video_subject") if isinstance(params, dict) else "")
            or ""
        )
        video_language = (
            getattr(params, "video_language", None)
            or (params.get("video_language") if isinstance(params, dict) else "")
            or ""
        )
        future = _cross_post_executor.submit(
            _run_cross_post_with_slot,
            task_id,
            tuple(video_paths),
            video_subject,
            video_script,
            video_language,
            tuple(platforms),
            youtube_privacy_status,
            youtube_made_for_kids,
            channel_id,
            external_profile_name,
            profile_id,
            db_path,
        )
        _register_cross_post_future(task_id, future)
        future.add_done_callback(partial(_finalize_cross_post_future, task_id))
    except RuntimeError as exc:
        _unregister_cross_post_future(task_id)
        _cross_post_slots.release()
        logger.exception(
            f"failed to schedule cross-post, task_id: {task_id}, error: {exc}"
        )
        _patch_cross_post_state(
            task_id,
            cross_post_state=const.CROSS_POST_STATE_FAILED,
            cross_post_error=f"failed to schedule cross-post: {exc}",
            cross_post_owner=None,
        )
        return f"failed to schedule cross-post: {exc}"

    return None


def publish_task(
    task_id: str,
    platforms: list[str] | None = None,
    channel_id: str | None = None,
    synchronous: bool = False,
    db_path: str | None = None,
    youtube_privacy_status: str | None = None,
) -> tuple[bool, str]:
    """
    Manually or automatically publish an existing completed task's final video to configured platforms via Upload-Post.
    Respeita o perfil imutável da task e os canais vinculados ao perfil correspondente.

    Args:
        task_id: The ID of the task to publish.
        platforms: Optional list of target platforms (e.g. ["tiktok"]).
                   If None, uses upload_post_service.platforms or resolved channel platform.
        channel_id: Optional specific publishing channel ID to use.
        synchronous: If True, executes publishing synchronously in caller thread.
                     If False, schedules publishing asynchronously in background.
        db_path: Optional custom SQLite DB path (useful for testing and execution engine isolation).

    Returns (True, "") on successful scheduling/execution, or (False, error_message) on failure.
    """
    from app.services import operator_console, profile_manager, youtube_publisher
    try:
        operator_console.require_primary_instance(db_path=db_path)
    except PermissionError as exc:
        return False, str(exc)

    if operator_console.is_factory_paused(db_path=db_path):
        return False, "Factory is paused: publishing blocked"

    from app.services import scheduler
    is_held, hold_reason = scheduler.is_task_held_for_safety_review(task_id, db_path=db_path)
    if is_held:
        operator_console.log_operational_event(
            component="task",
            severity="WARNING",
            event_type="HELD_SAFETY_REVIEW_MANUAL_PUBLISH_BLOCK",
            task_id=task_id,
            message=f"Publicação manual bloqueada: task '{task_id}' retida para revisão de segurança ({hold_reason}).",
            metadata={"hold_reason": hold_reason},
            db_path=db_path,
        )
        return False, f"Cannot publish: task '{task_id}' is held for safety review ({hold_reason})"

    yt_provider = youtube_publisher.get_youtube_publish_provider(db_path=db_path)
    req_platforms_check = [p.lower().strip() for p in platforms if p and p.strip()] if platforms is not None else None

    from app.services import post_for_me
    check_set = set(req_platforms_check) if req_platforms_check is not None else set()
    needs_upload_post = False

    if check_set:
        if "youtube" in check_set:
            if yt_provider == youtube_publisher.PROVIDER_POST_FOR_ME:
                c_yt = post_for_me.get_client_for_channel(channel_id=channel_id, platform="youtube", db_path=db_path)
                if not c_yt.is_configured():
                    return False, f"Post for Me is not configured (missing API Key for project '{c_yt.project_id}')"
            else:
                needs_upload_post = True
        if "tiktok" in check_set:
            c_tt = post_for_me.get_client_for_channel(channel_id=channel_id, platform="tiktok", db_path=db_path)
            if not c_tt.is_configured():
                return False, f"Post for Me is not configured (missing API Key for project '{c_tt.project_id}')"
        other_platforms = check_set - {"youtube", "tiktok"}
        if other_platforms:
            needs_upload_post = True
    else:
        needs_upload_post = True

    if needs_upload_post:
        if not upload_post.upload_post_service.enabled:
            return False, "Upload-Post integration is disabled in settings"
        if not upload_post.upload_post_service.is_configured():
            return False, "Upload-Post is not fully configured (missing API Key or username)"

    # 1. Resolução do perfil da task (imutável)
    task_profile_id = profile_manager.get_task_profile_id(task_id, db_path=db_path)
    prof = profile_manager.get_profile(task_profile_id, db_path=db_path)
    if prof and not prof.get("is_active"):
        operator_console.log_operational_event(
            component="task",
            severity="WARNING",
            event_type="PROFILE_DISABLED_BLOCK",
            task_id=task_id,
            message=f"Publicação bloqueada: perfil '{task_profile_id}' está desativado.",
            metadata={"profile_id": task_profile_id},
            db_path=db_path,
        )
        return False, f"Cannot publish: profile '{task_profile_id}' is disabled"

    # 2. Resolução do canal de publicação
    resolved_channel_id = channel_id
    external_profile_name = None

    if resolved_channel_id:
        ch = profile_manager.get_channel(resolved_channel_id, db_path=db_path)
        if not ch:
            return False, f"Channel '{resolved_channel_id}' not found"
        if ch.get("profile_id") != task_profile_id:
            return False, f"Channel '{resolved_channel_id}' does not belong to profile '{task_profile_id}'"
        if not ch.get("is_enabled"):
            operator_console.log_operational_event(
                component="task",
                severity="WARNING",
                event_type="CHANNEL_DISABLED_BLOCK",
                task_id=task_id,
                message=f"Publicação bloqueada: canal '{resolved_channel_id}' está desabilitado.",
                metadata={"channel_id": resolved_channel_id, "profile_id": task_profile_id},
                db_path=db_path,
            )
            return False, f"Cannot publish: channel '{resolved_channel_id}' is disabled"

        ch_plat = ch.get("platform", "").lower().strip()
        if platforms:
            req_plats = [p.lower().strip() for p in platforms if p and p.strip()]
            if ch_plat not in req_plats:
                return False, f"Channel '{resolved_channel_id}' is for platform '{ch_plat}', which does not match requested platforms {req_plats}"
        target_platforms = [ch_plat]
        external_profile_name = ch.get("external_profile_name")
    else:
        req_plats = [p.lower().strip() for p in platforms if p and p.strip()] if platforms is not None else list(upload_post.upload_post_service.platforms)
        if not req_plats:
            return False, "No target platforms selected for publishing"
        if "tiktok" in req_plats:
            tt_channels = profile_manager.resolve_task_channels(task_id, platforms=["tiktok"], db_path=db_path)
            if not tt_channels and (not task_profile_id or task_profile_id == profile_manager.DEFAULT_PROFILE_ID):
                profile_manager.ensure_default_profile(db_path=db_path)
                tt_channels = profile_manager.resolve_task_channels(task_id, platforms=["tiktok"], db_path=db_path)
            if not tt_channels:
                return False, f"Profile '{task_profile_id}' has no enabled TikTok channel"
        enabled_channels = profile_manager.resolve_task_channels(task_id, platforms=req_plats, db_path=db_path)
        all_channels = profile_manager.list_channels(profile_id=task_profile_id, db_path=db_path)

        if not enabled_channels:
            has_disabled_for_plat = False
            if all_channels:
                for c in all_channels:
                    if c.get("platform", "").lower().strip() in req_plats:
                        has_disabled_for_plat = True
                        break
            if has_disabled_for_plat:
                operator_console.log_operational_event(
                    component="task",
                    severity="WARNING",
                    event_type="CHANNEL_DISABLED_BLOCK",
                    task_id=task_id,
                    message=f"Todos os canais para as plataformas {req_plats} no perfil '{task_profile_id}' estão desabilitados.",
                    metadata={"profile_id": task_profile_id, "platforms": req_plats},
                    db_path=db_path,
                )
                return False, f"All channels for profile '{task_profile_id}' on platforms {req_plats} are disabled"

            # Fallback legado seguro (sem canais configurados no perfil)
            operator_console.log_operational_event(
                component="task",
                severity="INFO",
                event_type="CHANNEL_RESOLUTION_FALLBACK",
                task_id=task_id,
                message=f"Nenhum canal customizado configurado para o perfil '{task_profile_id}'. Usando fallback legado.",
                metadata={"profile_id": task_profile_id, "platforms": req_plats},
                db_path=db_path,
            )
            target_platforms = req_plats
            resolved_channel_id = None
            external_profile_name = None
        else:
            # Proteção contra ambiguidade: múltiplos canais para a mesma plataforma
            by_plat: dict[str, list[dict]] = {}
            for c in enabled_channels:
                by_plat.setdefault(c.get("platform", "").lower().strip(), []).append(c)
            for plat, ch_list in by_plat.items():
                if len(ch_list) > 1:
                    return False, f"Multiple active channels found for platform '{plat}' in profile '{task_profile_id}'. Explicit channel_id required to avoid ambiguity."

            if len(enabled_channels) == 1:
                resolved_channel_id = enabled_channels[0]["channel_id"]
                external_profile_name = enabled_channels[0].get("external_profile_name")
                target_platforms = [enabled_channels[0]["platform"].lower().strip()]
            else:
                channel_plats = {c["platform"].lower().strip() for c in enabled_channels}
                target_platforms = [p for p in req_plats if p in channel_plats] or [c["platform"].lower().strip() for c in enabled_channels]
                resolved_channel_id = None
                external_profile_name = None

    if not target_platforms:
        return False, "No target platforms selected for publishing"

    # 3. Idempotência preventiva
    from app.services import scheduler
    with scheduler.get_connection(db_path) as conn:
        all_published = True
        for p in target_platforms:
            if resolved_channel_id:
                pub_row = conn.execute(
                    "SELECT id FROM publication_events WHERE task_id = ? AND platform = ? AND (channel_id = ? OR channel_id IS NULL OR channel_id = '') AND status = 'success';",
                    (task_id, p, resolved_channel_id),
                ).fetchone()
            else:
                pub_row = conn.execute(
                    "SELECT id FROM publication_events WHERE task_id = ? AND platform = ? AND status = 'success';",
                    (task_id, p),
                ).fetchone()
            if not pub_row:
                all_published = False
            elif len(target_platforms) == 1:
                return False, f"Task '{task_id}' already published on platform '{p}'"
        if all_published and target_platforms:
            return False, f"Task '{task_id}' already published on all requested platforms"

    task = sm.state.get_task(task_id) or {}
    task_path = os.path.join(utils.task_dir(), task_id)
    if not os.path.isdir(task_path):
        return False, f"Task directory not found: {task_id}"

    if is_task_busy(task):
        return False, "Task is currently processing or already publishing"

    task_state = task.get("state")
    if task_state == const.TASK_STATE_FAILED:
        return False, "Cannot publish a failed task"

    video_paths = [v for v in (task.get("videos") or []) if os.path.isfile(v)]
    if not video_paths:
        final_videos = []
        try:
            for file_name in os.listdir(task_path):
                match = _FINAL_VIDEO_PATTERN.fullmatch(file_name)
                if match:
                    final_videos.append(
                        (int(match.group("index")), os.path.join(task_path, file_name))
                    )
        except OSError:
            pass
        if final_videos:
            final_videos.sort(key=lambda item: item[0])
            video_paths = [path for _, path in final_videos]

    if not video_paths:
        return False, "No final video file found for this task"

    script_data = {}
    script_file = os.path.join(task_path, "script.json")
    if os.path.isfile(script_file):
        try:
            with open(script_file, "r", encoding="utf-8") as f:
                script_data = json.load(f)
        except Exception as e:
            logger.warning(f"failed to read script data for task {task_id}: {e}")

    params_data = (
        script_data.get("params", {}) if isinstance(script_data, dict) else {}
    )
    video_script = (
        (script_data.get("script") if isinstance(script_data, dict) else "")
        or task.get("script", "")
        or ""
    )
    subject = (
        (params_data.get("video_subject") if isinstance(params_data, dict) else "")
        or task.get("video_subject")
        or task.get("subject")
        or task_id
    )

    if not synchronous:
        sm.state.update_task(
            task_id,
            state=const.TASK_STATE_COMPLETE,
            progress=100,
            video_subject=subject,
            videos=video_paths,
            script=video_script,
            cross_post_state=const.CROSS_POST_STATE_PENDING,
            cross_post_results=None,
            cross_post_error=None,
            cross_post_owner=_cross_post_process_owner,
        )

        effective_youtube_privacy = (
            youtube_privacy_status
            or upload_post.upload_post_service.youtube_privacy_status
        )

        scheduling_error = _schedule_cross_post(
            task_id=task_id,
            video_paths=video_paths,
            params=params_data,
            video_script=video_script,
            platforms=target_platforms,
            youtube_privacy_status=effective_youtube_privacy,
            youtube_made_for_kids=upload_post.upload_post_service.youtube_made_for_kids,
            channel_id=resolved_channel_id,
            external_profile_name=external_profile_name,
            profile_id=task_profile_id,
            db_path=db_path,
        )
        if scheduling_error:
            return False, scheduling_error

        return True, ""

    # Synchronous execution
    try:
        sm.state.update_task(
            task_id,
            state=const.TASK_STATE_COMPLETE,
            progress=100,
            cross_post_state=const.CROSS_POST_STATE_PROCESSING,
            cross_post_error=None,
            cross_post_owner=_cross_post_process_owner,
        )
        youtube_extra = None
        post_title = subject or "Check out this video! #shorts #viral"
        has_youtube = any(p.startswith("youtube") for p in target_platforms)
        social_platform = "youtube_shorts"
        if not has_youtube and target_platforms:
            first = (target_platforms[0] or "").strip().lower()
            social_platform = _CROSS_POST_SOCIAL_PLATFORMS.get(first, first)

        video_lang = (
            getattr(params_data, "video_language", None)
            or (params_data.get("video_language") if isinstance(params_data, dict) else "")
            or ""
        )
        is_short_growth = bool(
            getattr(params_data, "short_growth_mode", False)
            if not isinstance(params_data, dict)
            else params_data.get("short_growth_mode", False)
        )
        growth_outliers_file = (
            getattr(params_data, "outliers_file", None)
            if not isinstance(params_data, dict)
            else params_data.get("outliers_file")
        )
        meta_kwargs = dict(
            video_subject=subject,
            video_script=video_script,
            language=video_lang or "",
            platform=social_platform,
        )
        if is_short_growth:
            meta_kwargs["short_growth_mode"] = True
            meta_kwargs["outliers_file"] = growth_outliers_file
            meta_kwargs["profile_id"] = task_profile_id
        metadata = llm.generate_social_metadata(**meta_kwargs)
        if has_youtube:
            effective_youtube_privacy = (
                youtube_privacy_status
                or upload_post.upload_post_service.youtube_privacy_status
            )
            youtube_extra = {
                "youtube_title": metadata.get("title", subject),
                "youtube_description": metadata.get("caption", ""),
                "tags": metadata.get("hashtags", []),
                "privacyStatus": effective_youtube_privacy,
                "selfDeclaredMadeForKids": upload_post.upload_post_service.youtube_made_for_kids,
                "containsSyntheticMedia": True,
            }
        post_title = (
            metadata.get("caption")
            or metadata.get("title")
            or subject
            or "Check out this video! #shorts #viral"
        )

        norm_targets = [p.lower().strip() for p in target_platforms if p and p.strip()]
        norm_target_set = set(norm_targets)
        is_pfm_sync = norm_target_set.issubset({"youtube", "tiktok"}) and (
            ("youtube" not in norm_target_set or yt_provider == youtube_publisher.PROVIDER_POST_FOR_ME)
        )

        results = []
        recorded_platforms = set()
        for video_path in video_paths:
            if is_pfm_sync:
                sub_results = {}
                err_messages = []
                first_req_id = None
                first_ext_id = None
                first_ext_url = None

                # 1. Execução YouTube (se solicitado)
                if "youtube" in norm_target_set:
                    yt_chan = resolved_channel_id
                    if not yt_chan or yt_chan == "channel-default-tiktok":
                        yt_ch_list = profile_manager.resolve_task_channels(task_id, platforms=["youtube"], db_path=db_path)
                        yt_chan = yt_ch_list[0]["id"] if yt_ch_list else "channel-default-youtube"

                    existing_yt_pub = None
                    try:
                        from app.services import scheduler
                        with scheduler.get_connection(db_path) as conn:
                            existing_yt_pub = conn.execute(
                                "SELECT external_id, external_url, provider_request_id, privacy_status FROM publication_events "
                                "WHERE task_id = ? AND platform = 'youtube' AND (channel_id = ? OR channel_id IS NULL OR channel_id = '') AND status = 'success';",
                                (task_id, yt_chan),
                            ).fetchone()
                    except Exception:
                        existing_yt_pub = None

                    if existing_yt_pub:
                        logger.info(f"[PUBLISH_TASK] YouTube já publicado com sucesso para task {task_id} (channel={yt_chan}). Reutilizando evento local.")
                        yt_post_id = existing_yt_pub["external_id"]
                        yt_url = existing_yt_pub["external_url"]
                        yt_req = existing_yt_pub["provider_request_id"]
                        sub_results["youtube"] = {
                            "success": True,
                            "post_id": yt_post_id,
                            "url": yt_url,
                            "request_id": yt_req,
                        }
                        recorded_platforms.add("youtube")
                        if not first_req_id:
                            first_req_id = yt_req
                        if not first_ext_id:
                            first_ext_id = yt_post_id
                        if not first_ext_url:
                            first_ext_url = yt_url
                    else:

                        yt_pub_kwargs = dict(
                            video_path=video_path,
                            title=metadata.get("title", subject),
                            caption=metadata.get("caption", post_title),
                            task_id=task_id,
                            channel_id=yt_chan,
                            profile_id=task_profile_id,
                            privacy_status=effective_youtube_privacy,
                            made_for_kids=upload_post.upload_post_service.youtube_made_for_kids,
                            tags=metadata.get("hashtags", []),
                            external_profile_name=external_profile_name,
                            db_path=db_path,
                        )
                        if is_short_growth:
                            yt_pub_kwargs["default_language"] = (video_lang or "pt-BR").strip() or "pt-BR"
                            yt_pub_kwargs["category_id"] = "27"
                        yt_res = youtube_publisher.publish_youtube_video(**yt_pub_kwargs)
                        yt_success = bool(yt_res.get("success"))
                        yt_post_id = yt_res.get("external_id")
                        yt_url = yt_res.get("external_url")
                        yt_req = yt_res.get("request_id")
                        yt_priv = yt_res.get("privacy_status") or effective_youtube_privacy

                        if yt_success:
                            sub_results["youtube"] = {
                                "success": True,
                                "post_id": yt_post_id,
                                "url": yt_url,
                                "request_id": yt_req,
                            }
                            if not first_req_id:
                                first_req_id = yt_req
                            if not first_ext_id:
                                first_ext_id = yt_post_id
                            if not first_ext_url:
                                first_ext_url = yt_url

                            try:
                                scheduler.record_publication_event(
                                    task_id=task_id,
                                    platform="youtube",
                                    status="success",
                                    external_id=str(yt_post_id) if yt_post_id else None,
                                    provider_request_id=str(yt_req) if yt_req else None,
                                    channel_id=yt_chan,
                                    profile_id=task_profile_id,
                                    external_url=str(yt_url) if yt_url else None,
                                    privacy_status=yt_priv,
                                    db_path=db_path,
                                )
                                recorded_platforms.add("youtube")
                            except Exception as ev_err:
                                logger.warning(f"failed to record youtube publication event: {ev_err}")
                        else:
                            sub_results["youtube"] = {
                                "success": False,
                                "error": yt_res.get("error") or "YouTube publication failed",
                            }
                            err_messages.append(f"YouTube: {yt_res.get('error') or 'failed'}")

                # 2. Execução TikTok (se solicitado)
                if "tiktok" in norm_target_set:
                    tt_chan = resolved_channel_id
                    if not tt_chan or tt_chan == "channel-default-youtube":
                        tt_ch_list = profile_manager.resolve_task_channels(task_id, platforms=["tiktok"], db_path=db_path)
                        tt_chan = tt_ch_list[0]["id"] if tt_ch_list else None

                    existing_tt_pub = None
                    try:
                        from app.services import scheduler
                        with scheduler.get_connection(db_path) as conn:
                            if tt_chan:
                                existing_tt_pub = conn.execute(
                                    "SELECT external_id, external_url, provider_request_id, privacy_status FROM publication_events "
                                    "WHERE task_id = ? AND platform = 'tiktok' AND (channel_id = ? OR channel_id IS NULL OR channel_id = '') AND status = 'success';",
                                    (task_id, tt_chan),
                                ).fetchone()
                            else:
                                existing_tt_pub = conn.execute(
                                    "SELECT external_id, external_url, provider_request_id, privacy_status FROM publication_events "
                                    "WHERE task_id = ? AND platform = 'tiktok' AND status = 'success';",
                                    (task_id,),
                                ).fetchone()
                    except Exception:
                        existing_tt_pub = None

                    if existing_tt_pub:
                        logger.info(f"[PUBLISH_TASK] TikTok já publicado com sucesso para task {task_id} (channel={tt_chan}). Reutilizando evento local.")
                        tt_post_id = existing_tt_pub["external_id"]
                        tt_url = existing_tt_pub["external_url"]
                        tt_req = existing_tt_pub["provider_request_id"]
                        sub_results["tiktok"] = {
                            "success": True,
                            "post_id": tt_post_id,
                            "url": tt_url,
                            "request_id": tt_req,
                        }
                        recorded_platforms.add("tiktok")
                        if not first_req_id:
                            first_req_id = tt_req
                        if not first_ext_id:
                            first_ext_id = tt_post_id
                        if not first_ext_url:
                            first_ext_url = tt_url
                    else:

                        if not tt_chan:
                            err_msg = f"Perfil '{task_profile_id}' não possui canal TikTok habilitado nesta fase."
                            sub_results["tiktok"] = {
                                "success": False,
                                "error": err_msg,
                                "error_code": "TIKTOK_CHANNEL_NOT_AVAILABLE",
                            }
                            err_messages.append(f"TikTok: {err_msg}")
                        else:
                            tt_client = post_for_me.get_client_for_channel(
                                channel_id=tt_chan,
                                platform="tiktok",
                                profile_id=task_profile_id,
                                db_path=db_path,
                            )
                            tt_res = tt_client.publish_tiktok_video(
                                video_path=video_path,
                                caption=metadata.get("caption", post_title),
                                task_id=task_id,
                                channel_id=tt_chan,
                                title=metadata.get("title", subject),
                                privacy_status="public",
                                contains_synthetic_media=True,
                                profile_id=task_profile_id,
                            )
                            tt_success = bool(tt_res.get("success"))
                            tt_post_id = tt_res.get("external_id")
                            tt_url = tt_res.get("external_url")
                            tt_req = tt_res.get("request_id")
                            tt_priv = tt_res.get("privacy_status") or "public"

                            if tt_success:
                                sub_results["tiktok"] = {
                                    "success": True,
                                    "post_id": tt_post_id,
                                    "url": tt_url,
                                    "request_id": tt_req,
                                }
                                if not first_req_id:
                                    first_req_id = tt_req
                                if not first_ext_id:
                                    first_ext_id = tt_post_id
                                if not first_ext_url:
                                    first_ext_url = tt_url

                                try:
                                    scheduler.record_publication_event(
                                        task_id=task_id,
                                        platform="tiktok",
                                        status="success",
                                        external_id=str(tt_post_id) if tt_post_id else None,
                                        provider_request_id=str(tt_req) if tt_req else None,
                                        channel_id=tt_chan,
                                        profile_id=task_profile_id,
                                        external_url=str(tt_url) if tt_url else None,
                                        privacy_status=tt_priv,
                                        db_path=db_path,
                                    )
                                    recorded_platforms.add("tiktok")
                                except Exception as ev_err:
                                    logger.warning(f"failed to record tiktok publication event: {ev_err}")
                            else:
                                sub_results["tiktok"] = {
                                    "success": False,
                                    "error": tt_res.get("error") or "TikTok publication failed",
                                    "error_code": tt_res.get("error_code"),
                                }
                                err_messages.append(f"TikTok: {tt_res.get('error') or 'failed'}")

                overall_success = len(err_messages) == 0 and len(sub_results) == len(norm_target_set)
                res = {
                    "success": overall_success,
                    "request_id": first_req_id,
                    "external_id": first_ext_id,
                    "external_url": first_ext_url,
                    "results": sub_results,
                    "error": "; ".join(err_messages) if err_messages else None,
                }
            else:
                from app.services import publishing_idempotency
                pending_platforms = []
                for p in target_platforms:
                    is_safe, _ = publishing_idempotency.jit_provider_idempotency_guard(task_id, p, db_path=db_path)
                    if is_safe:
                        pending_platforms.append(p)
                    else:
                        logger.info(f"[PUBLISH_TASK] Plataforma '{p}' já publicada com sucesso para task {task_id}. Ignorando no Upload-Post.")

                if not pending_platforms:
                    logger.info(f"[PUBLISH_TASK] Todas as plataformas {target_platforms} já publicadas para {task_id}. Ignorando chamada ao Upload-Post.")
                    res = {"success": True, "results": {}, "skipped": True}
                else:
                    res = upload_post.cross_post_video(
                        video_path=video_path,
                        title=post_title,
                        platforms=pending_platforms,
                        youtube_extra=youtube_extra,
                        external_profile_name=external_profile_name,
                    )
            if not isinstance(res, dict):
                res = {"success": False, "error": "Publish provider returned an invalid response"}
            results.append(res)

        failures = [r for r in results if not r.get("success")]
        if failures:
            error_msgs = [str(r.get("error") or r.get("message") or "upload error") for r in failures]
            err_str = "; ".join(error_msgs)
            sm.state.update_task(
                task_id,
                state=const.TASK_STATE_COMPLETE,
                progress=100,
                cross_post_state=const.CROSS_POST_STATE_FAILED,
                cross_post_results=results,
                cross_post_error=err_str,
                cross_post_owner=None,
            )
            return False, err_str

        try:
            first_res = results[0] if results and isinstance(results[0], dict) else {}
            provider_req_id = first_res.get("request_id")
            sub_results = first_res.get("results", {}) if isinstance(first_res.get("results"), dict) else {}

            for p in target_platforms:
                p_clean = (p or "").lower().strip()
                if p_clean in recorded_platforms:
                    continue
                p_info = sub_results.get(p_clean, {})
                if not isinstance(p_info, dict):
                    p_info = {}
                platform_post_id = (
                    p_info.get("post_id")
                    or p_info.get("id")
                    or p_info.get("video_id")
                    or p_info.get("itemId")
                )
                platform_post_url = (
                    p_info.get("url")
                    or p_info.get("link")
                    or p_info.get("video_url")
                    or p_info.get("share_url")
                )
                scheduler.record_publication_event(
                    task_id=task_id,
                    platform=p,
                    status="success",
                    external_id=str(platform_post_id) if platform_post_id else None,
                    provider_request_id=str(provider_req_id) if provider_req_id else None,
                    channel_id=resolved_channel_id,
                    profile_id=task_profile_id,
                    external_url=str(platform_post_url) if platform_post_url else None,
                    privacy_status=effective_youtube_privacy if p_clean == "youtube" else None,
                    db_path=db_path,
                )
        except Exception as e:
            logger.warning(f"failed to record publication event in scheduler: {e}")

        if are_all_task_platforms_published(task_id, target_platforms, db_path=db_path):
            final_state = const.CROSS_POST_STATE_COMPLETE
        else:
            final_state = getattr(const, "CROSS_POST_STATE_PARTIAL", "partial")

        sm.state.update_task(
            task_id,
            state=const.TASK_STATE_COMPLETE,
            progress=100,
            cross_post_state=final_state,
            cross_post_results=results,
            cross_post_error=None,
            cross_post_owner=None,
        )
        return True, ""
    except Exception as exc:
        logger.exception(f"synchronous cross-post failed for task {task_id}: {exc}")
        sm.state.update_task(
            task_id,
            state=const.TASK_STATE_COMPLETE,
            progress=100,
            cross_post_state=const.CROSS_POST_STATE_FAILED,
            cross_post_error=str(exc),
            cross_post_owner=None,
        )
        return False, str(exc)


def _check_cancellation(task_id: str, checkpoint: str, progress: int = 0) -> dict | None:
    """Verifica se houve pedido de cancelamento seguro para a tarefa neste checkpoint."""
    try:
        from app.services import operator_console
        if operator_console.is_cancel_requested(task_id):
            logger.warning(f"[TASK][CANCEL] Tarefa {task_id} cancelada com sucesso no checkpoint '{checkpoint}'")
            sm.state.update_task(
                task_id,
                state=const.TASK_STATE_CANCELLED,
                progress=progress,
                cancelled=True,
                error=None,
            )
            operator_console.clear_task_cancel(task_id)
            operator_console.log_operational_event(
                component="task_manager",
                severity=operator_console.SEVERITY_INFO,
                event_type="task_cancelled",
                message=f"Tarefa cancelada com segurança no checkpoint '{checkpoint}'",
                task_id=task_id,
            )
            return {"task_id": task_id, "state": const.TASK_STATE_CANCELLED, "cancelled": True}
    except Exception as exc:
        logger.warning(f"Erro ao verificar cancelamento seguro para {task_id}: {exc}")
    return None



def _run_quiz_pipeline(
    task_id: str,
    params: VideoParams,
    stop_at: str = "video",
) -> dict:
    """Execução do pipeline do Quiz Engine homologado (Q0-R).
    
    Isola artefatos por task_id, invoca QuizContentGenerator, QuizAssetManager e
    QuizEngine em processo, aplica os Quality Gates (segurança, factual e mídia)
    e promove para READY_STOCK somente após aprovação integral.
    """
    logger.info(f"[QUIZ_PIPELINE][START] task_id={task_id} format={getattr(params, 'video_format', None)} structure={getattr(params, 'narrative_structure', None)}")
    video_format = getattr(params, "video_format", None) or const.DEFAULT_VIDEO_FORMAT
    narrative_structure = getattr(params, "narrative_structure", "") or ""
    is_paper_quiz = (video_format == const.VIDEO_FORMAT_QUIZ_PAPER or narrative_structure == const.STRUCTURE_QUIZ_PAPER)
    format_type = "factual" if ("factual" in narrative_structure or is_paper_quiz) else "subjective"
    is_short_growth_quiz = (not is_paper_quiz) and (format_type == "subjective") and bool(getattr(params, "short_growth_mode", False))
    growth_target_duration = getattr(params, "target_duration_seconds", None)
    growth_outliers_file = getattr(params, "outliers_file", None)

    if is_short_growth_quiz:
        from app.services import short_growth
        _quiz_bounds = short_growth.resolve_quiz_dilemma_duration_bounds(growth_target_duration)
        quiz_render_range = (_quiz_bounds["render_min"], _quiz_bounds["render_max"])
        quiz_safety_min = _quiz_bounds["safety_min"]
        quiz_safety_max = _quiz_bounds["safety_max"]
    else:
        quiz_render_range = (60.0, 70.0)
        quiz_safety_min = 60.0
        quiz_safety_max = 70.0

    niche = getattr(params, "niche", None) or getattr(params, "video_subject", None) or "dilemas"
    topic_brief = getattr(params, "topic_brief", None)
    closing_type = getattr(params, "closing_type", None)
    if not closing_type or closing_type == "auto":
        niche_clean = str(niche).lower()
        if is_short_growth_quiz:
            closing_type = "engagement_cta"
        elif any(w in niche_clean for w in ("religi", "bibli", "jesus", "deus", "fe", "evangel")):
            closing_type = "quiz_choice_religious"
        elif format_type == "factual" or is_paper_quiz:
            closing_type = "score_challenge"
        elif video_format in (const.VIDEO_FORMAT_QUIZ_DILEMMA, "quiz_dilemma") or narrative_structure in (const.STRUCTURE_QUIZ_DILEMMA, "quiz_dilemma", "quiz_dilemmas"):
            closing_type = "quiz_choice_religious"
        else:
            closing_type = "engagement_cta"
    elif closing_type == "comments":
        closing_type = "score_challenge"
    elif is_short_growth_quiz and closing_type == "quiz_choice_religious":
        closing_type = "engagement_cta"

    num_questions = getattr(params, "num_questions", None) or (5 if is_paper_quiz else (6 if format_type == "factual" else 8))
    if is_short_growth_quiz:
        from app.services import short_growth
        if num_questions > 6:
            num_questions = short_growth.resolve_quiz_dilemma_question_count(growth_target_duration)

    task_dir = utils.task_dir(task_id)
    temp_quiz_dir = os.path.join(task_dir, "temp_quiz")
    images_dir = os.path.join(task_dir, "images")
    final_video_path = os.path.join(task_dir, "final-1.mp4")
    thumbnail_path = os.path.join(task_dir, "thumbnail.jpg")
    quiz_config_path = os.path.join(task_dir, "quiz_config.json")

    os.makedirs(task_dir, exist_ok=True)
    os.makedirs(temp_quiz_dir, exist_ok=True)
    os.makedirs(images_dir, exist_ok=True)

    # 1. Geração de Conteúdo Estruturado (QuizContentGenerator)
    task_profile_id = getattr(params, "profile_id", None)
    if not task_profile_id and task_id:
        from app.services import profile_manager
        discovered_pid = profile_manager.get_task_profile_id(task_id)
        if discovered_pid and discovered_pid != profile_manager.DEFAULT_PROFILE_ID:
            task_profile_id = discovered_pid

    task_channel_id = getattr(params, "channel_id", None)

    sm.state.update_task(
        task_id,
        state=const.TASK_STATE_PROCESSING,
        progress=10,
        stage="SCRIPT",
        profile_id=task_profile_id,
    )

    excluded_channel_dilemmas: List[Dict[str, Any]] = []
    if (format_type == "subjective" or is_paper_quiz):
        try:
            from app.services import quiz_safety_gate
            if task_profile_id and task_profile_id != "default":
                channel_history = quiz_safety_gate.get_isolated_quiz_history(
                    profile_id=task_profile_id,
                    channel_id=task_channel_id,
                    exclude_task_id=task_id,
                    limit=20,
                )
                for h in channel_history:
                    for d in h.get("dilemmas", []):
                        if not d.get("is_closing"):
                            excluded_channel_dilemmas.append(d)
        except Exception as hist_err:
            logger.warning(f"[QUIZ_GEN] Erro ao carregar histórico isolado para exclusão: {hist_err}")

    try:
        from app.services.quiz_generator import QuizContentGenerator
        generator = QuizContentGenerator()
        if is_paper_quiz:
            raw_quiz = generator.generate_paper_quiz_structure(
                niche=niche,
                num_questions=num_questions,
                quiz_title=params.video_subject if params.video_subject and params.video_subject != "auto" else None,
                closing_type=closing_type,
                topic_brief=topic_brief,
                excluded_questions=excluded_channel_dilemmas,
            )
        else:
            raw_quiz = generator.generate_quiz_structure(
                niche=niche,
                format_type=format_type,
                num_questions=num_questions,
                quiz_title=params.video_subject if params.video_subject and params.video_subject != "auto" else None,
                closing_type=closing_type,
                topic_brief=topic_brief,
                excluded_dilemmas=excluded_channel_dilemmas,
                short_growth_mode=is_short_growth_quiz,
                target_duration_seconds=growth_target_duration,
                outliers_file=growth_outliers_file,
                profile_id=task_profile_id,
            )
    except Exception as exc:
        logger.error(f"[QUIZ_GEN][ERROR] task_id={task_id}: {exc}")
        err_msg = str(exc)
        err_details = {}
        if "SEM_DILEMAS_NOVOS" in err_msg:
            err_details = {
                "error_code": "SEM_DILEMAS_NOVOS",
                "reason": err_msg,
            }
        elif "SEM_PERGUNTAS_NOVAS" in err_msg:
            err_details = {
                "error_code": "SEM_PERGUNTAS_NOVAS",
                "reason": err_msg,
            }
        return _mark_task_failed(task_id, "script", f"Quiz generation failed: {exc}", details=err_details if err_details else None)

    questions = raw_quiz.get("questions", [])
    if not questions:
        return _mark_task_failed(task_id, "script", "No questions generated for quiz")

    # Em short_growth_mode para quiz_dilemma, garante título único ancorado no Dilema #1
    # (evita títulos clonados repetitivos que derrubam CTR e aumentam risco no YPP).
    if is_short_growth_quiz:
        from app.services import short_growth
        unique_quiz_title = short_growth.build_quiz_dilemma_unique_title(
            questions=questions,
            fallback_title=raw_quiz.get("quiz_title") or params.video_subject,
        )
        raw_quiz["quiz_title"] = unique_quiz_title
        params.video_subject = unique_quiz_title
        sm.state.update_task(task_id, video_subject=unique_quiz_title)

    video_script = "\n\n".join(
        f"[{q.get('id', f'q{i}')}] {q.get('header', '')} {q.get('narration', '')}"
        for i, q in enumerate(questions, 1)
    )
    video_terms = [
        q.get("top", {}).get("image_query", "")
        for q in questions
        if q.get("top", {}).get("image_query")
    ]

    save_script_data(task_id, video_script, video_terms, params)
    task_artifacts.patch_script_data(task_id, quiz_data=raw_quiz)

    # Quality Gate 1: Safety Gate (Moderação Prévia de Texto)
    try:
        from app.services import profile_manager, quiz_safety_gate, safety_gate
        task_profile_id = getattr(params, "profile_id", None)
        if not task_profile_id and task_id:
            discovered_pid = profile_manager.get_task_profile_id(task_id)
            if discovered_pid and discovered_pid != profile_manager.DEFAULT_PROFILE_ID:
                task_profile_id = discovered_pid

        # No pipeline de quiz, avalia estritamente via Quiz Safety Gate (evita falso-positivo no Hook/CTA padronizados)
        assessment = quiz_safety_gate.evaluate_quiz_script_safety(
            task_id=task_id,
            topic=params.video_subject or niche,
            script=video_script,
            quiz_data=raw_quiz,
            preset=getattr(params, "monetization_preset", None),
            narrative_structure=narrative_structure or const.STRUCTURE_QUIZ_DILEMMA,
            platform=getattr(params, "platform", None) or "youtube",
            profile_id=task_profile_id,
            channel_id=task_channel_id,
        )
        params.safety_status = assessment.get("safety_status")
        params.safety_reasons = "; ".join(assessment.get("safety_reasons", []))
        sm.state.update_task(
            task_id,
            safety_status=assessment.get("safety_status"),
            safety_reasons=assessment.get("safety_reasons"),
            narrative_structure=narrative_structure,
        )
        if params.safety_status == const.SAFETY_STATUS_BLOCK:
            logger.error(f"[SAFETY][BLOCK_QUIZ] task_id={task_id} reasons={params.safety_reasons}")
            return _mark_task_failed(
                task_id,
                "script",
                f"Safety Gate blocked script: {params.safety_reasons}",
                details={"safety_status": params.safety_status, "safety_reasons": assessment.get("safety_reasons", [])},
            )
    except Exception as exc:
        logger.warning(f"[SafetyGate] Falha ao avaliar roteiro quiz para {task_id}: {exc}")

    # Quality Gate 2: Factual Safety Check (Bloqueio sem fontes independentes)
    if format_type == "factual":
        unverified = [
            q for q in questions
            if not q.get("is_closing_choice") and (not q.get("verified") or q.get("publication_gate") == "BLOCKED_PENDING_EXTERNAL_AUDIT")
        ]
        content_questions = [q for q in questions if not q.get("is_closing_choice")]
        if unverified:
            logger.warning(f"[QUIZ_FACTUAL_GATE] {len(unverified)} perguntas factuais não verificadas na tarefa {task_id}")
            task_artifacts.patch_script_data(
                task_id,
                factual_safety={
                    "status": "BLOCKED",
                    "unverified_count": len(unverified),
                    "reason": "Perguntas factuais sem fontes independentes verificadas",
                },
            )
            return _mark_task_failed(
                task_id,
                "factual_gate",
                f"Factual quiz contains {len(unverified)} unverified questions without independent sources",
                details={"unverified_questions": [q.get("id") for q in unverified]},
            )
        if not content_questions:
            logger.warning(f"[QUIZ_FACTUAL_GATE] Nenhuma pergunta de conteúdo encontrada para {task_id}")
            return _mark_task_failed(
                task_id,
                "factual_gate",
                "Factual quiz does not contain any content questions",
            )

    if stop_at == "script":
        sm.state.update_task(task_id, state=const.TASK_STATE_COMPLETE, progress=100, script=video_script)
        return {"script": video_script, "quiz_data": raw_quiz}

    # Checkpoint de cancelamento
    cancel_res = _check_cancellation(task_id, "after_script", progress=20)
    if cancel_res:
        return cancel_res

    # 2. Resolução e Preparação de Imagens / Ativos
    sm.state.update_task(
        task_id,
        state=const.TASK_STATE_PROCESSING,
        progress=30,
        stage="MATERIALS",
    )

    if is_paper_quiz:
        processed_quiz = dict(raw_quiz)
        processed_quiz["asset_provenance"] = [
            {
                "asset_id": "pillow_paper_sheet",
                "provider": "paper_canvas_engine",
                "source_url": "internal://pillow/paper_sheet",
                "license": "internal_procedural",
                "verified": True,
            }
        ]
    else:
        try:
            from app.services.quiz_assets import QuizAssetManager
            asset_mgr = QuizAssetManager()
            processed_quiz = asset_mgr.process_quiz(
                quiz_data=raw_quiz,
                output_images_dir=images_dir,
                output_video_path=final_video_path,
                output_thumbnail_path=thumbnail_path,
                pop_out_3d=is_short_growth_quiz,
            )
        except Exception as exc:
            logger.error(f"[QUIZ_ASSETS][ERROR] task_id={task_id}: {exc}")
            return _mark_task_failed(task_id, "materials", f"Quiz assets processing failed: {exc}")

    task_artifacts.patch_script_data(
        task_id,
        asset_provenance=processed_quiz.get("asset_provenance", []),
    )

    if stop_at == "materials":
        material_paths = [p.get("local_path") for p in processed_quiz.get("asset_provenance", [])]
        sm.state.update_task(task_id, state=const.TASK_STATE_COMPLETE, progress=100, materials=material_paths)
        return {"materials": material_paths}

    # Checkpoint de cancelamento
    cancel_res = _check_cancellation(task_id, "after_materials", progress=50)
    if cancel_res:
        return cancel_res

    # 3. Renderização Completa
    sm.state.update_task(
        task_id,
        state=const.TASK_STATE_PROCESSING,
        progress=60,
        stage="VIDEO",
    )

    # Resolução de Trilha Segura para Quizzes (Missão H)
    quiz_format_key = "quiz_paper" if is_paper_quiz else "quiz_dilemma"
    from app.services import quiz_bgm
    bgm_resolution = quiz_bgm.resolve_quiz_bgm(
        format_key=quiz_format_key,
        work_dir=temp_quiz_dir,
        seed=task_id,
        duration_sec=65.0,
        mood="energetic",
    )
    resolved_bgm_path = bgm_resolution.get("path")
    bgm_source = bgm_resolution.get("source", "none")
    bgm_prov_status = bgm_resolution.get("provenance_status", "NONE")
    bgm_track_id = bgm_resolution.get("track_id")

    from app.services import profile_manager
    task_profile_id = getattr(params, "profile_id", None)
    if not task_profile_id and task_id:
        task_profile_id = profile_manager.get_task_profile_id(task_id)

    effective_bgm_vol = profile_manager.resolve_effective_bgm_volume(
        profile_id=task_profile_id,
        video_format=quiz_format_key,
    )

    if hasattr(params, "bgm_type"):
        params.bgm_type = "ambient_auto" if bgm_source == "procedural" else ("whitelist" if bgm_source == "whitelist" else "none")
    if hasattr(params, "bgm_file"):
        params.bgm_file = resolved_bgm_path or ""
    if hasattr(params, "bgm_volume"):
        params.bgm_volume = effective_bgm_vol if resolved_bgm_path else 0.0

    bgm_asset_entry = {
        "asset_id": bgm_track_id or f"bgm_{quiz_format_key}",
        "asset_type": "bgm",
        "provider": bgm_source,
        "source": bgm_source,
        "provenance_status": bgm_prov_status,
        "track_id": bgm_track_id,
        "local_file": resolved_bgm_path or "",
        "local_path": resolved_bgm_path or "",
        "license": (
            "whitelisted_manual"
            if bgm_prov_status == "WHITELISTED_MANUAL"
            else ("safe_procedural" if bgm_prov_status == "SAFE_PROCEDURAL" else "none")
        ),
        "verified": True,
    }
    if "asset_provenance" not in processed_quiz or not isinstance(processed_quiz["asset_provenance"], list):
        processed_quiz["asset_provenance"] = []
    processed_quiz["asset_provenance"].append(bgm_asset_entry)

    task_artifacts.patch_script_data(
        task_id,
        asset_provenance=processed_quiz["asset_provenance"],
        bgm_resolution=bgm_resolution,
    )

    raw_quiz_voice = getattr(params, "voice_name", None)
    if not raw_quiz_voice or not str(raw_quiz_voice).strip():
        effective_v = profile_manager.get_effective_voice_settings(task_profile_id)
        raw_quiz_voice = effective_v.get("voice_name", {}).get("value")

    if not raw_quiz_voice or not str(raw_quiz_voice).strip():
        logger.error(f"[QUIZ_PIPELINE][VOICE_ERROR] task_id={task_id}: voz do canal não definida")
        return _mark_task_failed(task_id, "video", "voz do canal não definida")

    quiz_voice_name = str(raw_quiz_voice).strip()

    if is_paper_quiz:
        try:
            from scripts.poc_quiz_paper_render import PaperQuizEngine, DurationGateError
            raw_rate = getattr(params, "voice_rate", None)
            v_rate_str = voice.resolve_quiz_voice_rate(raw_rate, default_rate="+20%")
            paper_cfg = generator.export_to_paper_quiz_config(
                raw_quiz=processed_quiz,
                output_json_path=quiz_config_path,
                output_video_path=final_video_path,
                output_thumbnail_path=thumbnail_path,
                temp_dir=temp_quiz_dir,
                voice_name=quiz_voice_name,
                voice_rate=v_rate_str,
                bgm_path=resolved_bgm_path,
                bgm_volume=effective_bgm_vol,
            )
            engine = PaperQuizEngine(config=paper_cfg)
            render_result = engine.render()
        except DurationGateError as dur_err:
            logger.error(f"[QUIZ_PAPER][DURATION_GATE_ERROR] task_id={task_id}: {dur_err}")
            return _mark_task_failed(task_id, "duration_safety", f"Duration safety blocked: {dur_err}")
        except ValueError as val_err:
            logger.error(f"[QUIZ_PAPER][VOICE_ERROR] task_id={task_id}: {val_err}")
            return _mark_task_failed(task_id, "video", str(val_err))
        except Exception as exc:
            logger.error(f"[QUIZ_PAPER][ERROR] task_id={task_id}: {exc}")
            return _mark_task_failed(task_id, "video", f"Paper quiz render failed: {exc}")
    else:
        try:
            from scripts.poc_quiz_render import QuizConfig, QuizEngine, DurationGateError
            raw_rate = getattr(params, "voice_rate", None)
            v_rate_str = voice.resolve_quiz_voice_rate(raw_rate, default_rate="+12%")
            quiz_cfg = generator.export_to_quiz_config(
                raw_quiz=processed_quiz,
                output_json_path=quiz_config_path,
                output_video_path=final_video_path,
                output_thumbnail_path=thumbnail_path,
                temp_dir=temp_quiz_dir,
                images_dir=images_dir,
                voice_name=quiz_voice_name,
                voice_rate=v_rate_str,
                bgm_path=resolved_bgm_path,
                bgm_volume=effective_bgm_vol,
                task_id=task_id,
                target_duration_range=quiz_render_range,
                short_growth_mode=is_short_growth_quiz,
            )
            engine = QuizEngine(config=quiz_cfg)
            render_result = engine.render()
        except DurationGateError as dur_err:
            dur_val = getattr(dur_err, "actual_duration", 0.0)
            logger.warning(f"[QUIZ_ENGINE][DURATION_GATE_ERROR] task_id={task_id}: {dur_err}")
            return _mark_task_failed(
                task_id,
                "duration_safety",
                f"Duração de {dur_val:.2f}s fora da faixa editorial obrigatória para Quiz [{quiz_render_range[0]:.1f}s, {quiz_render_range[1]:.1f}s]",
                details={"actual_duration": dur_val, "target_min": quiz_render_range[0], "target_max": quiz_render_range[1]},
            )
        except ValueError as val_err:
            logger.error(f"[QUIZ_ENGINE][VOICE_ERROR] task_id={task_id}: {val_err}")
            return _mark_task_failed(task_id, "video", str(val_err))
        except Exception as exc:
            logger.error(f"[QUIZ_ENGINE][ERROR] task_id={task_id}: {exc}")
            return _mark_task_failed(task_id, "video", f"Quiz render failed: {exc}")

    actual_duration = float(render_result.get("video_duration_sec", 0.0) or render_result.get("duration", 0.0))

    # Quality Gate 3: Duração Editorial Obrigatória para Quizzes ([60.0s, 70.0s] padrão ou [28.0s, 52.0s] em short_growth_mode)
    if actual_duration < quiz_safety_min or actual_duration > quiz_safety_max:
        logger.warning(f"[QUIZ_PIPELINE][DURATION_VIOLATION] task_id={task_id} dur={actual_duration:.2f}s fora de [{quiz_safety_min:.1f}s, {quiz_safety_max:.1f}s]")
        return _mark_task_failed(
            task_id,
            "duration_safety",
            f"Duração de {actual_duration:.2f}s fora da faixa editorial obrigatória para Quiz [{quiz_safety_min:.1f}s, {quiz_safety_max:.1f}s]",
            details={"actual_duration": actual_duration, "target_min": quiz_safety_min, "target_max": quiz_safety_max},
        )

    try:
        from app.services import profile_manager, quiz_safety_gate, safety_gate
        task_profile_id = getattr(params, "profile_id", None)
        if not task_profile_id and task_id:
            discovered_pid = profile_manager.get_task_profile_id(task_id)
            if discovered_pid and discovered_pid != profile_manager.DEFAULT_PROFILE_ID:
                task_profile_id = discovered_pid

        dur_assessment = quiz_safety_gate.evaluate_quiz_duration_safety(
            task_id=task_id,
            actual_duration=actual_duration,
            preset=getattr(params, "monetization_preset", None),
            platform=getattr(params, "platform", None) or "youtube",
            profile_id=task_profile_id,
            short_growth_mode=is_short_growth_quiz,
            target_duration_seconds=growth_target_duration,
        )
        params.safety_status = dur_assessment.get("safety_status")
        params.safety_reasons = "; ".join(dur_assessment.get("safety_reasons", []))
        if dur_assessment.get("safety_status") == const.SAFETY_STATUS_BLOCK:
            reasons = "; ".join(dur_assessment.get("safety_reasons", []))
            return _mark_task_failed(task_id, "duration_safety", f"Duration safety blocked: {reasons}", details=dur_assessment)
    except Exception as exc:
        logger.error(f"[SafetyGate] Falha ao avaliar duração pós-render para {task_id}: {exc}")
        return _mark_task_failed(task_id, "duration_safety", f"Duration evaluation failed: {exc}")

    # Quality Gate 4: Integridade de Mídia (Media Quality)
    mq_report = {}
    try:
        from app.services import media_quality
        # Isenção explícita de SRT para Quiz (cards visuais procedurais embutidos)
        params.subtitle_required = False
        params.subtitle_enabled = False
        is_media_quality_required = getattr(params, "final_media_quality_required", False)
        mq_report = media_quality.evaluate_final_media_quality(
            video_path=final_video_path,
            params=params,
            expected_audio_duration=actual_duration,
            task_id=task_id,
            required=is_media_quality_required,
        )
        if is_media_quality_required and mq_report.get("status") == "BLOCK":
            block_reasons = "; ".join(mq_report.get("reasons", []))
            return _mark_task_failed(task_id, "final_media_quality", f"Media quality blocked: {block_reasons}", details=mq_report)
    except Exception as exc:
        logger.warning(f"[MediaQuality] Falha na avaliação de qualidade de mídia para {task_id}: {exc}")

    # 4. Promoção a READY_STOCK (ou retenção em HELD_SAFETY_REVIEW)
    final_stage = "HELD_SAFETY_REVIEW" if getattr(params, "safety_status", None) == const.SAFETY_STATUS_REVIEW else "READY_STOCK"

    task_artifacts.patch_script_data(
        task_id,
        final_media_quality=mq_report,
        render_result=render_result,
        thumbnail_path=thumbnail_path,
        stage=final_stage,
        safety_status=getattr(params, "safety_status", None),
    )

    cross_post_enabled = (
        upload_post.upload_post_service.is_configured()
        and upload_post.upload_post_service.auto_upload
    )
    platforms = (
        list(upload_post.upload_post_service.platforms) if cross_post_enabled else []
    )
    should_cross_post = cross_post_enabled and bool(platforms) and final_stage == "READY_STOCK"
    cross_post_state = const.CROSS_POST_STATE_PENDING if should_cross_post else None

    kwargs = {
        "videos": [final_video_path],
        "combined_videos": [final_video_path],
        "script": video_script,
        "terms": video_terms,
        "audio_duration": actual_duration,
        "thumbnail_path": thumbnail_path,
        "asset_provenance": processed_quiz.get("asset_provenance", []),
        "final_media_quality_status": mq_report.get("status", "PASS"),
        "final_media_quality_reasons": mq_report.get("reasons", []),
        "final_media_quality_metrics": mq_report.get("metrics", {}),
        "final_media_reports": [mq_report] if mq_report else [],
        "cross_post_state": cross_post_state,
        "cross_post_results": None,
        "cross_post_error": None,
        "cross_post_owner": _cross_post_process_owner if should_cross_post else None,
    }

    sm.state.update_task(
        task_id,
        state=const.TASK_STATE_COMPLETE,
        progress=100,
        stage=final_stage,
        provider="ffmpeg",
        **kwargs,
    )

    if should_cross_post:
        scheduling_error = _schedule_cross_post(
            task_id=task_id,
            video_paths=[final_video_path],
            params=params,
            video_script=video_script,
            platforms=platforms,
            youtube_privacy_status=upload_post.upload_post_service.youtube_privacy_status,
            youtube_made_for_kids=upload_post.upload_post_service.youtube_made_for_kids,
        )
        if scheduling_error:
            kwargs["cross_post_state"] = const.CROSS_POST_STATE_FAILED
            kwargs["cross_post_error"] = scheduling_error
            kwargs["cross_post_owner"] = None

    logger.info(f"[QUIZ_PIPELINE][COMPLETE] task_id={task_id} video={final_video_path} duration={actual_duration:.1f}s")
    return kwargs


def _run_pipeline(
    task_id,
    params: VideoParams,
    stop_at: str = "video",
    voice_preview: dict | None = None,
    loomloom_video_request: loomloom.LoomLoomConfirmedVideoRequest | None = None,
    allow_server_file_input: bool = False,
):
    logger.info(f"start task: {task_id}, stop_at: {stop_at}")
    logger.info(f"[GEN][START] task_id={task_id} preset={getattr(params, 'monetization_preset', None)} structure={getattr(params, 'narrative_structure', None)}")
    sm.state.update_task(
        task_id,
        state=const.TASK_STATE_PROCESSING,
        progress=5,
        stage="TOPIC",
        profile_id=getattr(params, "profile_id", None),
    )

    if (
        stop_at in {"materials", "video"}
        and params.video_source == "volcengine_seedance"
        and not volcengine_seedance.is_enabled()
    ):
        return _mark_task_failed(
            task_id,
            "preflight",
            "Volcano Engine Seedance requires an Ark API key",
        )

    if (
        stop_at in {"materials", "video"}
        and params.video_source == "ofox"
        and not ofox.is_enabled()
    ):
        return _mark_task_failed(
            task_id,
            "preflight",
            "OFox video generation requires an OFox API key",
        )

    if (
        stop_at in {"materials", "video"}
        and params.video_source == "metaso_minimax"
        and not metaso_minimax.is_enabled()
    ):
        return _mark_task_failed(
            task_id,
            "preflight",
            "Metaso MiniMax requires an API key",
        )

    if (
        stop_at in {"materials", "video"}
        and params.video_source == "openai_image"
        and not material.is_openai_image_enabled(
            config.snapshot_config_with_pending(config.app)
        )
    ):
        return _mark_task_failed(
            task_id,
            "preflight",
            "OpenAI image source requires openai_image_base_url and "
            "openai_image_model in config.toml (openai_image_api_keys is "
            "optional for local gateways that need no auth)",
        )

    # 只有完整成片流程需要视频配乐供应商。尽早阻止缺少 Key 的完整任务，避免
    # 先消耗 LLM、TTS 和素材服务额度；中间产物接口仍可独立使用。
    video_music_provider = _VIDEO_MUSIC_PROVIDERS.get(params.bgm_type)
    video_music_enabled = (
        stop_at == "video"
        and video_music_provider is not None
        and bgm_service.should_use_bgm(params.bgm_type, params.bgm_volume)
    )
    if video_music_enabled:
        service = video_music_provider["service"]
        display_name = video_music_provider["display_name"]
        if not service.is_enabled():
            return _mark_task_failed(
                task_id,
                "preflight",
                f"{display_name} background music requires an API key",
            )

        # WebUI 会限制输入长度，但 API、CLI 和历史任务可以绕过前端控件。
        # 在生成脚本、配音和素材之前按供应商上限再次校验，避免完整视频合成后
        # 才由第三方请求拒绝。服务层仍保留同一校验，作为直接调用时的最后防线。
        music_prompt = _get_video_music_prompt(params)
        max_prompt_length = int(getattr(service, "MAX_PROMPT_LENGTH", 0) or 0)
        if max_prompt_length and len(music_prompt) > max_prompt_length:
            return _mark_task_failed(
                task_id,
                "preflight",
                (f"{display_name} music prompt exceeds {max_prompt_length} characters"),
            )

        # 供应商可以选择提供不计费的账号前置检查。检查函数只应抛出确定性
        # 错误；网络波动或权限范围无法确认时由服务层记录警告并继续实际生成。
        validate_access = getattr(service, "validate_generation_access", None)
        if callable(validate_access):
            try:
                validate_access()
            except video_music_provider["error_type"] as exc:
                return _mark_task_failed(task_id, "preflight", str(exc))

    # 只有 script/terms 中间产物不需要 FFmpeg（它们不生成音频或视频）。API、
    # CLI 和 WebUI 都通过这个共享入口执行任务，因此在此统一探测，而不是
    # 分别在各个入口重复检查，能保证三条路径的行为一致。放在配乐 Key 校验
    # 之后，是为了不改变那些校验原有的"最先失败"顺序和错误信息。
    if stop_at not in ("script", "terms") and not utils.check_ffmpeg_ready():
        return _mark_task_failed(
            task_id,
            "preflight",
            "ffmpeg is not available; install ffmpeg or set app.ffmpeg_path "
            "in config.toml to a working ffmpeg executable",
        )

    # Checkpoint 1: Antes do script
    cancel_res = _check_cancellation(task_id, "before_script", progress=5)
    if cancel_res:
        return cancel_res

    # Branch: Quiz Engine (Roteamento Canônico por video_format)
    v_format = getattr(params, "video_format", None)
    task_profile_id = getattr(params, "profile_id", None)
    if not task_profile_id and task_id:
        try:
            from app.services import profile_manager
            db_pid = profile_manager.get_task_profile_id(task_id)
            if db_pid and db_pid != profile_manager.DEFAULT_PROFILE_ID:
                task_profile_id = db_pid
        except Exception:
            pass

    if not v_format or v_format == const.VIDEO_FORMAT_TRADITIONAL:
        # Se associado a perfil de quiz, herda video_format e narrative_structure
        if task_profile_id and task_profile_id != "default":
            try:
                from app.services import profile_manager
                prof_ctx = profile_manager.get_generation_profile_context(task_profile_id)
                p_format = prof_ctx.get("video_format") or prof_ctx.get("content_style")
                if p_format and p_format in (const.VIDEO_FORMAT_QUIZ_DILEMMA, const.VIDEO_FORMAT_QUIZ_PAPER, "quiz_dilemma", "quiz_paper"):
                    v_format = p_format
                    params.video_format = p_format
                    params.narrative_structure = p_format
            except Exception:
                pass

        legacy_struct = getattr(params, "narrative_structure", None) or ""
        if legacy_struct in (const.STRUCTURE_QUIZ_DILEMMA, const.STRUCTURE_QUIZ_PAPER, "quiz_dilemma", "quiz_paper"):
            v_format = legacy_struct
            params.video_format = legacy_struct

    if v_format in (const.VIDEO_FORMAT_QUIZ_DILEMMA, const.VIDEO_FORMAT_QUIZ_PAPER, "quiz_dilemma", "quiz_paper"):
        return _run_quiz_pipeline(task_id=task_id, params=params, stop_at=stop_at)

    # 1. Generate script
    logger.info(f"[GEN][SCRIPT_START] task_id={task_id}")
    try:
        video_script = generate_script(task_id, params)
    except llm.WebResearchUnavailableError as web_err:
        err_msg = str(web_err)
        logger.warning(f"[GEN][WEB_RESEARCH_UNAVAILABLE] task_id={task_id} error={err_msg}")
        try:
            from app.services import autonomous_production
            autonomous_production.record_web_research_task_block_event(
                task_id=task_id,
                message=err_msg,
                failed_stage="script",
            )
        except Exception as blk_exc:
            logger.debug(f"[GEN][WEB_RESEARCH_UNAVAILABLE] Falha não-bloqueante ao registrar evento: {blk_exc}")
        return _mark_task_failed(
            task_id,
            "script",
            err_msg,
            details={
                "error_code": "web_research_unavailable",
                "reason": "web_research_unavailable",
                "WebResearch": "UNAVAILABLE",
            },
        )
    if not video_script or "Error: " in video_script:
        error = (
            video_script.removeprefix("Error: ").strip()
            if isinstance(video_script, str) and "Error: " in video_script
            else "failed to generate video script"
        )
        return _mark_task_failed(task_id, "script", error)
    logger.info(f"[GEN][SCRIPT_OK] task_id={task_id} script_length={len(video_script)}")

    # Safety Gate V1: Avaliação pré-TTS (tópico, roteiro, anti-repetição, estimativa)
    logger.info(f"[SAFETY][PRE_START] task_id={task_id}")
    try:
        from app.services import safety_gate
        assessment = safety_gate.evaluate_script_safety(
            task_id=task_id,
            topic=params.video_subject,
            script=video_script,
            preset=getattr(params, "monetization_preset", None),
            narrative_structure=getattr(params, "narrative_structure", None),
            platform=getattr(params, "platform", None) or "youtube",
        )
        params.safety_status = assessment.get("safety_status")
        params.safety_reasons = "; ".join(assessment.get("safety_reasons", []))
        sm.state.update_task(
            task_id,
            safety_status=assessment.get("safety_status"),
            safety_reasons=assessment.get("safety_reasons"),
            monetization_preset=assessment.get("preset"),
            narrative_structure=assessment.get("narrative_structure"),
        )
        logger.info(f"[SAFETY][PRE_RESULT] task_id={task_id} status={params.safety_status} reasons={params.safety_reasons}")
        if params.safety_status == const.SAFETY_STATUS_BLOCK:
            logger.error(f"[SAFETY][BLOCK_PRE_TTS] task_id={task_id} reasons={params.safety_reasons}")
            return _mark_task_failed(
                task_id,
                "script",
                f"Safety Gate blocked script: {params.safety_reasons}",
                details={"safety_status": params.safety_status, "safety_reasons": assessment.get("safety_reasons", [])},
            )
    except Exception as exc:
        logger.warning(f"[SafetyGate] Falha ao avaliar roteiro pré-TTS para {task_id}: {exc}")

    sm.state.update_task(
        task_id,
        state=const.TASK_STATE_PROCESSING,
        progress=10,
        stage="SCRIPT",
    )

    if stop_at == "script":
        sm.state.update_task(
            task_id, state=const.TASK_STATE_COMPLETE, progress=100, script=video_script
        )
        return {"script": video_script}

    # Checkpoint 2: Depois do script
    cancel_res = _check_cancellation(task_id, "after_script", progress=15)
    if cancel_res:
        return cancel_res

    # 2. Scene Planning & Search Terms
    scene_plan = None
    serialized_plan = None
    if getattr(params, "scene_based_generation_enabled", False):
        try:
            from app.services import scene_planner
            scene_plan = scene_planner.plan_scenes(
                video_script=video_script,
                params=params,
                task_id=task_id,
            )
            serialized_plan = [
                s.model_dump() if hasattr(s, "model_dump") else s.__dict__
                for s in scene_plan.scenes
            ]
        except Exception as exc:
            reason = getattr(exc, "reason_code", "SCENE_PLAN_EMPTY")
            logger.error(f"[SCENE_PLAN][BLOCK] task_id={task_id} reason={reason} detail={exc}")
            return _mark_task_failed(
                task_id,
                "scene_planning",
                f"failed to generate scene plan: {exc}",
                details={"reason": reason},
            )

    video_terms = ""
    if params.video_source != "local":
        if scene_plan and scene_plan.scenes:
            extracted = []
            for s in scene_plan.scenes:
                for t in s.search_terms:
                    if t and t not in extracted:
                        extracted.append(t)
            video_terms = extracted[:8]
        else:
            video_terms = generate_terms(task_id, params, video_script)

        if not video_terms:
            return _mark_task_failed(
                task_id,
                "terms",
                "failed to generate video search terms",
            )

    save_script_data(task_id, video_script, video_terms, params, scene_plan=serialized_plan)
    if serialized_plan:
        task_artifacts.patch_script_data(task_id, scene_plan=serialized_plan)
    logger.info(f"[GEN][SCRIPT_SAVE_OK] task_id={task_id}")

    if stop_at == "terms":
        sm.state.update_task(
            task_id, state=const.TASK_STATE_COMPLETE, progress=100, terms=video_terms
        )
        return {"script": video_script, "terms": video_terms}

    voice_prov = getattr(params, "voice_name", None) or "tts"
    sm.state.update_task(
        task_id,
        state=const.TASK_STATE_PROCESSING,
        progress=20,
        stage="NARRATION",
        provider=voice_prov,
    )

    # Checkpoint 3: Antes do áudio/TTS
    cancel_res = _check_cancellation(task_id, "before_audio", progress=20)
    if cancel_res:
        return cancel_res

    # 3. Generate audio
    logger.info(f"[TTS][START] task_id={task_id}")
    audio_file, audio_duration, sub_maker = generate_audio(
        task_id,
        params,
        video_script,
        voice_preview=voice_preview,
        allow_server_file_input=allow_server_file_input,
    )
    if not audio_file:
        return _mark_task_failed(
            task_id,
            "audio",
            "failed to prepare narration audio",
        )
    logger.info(f"[TTS][OK] task_id={task_id} duration={audio_duration:.2f}s")

    # Safety Gate V1: Validação pós-TTS com duração real exata
    try:
        from app.services import safety_gate
        dur_assessment = safety_gate.evaluate_duration_safety(
            task_id=task_id,
            actual_duration=audio_duration,
            preset=getattr(params, "monetization_preset", None),
            platform=getattr(params, "platform", None) or "youtube",
        )
        params.safety_status = dur_assessment.get("safety_status")
        params.safety_reasons = "; ".join(dur_assessment.get("safety_reasons", []))
        sm.state.update_task(
            task_id,
            safety_status=dur_assessment.get("safety_status"),
            safety_reasons=dur_assessment.get("safety_reasons"),
            audio_duration=audio_duration,
        )
        # Atualiza script.json com os parâmetros validados
        save_script_data(task_id, video_script, video_terms, params)
        logger.info(f"[SAFETY][POST_RESULT] task_id={task_id} status={params.safety_status} reasons={params.safety_reasons}")
        if params.safety_status == const.SAFETY_STATUS_BLOCK:
            logger.error(f"[SAFETY][BLOCK_POST_TTS] task_id={task_id} reasons={params.safety_reasons}")
            return _mark_task_failed(
                task_id,
                "audio",
                f"Safety Gate blocked audio duration: {params.safety_reasons}",
                details={"safety_status": params.safety_status, "safety_reasons": dur_assessment.get("safety_reasons", [])},
            )
    except Exception as exc:
        logger.warning(f"[SafetyGate] Falha ao avaliar duração pós-TTS para {task_id}: {exc}")

    sm.state.update_task(
        task_id,
        state=const.TASK_STATE_PROCESSING,
        progress=30,
        stage="NARRATION",
        provider=voice_prov,
    )

    # Checkpoint 4: Depois do áudio/TTS
    cancel_res = _check_cancellation(task_id, "after_audio", progress=30)
    if cancel_res:
        return cancel_res

    if stop_at == "audio":
        sm.state.update_task(
            task_id,
            state=const.TASK_STATE_COMPLETE,
            progress=100,
            audio_file=audio_file,
        )
        return {"audio_file": audio_file, "audio_duration": audio_duration}

    # 4. Generate subtitle
    subtitle_path = generate_subtitle(
        task_id, params, video_script, sub_maker, audio_file
    )

    if getattr(params, "subtitle_required", False):
        if not subtitle_path or not os.path.isfile(subtitle_path):
            return _mark_task_failed(
                task_id,
                stage="subtitle",
                error="subtitle_required_but_unavailable: legendas obrigatorias falharam tanto no Edge quanto no Whisper fallback",
            )

    if stop_at == "subtitle":
        sm.state.update_task(
            task_id,
            state=const.TASK_STATE_COMPLETE,
            progress=100,
            subtitle_path=subtitle_path,
        )
        return {"subtitle_path": subtitle_path}

    visuals_prov = (
        "Google Flow"
        if getattr(params, "flow_enabled", False)
        else (getattr(params, "video_source", None) or "materials")
    )
    flow_aid = None
    if getattr(params, "flow_enabled", False):
        try:
            from app.services import flow_account_pool
            scene_cnt = getattr(params, "flow_scene_count", 6) or 6
            req_cr = int(scene_cnt) * flow_account_pool.DEFAULT_FLOW_CREDITS_PER_SCENE
            acct = flow_account_pool.select_flow_account(required_credits=req_cr)
            if acct and acct.get("account_id"):
                flow_aid = acct.get("account_id")
                visuals_prov = f"Google Flow ({flow_aid})"
        except Exception:
            pass

    sm.state.update_task(
        task_id,
        state=const.TASK_STATE_PROCESSING,
        progress=40,
        stage="VISUALS",
        provider=visuals_prov,
        flow_enabled=getattr(params, "flow_enabled", False),
        flow_account_id=flow_aid,
    )

    # Checkpoint 5: Antes de baixar materiais
    cancel_res = _check_cancellation(task_id, "before_materials", progress=40)
    if cancel_res:
        return cancel_res

    # Safety Check: Nunca gastar créditos de materiais/Flow se Safety Gate reprovou
    if getattr(params, "safety_status", None) == const.SAFETY_STATUS_BLOCK:
        reason = f"Safety Gate bloqueado pré-materiais: {getattr(params, 'safety_reasons', '')}"
        logger.error(f"[SAFETY][BLOCK_PRE_MATERIALS] task_id={task_id} reason={reason}")
        return _mark_task_failed(
            task_id,
            "materials",
            reason,
            details={"safety_status": params.safety_status, "reason": "SAFETY_GATE_BLOCK"},
        )

    # Quality Gate V2: Avaliação editorial pré-geração (evita desperdício de créditos Flow)
    try:
        from app.services import quality_score
        target_plat = getattr(params, "platform", None) or "youtube"
        editorial_eval = quality_score.evaluate_pre_generation_editorial_quality(
            task_id=task_id,
            topic=params.video_subject,
            script=video_script,
            preset=getattr(params, "monetization_preset", None),
            niche=getattr(params, "niche", None),
            narrative_structure=getattr(params, "narrative_structure", None),
            platform=target_plat,
        )
        if not editorial_eval.get("can_proceed_to_visuals", True):
            q_score = editorial_eval.get("quality_score", 0.0)
            reasons_str = "; ".join(editorial_eval.get("reasons", []))
            logger.error(f"[QUALITY][BLOCK_PRE_MATERIALS] task_id={task_id} score={q_score:.1f} reasons={reasons_str}")
            return _mark_task_failed(
                task_id,
                "materials",
                f"Quality Gate editorial pré-geração reprovou roteiro ({q_score:.1f} < 55.0): {reasons_str}",
                details={"quality_score": q_score, "quality_label": "WEAK", "reasons": editorial_eval.get("reasons", [])},
            )
        sm.state.update_task(
            task_id,
            pre_quality_score=editorial_eval.get("quality_score"),
            pre_quality_label=editorial_eval.get("quality_label"),
        )
    except Exception as q_exc:
        logger.warning(f"[QualityGate] Falha ao avaliar qualidade pré-materiais para {task_id}: {q_exc}")

    # 5. Get video materials
    logger.info(f"[MATERIAL][START] task_id={task_id}")
    scene_instructions = None
    if getattr(params, "flow_enabled", False):
        if not scene_plan or not getattr(scene_plan, "scenes", None):
            reason = "FLOW_REQUIRES_SCENE_PLAN"
            logger.error(f"[FLOW][BLOCK] task_id={task_id} reason={reason}")
            return _mark_task_failed(
                task_id,
                "materials",
                "Google Flow integration requires a canonical ScenePlan",
                details={"reason": reason},
            )
        try:
            from app.services import flow_bridge, scene_assembly
            scene_materials, flow_meta = flow_bridge.resolve_flow_materials_for_task(
                task_id=task_id,
                params=params,
                video_script=video_script,
                scene_plan=scene_plan,
            )
            task_artifacts.patch_script_data(task_id, **flow_meta)
            scene_instructions = scene_assembly.assemble_scene_clips(
                scene_plan=scene_plan,
                material_selections=scene_materials,
                audio_duration=audio_duration,
                params=params,
                task_id=task_id,
            )
            downloaded_videos = scene_assembly.get_ordered_video_paths(scene_instructions)
        except Exception as exc:
            reason = getattr(exc, "reason_code", "FLOW_MATERIAL_FAILED")
            logger.error(f"[FLOW_MATERIAL][BLOCK] task_id={task_id} reason={reason} detail={exc}")
            fail_details = {"reason": reason}
            if reason != "FLOW_MATERIAL_FAILED":
                fail_details["error_code"] = reason
            return _mark_task_failed(
                task_id,
                "materials",
                f"Flow material resolution failed: {exc}",
                details=fail_details,
            )
    elif getattr(params, "scene_based_generation_enabled", False) and scene_plan:
        try:
            from app.services import scene_assembly, scene_material
            scene_materials = scene_material.resolve_scene_materials(
                task_id=task_id,
                scene_plan=scene_plan,
                params=params,
                audio_duration=audio_duration,
                strict=True,
            )
            scene_instructions = scene_assembly.assemble_scene_clips(
                scene_plan=scene_plan,
                material_selections=scene_materials,
                audio_duration=audio_duration,
                params=params,
                task_id=task_id,
            )
            downloaded_videos = scene_assembly.get_ordered_video_paths(scene_instructions)
        except Exception as exc:
            reason = getattr(exc, "reason_code", "SCENE_MATERIAL_MISSING")
            logger.error(f"[SCENE_MATERIAL][BLOCK] task_id={task_id} reason={reason} detail={exc}")
            return _mark_task_failed(
                task_id,
                "materials",
                f"scene material resolution failed: {exc}",
                details={"reason": reason},
            )
    else:
        downloaded_videos = get_video_materials(
            task_id,
            params,
            video_terms,
            audio_duration,
            loomloom_video_request=loomloom_video_request,
        )

    if not downloaded_videos:
        return _mark_task_failed(
            task_id,
            "materials",
            "failed to prepare video materials",
        )

    # Salva proveniência inicial dos ativos (Fase V14-B)
    try:
        from app.services import copyright_gate
        initial_prov = copyright_gate.build_asset_provenance(task_id, params)
        task_artifacts.patch_script_data(task_id, asset_provenance=initial_prov)
    except Exception as prov_exc:
        logger.warning(f"[COPYRIGHT] Falha ao persistir asset_provenance inicial: {prov_exc}")

    if stop_at == "materials":

        sm.state.update_task(
            task_id,
            state=const.TASK_STATE_COMPLETE,
            progress=100,
            materials=downloaded_videos,
        )
        return {"materials": downloaded_videos}

    sm.state.update_task(
        task_id,
        state=const.TASK_STATE_PROCESSING,
        progress=50,
        stage="RENDER",
        provider="ffmpeg",
    )

    # Checkpoint 6: Antes do render final FFmpeg
    cancel_res = _check_cancellation(task_id, "before_render", progress=50)
    if cancel_res:
        return cancel_res

    # 仅完整视频生成流程才需要处理视频拼接模式；
    # 这样可以避免 /subtitle 和 /audio 这类请求访问不存在的字段。
    if type(params.video_concat_mode) is str:
        params.video_concat_mode = VideoConcatMode(params.video_concat_mode)

    # 6. Generate final videos
    logger.info(f"[RENDER][START] task_id={task_id}")
    try:
        final_video_paths, combined_video_paths, generation_warnings = (
            generate_final_videos(
                task_id,
                params,
                downloaded_videos,
                audio_file,
                subtitle_path,
                audio_duration,
                scene_clip_instructions=scene_instructions,
            )
        )
    except Exception as exc:
        is_scene_mode = bool(getattr(params, "scene_based_generation_enabled", False))
        failed_stage = "scene_render" if is_scene_mode else "video"
        reason = getattr(exc, "reason_code", "SCENE_RENDER_FAILURE" if is_scene_mode else "RENDER_FAILURE")
        logger.error(f"[RENDER][BLOCK] task_id={task_id} stage={failed_stage} reason={reason} error={exc}")
        return _mark_task_failed(
            task_id,
            failed_stage,
            f"failed to render video: {exc}",
            details={"reason": reason, "stage": failed_stage},
        )

    if not final_video_paths:
        is_scene_mode = bool(getattr(params, "scene_based_generation_enabled", False))
        failed_stage = "scene_render" if is_scene_mode else "video"
        return _mark_task_failed(
            task_id,
            failed_stage,
            "failed to generate final video",
        )

    logger.info(f"[GEN][COMPLETE] task_id={task_id} final_videos={final_video_paths}")

    # 6.5. Final Media Quality Gate (Fase V16.3)
    is_media_quality_required = getattr(params, "final_media_quality_required", False)
    final_media_reports = []
    has_media_defect = False

    for idx, f_path in enumerate(final_video_paths, start=1):
        report = media_quality.evaluate_final_media_quality(
            video_path=f_path,
            params=params,
            expected_audio_duration=audio_duration,
            subtitle_path=subtitle_path,
            task_id=task_id,
            video_index=idx,
            required=is_media_quality_required,
        )
        final_media_reports.append(report)
        if report["status"] == "BLOCK":
            has_media_defect = True

    if is_media_quality_required and has_media_defect:
        all_block_reasons = []
        for r in final_media_reports:
            all_block_reasons.extend(r.get("reasons", []))
        all_block_reasons = list(dict.fromkeys(all_block_reasons))
        primary_metrics = (
            final_media_reports[0].get("metrics", {}) if final_media_reports else {}
        )
        reports_summary = [
            {
                "video_index": idx + 1,
                "status": r.get("status"),
                "reasons": r.get("reasons", []),
                "metrics": r.get("metrics", {}),
            }
            for idx, r in enumerate(final_media_reports)
        ]
        try:
            task_artifacts.patch_script_data(
                task_id,
                final_media_quality={
                    "status": "BLOCK",
                    "reasons": all_block_reasons,
                    "metrics": primary_metrics,
                    "reports": reports_summary,
                },
            )
        except Exception as mq_exc:
            logger.warning(
                f"[MEDIA_GATE] Falha ao persistir script_data no caminho de BLOCK (ignorado): {mq_exc}"
            )

        logger.error(
            f"[MEDIA_GATE][TASK_FAILED] task_id={task_id} reasons={all_block_reasons}"
        )
        return _mark_task_failed(
            task_id,
            "final_media_quality",
            f"final media quality check failed: {', '.join(all_block_reasons)}",
            details={
                "final_media_quality_status": "BLOCK",
                "final_media_quality_reasons": all_block_reasons,
                "final_media_quality_metrics": primary_metrics,
                "final_media_reports": final_media_reports,
            },
        )

    logger.success(
        f"task {task_id} finished, generated {len(final_video_paths)} videos."
    )

    # 7. 先完成视频生成任务，再按需提交跨平台发布。第三方上传可能耗时
    # 数分钟，不应阻塞视频结果返回，也不能反向影响已经生成的成片。
    cross_post_enabled = (
        upload_post.upload_post_service.is_configured()
        and upload_post.upload_post_service.auto_upload
    )
    platforms = (
        list(upload_post.upload_post_service.platforms) if cross_post_enabled else []
    )
    final_stage = (
        "HELD_SAFETY_REVIEW"
        if getattr(params, "safety_status", None) == const.SAFETY_STATUS_REVIEW
        else "READY_STOCK"
    )
    should_cross_post = cross_post_enabled and bool(platforms) and final_stage == "READY_STOCK"
    if cross_post_enabled and not platforms:
        logger.warning(
            f"skip cross-post because no platforms are configured, task_id: {task_id}"
        )
    cross_post_state = const.CROSS_POST_STATE_PENDING if should_cross_post else None

    # Atualiza proveniência dos ativos com renderização final (Fase V14-B)
    final_prov = None
    try:
        from app.services import copyright_gate
        final_prov = copyright_gate.build_asset_provenance(task_id, params)
        task_artifacts.patch_script_data(task_id, asset_provenance=final_prov)
    except Exception as prov_exc:
        logger.warning(f"[COPYRIGHT] Falha ao persistir asset_provenance final: {prov_exc}")

    primary_media_metrics = (
        final_media_reports[0].get("metrics", {}) if final_media_reports else {}
    )
    all_media_reasons = []
    for r in final_media_reports:
        all_media_reasons.extend(r.get("reasons", []))
    all_media_reasons = list(dict.fromkeys(all_media_reasons))
    reports_summary = [
        {
            "video_index": idx + 1,
            "status": r.get("status"),
            "reasons": r.get("reasons", []),
            "metrics": r.get("metrics", {}),
        }
        for idx, r in enumerate(final_media_reports)
    ]

    try:
        task_artifacts.patch_script_data(
            task_id,
            stage=final_stage,
            safety_status=getattr(params, "safety_status", None),
            final_media_quality={
                "status": "BLOCK" if has_media_defect else "PASS",
                "reasons": all_media_reasons,
                "metrics": primary_media_metrics,
                "reports": reports_summary,
            },
        )
    except Exception as mq_exc:
        logger.warning(f"[MEDIA_GATE] Falha ao persistir script_data: {mq_exc}")

    kwargs = {
        "videos": final_video_paths,
        "combined_videos": combined_video_paths,
        "script": video_script,
        "terms": video_terms,
        "audio_file": audio_file,
        "audio_duration": audio_duration,
        "subtitle_path": subtitle_path,
        "materials": downloaded_videos,
        "asset_provenance": final_prov,
        "final_media_quality_status": "BLOCK" if has_media_defect else "PASS",
        "final_media_quality_reasons": all_media_reasons,
        "final_media_quality_metrics": primary_media_metrics,
        "final_media_reports": final_media_reports,
        "cross_post_state": cross_post_state,
        "cross_post_results": None,
        "cross_post_error": None,
        "cross_post_owner": _cross_post_process_owner if should_cross_post else None,
        "warnings": generation_warnings or None,
    }

    sm.state.update_task(
        task_id,
        state=const.TASK_STATE_COMPLETE,
        progress=100,
        stage=final_stage,
        provider="ffmpeg",
        **kwargs,
    )

    if should_cross_post:
        scheduling_error = _schedule_cross_post(
            task_id=task_id,
            video_paths=final_video_paths,
            params=params,
            video_script=video_script,
            platforms=platforms,
            youtube_privacy_status=(
                upload_post.upload_post_service.youtube_privacy_status
            ),
            # 固定排队时的受众选择，之后修改 WebUI 不应改变已排队视频的声明。
            youtube_made_for_kids=(
                upload_post.upload_post_service.youtube_made_for_kids
            ),
        )
        # 队列满或线程池关闭属于同步可知的调度失败。任务状态已经由调度函数
        # 更新，这里同步修正返回快照，避免调用方收到与后续查询不一致的 pending。
        if scheduling_error:
            kwargs["cross_post_state"] = const.CROSS_POST_STATE_FAILED
            kwargs["cross_post_error"] = scheduling_error
            kwargs["cross_post_owner"] = None

    return kwargs


def start(
    task_id,
    params: VideoParams,
    stop_at: str = "video",
    voice_preview: dict | None = None,
    loomloom_video_request: loomloom.LoomLoomConfirmedVideoRequest | None = None,
    allow_server_file_input: bool = False,
):
    """
    执行任务流水线，并确保未预期异常也会转换成可查询的失败状态。

    ``allow_server_file_input`` 只供本机 CLI 使用。HTTP API 和 WebUI 必须保持
    默认值，让自定义音频始终受当前任务目录约束。
    """
    try:
        return _run_pipeline(
            task_id,
            params,
            stop_at=stop_at,
            voice_preview=voice_preview,
            loomloom_video_request=loomloom_video_request,
            allow_server_file_input=allow_server_file_input,
        )
    except Exception as exc:
        logger.exception(
            f"unexpected task pipeline failure, task_id: {task_id}, error: {exc}"
        )
        return _mark_task_failed(
            task_id,
            "pipeline",
            f"{type(exc).__name__}: {exc}",
        )


if __name__ == "__main__":
    task_id = "task_id"
    params = VideoParams(
        video_subject="金钱的作用",
        voice_name="zh-CN-XiaoyiNeural-Female",
        voice_rate=1.0,
    )
    start(task_id, params, stop_at="video")
