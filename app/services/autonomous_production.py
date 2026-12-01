"""
Serviço de Orquestração da Produção Autônoma (Fase V12-E).

Transforma a Video Factory em uma fábrica de conteúdo autônoma e self-feeding:
1. Detecta falta de estoque pronto (ready stock < target).
2. Escolhe novos temas via Trend Radar / Content Strategy sem duplicação.
3. Cria tasks e submete ao pipeline existente (webui_task).
4. Avalia Quality Score e Safety Gate após a geração.
5. Descarta/retém conteúdo inadequado (Quality < 55 ou Safety REVIEW/BLOCK).
6. Alimenta o Scheduler existente exclusivamente para YouTube (TikTok bloqueado nesta fase).
7. Mantém estoque mínimo respeitando o Growth Mode e limites diários de segurança.
8. NÃO constrói segundo pipeline; reutiliza estritamente os serviços existentes.
9. NUNCA publica diretamente: o Scheduler Worker permanece como único executor da publicação.
"""
import copy
import hashlib
import json
import math
import os
import shutil
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple, Union

from loguru import logger

from app.models import const
from app.models.schema import (
    VideoAspect,
    VideoConcatMode,
    VideoFitMode,
    VideoParams,
    VideoTransitionMode,
    _SUBTITLE_ANIMATIONS,
    _SUBTITLE_DISPLAY_MODES,
    _get_valid_ui_choice,
)
from app.services import (
    analytics,
    content_strategy,
    operator_console,
    profile_manager,
    quality_score,
    safety_gate,
    scheduler,
    trend_radar,
    voice,
    webui_task,
)
from app.utils import utils

# Estados da Máquina de Estados Autônoma
STATE_DISABLED = "disabled"
STATE_IDLE = "idle"
STATE_PLANNING = "planning"
STATE_GENERATING = "generating"
STATE_REVIEWING = "reviewing"
STATE_SCHEDULING = "scheduling"
STATE_WAITING_SCHEDULE = "waiting_schedule"
STATE_COOLDOWN = "cooldown"
STATE_BLOCKED = "blocked"
STATE_ERROR = "error"

VALID_AUTONOMOUS_STATES = {
    STATE_DISABLED,
    STATE_IDLE,
    STATE_PLANNING,
    STATE_GENERATING,
    STATE_REVIEWING,
    STATE_SCHEDULING,
    STATE_WAITING_SCHEDULE,
    STATE_COOLDOWN,
    STATE_BLOCKED,
    STATE_ERROR,
}

# Fontes de mídia permitidas sem supervisão para modo autônomo (fontes seguras/gratuitas)
ALLOWED_AUTONOMOUS_VIDEO_SOURCES = frozenset({"pexels", "pixabay", "coverr"})


class AutonomousConfigError(ValueError):
    """Erro de validação ou contrato de configuração para a produção autônoma."""
    pass


# Configurações padrão seguras
DEFAULT_AUTONOMOUS_MODE_ENABLED = False
DEFAULT_AUTONOMOUS_MAX_NEW_TASKS_PER_CYCLE = 1
DEFAULT_AUTONOMOUS_MAX_GENERATIONS_24H = 5
DEFAULT_AUTONOMOUS_CYCLE_INTERVAL_MINUTES = 15
MIN_REQUIRED_DISK_FREE_GB = 2.0
MIN_QUALITY_SCORE_FOR_AUTONOMOUS = 70.0

# Chaves de persistência em autopilot_settings
KEY_AUTONOMOUS_ENABLED = "autonomous_mode_enabled"
KEY_AUTONOMOUS_TARGET_STOCK = "autonomous_target_ready_stock"
KEY_AUTONOMOUS_MAX_TASKS_PER_CYCLE = "autonomous_max_new_tasks_per_cycle"
KEY_AUTONOMOUS_MAX_24H = "autonomous_max_generations_24h"
KEY_AUTONOMOUS_INTERVAL_MINUTES = "autonomous_cycle_interval_minutes"
KEY_AUTONOMOUS_LAST_TICK = "autonomous_last_tick"
KEY_AUTONOMOUS_STATE = "autonomous_state"
KEY_AUTONOMOUS_MESSAGE = "autonomous_message"
KEY_AUTONOMOUS_LAST_RESULT = "autonomous_last_result"
KEY_AUTONOMOUS_CURRENT_TASK_ID = "autonomous_current_task_id"
KEY_AUTONOMOUS_WAITING_TASK_ID = "autonomous_waiting_task_id"
KEY_AUTONOMOUS_LAST_ERROR = "autonomous_last_error"
KEY_AUTONOMOUS_CONSECUTIVE_REJECTIONS = "autonomous_consecutive_rejections"
KEY_AUTONOMOUS_MAX_ATTEMPTS_24H = "autonomous_max_attempts_24h"
KEY_AUTONOMOUS_LAST_NARRATIVE_STRUCTURE = "autonomous_last_narrative_structure"
KEY_AUTONOMOUS_REJECTED_NARRATIVE_STRUCTURE = "autonomous_rejected_narrative_structure"

# Chaves de persistência Global Cost Guard (Fase V12-F.5)
KEY_AUTONOMOUS_GLOBAL_MAX_24H = "autonomous_global_max_generations_24h"
KEY_AUTONOMOUS_GLOBAL_MAX_ATTEMPTS_24H = "autonomous_global_max_attempts_24h"

# Persistência e classificação única de bloqueio por saldo insuficiente no pool Google Flow
KEY_AUTONOMOUS_FLOW_CREDITS_BLOCK_SIG = "autonomous_flow_credits_block_sig"
KEY_AUTONOMOUS_FLOW_CREDITS_BLOCK_MSG = "autonomous_flow_credits_block_msg"
# Persistência e cooldown mínimo por perfil para indisponibilidade de Pesquisa na Web (Gemini Search grounding)
KEY_AUTONOMOUS_WEB_RESEARCH_COOLDOWN_UNTIL = "autonomous_web_research_cooldown_until"
KEY_AUTONOMOUS_WEB_RESEARCH_BLOCK_MSG = "autonomous_web_research_block_msg"
WEB_RESEARCH_COOLDOWN_MINUTES = 20

SQL_EXCLUDE_INSUFFICIENT_CREDITS_ATTEMPT = (
    "NOT EXISTS ("
    "SELECT 1 FROM operational_events blk "
    "WHERE blk.task_id = o.task_id "
    "  AND blk.task_id IS NOT NULL AND blk.task_id != '' "
    "  AND blk.component = 'autonomous_production' "
    "  AND blk.event_type = 'provider_unavailable_block' "
    "  AND json_valid(blk.metadata_json) = 1 "
    "  AND ("
    "    json_extract(blk.metadata_json, '$.Flow') = 'INSUFFICIENT_CREDITS'"
    "    OR json_extract(blk.metadata_json, '$.WebResearch') = 'UNAVAILABLE'"
    "  )"
    ")"
)

DEFAULT_AUTONOMOUS_MAX_CONSECUTIVE_REJECTIONS = 10
DEFAULT_AUTONOMOUS_MAX_ATTEMPTS_24H = 15
DEFAULT_AUTONOMOUS_GLOBAL_MAX_GENERATIONS_24H = 100
DEFAULT_AUTONOMOUS_GLOBAL_MAX_ATTEMPTS_24H = 100
_cycle_lock = threading.Lock()


def is_insufficient_credits_block_metadata(metadata: Any) -> bool:
    """Identifica metadados de evento provider_unavailable_block causados por saldo Flow insuficiente."""
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except Exception:
            return False
    return isinstance(metadata, dict) and metadata.get("Flow") == "INSUFFICIENT_CREDITS"


def is_web_research_unavailable_block_metadata(metadata: Any) -> bool:
    """Identifica metadados de evento provider_unavailable_block causados por pesquisa na web indisponível."""
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except Exception:
            return False
    return isinstance(metadata, dict) and metadata.get("WebResearch") == "UNAVAILABLE"


def is_non_attempt_provider_block_metadata(metadata: Any) -> bool:
    """Identifica bloqueios de provedor que NÃO devem ser contabilizados como tentativa de geração em 24h."""
    return is_insufficient_credits_block_metadata(metadata) or is_web_research_unavailable_block_metadata(metadata)


def _is_web_research_unavailable_failure(task_data: Dict[str, Any]) -> bool:
    """Identifica se uma task FAILED falhou por indisponibilidade da pesquisa na web (fail-closed)."""
    if not isinstance(task_data, dict):
        return False
    code = str(task_data.get("error_code") or task_data.get("reason") or "").strip().lower()
    if code == "web_research_unavailable":
        return True
    if task_data.get("WebResearch") == "UNAVAILABLE":
        return True
    details = task_data.get("details")
    if isinstance(details, dict):
        d_code = str(details.get("error_code") or details.get("reason") or "").strip().lower()
        if d_code == "web_research_unavailable" or details.get("WebResearch") == "UNAVAILABLE":
            return True
    err_txt = str(task_data.get("error") or "").lower()
    return "web_research_unavailable" in err_txt


def _is_insufficient_pool_credits_failure(task_data: Dict[str, Any]) -> bool:
    """Identifica se uma task FAILED falhou por falta de créditos no pool Google Flow."""
    if not isinstance(task_data, dict):
        return False
    code = str(task_data.get("error_code") or task_data.get("reason") or "").strip()
    if code == "INSUFFICIENT_POOL_CREDITS":
        return True
    details = task_data.get("details")
    if isinstance(details, dict):
        d_code = str(details.get("error_code") or details.get("reason") or "").strip()
        if d_code == "INSUFFICIENT_POOL_CREDITS":
            return True
    err_txt = str(task_data.get("error") or "")
    return "INSUFFICIENT_POOL_CREDITS" in err_txt


def _compute_flow_pool_credit_signature(
    flow_scene_count: Optional[int] = None,
    config_path: Optional[str] = None,
    runtime_path: Optional[str] = None,
) -> str:
    """Assinatura determinística do saldo/estado do pool Flow e custo exigido por vídeo."""
    from app.services import flow_account_pool
    scene_cnt = max(0, int(flow_scene_count if flow_scene_count is not None else 6))
    required_credits = scene_cnt * flow_account_pool.DEFAULT_FLOW_CREDITS_PER_SCENE
    accounts = flow_account_pool.load_accounts_config(config_path).get("accounts", [])
    acct_entries = []
    for acct in accounts:
        aid = str(acct.get("account_id") or "")
        rt = flow_account_pool.get_account_runtime(aid, runtime_path=runtime_path)
        acct_entries.append({
            "account_id": aid,
            "enabled": bool(acct.get("enabled", True)),
            "status": rt.get("status"),
            "credits_remaining": rt.get("credits_remaining"),
            "credits_source": rt.get("credits_source"),
            "credits_last_verified_at": rt.get("credits_last_verified_at"),
            "cooldown_until": rt.get("cooldown_until"),
        })
    acct_entries.sort(key=lambda item: item["account_id"])
    payload = {"required_credits": required_credits, "accounts": acct_entries}
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _resolve_profile_flow_scene_count(profile_id: Optional[str], db_path: Optional[str] = None) -> int:
    """Obtém flow_scene_count canônico do perfil sem efeitos colaterais."""
    try:
        assigned = profile_id or profile_manager.get_active_profile_id(db_path=db_path)
        ctx = profile_manager.get_generation_profile_context(profile_id=assigned, db_path=db_path)
        return max(1, int(ctx.get("flow_scene_count", 6) or 6))
    except Exception:
        return 6


def _record_flow_insufficient_credits_block(
    *,
    profile_id: Optional[str],
    message: str,
    flow_scene_count: Optional[int] = None,
    task_id: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
    db_path: Optional[str] = None,
    log_event: bool = True,
) -> Dict[str, Any]:
    """Fonte única de classificação e persistência do bloqueio por saldo Flow insuficiente."""
    _set_cycle_setting(KEY_AUTONOMOUS_STATE, STATE_BLOCKED, profile_id=profile_id, db_path=db_path)
    _set_cycle_setting(KEY_AUTONOMOUS_MESSAGE, message, profile_id=profile_id, db_path=db_path)
    _set_cycle_setting(KEY_AUTONOMOUS_LAST_RESULT, message, profile_id=profile_id, db_path=db_path)

    scene_cnt = (
        flow_scene_count
        if flow_scene_count is not None
        else _resolve_profile_flow_scene_count(profile_id, db_path=db_path)
    )
    try:
        sig = _compute_flow_pool_credit_signature(flow_scene_count=scene_cnt)
        _set_cycle_setting(KEY_AUTONOMOUS_FLOW_CREDITS_BLOCK_SIG, sig, profile_id=profile_id, db_path=db_path)
        _set_cycle_setting(KEY_AUTONOMOUS_FLOW_CREDITS_BLOCK_MSG, message, profile_id=profile_id, db_path=db_path)
    except Exception as sig_exc:
        logger.debug(f"[AUTONOMOUS_PRODUCTION] Falha ao calcular assinatura Flow credits: {sig_exc}")

    if log_event:
        meta = dict(details or {})
        meta.setdefault("Flow", "INSUFFICIENT_CREDITS")
        meta.setdefault("flow_scene_count", scene_cnt)
        operator_console.log_operational_event(
            component="autonomous_production",
            severity=operator_console.SEVERITY_ERROR,
            event_type="provider_unavailable_block",
            task_id=task_id,
            message=message,
            metadata=meta,
            db_path=db_path,
        )

    result: Dict[str, Any] = {
        "status": "blocked",
        "reason": "flow_creditos_insuficientes",
        "message": message,
        "profile_id": profile_id,
    }
    if task_id:
        result["task_id"] = task_id
    return result


def _has_web_research_block_event_for_task(
    task_id: Optional[str],
    db_path: Optional[str] = None,
) -> bool:
    """Verifica se já existe evento provider_unavailable_block de WebResearch para a task."""
    clean_tid = str(task_id or "").strip()
    if not clean_tid:
        return False
    try:
        effective_db = db_path or operator_console.get_db_path()
        with scheduler.get_connection(effective_db) as conn:
            row = conn.execute(
                """
                SELECT 1 FROM operational_events
                WHERE task_id = ?
                  AND component = 'autonomous_production'
                  AND event_type = 'provider_unavailable_block'
                  AND json_valid(metadata_json) = 1
                  AND json_extract(metadata_json, '$.WebResearch') = 'UNAVAILABLE'
                LIMIT 1;
                """,
                (clean_tid,),
            ).fetchone()
            return row is not None
    except Exception:
        return False


def record_web_research_task_block_event(
    task_id: str,
    message: str,
    *,
    failed_stage: str = "script",
    db_path: Optional[str] = None,
) -> None:
    """Registra evento provider_unavailable_block com marcador $.WebResearch='UNAVAILABLE' para uma task."""
    clean_tid = str(task_id or "").strip()
    effective_db = db_path or operator_console.get_db_path()
    if not clean_tid or _has_web_research_block_event_for_task(clean_tid, db_path=effective_db):
        return
    operator_console.log_operational_event(
        component="autonomous_production",
        severity=operator_console.SEVERITY_WARNING,
        event_type="provider_unavailable_block",
        task_id=clean_tid,
        message=message,
        metadata={
            "WebResearch": "UNAVAILABLE",
            "reason": "web_research_unavailable",
            "failed_stage": failed_stage,
        },
        db_path=effective_db,
    )


def _record_web_research_unavailable(
    *,
    profile_id: str,
    message: str,
    stage: str,
    now: datetime,
    task_id: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
    db_path: Optional[str] = None,
    log_event: bool = True,
    set_cooldown: bool = True,
    return_status: str = "idle",
    cooldown_remaining_minutes: Optional[int] = None,
) -> Dict[str, Any]:
    """Classifica, persiste estado/cooldown por perfil e registra evento de pesquisa na web indisponível."""
    _set_cycle_setting(KEY_AUTONOMOUS_STATE, STATE_BLOCKED, profile_id=profile_id, db_path=db_path)
    _set_cycle_setting(KEY_AUTONOMOUS_MESSAGE, message, profile_id=profile_id, db_path=db_path)
    _set_cycle_setting(KEY_AUTONOMOUS_LAST_RESULT, message, profile_id=profile_id, db_path=db_path)

    if set_cooldown:
        until_iso = (now + timedelta(minutes=WEB_RESEARCH_COOLDOWN_MINUTES)).isoformat()
        _set_cycle_setting(
            KEY_AUTONOMOUS_WEB_RESEARCH_COOLDOWN_UNTIL,
            until_iso,
            profile_id=profile_id,
            db_path=db_path,
        )
        _set_cycle_setting(
            KEY_AUTONOMOUS_WEB_RESEARCH_BLOCK_MSG,
            message,
            profile_id=profile_id,
            db_path=db_path,
        )

    if log_event and not _has_web_research_block_event_for_task(task_id, db_path=db_path):
        meta = dict(details or {})
        meta.setdefault("WebResearch", "UNAVAILABLE")
        meta.setdefault("reason", "web_research_unavailable")
        meta.setdefault("stage", stage)
        operator_console.log_operational_event(
            component="autonomous_production",
            severity=operator_console.SEVERITY_WARNING,
            event_type="provider_unavailable_block",
            task_id=task_id,
            message=message,
            metadata=meta,
            db_path=db_path,
        )

    result: Dict[str, Any] = {
        "status": return_status,
        "reason": "web_research_unavailable",
        "message": message,
        "profile_id": profile_id,
    }
    if task_id:
        result["task_id"] = task_id
    if cooldown_remaining_minutes is not None:
        result["cooldown_remaining_minutes"] = cooldown_remaining_minutes
    return result


# ---------------------------------------------------------------------------
# 1. Configurações Persistentes
# ---------------------------------------------------------------------------

def get_autonomous_setting(key: str, default: Any = None, db_path: Optional[str] = None) -> Any:
    """Lê configuração persistida do autonomous loop na tabela autopilot_settings."""
    return scheduler.get_setting(key, default, db_path=db_path)


def set_autonomous_setting(key: str, value: Any, db_path: Optional[str] = None) -> None:
    """Grava configuração persistida do autonomous loop na tabela autopilot_settings."""
    scheduler.set_setting(key, str(value), db_path=db_path)


def is_autonomous_mode_enabled(db_path: Optional[str] = None) -> bool:
    """Verifica se a produção autônoma está habilitada no banco."""
    val = get_autonomous_setting(KEY_AUTONOMOUS_ENABLED, str(DEFAULT_AUTONOMOUS_MODE_ENABLED), db_path=db_path)
    return str(val).lower() in ("true", "1", "yes")


def is_profile_autonomous_mode_enabled(profile_id: Optional[str] = None, db_path: Optional[str] = None) -> bool:
    """Verifica se a produção autônoma está habilitada para um perfil específico.

    O perfil padrão obedece ao switch global KEY_AUTONOMOUS_ENABLED.
    Perfis secundários possuem switch isolado (f'{KEY_AUTONOMOUS_ENABLED}:{profile_id}'),
    mantendo CONTINUOUS MODE estritamente OFF por padrão até homologação explícita.
    """
    clean_profile = str(profile_id or "").strip()
    if not clean_profile or clean_profile == profile_manager.DEFAULT_PROFILE_ID or clean_profile == "default":
        return is_autonomous_mode_enabled(db_path=db_path)
    val = get_autonomous_setting(f"{KEY_AUTONOMOUS_ENABLED}:{clean_profile}", "False", db_path=db_path)
    return str(val).lower() in ("true", "1", "yes")


def _get_cycle_setting(key: str, default: Any = None, profile_id: Optional[str] = None, db_path: Optional[str] = None) -> Any:
    clean_p = str(profile_id or "").strip()
    is_default = not clean_p or clean_p in (profile_manager.DEFAULT_PROFILE_ID, "default")
    if is_default:
        return get_autonomous_setting(key, default, db_path=db_path)
    val = get_autonomous_setting(f"{key}:{clean_p}", None, db_path=db_path)
    if val is not None:
        return val
    return default


def _set_cycle_setting(key: str, val: Any, profile_id: Optional[str] = None, db_path: Optional[str] = None) -> None:
    clean_p = str(profile_id or "").strip()
    is_default = not clean_p or clean_p in (profile_manager.DEFAULT_PROFILE_ID, "default")
    if is_default:
        set_autonomous_setting(key, val, db_path=db_path)
    else:
        set_autonomous_setting(f"{key}:{clean_p}", val, db_path=db_path)


def set_profile_autonomous_mode_enabled(profile_id: str, enabled: bool, db_path: Optional[str] = None) -> None:
    """Ativa ou desativa a produção autônoma de um perfil específico com validação de PRIMARY."""
    operator_console.require_primary_instance(db_path=db_path)
    clean_profile = str(profile_id or "").strip()
    if not clean_profile or clean_profile == profile_manager.DEFAULT_PROFILE_ID or clean_profile == "default":
        set_autonomous_mode_enabled(enabled, db_path=db_path)
        return
    val_str = "True" if enabled else "False"
    set_autonomous_setting(f"{KEY_AUTONOMOUS_ENABLED}:{clean_profile}", val_str, db_path=db_path)
    new_state = STATE_IDLE if enabled else STATE_DISABLED
    msg_state = "ativada" if enabled else "desativada"
    msg = f"Produção autônoma do perfil '{clean_profile}' {msg_state} pelo operador"
    set_autonomous_setting(f"{KEY_AUTONOMOUS_STATE}:{clean_profile}", new_state, db_path=db_path)
    set_autonomous_setting(f"{KEY_AUTONOMOUS_MESSAGE}:{clean_profile}", msg, db_path=db_path)
    operator_console.log_operational_event(
        component="autonomous_production",
        severity=operator_console.SEVERITY_INFO,
        event_type="profile_autonomous_mode_toggled",
        message=msg,
        metadata={"profile_id": clean_profile, "enabled": enabled},
        db_path=db_path,
    )
    logger.info(f"[AUTONOMOUS_PRODUCTION] {msg}")


def set_autonomous_mode_enabled(enabled: bool, db_path: Optional[str] = None) -> None:
    """Ativa ou desativa o modo autônomo com validação estrita de PRIMARY."""
    operator_console.require_primary_instance(db_path=db_path)
    val_str = "True" if enabled else "False"
    set_autonomous_setting(KEY_AUTONOMOUS_ENABLED, val_str, db_path=db_path)

    new_state = STATE_IDLE if enabled else STATE_DISABLED
    msg = "Produção autônoma ativada pelo operador" if enabled else "Produção autônoma desativada pelo operador"
    set_autonomous_setting(KEY_AUTONOMOUS_STATE, new_state, db_path=db_path)
    set_autonomous_setting(KEY_AUTONOMOUS_MESSAGE, msg, db_path=db_path)

    operator_console.log_operational_event(
        component="autonomous_production",
        severity=operator_console.SEVERITY_INFO,
        event_type="autonomous_mode_toggled",
        message=msg,
        metadata={"enabled": enabled},
        db_path=db_path,
    )
    logger.info(f"[AUTONOMOUS_PRODUCTION] {msg}")


def get_profile_growth_mode(profile_id: Optional[str] = None, db_path: Optional[str] = None) -> str:
    """Retorna o Growth Mode associado ao perfil de forma isolada."""
    clean_p = str(profile_id or "").strip()
    if clean_p and clean_p not in (profile_manager.DEFAULT_PROFILE_ID, "default"):
        try:
            prof = profile_manager.get_profile(clean_p, db_path=db_path)
            if prof and prof.get("growth_mode"):
                return str(prof.get("growth_mode")).lower().strip()
        except Exception:
            pass
    try:
        prof = profile_manager.get_profile(profile_manager.DEFAULT_PROFILE_ID, db_path=db_path)
        if prof and prof.get("growth_mode"):
            return str(prof.get("growth_mode")).lower().strip()
    except Exception:
        pass
    try:
        gm = scheduler.get_growth_mode("youtube", db_path=db_path)
        if gm:
            return str(gm).lower().strip()
    except Exception:
        pass
    return const.DEFAULT_GROWTH_MODE


def get_target_ready_stock(profile_id: Optional[str] = None, db_path: Optional[str] = None) -> int:
    """Retorna a meta de estoque pronto para um perfil específico (ou default).

    Regras V12-F.5:
    - WARMUP: default conservador = 3 (configurável de 3 a 10)
    - SCALE: default sugerido = 5 (configurável de 3 a 10)
    - Perfil default mantém fallback backward-compatible para a chave legada KEY_AUTONOMOUS_TARGET_STOCK.
    - Valores persistidos de produção não são alterados automaticamente.
    """
    clean_p = str(profile_id or "").strip()
    is_default = (not clean_p) or (clean_p in (profile_manager.DEFAULT_PROFILE_ID, "default"))

    stored = None
    if not is_default:
        stored = get_autonomous_setting(f"{KEY_AUTONOMOUS_TARGET_STOCK}:{clean_p}", None, db_path=db_path)
    else:
        if clean_p:
            stored = get_autonomous_setting(f"{KEY_AUTONOMOUS_TARGET_STOCK}:{clean_p}", None, db_path=db_path)
        if stored is None:
            stored = get_autonomous_setting(KEY_AUTONOMOUS_TARGET_STOCK, None, db_path=db_path)
        if stored is None:
            try:
                min_stock = operator_console.get_minimum_ready_stock(db_path=db_path)
                if min_stock is not None:
                    stored = min_stock
            except Exception:
                pass

    if stored is not None:
        try:
            val = int(stored)
            return max(3, min(10, val))
        except (ValueError, TypeError):
            pass

    gm = get_profile_growth_mode(clean_p, db_path=db_path)
    if gm == const.GROWTH_MODE_SCALE:
        return 5
    return 3


def set_target_ready_stock(
    target: int,
    profile_id: Optional[str] = None,
    db_path: Optional[str] = None,
) -> None:
    """Grava a meta de estoque pronto isolada por perfil, validando o intervalo [3, 10]."""
    operator_console.require_primary_instance(db_path=db_path)
    clean_p = str(profile_id or "").strip()
    clamped_target = max(3, min(10, int(target)))
    is_default = (not clean_p) or (clean_p in (profile_manager.DEFAULT_PROFILE_ID, "default"))
    if not is_default:
        set_autonomous_setting(f"{KEY_AUTONOMOUS_TARGET_STOCK}:{clean_p}", str(clamped_target), db_path=db_path)
    else:
        if clean_p:
            set_autonomous_setting(f"{KEY_AUTONOMOUS_TARGET_STOCK}:{clean_p}", str(clamped_target), db_path=db_path)
        set_autonomous_setting(KEY_AUTONOMOUS_TARGET_STOCK, str(clamped_target), db_path=db_path)


def get_max_tasks_per_cycle(db_path: Optional[str] = None) -> int:
    """Retorna o limite de novas tarefas criadas por ciclo (padrão conservador 1)."""
    val = get_autonomous_setting(KEY_AUTONOMOUS_MAX_TASKS_PER_CYCLE, str(DEFAULT_AUTONOMOUS_MAX_NEW_TASKS_PER_CYCLE), db_path=db_path)
    try:
        return min(DEFAULT_AUTONOMOUS_MAX_NEW_TASKS_PER_CYCLE, max(1, int(val)))
    except (ValueError, TypeError):
        return DEFAULT_AUTONOMOUS_MAX_NEW_TASKS_PER_CYCLE


def is_procedural_scale_profile(profile_id: Optional[str], db_path: Optional[str] = None) -> bool:
    """Verifica se o perfil corresponde a um formato procedural sem Google Flow (ex: quiz_dilemma, quiz_paper).

    Perfis procedurais operam via código local / canvas gráfico sem consumo de APIs de IA generativa
    de vídeo/imagem (como Google Flow / Nano Banana). Por isso, no modo ESCALA (SCALE), esses perfis
    são autorizados a operar com limite padrão de até 10 aprovações e 30 tentativas por 24h.
    Perfis tradicionais com Google Flow preservam limite conservador de 5 aprovações e 15 tentativas.
    """
    clean_p = str(profile_id or "").strip()
    if not clean_p or clean_p in (profile_manager.DEFAULT_PROFILE_ID, "default"):
        return False
    try:
        prof = profile_manager.get_profile(clean_p, db_path=db_path)
        if not prof:
            return False
        name = str(prof.get("name") or "").lower()
        slug = str(prof.get("slug") or "").lower()
        pid = str(prof.get("id") or "").lower()

        ctx = profile_manager.get_generation_profile_context(clean_p, db_path=db_path)
        p_fmt = str(ctx.get("video_format") or "").strip().lower()
        p_style = str(ctx.get("narrative_structure") or ctx.get("content_style") or "").strip().lower()
        flow_enabled = bool(ctx.get("flow_enabled", False))

        procedural_formats = {
            const.VIDEO_FORMAT_QUIZ_DILEMMA,
            const.VIDEO_FORMAT_QUIZ_PAPER,
            "quiz_dilemma",
            "quiz_paper",
            "quiz_escolhas_impossiveis",
            "quiz",
            "paper",
        }

        # 1. Formato editorial reconhecido diretamente como procedural
        if p_fmt in procedural_formats or any(p_fmt.startswith(f) for f in ("quiz_dilemma", "quiz_paper")):
            return True
        if p_style in procedural_formats or any(p_style.startswith(f) for f in ("quiz_dilemma", "quiz_paper")):
            return True

        # 2. Perfil identificado por nomenclatura de Quiz ou Escolhas (sem Flow)
        if "escolhas" in name or "escolhas" in slug or "escolhas" in pid:
            return True
        if ("quiz" in name or "quiz" in slug or "quiz" in pid) and not flow_enabled:
            return True

        # 3. Inspeção em settings_json caso o contexto não tenha resolvido
        settings = profile_manager.get_profile_settings(clean_p, db_path=db_path)
        raw_fmt = str(getattr(getattr(settings, "editorial", None), "video_format", "") or "").strip().lower()
        raw_style = str(
            getattr(getattr(settings, "editorial", None), "narrative_structure", "")
            or getattr(getattr(settings, "editorial", None), "content_style", "")
            or ""
        ).strip().lower()
        flow_in_settings = bool(getattr(getattr(settings, "visual", None), "flow_enabled", False))

        if raw_fmt in procedural_formats or raw_style in procedural_formats:
            return True

        # 4. Canal genérico procedural: se Flow estiver desativado e formato não for traditional
        if not flow_enabled and not flow_in_settings:
            if p_fmt and p_fmt != const.VIDEO_FORMAT_TRADITIONAL:
                return True
            if raw_fmt and raw_fmt != const.VIDEO_FORMAT_TRADITIONAL:
                return True
    except Exception:
        pass
    return False


def _is_quiz_escolhas_profile(profile_id: Optional[str], db_path: Optional[str] = None) -> bool:
    """Verifica se o perfil corresponde ao canal piloto Dose Diária de Escolhas (Quiz) ou procedural."""
    return is_procedural_scale_profile(profile_id, db_path=db_path)


def get_max_generations_24h(profile_id: Optional[str] = None, db_path: Optional[str] = None) -> int:
    """Retorna o teto de gerações aprovadas em 24h para um perfil específico (ou default).

    Regras V12-F.5 / Fail-Safe Hotfix / Missão E / Missão J:
    - Growth Mode define o TETO MÁXIMO de segurança:
      * WARMUP: approved cap = 2
      * SCALE: approved cap = 10 (Formatos procedurais autorizados a 10; tradicionais com Flow padrão 5)
    - Override persistido pode REDUZIR o teto, mas NÃO pode AUMENTAR o teto do modo.
    - Configuração isolada por perfil: autonomous_max_generations_24h:<profile_id>
    - Perfil default mantém compatibilidade com KEY_AUTONOMOUS_MAX_24H quando não houver override.
    """
    clean_p = str(profile_id or "").strip()
    is_default = (not clean_p) or (clean_p in (profile_manager.DEFAULT_PROFILE_ID, "default"))

    stored = None
    if not is_default:
        stored = get_autonomous_setting(f"{KEY_AUTONOMOUS_MAX_24H}:{clean_p}", None, db_path=db_path)
    else:
        if clean_p:
            stored = get_autonomous_setting(f"{KEY_AUTONOMOUS_MAX_24H}:{clean_p}", None, db_path=db_path)
        if stored is None:
            stored = get_autonomous_setting(KEY_AUTONOMOUS_MAX_24H, None, db_path=db_path)

    parsed_stored = None
    if stored is not None:
        try:
            parsed_stored = max(1, int(stored))
        except (ValueError, TypeError):
            parsed_stored = None

    gm = get_profile_growth_mode(clean_p, db_path=db_path)
    if gm == const.GROWTH_MODE_WARMUP:
        mode_cap = 2
        return min(parsed_stored, mode_cap) if parsed_stored is not None else mode_cap
    elif gm == const.GROWTH_MODE_SCALE:
        scale_ceiling = 10
        # Capacidade autorizada em ESCALA: Formatos procedurais (sem Flow) operam com 10/24h por padrão.
        # Demais perfis (com Google Flow) permanecem em 5 por padrão para proteção de custos de API.
        scale_default = 10 if is_procedural_scale_profile(clean_p, db_path=db_path) else 5
        return min(parsed_stored, scale_ceiling) if parsed_stored is not None else scale_default

    if parsed_stored is not None:
        return parsed_stored
    return DEFAULT_AUTONOMOUS_MAX_GENERATIONS_24H if is_default else 5


def set_max_generations_24h(
    val: int,
    profile_id: Optional[str] = None,
    db_path: Optional[str] = None,
) -> None:
    """Grava o teto de gerações aprovadas em 24h para um perfil específico."""
    operator_console.require_primary_instance(db_path=db_path)
    clean_p = str(profile_id or "").strip()
    clamped = max(1, int(val))
    is_default = (not clean_p) or (clean_p in (profile_manager.DEFAULT_PROFILE_ID, "default"))
    if not is_default:
        set_autonomous_setting(f"{KEY_AUTONOMOUS_MAX_24H}:{clean_p}", str(clamped), db_path=db_path)
    else:
        if clean_p:
            set_autonomous_setting(f"{KEY_AUTONOMOUS_MAX_24H}:{clean_p}", str(clamped), db_path=db_path)
        set_autonomous_setting(KEY_AUTONOMOUS_MAX_24H, str(clamped), db_path=db_path)


def get_cycle_interval_minutes(db_path: Optional[str] = None) -> int:
    """Retorna o intervalo entre ciclos normais em minutos."""
    val = get_autonomous_setting(KEY_AUTONOMOUS_INTERVAL_MINUTES, str(DEFAULT_AUTONOMOUS_CYCLE_INTERVAL_MINUTES), db_path=db_path)
    try:
        return max(1, int(val))
    except (ValueError, TypeError):
        return DEFAULT_AUTONOMOUS_CYCLE_INTERVAL_MINUTES


def get_consecutive_rejections(db_path: Optional[str] = None, profile_id: Optional[str] = None) -> int:
    """Retorna a contagem atual de rejeições consecutivas nos Gates."""
    clean_profile = str(profile_id or "").strip()
    if clean_profile and clean_profile != profile_manager.DEFAULT_PROFILE_ID:
        val = get_autonomous_setting(f"{KEY_AUTONOMOUS_CONSECUTIVE_REJECTIONS}:{clean_profile}", "0", db_path=db_path)
    else:
        val = get_autonomous_setting(KEY_AUTONOMOUS_CONSECUTIVE_REJECTIONS, "0", db_path=db_path)
    try:
        return max(0, int(val))
    except (ValueError, TypeError):
        return 0


def get_max_attempts_24h(profile_id: Optional[str] = None, db_path: Optional[str] = None) -> int:
    """Retorna o teto de tentativas totais de geração em 24h para um perfil específico (ou default).

    Regras V12-F.5 / Fail-Safe Hotfix:
    - Growth Mode define o TETO MÁXIMO de segurança:
      * WARMUP: attempt cap = 8
      * SCALE: attempt cap = 15
    - Override persistido pode REDUZIR o teto, mas NÃO pode AUMENTAR o teto do modo.
    - Configuração isolada por perfil: autonomous_max_attempts_24h:<profile_id>
    - Perfil default mantém compatibilidade com KEY_AUTONOMOUS_MAX_ATTEMPTS_24H quando não houver override.
    """
    clean_p = str(profile_id or "").strip()
    is_default = (not clean_p) or (clean_p in (profile_manager.DEFAULT_PROFILE_ID, "default"))

    stored = None
    if not is_default:
        stored = get_autonomous_setting(f"{KEY_AUTONOMOUS_MAX_ATTEMPTS_24H}:{clean_p}", None, db_path=db_path)
    else:
        if clean_p:
            stored = get_autonomous_setting(f"{KEY_AUTONOMOUS_MAX_ATTEMPTS_24H}:{clean_p}", None, db_path=db_path)
        if stored is None:
            stored = get_autonomous_setting(KEY_AUTONOMOUS_MAX_ATTEMPTS_24H, None, db_path=db_path)

    parsed_stored = None
    if stored is not None:
        try:
            parsed_stored = max(1, int(stored))
        except (ValueError, TypeError):
            parsed_stored = None

    gm = get_profile_growth_mode(clean_p, db_path=db_path)
    if gm == const.GROWTH_MODE_WARMUP:
        mode_cap = 8
        return min(parsed_stored, mode_cap) if parsed_stored is not None else mode_cap
    elif gm == const.GROWTH_MODE_SCALE:
        scale_attempts_ceiling = 30
        # Capacidade autorizada de tentativas em ESCALA: Formatos procedurais (sem Flow) operam com 30/24h por padrão.
        # Demais perfis (com Google Flow) permanecem em 15 por padrão para proteção de custos de API.
        scale_attempts_default = 30 if is_procedural_scale_profile(clean_p, db_path=db_path) else 15
        return min(parsed_stored, scale_attempts_ceiling) if parsed_stored is not None else scale_attempts_default

    if parsed_stored is not None:
        return parsed_stored
    return DEFAULT_AUTONOMOUS_MAX_ATTEMPTS_24H if is_default else 8


def set_max_attempts_24h(
    val: int,
    profile_id: Optional[str] = None,
    db_path: Optional[str] = None,
) -> None:
    """Grava o teto de tentativas totais em 24h para um perfil específico."""
    operator_console.require_primary_instance(db_path=db_path)
    clean_p = str(profile_id or "").strip()
    clamped = max(1, int(val))
    is_default = (not clean_p) or (clean_p in (profile_manager.DEFAULT_PROFILE_ID, "default"))
    if not is_default:
        set_autonomous_setting(f"{KEY_AUTONOMOUS_MAX_ATTEMPTS_24H}:{clean_p}", str(clamped), db_path=db_path)
    else:
        if clean_p:
            set_autonomous_setting(f"{KEY_AUTONOMOUS_MAX_ATTEMPTS_24H}:{clean_p}", str(clamped), db_path=db_path)
        set_autonomous_setting(KEY_AUTONOMOUS_MAX_ATTEMPTS_24H, str(clamped), db_path=db_path)


def get_global_max_generations_24h(db_path: Optional[str] = None) -> int:
    """Retorna o teto global de gerações aprovadas em 24h somando todos os perfis."""
    val = get_autonomous_setting(KEY_AUTONOMOUS_GLOBAL_MAX_24H, str(DEFAULT_AUTONOMOUS_GLOBAL_MAX_GENERATIONS_24H), db_path=db_path)
    try:
        return max(1, int(val))
    except (ValueError, TypeError):
        return DEFAULT_AUTONOMOUS_GLOBAL_MAX_GENERATIONS_24H


def set_global_max_generations_24h(max_gen: int, db_path: Optional[str] = None) -> None:
    """Define o teto global de gerações aprovadas em 24h somando todos os perfis (clamped até 100)."""
    operator_console.require_primary_instance(db_path=db_path)
    clamped = max(1, min(int(max_gen), 100))
    set_autonomous_setting(KEY_AUTONOMOUS_GLOBAL_MAX_24H, str(clamped), db_path=db_path)


def get_global_max_attempts_24h(db_path: Optional[str] = None) -> int:
    """Retorna o teto global de tentativas de geração em 24h somando todos os perfis."""
    val = get_autonomous_setting(KEY_AUTONOMOUS_GLOBAL_MAX_ATTEMPTS_24H, str(DEFAULT_AUTONOMOUS_GLOBAL_MAX_ATTEMPTS_24H), db_path=db_path)
    try:
        return max(1, int(val))
    except (ValueError, TypeError):
        return DEFAULT_AUTONOMOUS_GLOBAL_MAX_ATTEMPTS_24H


def set_global_max_attempts_24h(max_att: int, db_path: Optional[str] = None) -> None:
    """Define o teto global de tentativas de geração em 24h somando todos os perfis (clamped até 100)."""
    operator_console.require_primary_instance(db_path=db_path)
    clamped = max(1, min(int(max_att), 100))
    set_autonomous_setting(KEY_AUTONOMOUS_GLOBAL_MAX_ATTEMPTS_24H, str(clamped), db_path=db_path)


def resolve_autonomous_youtube_channel(profile_id: str, db_path: Optional[str] = None) -> Optional[str]:
    """Resolve com segurança o canal YouTube ativo do perfil.

    Retorna o channel_id somente se houver exatamente um canal habilitado
    para a plataforma 'youtube' em um perfil ativo. Caso contrário (0 ou múltiplos),
    retorna None para garantir isolamento estrito e fail-safe para baseline.
    """
    clean_profile = str(profile_id or "").strip()
    if not clean_profile:
        return None
    try:
        with scheduler.get_connection(db_path) as conn:
            ch_rows = conn.execute(
                "SELECT c.id FROM publishing_channels c JOIN content_profiles p ON p.id = c.profile_id "
                "WHERE c.platform = 'youtube' AND c.profile_id = ? AND c.is_enabled = 1 AND p.is_active = 1",
                (clean_profile,),
            ).fetchall()
            if len(ch_rows) == 1:
                return str(ch_rows[0][0])
    except Exception:
        pass
    return None


def resolve_autonomous_primary_channel(profile_id: str, db_path: Optional[str] = None) -> Optional[str]:
    """Resolve com segurança o canal primário ativo do perfil (YouTube se houver, senão TikTok se houver).

    Retorna o channel_id somente se houver exatamente um canal habilitado
    para a plataforma ativa em um perfil ativo. Caso contrário, retorna None.
    """
    clean_profile = str(profile_id or "").strip()
    if not clean_profile:
        return None
    active_plats = get_channel_active_platforms(clean_profile, db_path=db_path)
    if "youtube" in active_plats:
        return resolve_autonomous_youtube_channel(clean_profile, db_path=db_path)
    if "tiktok" in active_plats:
        try:
            with scheduler.get_connection(db_path) as conn:
                ch_rows = conn.execute(
                    "SELECT c.id FROM publishing_channels c JOIN content_profiles p ON p.id = c.profile_id "
                    "WHERE c.platform = 'tiktok' AND c.profile_id = ? AND c.is_enabled = 1 AND p.is_active = 1",
                    (clean_profile,),
                ).fetchall()
                if len(ch_rows) == 1:
                    return str(ch_rows[0][0])
        except Exception:
            pass
    return None



def get_channel_last_narrative_structure(
    profile_id: str,
    channel_id: Optional[str],
    db_path: Optional[str] = None,
) -> Optional[str]:
    """Recupera a última estrutura narrativa isolada por perfil e canal."""
    clean_profile = str(profile_id or "").strip()
    clean_channel = str(channel_id or "").strip()
    if clean_profile and clean_channel:
        scoped_key = f"{KEY_AUTONOMOUS_LAST_NARRATIVE_STRUCTURE}:{clean_profile}:{clean_channel}"
        val = get_autonomous_setting(scoped_key, None, db_path=db_path)
        if val:
            return val
    if clean_profile == profile_manager.DEFAULT_PROFILE_ID:
        return get_autonomous_setting(KEY_AUTONOMOUS_LAST_NARRATIVE_STRUCTURE, None, db_path=db_path)
    return None


def set_channel_last_narrative_structure(
    profile_id: str,
    channel_id: Optional[str],
    structure: str,
    db_path: Optional[str] = None,
) -> None:
    """Persiste a última estrutura narrativa isolada por perfil e canal."""
    clean_profile = str(profile_id or "").strip()
    clean_channel = str(channel_id or "").strip()
    if clean_profile and clean_channel:
        scoped_key = f"{KEY_AUTONOMOUS_LAST_NARRATIVE_STRUCTURE}:{clean_profile}:{clean_channel}"
        set_autonomous_setting(scoped_key, structure, db_path=db_path)
    if clean_profile == profile_manager.DEFAULT_PROFILE_ID or not clean_profile:
        set_autonomous_setting(KEY_AUTONOMOUS_LAST_NARRATIVE_STRUCTURE, structure, db_path=db_path)


def get_channel_rejected_narrative_structure(
    profile_id: str,
    channel_id: Optional[str],
    db_path: Optional[str] = None,
) -> Optional[str]:
    clean_profile = str(profile_id or "").strip()
    clean_channel = str(channel_id or "").strip()
    if clean_profile and clean_channel:
        scoped_key = f"{KEY_AUTONOMOUS_REJECTED_NARRATIVE_STRUCTURE}:{clean_profile}:{clean_channel}"
        val = get_autonomous_setting(scoped_key, None, db_path=db_path)
        if val:
            return val
    if clean_profile == profile_manager.DEFAULT_PROFILE_ID:
        return get_autonomous_setting(KEY_AUTONOMOUS_REJECTED_NARRATIVE_STRUCTURE, None, db_path=db_path)
    return None


def set_channel_rejected_narrative_structure(
    profile_id: str,
    channel_id: Optional[str],
    structure: str,
    db_path: Optional[str] = None,
) -> None:
    clean_profile = str(profile_id or "").strip()
    clean_channel = str(channel_id or "").strip()
    if clean_profile and clean_channel:
        scoped_key = f"{KEY_AUTONOMOUS_REJECTED_NARRATIVE_STRUCTURE}:{clean_profile}:{clean_channel}"
        set_autonomous_setting(scoped_key, structure, db_path=db_path)
    if clean_profile == profile_manager.DEFAULT_PROFILE_ID or not clean_profile:
        set_autonomous_setting(KEY_AUTONOMOUS_REJECTED_NARRATIVE_STRUCTURE, structure, db_path=db_path)


# ---------------------------------------------------------------------------
# 2. Telemetria e Status
# ---------------------------------------------------------------------------

class SingleFlightCache:
    """Thread-safe single-flight + TTL in-memory cache for API read paths."""

    def __init__(self, ttl_seconds: float = 12.0):
        self.ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._cache: Dict[Any, Tuple[float, Any]] = {}
        self._inflight: Dict[Any, threading.Event] = {}
        self._last_read_ts: float = 0.0

    def record_read(self) -> None:
        """Registra leitura da API para tracking de atividade recente."""
        with self._lock:
            self._last_read_ts = time.monotonic()

    def get_last_read_ts(self) -> float:
        with self._lock:
            return self._last_read_ts

    def is_active_recently(self, max_idle_seconds: float = 60.0) -> bool:
        """Verifica se o cache foi lido pela API nos últimos max_idle_seconds."""
        with self._lock:
            if self._last_read_ts <= 0:
                return False
            return (time.monotonic() - self._last_read_ts) <= max_idle_seconds

    def get_or_compute(self, key: Any, compute_fn, fresh: bool = False):
        if fresh:
            return compute_fn()

        now = time.monotonic()
        with self._lock:
            self._last_read_ts = now
            if key in self._cache:
                ts, val = self._cache[key]
                if (now - ts) < self.ttl_seconds:
                    return copy.deepcopy(val)
            if key in self._inflight:
                event = self._inflight[key]
                wait_on_inflight = True
            else:
                event = threading.Event()
                self._inflight[key] = event
                wait_on_inflight = False

        if wait_on_inflight:
            event.wait(timeout=30.0)
            with self._lock:
                if key in self._cache:
                    return copy.deepcopy(self._cache[key][1])
            return compute_fn()

        try:
            res = compute_fn()
            with self._lock:
                self._cache[key] = (time.monotonic(), copy.deepcopy(res))
            return res
        finally:
            with self._lock:
                self._inflight.pop(key, None)
                event.set()

    def refresh(self, key: Any, compute_fn):
        """Calcula e atualiza o cache atomicamente, respeitando single-flight.

        Usado pelo warmer para repovoar o cache da API sem depender de chamada de tela.
        Não atualiza _last_read_ts (apenas leituras de consumidores contam como atividade).
        """
        with self._lock:
            if key in self._inflight:
                event = self._inflight[key]
                wait_on_inflight = True
            else:
                event = threading.Event()
                self._inflight[key] = event
                wait_on_inflight = False

        if wait_on_inflight:
            event.wait(timeout=30.0)
            with self._lock:
                if key in self._cache:
                    return copy.deepcopy(self._cache[key][1])
            return self.refresh(key, compute_fn)

        try:
            res = compute_fn()
            with self._lock:
                self._cache[key] = (time.monotonic(), copy.deepcopy(res))
            return res
        finally:
            with self._lock:
                self._inflight.pop(key, None)
                event.set()

    def invalidate(self) -> None:
        with self._lock:
            self._cache.clear()


_API_READY_STOCK_CACHE = SingleFlightCache(ttl_seconds=12.0)


def invalidate_autonomous_ready_stock_cache() -> None:
    """Invalida o cache single-flight da API quando tarefas ou canais são alterados."""
    _API_READY_STOCK_CACHE.invalidate()


class ReadyStockCacheWarmer(threading.Thread):
    """Thread daemon que pré-aquece no boot e renova o cache de estoque em segundo plano antes de vencer."""

    def __init__(
        self,
        interval_seconds: float = 8.0,
        task_base_dir: Optional[str] = None,
        db_path: Optional[str] = None,
    ):
        super().__init__(name="ReadyStockCacheWarmer", daemon=True)
        self.interval_seconds = interval_seconds
        self.task_base_dir = task_base_dir
        self.db_path = db_path
        self._stop_event = threading.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        logger.info(
            f"[STOCK_CACHE_WARMER] Warmer ativo (intervalo: {self.interval_seconds}s, daemon=True)."
        )
        # 1. Warmup imediato de boot em segundo plano (popula o cache sem simular leitura de tela)
        try:
            get_autonomous_ready_stock(
                task_base_dir=self.task_base_dir,
                db_path=self.db_path,
                warm_refresh=True,
            )
            logger.info("[STOCK_CACHE_WARMER] Pré-aquecimento inicial de boot concluído.")
        except Exception as exc:
            logger.debug(f"[STOCK_CACHE_WARMER] Erro no pré-aquecimento inicial: {exc}")

        # 2. Renovação proativa do cache antes do vencimento do TTL de 12s, apenas se ativo recentemente (< 60s)
        while not self._stop_event.wait(self.interval_seconds):
            if not _API_READY_STOCK_CACHE.is_active_recently(max_idle_seconds=60.0):
                logger.debug("[STOCK_CACHE_WARMER] Cache ocioso (>60s sem leitura da API); pulando renovação.")
                continue
            try:
                get_autonomous_ready_stock(
                    task_base_dir=self.task_base_dir,
                    db_path=self.db_path,
                    warm_refresh=True,
                )
                logger.debug("[STOCK_CACHE_WARMER] Cache de estoque renovado proativamente.")
            except Exception as exc:
                logger.debug(f"[STOCK_CACHE_WARMER] Erro na renovação proativa: {exc}")
        logger.info("[STOCK_CACHE_WARMER] Warmer de estoque finalizado.")


_GLOBAL_CACHE_WARMER: Optional[ReadyStockCacheWarmer] = None
_GLOBAL_CACHE_WARMER_LOCK = threading.Lock()


def start_ready_stock_cache_warmer(
    interval_seconds: float = 8.0,
    task_base_dir: Optional[str] = None,
    db_path: Optional[str] = None,
) -> ReadyStockCacheWarmer:
    """Inicia a thread daemon de pre-warm e renovação proativa em background."""
    global _GLOBAL_CACHE_WARMER
    with _GLOBAL_CACHE_WARMER_LOCK:
        if _GLOBAL_CACHE_WARMER is None or not _GLOBAL_CACHE_WARMER.is_alive():
            warmer = ReadyStockCacheWarmer(
                interval_seconds=interval_seconds,
                task_base_dir=task_base_dir,
                db_path=db_path,
            )
            warmer.start()
            _GLOBAL_CACHE_WARMER = warmer
        return _GLOBAL_CACHE_WARMER


def stop_ready_stock_cache_warmer() -> None:
    """Para a thread daemon de cache warmer."""
    global _GLOBAL_CACHE_WARMER
    with _GLOBAL_CACHE_WARMER_LOCK:
        if _GLOBAL_CACHE_WARMER is not None:
            _GLOBAL_CACHE_WARMER.stop()
            _GLOBAL_CACHE_WARMER = None


def get_autonomous_ready_stock(
    task_base_dir: Optional[str] = None,
    db_path: Optional[str] = None,
    profile_id: Optional[str] = None,
    channel_id: Optional[str] = None,
    fresh: bool = True,
    warm_refresh: bool = False,
) -> Dict[str, Any]:
    """Calcula o estoque pronto elegível para o loop autônomo (fail-closed em Safety e Quality).

    Garante que:
    - Tarefa em TASK_STATE_COMPLETE com vídeo físico existente em disco.
    - Safety PASS explícito.
    - Quality assessment existente com quality_score >= 70 e quality_label em ('GOOD', 'STRONG').
    - Ausência de Quality assessment é fail-closed (não conta no estoque autônomo).
    - Tarefa ainda não publicada na plataforma de destino do perfil.
    - Aprovação e destinos persistidos; perfil ativo e canal habilitado.
    - MemoryState vazio não elimina aprovações recuperáveis.
    - Isolamento estrito por perfil e canal se especificados.
    """
    from app.services import operator_console
    rp_cache = operator_console.get_render_pass_cache()
    base_cache_key = (
        "autonomous_ready_stock_base",
        os.path.abspath(task_base_dir or utils.task_dir()),
        os.path.abspath(scheduler.get_db_path(db_path)),
    )
    plats_by_prof: Dict[Optional[str], List[str]] = {}

    def _compute_base_eligible() -> Tuple[List[Dict[str, Any]], Dict[Optional[str], List[str]]]:
        local_plats_by_prof: Dict[Optional[str], List[str]] = {}
        scheduler.init_db(db_path)
        quality_score.init_quality_db(db_path)
        with scheduler.get_connection(db_path) as conn:
            rows = conn.execute(
                "SELECT ms.task_id, tp.profile_id "
                "FROM monetization_safety ms "
                "LEFT JOIN task_profiles tp ON tp.task_id = ms.task_id "
                "WHERE ms.safety_status = 'PASS' "
                "ORDER BY ms.checked_at, ms.task_id"
            ).fetchall()
            excluded_yt = {r["task_id"] for r in conn.execute(
                "SELECT task_id FROM publication_events WHERE platform='youtube' AND status='success' "
                "UNION SELECT task_id FROM scheduled_posts WHERE platform='youtube' "
                "AND status IN ('published', 'cancelled')"
            )}
            excluded_tt = {r["task_id"] for r in conn.execute(
                "SELECT task_id FROM publication_events WHERE platform='tiktok' AND status='success' "
                "UNION SELECT task_id FROM scheduled_posts WHERE platform='tiktok' "
                "AND status IN ('published', 'cancelled')"
            )}

            # Batch loading de tabelas auxiliares para evitar consultas O(N) por task
            candidate_tids = [r["task_id"] for r in rows]
            safety_map: Dict[str, Dict[str, Any]] = {}
            quality_map: Dict[str, Dict[str, Any]] = {}
            hr_map: Dict[str, Dict[str, Any]] = {}
            qsh_map: Dict[str, str] = {}
            task_plats_map: Dict[str, List[str]] = {}
            task_prof_map: Dict[str, str] = {}
            adverse_copyright: Set[str] = set()

            if candidate_tids:
                # 1. Carrega monetization_safety em lote
                chunks = [candidate_tids[i:i+400] for i in range(0, len(candidate_tids), 400)]
                for chunk in chunks:
                    ph = ",".join("?" * len(chunk))
                    for sr in conn.execute(f"SELECT * FROM monetization_safety WHERE task_id IN ({ph});", chunk).fetchall():
                        sd = dict(sr)
                        sd["safety_reasons"] = [r.strip() for r in (sd.get("safety_reasons") or "").split(";") if r.strip()]
                        safety_map[sd["task_id"]] = sd

                    # 2. Carrega content_quality_scores mais recentes em lote
                    q_rows = conn.execute(
                        f"SELECT task_id, quality_score, quality_label FROM content_quality_scores "
                        f"WHERE task_id IN ({ph}) ORDER BY created_at DESC, id DESC;", chunk
                    ).fetchall()
                    for qr in q_rows:
                        qid = qr["task_id"]
                        if qid not in quality_map:
                            quality_map[qid] = {"quality_score": qr["quality_score"], "quality_label": qr["quality_label"]}

                    # 3. Carrega operator_video_reviews (APPROVED) em lote
                    has_review = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='operator_video_reviews';").fetchone()
                    if has_review:
                        for hr in conn.execute(
                            f"SELECT task_id, decision, operator_id, approved_below_threshold FROM operator_video_reviews "
                            f"WHERE task_id IN ({ph}) AND decision = 'APPROVED';", chunk
                        ).fetchall():
                            hr_map[hr["task_id"]] = dict(hr)

                    # 4. Carrega quiz_safety_history em lote
                    has_qsh = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='quiz_safety_history';").fetchone()
                    if has_qsh:
                        for qr in conn.execute(f"SELECT task_id, safety_status FROM quiz_safety_history WHERE task_id IN ({ph});", chunk).fetchall():
                            qsh_map[qr["task_id"]] = qr["safety_status"]

                    # 5. Carrega task_platforms em lote
                    for tr in conn.execute(f"SELECT task_id, platform FROM task_platforms WHERE task_id IN ({ph});", chunk).fetchall():
                        task_plats_map.setdefault(tr["task_id"], []).append(tr["platform"])

                    # 6. Carrega task_profiles em lote
                    for tpr in conn.execute(f"SELECT task_id, profile_id FROM task_profiles WHERE task_id IN ({ph});", chunk).fetchall():
                        task_prof_map[tpr["task_id"]] = tpr["profile_id"]

            # 7. Status de direitos autorais adverso pré-computado com semântica canônica idêntica
            from app.services import copyright_gate
            batch_cp_statuses = copyright_gate.get_batch_publication_copyright_status(
                candidate_tids, db_path=db_path, conn=conn
            )
            adverse_copyright: Set[str] = {
                tid for tid, st in batch_cp_statuses.items()
                if st in (
                    copyright_gate.COPYRIGHT_STATUS_CLAIMED,
                    copyright_gate.COPYRIGHT_STATUS_BLOCKED,
                    copyright_gate.COPYRIGHT_STATUS_STRIKE,
                )
            }

        # Perfis e canais ativos pré-carregados
        all_profiles = {p["id"]: dict(p) for p in profile_manager.list_profiles(db_path=db_path)}
        all_channels = profile_manager.list_channels(db_path=db_path)
        channels_by_prof: Dict[str, List[Dict[str, Any]]] = {}
        for c in all_channels:
            channels_by_prof.setdefault(c.get("profile_id"), []).append(dict(c))

        batch_ctx = {
            "safety": safety_map,
            "quality": quality_map,
            "human_review": hr_map,
            "quiz_safety": qsh_map,
            "task_platforms": task_plats_map,
            "task_profiles": task_prof_map,
            "adverse_copyright": adverse_copyright,
            "copyright_statuses": batch_cp_statuses,
            "profiles": all_profiles,
            "channels_by_prof": channels_by_prof,
            "plats_by_prof": local_plats_by_prof,
            "settings": {
                "youtube_enabled": scheduler.get_setting("youtube_enabled", "true", db_path=db_path).lower() == "true",
                "tiktok_enabled": scheduler.get_setting("tiktok_enabled", "true", db_path=db_path).lower() == "true",
            },
        }

        for row in rows:
            t_prof = row["profile_id"] or task_prof_map.get(row["task_id"]) or profile_manager.get_task_profile_id(row["task_id"], db_path=db_path)
            if t_prof not in local_plats_by_prof:
                local_plats_by_prof[t_prof] = get_channel_active_platforms(t_prof, db_path=db_path)

        def _evaluate_candidate(row):
            tid = row["task_id"]
            t_prof = row["profile_id"] or task_prof_map.get(tid)
            t_plats = local_plats_by_prof.get(t_prof) or []
            if not t_plats:
                return None
            if "youtube" in t_plats:
                if tid in excluded_yt:
                    return None
            elif "tiktok" in t_plats:
                if tid in excluded_tt:
                    return None
            else:
                return None

            try:
                t = _recover_waiting_task(tid, db_path, task_base_dir, batch_context=batch_ctx)
            except (ValueError, TypeError, OSError):
                return None

            if "tiktok" in t_plats:
                tt_check = check_asset_eligibility_for_destination(t, "tiktok", db_path=db_path, batch_context=batch_ctx)
                t["is_tiktok_eligible"] = bool(tt_check.get("eligible"))
                if "youtube" not in t_plats and not t["is_tiktok_eligible"]:
                    return None
            else:
                t["is_tiktok_eligible"] = False

            return t

        if len(rows) > 4:
            from concurrent.futures import ThreadPoolExecutor
            max_workers = min(4, os.cpu_count() or 4)
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                results = list(pool.map(_evaluate_candidate, rows))
            eligible_list = [t for t in results if t is not None]
        else:
            eligible_list = []
            for row in rows:
                t = _evaluate_candidate(row)
                if t is not None:
                    eligible_list.append(t)

        return eligible_list, local_plats_by_prof

    if rp_cache is not None and base_cache_key in rp_cache and not warm_refresh:
        base_eligible = rp_cache[base_cache_key]
    else:
        if warm_refresh:
            base_eligible, plats_by_prof = _API_READY_STOCK_CACHE.refresh(
                base_cache_key, _compute_base_eligible
            )
        elif fresh:
            base_eligible, plats_by_prof = _compute_base_eligible()
        else:
            base_eligible, plats_by_prof = _API_READY_STOCK_CACHE.get_or_compute(
                base_cache_key, _compute_base_eligible, fresh=False
            )
        if rp_cache is not None:
            rp_cache[base_cache_key] = base_eligible

    eligible = []
    clean_profile = str(profile_id or "").strip()
    clean_channel = str(channel_id or "").strip()
    for t in base_eligible:
        if clean_profile and t.get("profile_id") != clean_profile:
            continue
        if clean_channel and t.get("channel_id") != clean_channel:
            continue
        eligible.append(dict(t))
    target = get_target_ready_stock(profile_id=clean_profile, db_path=db_path)
    tt_count = 0
    yt_count = 0
    for t in eligible:
        t_prof = t.get("profile_id")
        t_plats = plats_by_prof.get(t_prof) or get_channel_active_platforms(t_prof, db_path=db_path)
        if "youtube" in t_plats:
            yt_count += 1
        if "tiktok" in t_plats:
            if "is_tiktok_eligible" in t:
                if t["is_tiktok_eligible"]:
                    tt_count += 1
            else:
                tt_check = check_asset_eligibility_for_destination(t, "tiktok", db_path=db_path)
                if tt_check.get("eligible"):
                    tt_count += 1
    return {
        "ready_count": len(eligible),
        "youtube_count": yt_count,
        "tiktok_count": tt_count,
        "target_stock": target,
        "is_below_target": len(eligible) < target,
        "ready_tasks": eligible,
        "youtube_ready": eligible,
    }


def get_autonomous_status(
    db_path: Optional[str] = None,
    profile_id: Optional[str] = None,
    channel_id: Optional[str] = None,
    include_canonical_status: bool = True,
) -> Dict[str, Any]:
    """Retorna snapshot completo da telemetria de produção autônoma para UI e diagnósticos."""
    scheduler.init_db(db_path)
    target_profile = profile_id or profile_manager.get_active_profile_id(db_path=db_path)
    target_channel = channel_id or resolve_autonomous_primary_channel(target_profile, db_path=db_path)

    enabled = is_profile_autonomous_mode_enabled(target_profile, db_path=db_path)
    state = _get_cycle_setting(KEY_AUTONOMOUS_STATE, STATE_DISABLED if not enabled else STATE_IDLE, profile_id=target_profile, db_path=db_path)
    sched_settings = scheduler.get_all_settings(db_path=db_path)
    is_sched = bool(sched_settings.get("scheduler_enabled", False))
    if not enabled:
        state = STATE_DISABLED
    default_msg = "Aguardando próximo ciclo" if enabled else (
        f"Agendamento ativo para perfil '{target_profile}' (produção autônoma pausada)." if is_sched
        else f"Produção autônoma desativada para perfil '{target_profile}'."
    )
    message = _get_cycle_setting(KEY_AUTONOMOUS_MESSAGE, default_msg, profile_id=target_profile, db_path=db_path)
    last_result = _get_cycle_setting(KEY_AUTONOMOUS_LAST_RESULT, "Nenhum ciclo executado ainda", profile_id=target_profile, db_path=db_path)
    last_tick = _get_cycle_setting(KEY_AUTONOMOUS_LAST_TICK, None, profile_id=target_profile, db_path=db_path)
    last_error = _get_cycle_setting(KEY_AUTONOMOUS_LAST_ERROR, None, profile_id=target_profile, db_path=db_path)
    current_task_id = _get_cycle_setting(KEY_AUTONOMOUS_CURRENT_TASK_ID, None, profile_id=target_profile, db_path=db_path)
    waiting_task_id = _get_cycle_setting(KEY_AUTONOMOUS_WAITING_TASK_ID, None, profile_id=target_profile, db_path=db_path)

    # Scoping de current_task_id e waiting_task_id para o perfil alvo
    if current_task_id:
        task_prof = profile_manager.get_task_profile_id(current_task_id, db_path=db_path)
        if not task_prof:
            from app.services import state as sm
            t_obj = sm.state.get_task(current_task_id) or {}
            task_prof = t_obj.get("profile_id")
        is_default_target = not target_profile or target_profile in (profile_manager.DEFAULT_PROFILE_ID, "default")
        if is_default_target:
            if task_prof and task_prof not in (profile_manager.DEFAULT_PROFILE_ID, "default"):
                current_task_id = None
        else:
            if task_prof and task_prof != target_profile:
                current_task_id = None

    if waiting_task_id:
        task_prof = profile_manager.get_task_profile_id(waiting_task_id, db_path=db_path)
        if not task_prof:
            from app.services import state as sm
            t_obj = sm.state.get_task(waiting_task_id) or {}
            task_prof = t_obj.get("profile_id")
        is_default_target = not target_profile or target_profile in (profile_manager.DEFAULT_PROFILE_ID, "default")
        if is_default_target:
            if task_prof and task_prof not in (profile_manager.DEFAULT_PROFILE_ID, "default"):
                waiting_task_id = None
        else:
            if task_prof and task_prof != target_profile:
                waiting_task_id = None

    # Contagem de gerações nas últimas 24h
    generated_today = count_generations_in_last_24h(db_path=db_path, profile_id=target_profile, channel_id=target_channel)
    attempts_today = count_generation_attempts_in_last_24h(db_path=db_path, profile_id=target_profile)
    max_24h = get_max_generations_24h(profile_id=target_profile, db_path=db_path)
    max_att = get_max_attempts_24h(profile_id=target_profile, db_path=db_path)
    consecutive_rejections = get_consecutive_rejections(db_path=db_path, profile_id=target_profile)

    # Estoque atual e meta (estritamente elegível para YouTube e para o perfil selecionado).
    # Não mascarar falha de leitura de estoque como 0: propagar None.
    try:
        stock_info = get_autonomous_ready_stock(db_path=db_path, profile_id=target_profile, channel_id=target_channel)
        target_stock = stock_info["target_stock"]
        ready_count = stock_info["ready_count"]
        yt_ready_count = stock_info["youtube_count"]
        is_below_target = stock_info["is_below_target"]
    except Exception as exc:
        logger.warning(f"[AUTONOMOUS] Falha ao ler estoque pronto para o perfil '{target_profile}': {exc}")
        try:
            target_stock = get_target_ready_stock(profile_id=target_profile, db_path=db_path)
        except Exception:
            target_stock = 3
        ready_count = None
        yt_ready_count = None
        is_below_target = None

    # Global Cost Guard snapshot
    global_approved = count_all_profiles_generations_24h(db_path=db_path)
    global_max_gen = get_global_max_generations_24h(db_path=db_path)
    global_attempts = count_all_profiles_attempts_24h(db_path=db_path)
    global_max_att = get_global_max_attempts_24h(db_path=db_path)

    # Próximo ciclo previsto
    interval_min = get_cycle_interval_minutes(db_path=db_path)
    next_cycle_iso = None
    if last_tick:
        try:
            last_dt = scheduler._from_iso(last_tick)
            next_dt = last_dt + timedelta(minutes=interval_min)
            next_cycle_iso = scheduler._to_iso(next_dt)
        except Exception:
            pass

    # Status canônico via helper único de operator_console (ignorado em loops que já possuem status_map)
    canonical_status = None
    if include_canonical_status:
        try:
            from app.services import operator_console
            st_map = operator_console.get_channel_status_map(db_path=db_path)
            canonical_status = st_map.get(target_profile)
        except Exception as exc:
            logger.warning(f"[AUTONOMOUS] Erro ao obter canonical_status para '{target_profile}': {exc}")

    return {
        "autonomous_mode_enabled": enabled,
        "canonical_status": canonical_status,
        "state": state,
        "message": message,
        "last_result": last_result,
        "last_tick": last_tick,
        "next_cycle_at": next_cycle_iso,
        "last_error": last_error,
        "current_task_id": current_task_id,
        "waiting_task_id": waiting_task_id,
        "ready_stock_total": ready_count,
        "target_ready_stock": target_stock,
        "youtube_ready_count": yt_ready_count,
        "is_below_target": is_below_target,
        "generated_today_24h": generated_today,
        "max_generations_24h": max_24h,
        "generation_attempts_24h": attempts_today,
        "max_attempts_24h": max_att,
        "global_approved_24h": global_approved,
        "global_max_generations_24h": global_max_gen,
        "global_attempts_24h": global_attempts,
        "global_max_attempts_24h": global_max_att,
        "consecutive_rejections": consecutive_rejections,
        "max_tasks_per_cycle": get_max_tasks_per_cycle(db_path=db_path),
        "cycle_interval_minutes": interval_min,
        "profile_id": target_profile,
        "channel_id": target_channel,
    }


def count_generations_in_last_24h(now: Optional[datetime] = None, db_path: Optional[str] = None, profile_id: Optional[str] = None, channel_id: Optional[str] = None) -> int:
    """Conta quantas gerações APROVADAS foram concluídas pelo autonomous loop nas últimas 24 horas.

    Separa tentativas/rejeições de vídeos aprovados/prontos para assegurar que
    rejeições não impeçam a fábrica de repor o estoque até a meta.
    Mantém isolamento por perfil e canal sem quebrar compatibilidade com eventos legados.
    """
    scheduler.init_db(db_path)
    try:
        operator_console.init_operator_db(db_path)
    except Exception:
        pass
    now_utc = scheduler._normalize_utc(now)
    since_iso = scheduler._to_iso(now_utc - timedelta(hours=24))

    clean_profile = str(profile_id or "").strip()
    clean_channel = str(channel_id or "").strip()
    is_default = (not clean_profile) or (clean_profile == profile_manager.DEFAULT_PROFILE_ID) or (clean_profile == "default")

    try:
        from app.services import operator_console
        rp_cache = operator_console.get_render_pass_cache()
        if rp_cache is not None and not clean_channel:
            batch = rp_cache.get(("app_24h_batch", scheduler.get_db_path(db_path)))
            if batch is not None:
                if not clean_profile or is_default:
                    return int(batch.get("default", 0))
                return int(batch.get(clean_profile, 0))
    except Exception:
        pass

    try:
        with scheduler.get_connection(db_path) as conn:
            if clean_channel:
                row = conn.execute(
                    """
                    SELECT count(DISTINCT COALESCE(NULLIF(o.task_id, ''), CAST(o.id AS TEXT)))
                    FROM operational_events o
                    LEFT JOIN scheduled_posts sp ON sp.task_id = o.task_id
                    LEFT JOIN task_profiles tp ON tp.task_id = o.task_id
                    WHERE o.component = 'autonomous_production'
                      AND (
                          o.event_type = 'generation_approved'
                          OR (
                              o.event_type IN ('task_approved_and_scheduled', 'task_waiting_schedule')
                              AND EXISTS (
                                  SELECT 1
                                  FROM operational_events og
                                  WHERE og.component = 'autonomous_production'
                                    AND og.event_type = 'generation_started'
                                    AND og.task_id = o.task_id
                                    AND og.task_id IS NOT NULL
                                    AND og.task_id != ''
                                    AND og.timestamp >= ?
                              )
                          )
                      )
                      AND (
                          sp.channel_id = ?
                          OR (o.metadata_json IS NOT NULL AND json_extract(o.metadata_json, '$.channel_id') = ?)
                          OR (
                              sp.channel_id IS NULL
                              AND (o.metadata_json IS NULL OR json_extract(o.metadata_json, '$.channel_id') IS NULL)
                              AND tp.profile_id = (SELECT pc.profile_id FROM publishing_channels pc WHERE pc.id = ? AND pc.is_enabled = 1)
                              AND (
                                  SELECT count(*)
                                  FROM publishing_channels pc2
                                  WHERE pc2.profile_id = tp.profile_id
                                    AND pc2.platform = (SELECT platform FROM publishing_channels WHERE id = ?)
                                    AND pc2.is_enabled = 1
                              ) = 1
                          )
                      )
                      AND o.timestamp >= ?;
                    """,
                    (
                        since_iso,
                        clean_channel,
                        clean_channel,
                        clean_channel,
                        clean_channel,
                        since_iso,
                    ),
                ).fetchone()
            elif not clean_profile:
                row = conn.execute(
                    """
                    SELECT count(DISTINCT COALESCE(NULLIF(o.task_id, ''), CAST(o.id AS TEXT)))
                    FROM operational_events o
                    WHERE o.component = 'autonomous_production'
                      AND (
                          o.event_type = 'generation_approved'
                          OR (
                              o.event_type IN ('task_approved_and_scheduled', 'task_waiting_schedule')
                              AND EXISTS (
                                  SELECT 1
                                  FROM operational_events og
                                  WHERE og.component = 'autonomous_production'
                                    AND og.event_type = 'generation_started'
                                    AND og.task_id = o.task_id
                                    AND og.task_id IS NOT NULL
                                    AND og.task_id != ''
                                    AND og.timestamp >= ?
                              )
                          )
                      )
                      AND o.timestamp >= ?;
                    """,
                    (since_iso, since_iso),
                ).fetchone()
            elif is_default:
                row = conn.execute(
                    """
                    SELECT count(DISTINCT COALESCE(NULLIF(o.task_id, ''), CAST(o.id AS TEXT)))
                    FROM operational_events o
                    LEFT JOIN task_profiles tp ON tp.task_id = o.task_id
                    WHERE o.component = 'autonomous_production'
                      AND (
                          o.event_type = 'generation_approved'
                          OR (
                              o.event_type IN ('task_approved_and_scheduled', 'task_waiting_schedule')
                              AND EXISTS (
                                  SELECT 1
                                  FROM operational_events og
                                  WHERE og.component = 'autonomous_production'
                                    AND og.event_type = 'generation_started'
                                    AND og.task_id = o.task_id
                                    AND og.task_id IS NOT NULL
                                    AND og.task_id != ''
                                    AND og.timestamp >= ?
                              )
                          )
                      )
                      AND (tp.profile_id = ? OR tp.profile_id IS NULL OR tp.profile_id = 'default')
                      AND o.timestamp >= ?;
                    """,
                    (since_iso, profile_manager.DEFAULT_PROFILE_ID, since_iso),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT count(DISTINCT COALESCE(NULLIF(o.task_id, ''), CAST(o.id AS TEXT)))
                    FROM operational_events o
                    JOIN task_profiles tp ON tp.task_id = o.task_id
                    WHERE o.component = 'autonomous_production'
                      AND (
                          o.event_type = 'generation_approved'
                          OR (
                              o.event_type IN ('task_approved_and_scheduled', 'task_waiting_schedule')
                              AND EXISTS (
                                  SELECT 1
                                  FROM operational_events og
                                  WHERE og.component = 'autonomous_production'
                                    AND og.event_type = 'generation_started'
                                    AND og.task_id = o.task_id
                                    AND og.task_id IS NOT NULL
                                    AND og.task_id != ''
                                    AND og.timestamp >= ?
                              )
                          )
                      )
                      AND tp.profile_id = ?
                      AND o.timestamp >= ?;
                    """,
                    (since_iso, clean_profile, since_iso),
                ).fetchone()
            return int(row[0]) if (row and row[0] is not None) else 0
    except Exception as exc:
        logger.warning(f"[AUTONOMOUS_PRODUCTION] Erro ao contar gerações aprovadas 24h: {exc}")
        return 0


def count_generation_attempts_in_last_24h(now: Optional[datetime] = None, db_path: Optional[str] = None, profile_id: Optional[str] = None) -> int:
    """Conta quantas tentativas de geração foram iniciadas pelo autonomous loop nas últimas 24 horas."""
    scheduler.init_db(db_path)
    try:
        operator_console.init_operator_db(db_path)
    except Exception:
        pass
    now_utc = scheduler._normalize_utc(now)
    since_iso = scheduler._to_iso(now_utc - timedelta(hours=24))

    clean_profile = str(profile_id or "").strip()
    is_default = (not clean_profile) or (clean_profile == profile_manager.DEFAULT_PROFILE_ID) or (clean_profile == "default")

    try:
        from app.services import operator_console
        rp_cache = operator_console.get_render_pass_cache()
        if rp_cache is not None:
            batch = rp_cache.get(("att_24h_batch", scheduler.get_db_path(db_path)))
            if batch is not None:
                if not clean_profile or is_default:
                    return int(batch.get("default", 0))
                return int(batch.get(clean_profile, 0))
    except Exception:
        pass

    try:
        with scheduler.get_connection(db_path) as conn:
            if not clean_profile:
                row = conn.execute(
                    f"""
                    SELECT count(DISTINCT COALESCE(NULLIF(o.task_id, ''), CAST(o.id AS TEXT)))
                    FROM operational_events o
                    WHERE o.component = 'autonomous_production'
                      AND o.event_type = 'generation_started'
                      AND o.timestamp >= ?
                      AND {SQL_EXCLUDE_INSUFFICIENT_CREDITS_ATTEMPT};
                    """,
                    (since_iso,),
                ).fetchone()
            elif is_default:
                row = conn.execute(
                    f"""
                    SELECT count(DISTINCT COALESCE(NULLIF(o.task_id, ''), CAST(o.id AS TEXT)))
                    FROM operational_events o
                    LEFT JOIN task_profiles tp ON tp.task_id = o.task_id
                    WHERE o.component = 'autonomous_production'
                      AND o.event_type = 'generation_started'
                      AND (tp.profile_id = ? OR tp.profile_id IS NULL OR tp.profile_id = 'default')
                      AND o.timestamp >= ?
                      AND {SQL_EXCLUDE_INSUFFICIENT_CREDITS_ATTEMPT};
                    """,
                    (profile_manager.DEFAULT_PROFILE_ID, since_iso),
                ).fetchone()
            else:
                row = conn.execute(
                    f"""
                    SELECT count(DISTINCT COALESCE(NULLIF(o.task_id, ''), CAST(o.id AS TEXT)))
                    FROM operational_events o
                    JOIN task_profiles tp ON tp.task_id = o.task_id
                    WHERE o.component = 'autonomous_production'
                      AND o.event_type = 'generation_started'
                      AND tp.profile_id = ?
                      AND o.timestamp >= ?
                      AND {SQL_EXCLUDE_INSUFFICIENT_CREDITS_ATTEMPT};
                    """,
                    (clean_profile, since_iso),
                ).fetchone()
            return int(row[0]) if (row and row[0] is not None) else 0
    except Exception as exc:
        logger.warning(f"[AUTONOMOUS_PRODUCTION] Erro ao contar tentativas 24h: {exc}")
        return 0


def count_all_profiles_generations_24h(now: Optional[datetime] = None, db_path: Optional[str] = None) -> int:
    """Conta de forma explícita e agregada quantas gerações APROVADAS foram concluídas
    por TODOS os perfis combinados nas últimas 24 horas."""
    try:
        from app.services import operator_console
        rp_cache = operator_console.get_render_pass_cache()
        if rp_cache is not None:
            batch = rp_cache.get(("app_24h_batch", scheduler.get_db_path(db_path)))
            if batch is not None:
                return int(sum(batch.values()))
    except Exception:
        pass
    scheduler.init_db(db_path)
    try:
        operator_console.init_operator_db(db_path)
    except Exception:
        pass
    now_utc = scheduler._normalize_utc(now)
    since_iso = scheduler._to_iso(now_utc - timedelta(hours=24))
    try:
        with scheduler.get_connection(db_path) as conn:
            row = conn.execute(
                """
                SELECT count(DISTINCT COALESCE(NULLIF(o.task_id, ''), CAST(o.id AS TEXT)))
                FROM operational_events o
                WHERE o.component = 'autonomous_production'
                  AND (
                      o.event_type = 'generation_approved'
                      OR (
                          o.event_type IN ('task_approved_and_scheduled', 'task_waiting_schedule')
                          AND EXISTS (
                              SELECT 1
                              FROM operational_events og
                              WHERE og.component = 'autonomous_production'
                                AND og.event_type = 'generation_started'
                                AND og.task_id = o.task_id
                                AND og.task_id IS NOT NULL
                                AND og.task_id != ''
                                AND og.timestamp >= ?
                          )
                      )
                  )
                  AND o.timestamp >= ?;
                """,
                (since_iso, since_iso),
            ).fetchone()
            return int(row[0]) if (row and row[0] is not None) else 0
    except Exception as exc:
        logger.warning(f"[AUTONOMOUS_PRODUCTION] Erro ao contar gerações globais 24h: {exc}")
        return 0


def count_all_profiles_attempts_24h(now: Optional[datetime] = None, db_path: Optional[str] = None) -> int:
    """Conta de forma explícita e agregada quantas tentativas de geração foram iniciadas
    por TODOS os perfis combinados nas últimas 24 horas."""
    try:
        from app.services import operator_console
        rp_cache = operator_console.get_render_pass_cache()
        if rp_cache is not None:
            batch = rp_cache.get(("att_24h_batch", scheduler.get_db_path(db_path)))
            if batch is not None:
                return int(sum(batch.values()))
    except Exception:
        pass
    scheduler.init_db(db_path)
    try:
        operator_console.init_operator_db(db_path)
    except Exception:
        pass
    now_utc = scheduler._normalize_utc(now)
    since_iso = scheduler._to_iso(now_utc - timedelta(hours=24))
    try:
        with scheduler.get_connection(db_path) as conn:
            row = conn.execute(
                f"""
                SELECT count(DISTINCT COALESCE(NULLIF(o.task_id, ''), CAST(o.id AS TEXT)))
                FROM operational_events o
                WHERE o.component = 'autonomous_production'
                  AND o.event_type = 'generation_started'
                  AND o.timestamp >= ?
                  AND {SQL_EXCLUDE_INSUFFICIENT_CREDITS_ATTEMPT};
                """,
                (since_iso,),
            ).fetchone()
            return int(row[0]) if (row and row[0] is not None) else 0
    except Exception as exc:
        logger.warning(f"[AUTONOMOUS_PRODUCTION] Erro ao contar tentativas globais 24h: {exc}")
        return 0


def get_global_cost_guard_status(now: Optional[datetime] = None, db_path: Optional[str] = None) -> Dict[str, Any]:
    """Retorna o estado agregado do Global Cost Guard somando todos os perfis."""
    global_approved = count_all_profiles_generations_24h(now=now, db_path=db_path)
    global_max_gen = get_global_max_generations_24h(db_path=db_path)
    global_attempts = count_all_profiles_attempts_24h(now=now, db_path=db_path)
    global_max_att = get_global_max_attempts_24h(db_path=db_path)
    is_blocked = (global_attempts >= global_max_att) or (global_approved >= global_max_gen)
    return {
        "global_approved_24h": global_approved,
        "global_max_generations_24h": global_max_gen,
        "global_attempts_24h": global_attempts,
        "global_max_attempts_24h": global_max_att,
        "is_limit_reached": is_blocked,
    }


def compute_active_platforms(
    channels: List[Dict[str, Any]],
    youtube_enabled: bool,
    tiktok_enabled: bool,
    profile_active: bool = True,
    channel_id: Optional[str] = None,
) -> List[str]:
    """Calcula determinística e puramente as plataformas ativas para um perfil/canal.

    FONTE ÚNICA de regras de elegibilidade de destinos de publicação.
    Função estritamente pura: sem acesso a banco de dados nem estado global.

    Regras (Fail-closed estrito):
    - Se perfil inativo (profile_active=False) -> retorna []
    - Se channel_id fornecido:
        - busca canal com id == channel_id em channels
        - se não encontrar ou is_enabled for falso -> retorna []
        - se plataforma for youtube -> retorna ["youtube"] se youtube_enabled senão []
        - se plataforma for tiktok -> retorna ["tiktok"] se tiktok_enabled senão []
        - qualquer outra plataforma -> []
    - YouTube: youtube_enabled é True E existe ao menos 1 canal com platform == "youtube" e is_enabled == True
    - TikTok: tiktok_enabled é True E existe EXATAMENTE 1 canal com platform == "tiktok" e is_enabled == True
    - Ambos válidos -> ["youtube", "tiktok"]
    - Apenas um válido -> [plataforma]
    - Nenhum válido -> []
    """
    if not profile_active:
        return []

    if channel_id:
        target = next(
            (c for c in channels if str(c.get("id") or c.get("channel_id") or "") == str(channel_id)),
            None,
        )
        if not target or not target.get("is_enabled"):
            return []
        plat = str(target.get("platform") or "").lower().strip()
        if plat == "youtube":
            return ["youtube"] if youtube_enabled else []
        elif plat == "tiktok":
            return ["tiktok"] if tiktok_enabled else []
        return []

    planned: List[str] = []

    # 1. YouTube: setting ligado + ao menos 1 canal youtube habilitado
    enabled_yt = [
        c for c in channels
        if str(c.get("platform") or "").lower().strip() == "youtube" and c.get("is_enabled")
    ]
    if youtube_enabled and enabled_yt:
        planned.append("youtube")

    # 2. TikTok: setting ligado + EXATAMENTE 1 canal tiktok habilitado
    enabled_tt = [
        c for c in channels
        if str(c.get("platform") or "").lower().strip() == "tiktok" and c.get("is_enabled")
    ]
    if tiktok_enabled and len(enabled_tt) == 1:
        planned.append("tiktok")

    return planned


def get_channel_active_platforms(
    profile_id: Optional[str] = None,
    channel_id: Optional[str] = None,
    db_path: Optional[str] = None,
) -> List[str]:
    """Retorna lista canônica de plataformas ativas/habilitadas para o perfil/canal.

    FONTE ÚNICA de verdade sobre quais plataformas de publicação estão habilitadas
    para um perfil/canal no loop autônomo.
    Busca os dados no banco e delega as decisões puramente para compute_active_platforms.
    """
    prof_id = profile_id or profile_manager.get_active_profile_id(db_path=db_path)
    if not prof_id:
        return []

    prof = profile_manager.get_profile(prof_id, db_path=db_path)
    if not prof or not prof.get("is_active"):
        return []

    yt_enabled = str(scheduler.get_setting("youtube_enabled", "true", db_path=db_path)).lower() == "true"
    tt_enabled = str(scheduler.get_setting("tiktok_enabled", "true", db_path=db_path)).lower() == "true"

    if channel_id:
        ch = profile_manager.get_channel(channel_id, db_path=db_path)
        if not ch or ch.get("profile_id") != prof_id:
            return []
        channels = [ch]
    else:
        channels = profile_manager.list_channels(profile_id=prof_id, db_path=db_path)

    return compute_active_platforms(
        channels=channels,
        youtube_enabled=yt_enabled,
        tiktok_enabled=tt_enabled,
        profile_active=bool(prof.get("is_active", True)),
        channel_id=channel_id,
    )


def resolve_autonomous_planned_platforms(
    profile_id: Optional[str] = None,
    db_path: Optional[str] = None,
) -> List[str]:
    """Resolve os destinos de publicação planejados para o loop autônomo baseado no estado real.

    Delega para a fonte canônica get_channel_active_platforms.
    """
    return get_channel_active_platforms(profile_id=profile_id, db_path=db_path)


def check_asset_eligibility_for_destination(
    task_data: Dict[str, Any],
    platform: str,
    db_path: Optional[str] = None,
    batch_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Avalia a elegibilidade de um asset aprovado para um destino específico.

    Conceito arquitetural multi-destino:
    Prepara a distribuição de 1 asset aprovado para múltiplos destinos (ex: YouTube e TikTok)
    sem necessidade de re-renderização, validando critérios como:
    - perfil existente e ativo (fail-closed)
    - plataforma globalmente habilitada
    - canal daquela plataforma existente e habilitado para o perfil
    """
    clean_plat = str(platform or "").lower().strip()
    prof_id = task_data.get("profile_id")
    if not prof_id:
        if batch_context and "active_profile_id" in batch_context:
            prof_id = batch_context["active_profile_id"]
        else:
            prof_id = profile_manager.get_active_profile_id(db_path=db_path)
    if not prof_id:
        return {
            "platform": clean_plat,
            "eligible": False,
            "enabled": False,
            "reasons": ["profile_not_found_or_inactive"],
        }

    if batch_context and "profiles" in batch_context:
        prof = batch_context["profiles"].get(prof_id)
    else:
        prof = profile_manager.get_profile(prof_id, db_path=db_path)

    if not prof or not prof.get("is_active"):
        return {
            "platform": clean_plat,
            "eligible": False,
            "enabled": False,
            "reasons": ["profile_not_found_or_inactive"],
        }

    if batch_context and "channels_by_prof" in batch_context:
        channels = batch_context["channels_by_prof"].get(prof_id, [])
    else:
        channels = profile_manager.list_channels(profile_id=prof_id, db_path=db_path)

    dur = float(task_data.get("audio_duration") or task_data.get("duration") or 0.0)

    if clean_plat == "youtube":
        if batch_context and "settings" in batch_context:
            yt_enabled = bool(batch_context["settings"].get("youtube_enabled", True))
        else:
            yt_enabled = scheduler.get_setting("youtube_enabled", "true", db_path=db_path).lower() == "true"
        enabled_yt = [c for c in channels if c.get("platform", "").lower().strip() == "youtube" and c.get("is_enabled")]
        if not yt_enabled:
            return {
                "platform": "youtube",
                "eligible": False,
                "enabled": False,
                "reasons": ["youtube_disabled_globally"],
            }
        if not enabled_yt:
            return {
                "platform": "youtube",
                "eligible": False,
                "enabled": False,
                "reasons": ["no_enabled_youtube_channel_for_profile"],
            }
        # Validação de duração específica para YouTube Shorts (15s a 180s; < 60s permitido)
        if dur > 0.0:
            if dur < 15.0:
                return {
                    "platform": "youtube",
                    "eligible": False,
                    "enabled": True,
                    "reasons": ["youtube_shorts_duration_too_short"],
                }
            if dur > 180.0:
                return {
                    "platform": "youtube",
                    "eligible": False,
                    "enabled": True,
                    "reasons": ["youtube_shorts_duration_exceeds_180s"],
                }
        return {
            "platform": "youtube",
            "eligible": True,
            "enabled": True,
            "duration_eligible": True,
            "monetization_eligible": True,
            "reasons": [],
        }
    elif clean_plat == "tiktok":
        if batch_context and "settings" in batch_context:
            tt_enabled = bool(batch_context["settings"].get("tiktok_enabled", True))
        else:
            tt_enabled = scheduler.get_setting("tiktok_enabled", "true", db_path=db_path).lower() == "true"
        enabled_tt = [c for c in channels if c.get("platform", "").lower().strip() == "tiktok" and c.get("is_enabled")]
        if not tt_enabled:
            return {
                "platform": "tiktok",
                "eligible": False,
                "enabled": False,
                "reasons": ["tiktok_disabled_globally"],
            }
        if len(enabled_tt) != 1:
            return {
                "platform": "tiktok",
                "eligible": False,
                "enabled": False,
                "reasons": ["tiktok_channel_not_available_or_ambiguous"],
            }
        # Validação de duração TikTok: upload normal vs Creator Rewards (> 60s)
        creator_rewards_eligible = dur > 60.0 if dur > 0.0 else False
        if dur > 0.0:
            if dur < 15.0:
                return {
                    "platform": "tiktok",
                    "eligible": False,
                    "enabled": True,
                    "reasons": ["tiktok_duration_too_short"],
                }
            if dur > 600.0:
                return {
                    "platform": "tiktok",
                    "eligible": False,
                    "enabled": True,
                    "reasons": ["tiktok_duration_too_long"],
                }
        tt_reasons = [] if creator_rewards_eligible else ["tiktok_creator_rewards_requires_gt_60s"]
        return {
            "platform": "tiktok",
            "eligible": True,
            "enabled": True,
            "duration_eligible": True,
            "creator_rewards_eligible": creator_rewards_eligible,
            "reasons": tt_reasons,
        }
    return {
        "platform": clean_plat,
        "eligible": False,
        "enabled": False,
        "reasons": [f"unsupported_platform_{clean_plat}"],
    }


# ---------------------------------------------------------------------------
# 2.1. Contrato de Conteúdo Brasileiro (Fase V16.1 — Brazilian Content Contract)
# ---------------------------------------------------------------------------

# Allowlist explícita de vozes multilíngues homologadas com suporte oficial ao português (pt-BR)
_APPROVED_MULTILINGUAL_PT_BR_VOICES: frozenset[str] = frozenset({
    "en-us-brianmultilingualneural",
})


def is_valid_pt_br_voice(voice_name: Optional[str]) -> bool:
    """Verifica se um identificador de voz TTS é compatível com pt-BR para o contrato autônomo (V16.1 / V1.5E-G8.6).

    Regras:
    - Retorna False para strings vazias, None ou sentinelas de sem voz ('no-voice', 'none').
    - Aceita a allowlist explícita de vozes multilíngues homologadas para pt-BR ('en-US-BrianMultilingualNeural').
    - Aceita identificadores com prefixo pt-BR (ex: 'pt-BR-AntonioNeural', 'pt-BR-FranciscaNeural-Female',
      'pt-BR-ThalitaMultilingualNeural', 'pt-BR-AntonioNeural-Male').
    - Rejeita qualquer outro locale ou voz estrangeira não homologada (ex: 'af-ZA-*', 'en-US-JennyNeural', 'en-US-GuyNeural', 'zh-*', 'pt-PT-*').
    """
    if not voice_name or not str(voice_name).strip():
        return False
    clean = str(voice_name).strip()
    if clean.lower() in ("no-voice", "none"):
        return False

    # 1. Allowlist explícita de vozes multilíngues homologadas para pt-BR
    normalized = clean.replace("_", "-").lower()
    if normalized in _APPROVED_MULTILINGUAL_PT_BR_VOICES:
        return True

    # 2. Vozes nativas do locale pt-BR
    parts = clean.replace("_", "-").split("-")
    if len(parts) >= 2:
        lang_part = parts[0].strip().lower()
        region_part = parts[1].strip().upper()
        if lang_part == "pt" and region_part == "BR":
            return True
    return False


def validate_autonomous_brazilian_content_contract(
    params: Union[VideoParams, Dict[str, Any]]
) -> Dict[str, Any]:
    """Valida o Contrato de Conteúdo Brasileiro (V16.1) para parâmetros de vídeo autônomos.

    Regras canônicas (Fail-Closed):
    - video_language == 'pt-BR'
    - region == 'BR'
    - subtitle_enabled is True
    - text_fore_color normalizado == '#FFFFFF'
    - stroke_color normalizado == '#000000'
    - stroke_width >= 1.5
    - Se voice_mode/TTS ativo:
        voice_name não pode ser vazio
        voice_name deve pertencer comprovadamente ao locale pt-BR (ex: pt-BR-AntonioNeural)
        Vozes estrangeiras (en-*, af-ZA-*, zh-*, pt-PT-*, etc.) são expressamente BLOQUEADAS.
    """
    def _get(field, default=None):
        if isinstance(params, dict):
            return params.get(field, default)
        return getattr(params, field, default)

    reasons: List[str] = []

    # 1. Idioma do script / roteiro (deve ser pt-BR)
    video_lang = _get("video_language")
    if not video_lang or str(video_lang).strip().lower() != "pt-br":
        reasons.append("invalid_video_language")

    # 2. Região geográfica (deve ser BR)
    reg = _get("region")
    if not reg or str(reg).strip().upper() != "BR":
        reasons.append("invalid_region")

    # 3, 4, 5. Validação de legendas externas (isenta para quiz_dilemma e quiz_paper - CF-L4-05)
    v_format = _get("video_format") or _get("content_style") or "traditional"
    is_quiz = v_format in ("quiz_dilemma", "quiz_paper")

    sub_enabled = _get("subtitle_enabled")
    text_color = _get("text_fore_color")
    stroke_color = _get("stroke_color")
    raw_stroke_width = _get("stroke_width")
    normalized_stroke_width: float = 0.0

    if not is_quiz:
        if sub_enabled is not True:
            reasons.append("subtitle_disabled")

        if not text_color or str(text_color).strip().upper() != "#FFFFFF":
            reasons.append("invalid_subtitle_color")

        if not stroke_color or str(stroke_color).strip().upper() != "#000000":
            reasons.append("invalid_stroke_color")

        try:
            if raw_stroke_width is not None and str(raw_stroke_width).strip() != "":
                parsed_width = float(raw_stroke_width)
                normalized_stroke_width = parsed_width
                if parsed_width < 1.5:
                    reasons.append("stroke_width_too_thin")
            else:
                reasons.append("invalid_stroke_width")
        except (ValueError, TypeError):
            reasons.append("invalid_stroke_width")

    # 6. Validação independente de TTS / Voz
    voice_name = _get("voice_name")
    is_no_voice = not voice_name or str(voice_name).strip().lower() in ("no-voice", "none")
    if is_no_voice:
        if voice_name is None or str(voice_name).strip() == "":
            reasons.append("empty_voice_name")
    else:
        if not is_valid_pt_br_voice(voice_name):
            reasons.append("foreign_or_invalid_voice_locale")

    is_valid = len(reasons) == 0
    return {
        "valid": is_valid,
        "status": "PASS" if is_valid else "BLOCK",
        "reasons": reasons,
        "details": {
            "video_language": str(video_lang) if video_lang else "",
            "region": str(reg) if reg else "",
            "subtitle_enabled": bool(sub_enabled),
            "text_fore_color": str(text_color) if text_color else "",
            "stroke_color": str(stroke_color) if stroke_color else "",
            "stroke_width": normalized_stroke_width,
            "voice_name": str(voice_name) if voice_name else "",
            "voice_is_pt_br": is_valid_pt_br_voice(voice_name),
        }
    }


# ---------------------------------------------------------------------------
# 3. Deduplicação e Seleção de Temas
# ---------------------------------------------------------------------------

def collect_existing_topics(db_path: Optional[str] = None) -> List[str]:
    """Coleta tópicos recentes de tarefas, agendamentos e publicações para anti-duplicação."""
    from app.services import state as sm
    existing_topics: List[str] = []
    seen = set()

    def _add(text: Optional[str]):
        if not text:
            return
        cleaned = text.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            existing_topics.append(cleaned)

    # 1. Tarefas em memória/estado recente
    try:
        tasks, _ = sm.state.get_all_tasks(1, 100)
        for t in tasks:
            _add(t.get("video_subject") or t.get("topic"))
    except Exception:
        pass

    # 2. monetization_safety (histórico recente)
    try:
        with scheduler.get_connection(db_path) as conn:
            rows = conn.execute(
                "SELECT topic FROM monetization_safety ORDER BY checked_at DESC LIMIT 50;"
            ).fetchall()
            for r in rows:
                _add(r["topic"])
    except Exception:
        pass

    # 3. content_quality_scores
    try:
        with scheduler.get_connection(db_path) as conn:
            rows = conn.execute(
                "SELECT topic FROM content_quality_scores ORDER BY created_at DESC LIMIT 50;"
            ).fetchall()
            for r in rows:
                _add(r["topic"])
    except Exception:
        pass

    # 4. scheduled_posts / trends marcadas como USED
    try:
        with scheduler.get_connection(db_path) as conn:
            rows = conn.execute(
                "SELECT title FROM trend_items WHERE status = 'USED' ORDER BY id DESC LIMIT 50;"
            ).fetchall()
            for r in rows:
                _add(r["title"])
    except Exception:
        pass

    return existing_topics


def is_topic_duplicate(candidate_topic: str, existing_topics: List[str], threshold: float = 0.65) -> bool:
    """Verifica se um tópico é idêntico ou semanticamente/lexicamente similar a tópicos existentes."""
    if not candidate_topic or not candidate_topic.strip():
        return True

    norm_cand = trend_radar.normalize_topic(candidate_topic)
    if not norm_cand:
        return True

    for exist in existing_topics:
        norm_exist = trend_radar.normalize_topic(exist)
        if not norm_exist:
            continue
        # Igualdade exata após normalização
        if norm_cand == norm_exist:
            return True
        # Similaridade leve via Trend Radar
        if trend_radar.are_topics_similar(norm_cand, norm_exist):
            return True
        # Similaridade léxica / overlap via Safety Gate
        sim = safety_gate.text_similarity(norm_cand, norm_exist)
        if sim >= threshold:
            return True

    return False


def discover_candidate_topic(
    niche: str,
    language: str = "pt-BR",
    db_path: Optional[str] = None,
    topic_brief: Optional[str] = None,
    web_search: bool = False,
    short_growth_mode: bool = False,
    target_duration_seconds: Optional[int] = None,
    outliers_file: Optional[str] = None,
    profile_slug: Optional[str] = None,
    profile_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Obtém o melhor candidato a novo tema a partir do Trend Radar ou Content Strategy.

    Remove temas repetidos ou duplicados antes de retornar.
    """
    existing_topics = collect_existing_topics(db_path=db_path)

    # 1. Tenta candidatos pré-aprovados no Trend Radar
    try:
        approved_trends = trend_radar.get_trend_items(status="APPROVED", niche=niche, limit=15, db_path=db_path)
        for t in approved_trends:
            title = t.get("title") or t.get("topic")
            if not is_topic_duplicate(title, existing_topics):
                return {
                    "topic": title,
                    "trend_id": t.get("trend_id"),
                    "source": t.get("source", "trend_radar"),
                    "trend_data": t,
                    "origin": "trend_radar_approved",
                }
    except Exception as exc:
        logger.warning(f"[AUTONOMOUS_PRODUCTION] Erro ao consultar trends aprovadas: {exc}")

    # 2. Tenta candidatos existentes no Trend Radar
    try:
        fresh_trends = trend_radar.get_trend_items(niche=niche, limit=20, db_path=db_path)
        for t in fresh_trends:
            title = t.get("title") or t.get("topic")
            if not is_topic_duplicate(title, existing_topics):
                return {
                    "topic": title,
                    "trend_id": t.get("trend_id"),
                    "source": t.get("source", "trend_radar_fresh"),
                    "trend_data": t,
                    "origin": "trend_radar_fresh",
                }
    except Exception as exc:
        logger.warning(f"[AUTONOMOUS_PRODUCTION] Erro ao consultar fresh trends: {exc}")

    # 3. Fallback: Autopilot Idea Generator
    try:
        from app.services import autopilot, llm
        ideas_kwargs: Dict[str, Any] = {
            "niche": niche,
            "count": 10,
            "language": language,
            "topic_brief": topic_brief,
            "web_search": bool(web_search),
        }
        if short_growth_mode:
            ideas_kwargs["short_growth_mode"] = True
            ideas_kwargs["target_duration_seconds"] = target_duration_seconds
            ideas_kwargs["outliers_file"] = outliers_file
            ideas_kwargs["profile_slug"] = profile_slug
            ideas_kwargs["profile_id"] = profile_id
        ideas = autopilot.generate_ideas(**ideas_kwargs)
        for idea in ideas:
            if not is_topic_duplicate(idea, existing_topics):
                return {
                    "topic": idea,
                    "trend_id": None,
                    "source": "autopilot_llm",
                    "trend_data": None,
                    "origin": "autopilot_ideas",
                }
    except llm.WebResearchUnavailableError:
        raise
    except Exception as exc:
        logger.warning(f"[AUTONOMOUS_PRODUCTION] Erro ao gerar ideias via autopilot: {exc}")

    return None


# ---------------------------------------------------------------------------
# 4. Revisão de Qualidade e Segurança (Quality & Safety Gates)
# ---------------------------------------------------------------------------

def evaluate_completed_task_gates(
    task_id: str,
    db_path: Optional[str] = None,
    task_base_dir: Optional[str] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Avalia uma tarefa recém-concluída através dos Gates de Quality Score e Safety Gate.

    Retorna: (is_approved, reason, metrics)
    Regras estritas (FAIL-CLOSED):
    - Quality Score >= 70 (apenas GOOD e STRONG; REVIEW e WEAK são retidos/rejeitados).
    - Safety Status == PASS explícito (rejeita BLOCK, REVIEW, ausente ou desconhecido).
    - Arquivo de vídeo final deve existir fisicamente em disco.
    - NUNCA infere PASS na ausência de registro.
    """
    from app.services import state as sm

    task_data = sm.state.get_task(task_id) or {}

    # 1. Verifica integridade do vídeo em disco
    video_path = scheduler.get_task_final_video(task_id, task_base_dir=task_base_dir)
    if not video_path or not os.path.isfile(video_path) or os.path.getsize(video_path) == 0:
        return False, "Arquivo de vídeo final inexistente ou vazio em disco", {}

    # 2. Consulta Safety Gate (estritamente FAIL-CLOSED)
    try:
        safety_rec = safety_gate.get_safety_assessment(task_id, db_path=db_path)
    except Exception as exc:
        return False, f"Falha ao consultar Safety Gate (fail-closed): {exc}", {"safety_status": "ERROR"}

    safety_status = (safety_rec.get("safety_status") if safety_rec else None) or task_data.get("safety_status")
    safety_reasons = (safety_rec.get("safety_reasons") if safety_rec else None) or task_data.get("safety_reasons") or []

    if not safety_rec and not task_data.get("safety_status"):
        return False, "Safety Gate assessment ausente para a tarefa (fail-closed)", {"safety_status": "MISSING"}

    if not safety_status:
        return False, "Safety status ausente na avaliação (fail-closed)", {"safety_status": "MISSING"}

    clean_status = str(safety_status).upper().strip()
    if clean_status == const.SAFETY_STATUS_BLOCK:
        return False, f"Safety Gate REPROVADO (BLOCK): {'; '.join(safety_reasons)}", {"safety_status": clean_status}

    if clean_status == const.SAFETY_STATUS_REVIEW:
        return False, f"Safety Gate RETIDO para revisão manual (REVIEW): {'; '.join(safety_reasons)}", {"safety_status": clean_status, "is_safety_review": True}

    if clean_status != const.SAFETY_STATUS_PASS:
        return False, f"Safety Gate status desconhecido/não aprovado ({clean_status})", {"safety_status": clean_status}

    # Recuperação determinística de Topic pós-restart (V15-C.1)
    # Precedência: 1. video_subject, 2. topic (memória), 3. safety_rec.topic, 4. task_id (fail-safe)
    safety_topic = safety_rec.get("topic") if safety_rec else None
    topic = (
        task_data.get("video_subject")
        or task_data.get("topic")
        or safety_topic
        or task_id
    )

    # Recuperação determinística de Profile e Niche pós-restart (V15-C.1)
    profile_id = task_data.get("profile_id") or profile_manager.get_task_profile_id(task_id, db_path=db_path)
    niche = task_data.get("niche")
    if not niche and profile_id:
        try:
            p_ctx = profile_manager.get_generation_profile_context(profile_id=profile_id, db_path=db_path)
            niche = p_ctx.get("niche")
        except Exception:
            niche = None

    # Resolução canônica de Channel para isolamento estrito (V15-C.2)
    channel_id = task_data.get("channel_id") or resolve_autonomous_youtube_channel(profile_id, db_path=db_path)
    target_plat = "youtube"
    actual_dur = task_data.get("audio_duration") or (safety_rec.get("actual_duration") if safety_rec else None)
    preset_used = task_data.get("monetization_preset") or (safety_rec.get("preset") if safety_rec else None)

    # 3. Avalia Quality Score (Fase V12-E.1: MIN_QUALITY_SCORE_FOR_AUTONOMOUS = 70.0)
    q_eval = quality_score.evaluate_quality(
        topic=topic,
        niche=niche,
        hook_text=task_data.get("hook_text"),
        script_text=task_data.get("video_script") or task_data.get("script") or task_data.get("script_text"),
        task_id=task_id,
        profile_id=profile_id,
        channel_id=channel_id,
        preset=preset_used,
        actual_duration=actual_dur,
        platform=target_plat,
        persist=True,
        db_path=db_path,
    )
    q_score = q_eval.get("quality_score", 0.0)
    q_label = q_eval.get("quality_label", "WEAK")

    is_borderline = quality_score.is_borderline_review_candidate(
        quality_score=q_score,
        safety_status=clean_status,
        copyright_status="PASS",
        has_valid_mp4=bool(video_path and os.path.isfile(video_path)),
    )

    if q_score < MIN_QUALITY_SCORE_FOR_AUTONOMOUS or q_label in (quality_score.LABEL_WEAK, quality_score.LABEL_REVIEW):
        is_sub_55 = (isinstance(q_score, (int, float)) and math.isfinite(q_score) and q_score < 55.0)
        is_quality_review = (not is_sub_55) and bool(
            q_label == quality_score.LABEL_REVIEW or is_borderline or (55.0 <= q_score < MIN_QUALITY_SCORE_FOR_AUTONOMOUS)
        )
        metrics_ret = {
            "quality_score": q_score,
            "quality_label": q_label,
            "safety_status": clean_status,
            "borderline_candidate": is_borderline if not is_sub_55 else False,
            "is_quality_review": is_quality_review,
            "reasons": q_eval.get("reasons", []),
            "profile_id": profile_id,
            "channel_id": channel_id,
        }
        return False, f"Quality Score insuficiente para produção autônoma ({q_score:.1f} - {q_label} < {MIN_QUALITY_SCORE_FOR_AUTONOMOUS})", metrics_ret

    # Garante persistência na tabela content_quality_scores caso evaluate_quality
    # tenha sido interceptada por mock ou não tenha persistido.
    try:
        quality_score.init_quality_db(db_path)
        with scheduler.get_connection(db_path) as conn:
            existing = conn.execute(
                "SELECT id FROM content_quality_scores WHERE task_id = ? LIMIT 1;", (task_id,)
            ).fetchone()
            if not existing:
                created_iso = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    """
                    INSERT INTO content_quality_scores (
                        task_id, topic, quality_score, quality_label, created_at
                    ) VALUES (?, ?, ?, ?, ?);
                    """,
                    (task_id, str(topic or task_id), q_score, q_label, created_iso),
                )
    except Exception as p_exc:
        logger.warning(f"[AUTONOMOUS_PRODUCTION] Erro ao assegurar persistência de quality score: {p_exc}")

    # 4. Avalia Copyright Provenance Gate (Fase V14-B: fail-closed)
    from app.services import copyright_gate
    try:
        cp_approved, cp_reason, cp_metrics = copyright_gate.evaluate_copyright_provenance_gate(
            task_id=task_id,
            task_data=task_data,
            task_base_dir=task_base_dir,
            db_path=db_path,
        )
    except Exception as cp_exc:
        return False, f"Falha ao avaliar Copyright Gate (fail-closed): {cp_exc}", {
            "quality_score": q_score,
            "quality_label": q_label,
            "safety_status": clean_status,
            "copyright_provenance_gate": "FAIL",
            "copyright_reason": str(cp_exc),
        }

    if not cp_approved:
        return False, f"Copyright Provenance Gate REPROVADO: {cp_reason}", {
            "quality_score": q_score,
            "quality_label": q_label,
            "safety_status": clean_status,
            "copyright_provenance_gate": "FAIL",
            "copyright_reason": cp_reason,
        }

    return True, "Aprovado nos Gates de Qualidade, Segurança e Copyright", {
        "quality_score": q_score,
        "quality_label": q_label,
        "safety_status": clean_status,
        "video_path": video_path,
        "copyright_provenance_gate": "PASS",
        "profile_id": profile_id,
        "channel_id": channel_id,
    }



def get_canonical_global_voice() -> str:
    """Retorna a voz global canônica da fábrica (com sufixos de gênero normalizados).

    Lê a fonte global existente:
    config.ui["voice_name"]
    fallback config.app["voice_name"]
    fallback "en-US-BrianMultilingualNeural"

    Passa o resultado por voice.canonicalize_voice_name(...)
    Retorna sempre a identidade canônica.
    """
    from app.config import config
    from app.services import voice

    raw = (
        config.ui.get("voice_name")
        or config.app.get("voice_name")
        or "en-US-BrianMultilingualNeural"
    )
    return voice.canonicalize_voice_name(raw) or "en-US-BrianMultilingualNeural"


def build_autonomous_video_params(
    topic: str,
    profile_id: Optional[str] = None,
    narrative_structure: Optional[str] = None,
    db_path: Optional[str] = None,
) -> VideoParams:
    """Constrói VideoParams canônico para produção autônoma herdando configurações reais persistidas.

    Precedência estrita:
    1. Perfil específico (quando o campo fizer parte do perfil)
    2. Configuração persistida da aplicação/WebUI (config.app e config.ui)
    3. Defaults seguros do schema (VideoParams)
    """
    from app.config import config
    from app.services import voice

    # 1. Obter contexto do perfil
    assigned_profile_id = profile_id or profile_manager.get_active_profile_id(db_path=db_path)
    ctx = profile_manager.get_generation_profile_context(profile_id=assigned_profile_id, db_path=db_path)

    # Identidade / Metadados operacionais - Contrato Brasileiro Canônico (V16.1)
    # A produção autônoma tem compromisso estrito com pt-BR e região BR
    niche = ctx.get("niche") or config.app.get("default_niche") or "curiosidades"
    language = "pt-BR"
    region = "BR"
    preset = ctx.get("default_preset") or const.DEFAULT_MONETIZATION_PRESET

    # Formato e Estrutura Narrativa com herança do perfil (Fase Q5-C1)
    profile_format = ctx.get("video_format") or ctx.get("content_style")
    resolved_narrative_structure = narrative_structure
    if not resolved_narrative_structure or resolved_narrative_structure == "auto":
        if profile_format and profile_format not in ("traditional", "standard", ""):
            resolved_narrative_structure = profile_format

    resolved_closing_type = ctx.get("closing_type") or None
    resolved_num_questions = ctx.get("num_questions") or None

    # 2. Fonte de Vídeo (video_source)
    # Precedência: Profile -> config.app["video_source"] -> "pexels"
    raw_source = ctx.get("video_source") or config.app.get("video_source", "pexels")
    video_source = str(raw_source or "pexels").lower().strip()

    if video_source not in ALLOWED_AUTONOMOUS_VIDEO_SOURCES:
        raise AutonomousConfigError(
            f"Fonte requer confirmação de custo e não é permitida em modo autônomo: '{video_source}'"
        )

    # 3. Voz (voice_mode & voice_name)
    saved_voice_mode = ctx.get("voice_mode") or config.ui.get("voice_mode")
    saved_tts_server = config.ui.get("tts_server", "azure-tts-v1")

    if saved_voice_mode not in {"tts", "upload", "none"}:
        if saved_tts_server == voice.NO_VOICE_NAME:
            saved_voice_mode = "none"
        else:
            saved_voice_mode = "tts"

    if saved_voice_mode == "upload":
        raise AutonomousConfigError(
            "Modo de voz 'upload' requer áudio manual e não é permitido em modo autônomo"
        )
    elif saved_voice_mode == "none":
        resolved_voice_name = voice.NO_VOICE_NAME
    else:  # "tts"
        resolved_voice_name = ctx.get("voice_name") or config.ui.get("voice_name", "")
        resolved_voice_name = str(resolved_voice_name or "").strip()
        if not resolved_voice_name:
            raise AutonomousConfigError(
                "voice_name vazio quando TTS ativo na configuração persistida"
            )
        if not is_valid_pt_br_voice(resolved_voice_name):
            raise AutonomousConfigError(
                f"voice_name '{resolved_voice_name}' não pertence ao locale pt-BR exigido pelo contrato autônomo (V16.1)"
            )

    try:
        raw_vol = ctx.get("voice_volume") if ctx.get("voice_volume") is not None else config.ui.get("voice_volume", 1.0)
        voice_volume = float(raw_vol)
    except (ValueError, TypeError):
        voice_volume = 1.0

    try:
        raw_rate = ctx.get("voice_rate") if ctx.get("voice_rate") is not None else config.ui.get("voice_rate", 1.0)
        raw_rate = round(float(raw_rate), 2)
        # Faixa aceita de velocidade de narração: 0.80 - 1.30 (preserva 0.8 homologado no G8.8).
        # Valores fora da faixa (< 0.80 ou > 1.30) ou corrompidos degradam a fala; normaliza para 1.0 (fail-closed).
        if raw_rate < 0.80 or raw_rate > 1.30:
            logger.warning(
                f"voice_rate={raw_rate} fora da faixa aceita para narração (0.80-1.30). Normalizando para 1.0."
            )
            voice_rate = 1.0
        else:
            voice_rate = raw_rate
    except (ValueError, TypeError):
        voice_rate = 1.0

    # 4. Aspect Ratio & Fit Mode
    default_aspect = VideoAspect.landscape.value if video_source == "coverr" else VideoAspect.portrait.value
    aspect_str = config.ui.get(f"video_aspect_{video_source}") or config.ui.get("video_aspect") or default_aspect
    try:
        video_aspect = VideoAspect(aspect_str)
    except (ValueError, TypeError):
        video_aspect = VideoAspect(default_aspect)

    fit_mode_str = config.ui.get("video_fit_mode", VideoFitMode.cover.value)
    try:
        video_fit_mode = VideoFitMode(fit_mode_str)
    except (ValueError, TypeError):
        video_fit_mode = VideoFitMode.cover

    # 5. Concat Mode & Script Order Match (V16.1: default autônomo seguro match_materials_to_script=True)
    match_materials_to_script = True
    video_concat_mode = VideoConcatMode.sequential

    # 6. Transição
    trans_str = config.ui.get("video_transition_mode", None)
    if trans_str:
        try:
            video_transition_mode = VideoTransitionMode(trans_str)
        except (ValueError, TypeError):
            video_transition_mode = None
    else:
        video_transition_mode = None

    # 7. Duração do clipe e contagem de vídeos
    try:
        video_clip_duration = max(1, int(config.ui.get("video_clip_duration", 5)))
    except (ValueError, TypeError):
        video_clip_duration = 5

    try:
        video_count = max(1, int(config.ui.get("video_count", 1)))
    except (ValueError, TypeError):
        video_count = 1

    # 8. Legendas - Contrato Brasileiro Canônico (V16.1: Legenda Branca Obrigatória)
    subtitle_enabled = True
    font_name = str(config.ui.get("font_name", "MicrosoftYaHeiBold.ttc") or "MicrosoftYaHeiBold.ttc")
    raw_sub_pos = str(config.ui.get("subtitle_position", "bottom"))
    # V16.5.1 Subtitle Recovery: 'top' não deve ser usado como default na produção autônoma de short-form,
    # pois colide com controles de navegação e gera distração visual. Normaliza para 'bottom' (região inferior segura).
    if raw_sub_pos == "top":
        logger.warning(
            "subtitle_position='top' detectado; normalizando para 'bottom' (região inferior segura V16.5.1)."
        )
        subtitle_position = "bottom"
    else:
        subtitle_position = raw_sub_pos
    subtitle_display_mode = _get_valid_ui_choice("subtitle_display_mode", _SUBTITLE_DISPLAY_MODES, "sentence")
    subtitle_animation = _get_valid_ui_choice("subtitle_animation", _SUBTITLE_ANIMATIONS, "none")
    try:
        custom_position = float(config.ui.get("custom_position", 70.0))
    except (ValueError, TypeError):
        custom_position = 70.0

    text_fore_color = "#FFFFFF"
    try:
        font_size = int(config.ui.get("font_size", 60))
    except (ValueError, TypeError):
        font_size = 60
    # V16.5.1 Subtitle Recovery: para formato vertical 9:16, tamanho mínimo legível é 50 (default canônico 60)
    if video_aspect == VideoAspect.portrait and font_size < 50:
        logger.warning(
            f"font_size={font_size} abaixo do mínimo legível (50) para vídeo vertical 9:16. Ajustando para default 60."
        )
        font_size = 60

    stroke_color = "#000000"
    try:
        raw_stroke_width = float(config.ui.get("stroke_width", 2.0))
        # Contrato V16.1: preferencialmente 2.0 para novas gerações autônomas (mínimo 1.5)
        if raw_stroke_width <= 1.5:
            stroke_width = 2.0
        else:
            stroke_width = raw_stroke_width
    except (ValueError, TypeError):
        stroke_width = 2.0

    subtitle_bg_enabled = bool(config.ui.get("subtitle_background_enabled", False))
    subtitle_bg_color = str(config.ui.get("subtitle_background_color", "#000000"))
    text_background_color = subtitle_bg_color if subtitle_bg_enabled else False
    rounded_subtitle_background = bool(config.ui.get("rounded_subtitle_background", False))

    # 9. Trilha Sonora (BGM) - Fail-closed para modo autônomo (V14-B / V1.5E-G8)
    from app.services import bgm as bgm_service
    auto_bgm = bgm_service.resolve_autonomous_bgm(
        config_ui=config.ui,
        music_settings=ctx.get("music"),
    )
    bgm_type = auto_bgm["type"]
    bgm_file = auto_bgm["file"]
    bgm_volume = auto_bgm["volume"]
    bgm_default_mood = auto_bgm.get("default_mood", "neutral")

    norm_pf = str(profile_format or "").strip().lower()
    norm_ns = str(resolved_narrative_structure or "").strip().lower()
    is_quiz_paper_fmt = norm_pf == const.VIDEO_FORMAT_QUIZ_PAPER or norm_ns in (
        const.VIDEO_FORMAT_QUIZ_PAPER,
        const.STRUCTURE_QUIZ_PAPER,
    )
    is_quiz_dilemma_fmt = norm_pf == const.VIDEO_FORMAT_QUIZ_DILEMMA or norm_ns in (
        const.VIDEO_FORMAT_QUIZ_DILEMMA,
        const.STRUCTURE_QUIZ_DILEMMA,
        "quiz_dilemmas",
    )
    is_quiz_fmt = is_quiz_paper_fmt or is_quiz_dilemma_fmt
    resolved_web_search = False if is_quiz_fmt else bool(ctx.get("web_search", False))
    resolved_short_growth = False if is_quiz_paper_fmt else bool(ctx.get("short_growth_mode", False))
    resolved_target_duration = None if is_quiz_paper_fmt else ctx.get("target_duration_seconds")
    resolved_outliers_file = None if is_quiz_paper_fmt else (ctx.get("outliers_file") or None)
    if resolved_short_growth and is_quiz_dilemma_fmt:
        from app.services import short_growth
        resolved_num_questions = short_growth.resolve_quiz_dilemma_question_count(resolved_target_duration)

    params = VideoParams(
        video_subject=topic,
        video_language=language,
        niche=niche,
        region=region,
        monetization_preset=preset,
        narrative_structure=resolved_narrative_structure,
        closing_type=resolved_closing_type,
        num_questions=resolved_num_questions,
        topic_brief=ctx.get("topic_brief") or None,
        web_search=resolved_web_search,
        short_growth_mode=resolved_short_growth,
        target_duration_seconds=resolved_target_duration,
        outliers_file=resolved_outliers_file,
        profile_id=assigned_profile_id,
        video_source=video_source,
        voice_name=resolved_voice_name,
        voice_volume=voice_volume,
        voice_rate=voice_rate,
        video_aspect=video_aspect,
        video_fit_mode=video_fit_mode,
        video_concat_mode=video_concat_mode,
        video_transition_mode=video_transition_mode,
        match_materials_to_script=match_materials_to_script,
        video_clip_duration=video_clip_duration,
        video_count=video_count,
        subtitle_enabled=subtitle_enabled,
        subtitle_required=True,
        final_media_quality_required=True,
        scene_based_generation_enabled=True,
        font_name=font_name,
        subtitle_position=subtitle_position,
        subtitle_display_mode=subtitle_display_mode,
        subtitle_animation=subtitle_animation,
        custom_position=custom_position,
        text_fore_color=text_fore_color,
        font_size=font_size,
        stroke_color=stroke_color,
        stroke_width=stroke_width,
        text_background_color=text_background_color,
        rounded_subtitle_background=rounded_subtitle_background,
        bgm_type=bgm_type,
        bgm_file=bgm_file,
        bgm_volume=bgm_volume,
        bgm_default_mood=bgm_default_mood,
        # Channel Factory / Flow Integration (Fase V1.5E-E)
        visual_director_enabled=bool(ctx.get("visual_director_enabled", False)),
        visual_style_brief=str(ctx.get("visual_style_brief") or ""),
        flow_enabled=bool(ctx.get("flow_enabled", False)),
        flow_scene_count=int(ctx.get("flow_scene_count", 6)),
        stock_fallback_enabled=bool(ctx.get("stock_fallback_enabled", True)),
        # Virtual Presenter (V14-C): estritamente desativado para novas gerações autônomas
        avatar_mode="none",
        avatar_provider="local",
        avatar_character_id="",
        avatar_asset_path="",
    )

    contract_eval = validate_autonomous_brazilian_content_contract(params)
    if not contract_eval["valid"]:
        raise AutonomousConfigError(
            f"Violação do Contrato de Conteúdo Brasileiro (V16.1): {', '.join(contract_eval['reasons'])}"
        )

    return params


def check_required_providers_preflight(
    video_source: Optional[str] = None,
    voice_name: Optional[str] = None,
    db_path: Optional[str] = None,
    flow_enabled: bool = False,
    flow_scene_count: Optional[int] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Validação passiva e estática (sem chamadas pagas) de provedores requeridos."""
    from app.config import config
    from app.models.llm_provider import get_llm_provider, DEFAULT_LLM_PROVIDER_ID
    from app.services import voice

    # Se não especificado explicitamente, herda os parâmetros configurados canônicos
    if video_source is None:
        video_source = config.app.get("video_source", "pexels")

    if voice_name is None:
        mode = config.ui.get("voice_mode")
        if mode == "none":
            voice_name = voice.NO_VOICE_NAME
        else:
            voice_name = config.ui.get("voice_name", "")

    details: Dict[str, Any] = {}

    # 1. FFmpeg
    health_summary = operator_console.get_provider_health_summary(db_path=db_path)
    ffmpeg_st = health_summary.get("FFmpeg", {}).get("status")
    if ffmpeg_st == operator_console.PROVIDER_UNAVAILABLE or not utils.check_ffmpeg_ready():
        return False, "FFmpeg não encontrado no PATH ou não executável", {"FFmpeg": "UNAVAILABLE"}
    details["FFmpeg"] = "HEALTHY"

    # 2. Armazenamento (>= 2GB livres)
    try:
        task_dir_path = utils.task_dir()
        _, _, free_bytes = shutil.disk_usage(task_dir_path)
        free_gb = free_bytes / (1024 ** 3)
        if free_gb < MIN_REQUIRED_DISK_FREE_GB:
            return False, f"Armazenamento insuficiente ({free_gb:.2f} GB livres < mínimo {MIN_REQUIRED_DISK_FREE_GB} GB)", {"Storage": "LOW"}
        details["Storage"] = f"{free_gb:.2f}GB"
    except Exception as exc:
        logger.warning(f"[AUTONOMOUS_PRODUCTION] Falha ao verificar disco: {exc}")

    # 3. LLM Configurado
    llm_prov_id = config.app.get("llm_provider", DEFAULT_LLM_PROVIDER_ID)
    prov_spec = get_llm_provider(llm_prov_id)
    if prov_spec and prov_spec.requires_api_key:
        api_key = config.app.get(prov_spec.config_key("api_key"), "") or os.environ.get(prov_spec.config_key("api_key").upper(), "")
        if not api_key:
            if llm_prov_id == "gemini":
                api_key = config.app.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY")
            elif llm_prov_id == "openai":
                api_key = config.app.get("openai_api_key") or os.environ.get("OPENAI_API_KEY")
        if not api_key:
            return False, f"Provedor de LLM configurado ('{llm_prov_id}') não possui API Key configurada", {"LLM": "UNAVAILABLE"}
    details["LLM"] = "HEALTHY"

    # 4. Provedor de TTS Selecionado
    if voice.is_no_voice(voice_name):
        details["TTS"] = "None (No Voiceover)"
    elif not voice_name or not voice_name.strip():
        return False, "voice_name vazio quando TTS ativo na configuração persistida", {"TTS": "MISSING"}
    elif not is_valid_pt_br_voice(voice_name):
        return False, f"voice_name '{voice_name}' não pertence ao locale pt-BR exigido pelo contrato autônomo (V16.1)", {"TTS": "INVALID_LOCALE"}
    else:
        clean_voice = voice_name.lower().strip()
        if "azure" in clean_voice:
            azure_key = config.azure.get("speech_key") or os.environ.get("AZURE_SPEECH_KEY")
            if not azure_key:
                return False, "Provedor Azure TTS selecionado mas speech_key ausente", {"TTS": "UNAVAILABLE"}
            details["TTS"] = "Azure"
        elif "elevenlabs" in clean_voice:
            el_key = config.elevenlabs.get("api_key") or os.environ.get("ELEVENLABS_API_KEY")
            if not el_key:
                return False, "Provedor ElevenLabs selecionado mas api_key ausente", {"TTS": "UNAVAILABLE"}
            details["TTS"] = "ElevenLabs"
        elif "siliconflow" in clean_voice:
            sf_key = config.siliconflow.get("api_key") or os.environ.get("SILICONFLOW_API_KEY")
            if not sf_key:
                return False, "Provedor SiliconFlow TTS selecionado mas api_key ausente", {"TTS": "UNAVAILABLE"}
            details["TTS"] = "SiliconFlow"
        elif "gemini" in clean_voice:
            gemini_key = config.app.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY")
            if not gemini_key:
                return False, "Provedor Gemini TTS selecionado mas gemini_api_key ausente", {"TTS": "UNAVAILABLE"}
            details["TTS"] = "Gemini"
        else:
            try:
                import edge_tts  # noqa: F401
                details["TTS"] = "Edge TTS"
            except Exception as exc:
                return False, f"Provedor de TTS (Edge TTS) indisponível: {exc}", {"TTS": "UNAVAILABLE"}

    # 5. Fonte de Mídia Selecionada (contratos canônicos: pexels_api_keys, pixabay_api_keys, coverr_api_keys)
    source_clean = (video_source or "pexels").lower().strip()
    if source_clean not in ALLOWED_AUTONOMOUS_VIDEO_SOURCES:
        return False, f"Fonte requer confirmação de custo e não é permitida em modo autônomo: '{source_clean}'", {"Media": "UNAUTHORIZED_SOURCE"}

    from app.services import material
    if source_clean == "pexels":
        if not material.has_material_api_keys("pexels"):
            return False, "Fonte de mídia 'pexels' selecionada mas pexels_api_keys não está configurada", {"Media": "UNAVAILABLE"}
        details["Media"] = "Pexels"
    elif source_clean == "pixabay":
        if not material.has_material_api_keys("pixabay"):
            return False, "Fonte de mídia 'pixabay' selecionada mas pixabay_api_keys não está configurada", {"Media": "UNAVAILABLE"}
        details["Media"] = "Pixabay"
    elif source_clean == "coverr":
        if not material.has_material_api_keys("coverr"):
            return False, "Fonte de mídia 'coverr' selecionada mas coverr_api_keys não está configurada", {"Media": "UNAVAILABLE"}
        details["Media"] = "Coverr"

    # 6. Google Flow Multi-Account Pool (se Flow estiver ativado no perfil)
    if flow_enabled:
        from app.services import flow_account_pool
        scene_cnt = int(flow_scene_count or 6)
        req_credits = scene_cnt * flow_account_pool.DEFAULT_FLOW_CREDITS_PER_SCENE
        acct = flow_account_pool.select_flow_account(required_credits=req_credits)
        if not acct:
            return (
                False,
                f"Créditos Flow insuficientes no pool de contas (necessário: {req_credits} cr para {scene_cnt} cenas)",
                {"Flow": "INSUFFICIENT_CREDITS"},
            )
        details["Flow"] = f"Account {acct.get('account_id')}"

    return True, "Todos os provedores necessários estão disponíveis", details


# ---------------------------------------------------------------------------
# 5. Ciclo Principal do Orquestrador
# ---------------------------------------------------------------------------

def _recover_waiting_task(task_id: str, db_path: Optional[str] = None,
                          task_base_dir: Optional[str] = None,
                          batch_context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Revalidate persisted approval before retrying the existing scheduler."""
    from app.services import state as sm

    task = dict(sm.state.get_task(task_id) or {})
    if task.get("state") in (const.TASK_STATE_FAILED, const.TASK_STATE_CANCELLED) or task.get("cancelled"):
        raise ValueError("waiting_task_not_complete")

    video = scheduler.get_task_final_video(task_id, task_base_dir=task_base_dir)
    if not video or not os.path.isfile(video) or os.path.getsize(video) <= 0:
        raise ValueError("waiting_final_video_missing")

    if task.get("state") in (const.TASK_STATE_PROCESSING, const.TASK_STATE_PENDING):
        try:
            from app.services import webui_task
            if webui_task.has_active_generation_tasks() and task_id in webui_task.get_active_task_ids():
                raise ValueError("waiting_task_not_complete")
        except Exception:
            pass

    if batch_context and "safety" in batch_context:
        safety = batch_context["safety"].get(task_id) or {}
    else:
        safety = safety_gate.get_safety_assessment(task_id, db_path=db_path) or {}
    if safety.get("safety_status") != const.SAFETY_STATUS_PASS:
        raise ValueError("waiting_safety_not_pass")

    if batch_context and "quality" in batch_context:
        quality = batch_context["quality"].get(task_id)
        prof_id_ctx = batch_context.get("task_profiles", {}).get(task_id)
        profile = {"profile_id": prof_id_ctx} if prof_id_ctx else None
        human_review = batch_context.get("human_review", {}).get(task_id)
    else:
        with scheduler.get_connection(db_path) as conn:
            quality = conn.execute(
                "SELECT quality_score, quality_label FROM content_quality_scores "
                "WHERE task_id = ? ORDER BY created_at DESC, id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            profile = conn.execute(
                "SELECT profile_id FROM task_profiles WHERE task_id = ?", (task_id,),
            ).fetchone()

            human_review = None
            has_review_tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='operator_video_reviews';"
            ).fetchone()
            if has_review_tbl:
                human_review = conn.execute(
                    "SELECT decision, operator_id, approved_below_threshold FROM operator_video_reviews WHERE task_id = ? AND decision = 'APPROVED';",
                    (task_id,),
                ).fetchone()

    score = float(quality["quality_score"]) if quality else float("nan")
    is_auto_quality_approved = (
        math.isfinite(score)
        and score >= MIN_QUALITY_SCORE_FOR_AUTONOMOUS
        and quality
        and quality["quality_label"] in ("GOOD", "STRONG")
    )
    if not is_auto_quality_approved:
        # CF-3B-01: Restringe aprovação humana estritamente à faixa 55.0 <= score < 70.0
        is_human_eligible = (math.isfinite(score) and 55.0 <= score < MIN_QUALITY_SCORE_FOR_AUTONOMOUS)
        if not (is_human_eligible and human_review):
            raise ValueError("waiting_quality_not_approved")

    # Validação centralizada fail-closed dos gates técnico, segurança e copyright para todas as tarefas elegíveis
    ts_ok, ts_reason, _ = scheduler.validate_candidate_technical_and_safety_gates(
        task_id=task_id,
        task_data=task,
        db_path=db_path,
        task_base_dir=task_base_dir,
        batch_context=batch_context,
    )
    if not ts_ok:
        raise ValueError(f"waiting_technical_or_safety_failed: {ts_reason}")

    if batch_context and "task_platforms" in batch_context:
        persisted_plats = batch_context["task_platforms"].get(task_id, [])
    else:
        persisted_plats = scheduler.get_task_platforms(task_id, db_path=db_path)

    prof_id = profile["profile_id"] if profile else profile_manager.DEFAULT_PROFILE_ID
    if batch_context and "plats_by_prof" in batch_context:
        target_platforms = batch_context["plats_by_prof"].get(prof_id) or get_channel_active_platforms(prof_id, db_path=db_path)
    else:
        target_platforms = get_channel_active_platforms(prof_id, db_path=db_path)
    if not target_platforms:
        raise ValueError("waiting_no_eligible_destinations")

    if batch_context and "profiles" in batch_context:
        prof = batch_context["profiles"].get(prof_id)
    else:
        prof = profile_manager.get_profile(prof_id, db_path=db_path) if profile else None
    if not prof or not prof.get("is_active"):
        raise ValueError("waiting_profile_unavailable")

    # Auto-reconciliação para tarefas legítimas de perfil autônomo ativo (Missão G + Hotfix TikTok)
    has_active_persisted = any(p in target_platforms for p in persisted_plats)
    has_active_planned = any(p in target_platforms for p in (task.get("planned_platforms") or []))
    if not has_active_persisted and not has_active_planned:
        if target_platforms and profile and profile["profile_id"]:
            scheduler.save_task_platforms(task_id, target_platforms, db_path=db_path)
            persisted_plats = scheduler.get_task_platforms(task_id, db_path=db_path)
            if batch_context and "task_platforms" in batch_context:
                batch_context["task_platforms"][task_id] = persisted_plats
        else:
            raise ValueError("waiting_destination_missing")

    resolved_channel = None
    if batch_context and "channels_by_prof" in batch_context:
        prof_chans = [c for c in batch_context["channels_by_prof"].get(prof_id, []) if c.get("is_enabled")]
        if "youtube" in target_platforms:
            resolved_channel = [c for c in prof_chans if c.get("platform") == "youtube"]
            if not resolved_channel:
                raise ValueError("waiting_youtube_channel_unavailable")
        elif "tiktok" in target_platforms:
            resolved_channel = [c for c in prof_chans if c.get("platform") == "tiktok"]
            if not resolved_channel:
                raise ValueError("waiting_tiktok_channel_unavailable")
        else:
            raise ValueError("waiting_channel_unavailable")
    else:
        if "youtube" in target_platforms:
            resolved_channel = profile_manager.resolve_task_channels(task_id, platforms=["youtube"], db_path=db_path)
            if not resolved_channel:
                raise ValueError("waiting_youtube_channel_unavailable")
        elif "tiktok" in target_platforms:
            resolved_channel = profile_manager.resolve_task_channels(task_id, platforms=["tiktok"], db_path=db_path)
            if not resolved_channel:
                raise ValueError("waiting_tiktok_channel_unavailable")
        else:
            raise ValueError("waiting_channel_unavailable")

    chan_id = resolved_channel[0].get("channel_id") or resolved_channel[0].get("id")
    prof_id = profile["profile_id"] if profile else profile_manager.DEFAULT_PROFILE_ID

    # NOTA DE OTIMIZAÇÃO: O Copyright Provenance Gate já é validado de forma estrita e fail-closed
    # acima dentro de scheduler.validate_candidate_technical_and_safety_gates (passagem única).

    if not (batch_context and "plats_by_prof" in batch_context and target_platforms):
        target_platforms = resolve_autonomous_planned_platforms(prof_id, db_path=db_path)
    combined_plats = [p for p in target_platforms if p in persisted_plats or p in target_platforms]
    if not combined_plats:
        raise ValueError("waiting_no_eligible_destinations")

    quality_lbl = quality["quality_label"] if quality else ("APPROVED_BY_OPERATOR" if human_review else "UNKNOWN")
    task.update(task_id=task_id, state=const.TASK_STATE_COMPLETE, video_file=video,
                safety_status=const.SAFETY_STATUS_PASS, planned_platforms=combined_plats,
                profile_id=prof_id, quality_score=score,
                quality_label=quality_lbl,
                channel_id=chan_id,
                copyright_provenance_gate="PASS")
    return task


def run_autonomous_cycle(
    force: bool = False,
    one_shot: bool = False,
    now: Optional[datetime] = None,
    db_path: Optional[str] = None,
    profile_id: Optional[str] = None,
    channel_id: Optional[str] = None,
    task_base_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Serialize worker/manual cycles inside the PRIMARY process."""
    if not _cycle_lock.acquire(blocking=False):
        return {
            "status": "busy",
            "reason": "cycle_in_progress",
            "message": "Ciclo de produção autônoma já em execução em segundo plano.",
        }
    try:
        return _run_autonomous_cycle(
            force=force,
            one_shot=one_shot,
            now=now,
            db_path=db_path,
            profile_id=profile_id,
            channel_id=channel_id,
            task_base_dir=task_base_dir,
        )
    finally:
        _cycle_lock.release()


def _run_autonomous_cycle(
    force: bool = False,
    one_shot: bool = False,
    now: Optional[datetime] = None,
    db_path: Optional[str] = None,
    profile_id: Optional[str] = None,
    channel_id: Optional[str] = None,
    task_base_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Executa um ciclo determinístico e idempotente do loop de produção autônoma.

    Responsabilidades:
    1. Exige nó PRIMARY e fábrica RUNNING.
    2. Verifica autonomous_mode_enabled (ou one_shot=True para execução supervisionada).
    3. Monitora/revisa a geração atual antes de escolher uma nova ação.
    4. Recupera aprovações persistidas e tenta agendar uma task se houver slot.
    5. Avalia espaço em disco e saúde passiva dos provedores críticos requeridos.
    6. Verifica teto de gerações em 24h.
    7. Calcula estoque pronto elegível estritamente para YouTube.
    8. Se estoque suficiente -> entra em IDLE.
    9. Se estoque insuficiente -> seleciona tópico sem duplicação e cria nova tarefa no pipeline existente.
    10. Marca trend como USED apenas após sucesso de submissão da task.
    11. Tarefas aprovadas são adotadas no Scheduler exclusivamente para YouTube.
    12. Registra operational_events e atualiza telemetria isolada por perfil.
    """
    scheduler.init_db(db_path)
    current_time = scheduler._normalize_utc(now)
    now_iso = scheduler._to_iso(current_time)

    target_profile_id = profile_id or profile_manager.get_active_profile_id(db_path=db_path)
    target_channel_id = channel_id or resolve_autonomous_primary_channel(target_profile_id, db_path=db_path)

    def _set_status(key: str, val: Any) -> None:
        _set_cycle_setting(key, val, profile_id=target_profile_id, db_path=db_path)

    def _get_status(key: str, default: Any = None) -> Any:
        return _get_cycle_setting(key, default, profile_id=target_profile_id, db_path=db_path)

    # -----------------------------------------------------------------------
    # Guarda 1: PRIMARY Lock
    # -----------------------------------------------------------------------
    try:
        operator_console.require_primary_instance(db_path=db_path)
    except PermissionError as p_err:
        _set_status(KEY_AUTONOMOUS_STATE, STATE_BLOCKED)
        _set_status(KEY_AUTONOMOUS_MESSAGE, "Instância em modo SECONDARY_VIEW_ONLY. Produção autônoma bloqueada.")
        return {
            "status": "blocked",
            "reason": "secondary_view_only",
            "message": str(p_err),
        }

    # -----------------------------------------------------------------------
    # Guarda 2: Factory State RUNNING
    # -----------------------------------------------------------------------
    if operator_console.is_factory_paused(db_path=db_path):
        _set_status(KEY_AUTONOMOUS_STATE, STATE_BLOCKED)
        _set_status(KEY_AUTONOMOUS_MESSAGE, "Fábrica PAUSADA. Novas produções e agendamentos bloqueados.")
        return {
            "status": "blocked",
            "reason": "factory_paused",
            "message": "Fábrica pausada pelo operador",
        }

    # -----------------------------------------------------------------------
    # Guarda 3: Produção ou Agendamento Ativo
    # -----------------------------------------------------------------------
    sched_settings = scheduler.get_all_settings(db_path=db_path)
    is_sched_enabled = bool(sched_settings.get("scheduler_enabled", False))
    is_prod_enabled = is_profile_autonomous_mode_enabled(target_profile_id, db_path=db_path) or one_shot

    if not is_prod_enabled and not is_sched_enabled:
        msg = f"Produção autônoma e agendamento desativados para perfil '{target_profile_id}'."
        _set_status(KEY_AUTONOMOUS_STATE, STATE_DISABLED)
        _set_status(KEY_AUTONOMOUS_MESSAGE, msg)
        return {
            "status": "disabled",
            "profile_id": target_profile_id,
            "message": f"autonomous_mode_enabled is False and scheduler_enabled is False for profile '{target_profile_id}'",
        }

    # Guarda 3B: Destino de Publicação Habilitado (Fail-closed)
    active_platforms = get_channel_active_platforms(target_profile_id, db_path=db_path)
    if is_prod_enabled and not active_platforms:
        msg = "Nenhum canal/destino de publicação habilitado para o perfil (YouTube ou TikTok)."
        _set_status(KEY_AUTONOMOUS_STATE, STATE_BLOCKED)
        _set_status(KEY_AUTONOMOUS_MESSAGE, msg)
        return {
            "status": "blocked",
            "reason": "no_publish_destination",
            "message": msg,
            "profile_id": target_profile_id,
        }

    # -----------------------------------------------------------------------
    # Etapa A2: Tratar Geração Anterior / Revisão de Tarefas Concluídas
    # -----------------------------------------------------------------------
    # Reconciliação não-destrutiva de tarefas órfãs (reutiliza mecanismo existente)
    try:
        operator_console.reconcile_orphaned_tasks(task_base_dir=task_base_dir, db_path=db_path)
    except Exception as rec_err:
        logger.debug(f"[AUTONOMOUS] Erro na reconciliação de tarefas órfãs (ignorado): {rec_err}")

    current_task_id = _get_status(KEY_AUTONOMOUS_CURRENT_TASK_ID, None)
    if current_task_id:
        task_prof = profile_manager.get_task_profile_id(current_task_id, db_path=db_path)
        is_default_target = not target_profile_id or target_profile_id in (profile_manager.DEFAULT_PROFILE_ID, "default")
        is_default_task = not task_prof or task_prof in (profile_manager.DEFAULT_PROFILE_ID, "default")
        if (is_default_target and not is_default_task) or (not is_default_target and task_prof != target_profile_id):
            current_task_id = None

    # Se há tarefas ativas gerando no task manager
    if webui_task.has_active_generation_tasks():
        _set_status(KEY_AUTONOMOUS_STATE, STATE_GENERATING)
        active_ids = webui_task.get_active_task_ids()
        msg = f"Geração em andamento (tarefas ativas: {', '.join(active_ids[:3])})"
        _set_status(KEY_AUTONOMOUS_MESSAGE, msg)
        res = {
            "status": "busy",
            "reason": "active_tasks_generating",
            "state": STATE_GENERATING,
            "message": msg,
            "active_task_ids": active_ids,
        }
        if current_task_id:
            res["task_id"] = current_task_id
        return res

    if current_task_id:
        from app.services import state as sm
        task_data = sm.state.get_task(current_task_id) or {}
        task_state = task_data.get("state")
        video_path = scheduler.get_task_final_video(current_task_id, task_base_dir=task_base_dir)
        has_final_video = bool(video_path and os.path.isfile(video_path) and os.path.getsize(video_path) > 0)
        failed_stage = task_data.get("failed_stage")

        # 1. Terminal explícito: FAILED
        if task_state == const.TASK_STATE_FAILED:
            failed_task_id = current_task_id
            _set_status(KEY_AUTONOMOUS_CURRENT_TASK_ID, "")
            if _is_insufficient_pool_credits_failure(task_data):
                err_detail = task_data.get("error") or failed_stage or "Créditos Flow insuficientes no pool"
                return _record_flow_insufficient_credits_block(
                    profile_id=target_profile_id,
                    message=err_detail,
                    task_id=failed_task_id,
                    details={
                        "Flow": "INSUFFICIENT_CREDITS",
                        "error_code": "INSUFFICIENT_POOL_CREDITS",
                        "failed_stage": failed_stage or task_data.get("stage"),
                    },
                    db_path=db_path,
                    log_event=True,
                )
            if _is_web_research_unavailable_failure(task_data):
                err_detail = task_data.get("error") or "Pesquisa na web indisponível"
                msg = (
                    f"Pesquisa na web indisponível no roteiro ({err_detail}). "
                    f"Vídeo adiado por {WEB_RESEARCH_COOLDOWN_MINUTES} min (sem consumir tentativa)."
                )
                return _record_web_research_unavailable(
                    profile_id=target_profile_id,
                    message=msg,
                    stage="script",
                    now=current_time,
                    task_id=failed_task_id,
                    details={
                        "WebResearch": "UNAVAILABLE",
                        "reason": "web_research_unavailable",
                        "failed_stage": failed_stage or task_data.get("stage") or "script",
                    },
                    db_path=db_path,
                    log_event=True,
                    set_cooldown=True,
                    return_status="blocked",
                )
            _set_status(KEY_AUTONOMOUS_STATE, STATE_ERROR)
            is_interrupted = (
                failed_stage in ("interrupted_by_restart", "generation_interrupted")
                or "interrompida" in str(task_data.get("error", "")).lower()
                or "interrupted" in str(task_data.get("error", "")).lower()
            )
            if is_interrupted:
                msg = f"Geração da tarefa {failed_task_id} interrompida (reboot/crash). Vídeo final ausente."
                _set_status(KEY_AUTONOMOUS_LAST_ERROR, msg)
                _set_status(KEY_AUTONOMOUS_MESSAGE, msg)
                operator_console.log_operational_event(
                    component="autonomous_production",
                    severity=operator_console.SEVERITY_WARNING,
                    event_type="generation_interrupted_recovery",
                    task_id=failed_task_id,
                    message=msg,
                    db_path=db_path,
                )
                return {
                    "status": "recovery_error",
                    "task_id": failed_task_id,
                    "reason": "generation_interrupted",
                    "message": msg,
                }
            else:
                err_detail = task_data.get("error") or failed_stage or "Falha na geração"
                err_code = task_data.get("error_code")
                msg = f"Geração da tarefa {failed_task_id} falhou: {err_detail}"
                _set_status(KEY_AUTONOMOUS_LAST_ERROR, msg)
                _set_status(KEY_AUTONOMOUS_MESSAGE, msg)
                operator_console.log_operational_event(
                    component="autonomous_production",
                    severity=operator_console.SEVERITY_ERROR,
                    event_type="generation_failed",
                    task_id=failed_task_id,
                    message=msg,
                    metadata={
                        "failed_stage": failed_stage or task_data.get("failed_stage") or task_data.get("stage"),
                        "error_code": err_code,
                        "error": err_detail,
                    },
                    db_path=db_path,
                )
                return {
                    "status": "error",
                    "task_id": failed_task_id,
                    "reason": "generation_failed",
                    "message": msg,
                }

        # 2. Terminal explícito: CANCELLED
        if task_state == const.TASK_STATE_CANCELLED or bool(task_data.get("cancelled")):
            cancelled_task_id = current_task_id
            _set_status(KEY_AUTONOMOUS_CURRENT_TASK_ID, "")
            _set_status(KEY_AUTONOMOUS_STATE, STATE_IDLE)
            msg = f"Geração da tarefa {cancelled_task_id} cancelada."
            _set_status(KEY_AUTONOMOUS_MESSAGE, msg)
            operator_console.log_operational_event(
                component="autonomous_production",
                severity=operator_console.SEVERITY_INFO,
                event_type="generation_cancelled",
                task_id=cancelled_task_id,
                message=msg,
                db_path=db_path,
            )
            return {
                "status": "cancelled",
                "task_id": cancelled_task_id,
                "message": msg,
            }

        # 3. Geração em andamento / Incompleta (sem evidência positiva de conclusão)
        # Regra FAIL-CLOSED: ausência de final-*.mp4 NÃO significa finalizada/reprovada.
        # Exige evidência positiva: arquivo existe, tamanho > 0 bytes, e estado não está PENDING/PROCESSING.
        is_worker_alive = bool(
            (webui_task.has_active_generation_tasks() and current_task_id in webui_task.get_active_task_ids())
            or (task_state in (const.TASK_STATE_PROCESSING, const.TASK_STATE_PENDING))
        )
        if not has_final_video and not is_worker_alive:
            # Recuperação determinística de interrupção inesperada (queda de energia / reboot - Missão G)
            failed_task_id = current_task_id
            _set_status(KEY_AUTONOMOUS_CURRENT_TASK_ID, "")
            _set_status(KEY_AUTONOMOUS_STATE, STATE_ERROR)
            msg = f"Geração da tarefa {failed_task_id} interrompida por reinicialização do sistema (queda de energia/reboot). Vídeo final ausente."
            _set_status(KEY_AUTONOMOUS_LAST_ERROR, msg)
            _set_status(KEY_AUTONOMOUS_MESSAGE, msg)
            operator_console.log_operational_event(
                component="autonomous_production",
                severity=operator_console.SEVERITY_WARNING,
                event_type="generation_interrupted_recovery",
                task_id=failed_task_id,
                message=msg,
                db_path=db_path,
            )
            return {
                "status": "recovery_error",
                "task_id": failed_task_id,
                "reason": "generation_interrupted",
                "message": msg,
            }

        is_still_generating = (
            not has_final_video
            or task_state in (const.TASK_STATE_PROCESSING, const.TASK_STATE_PENDING)
            or (webui_task.has_active_generation_tasks() and current_task_id in webui_task.get_active_task_ids())
        )

        if is_still_generating:
            _set_status(KEY_AUTONOMOUS_STATE, STATE_GENERATING)
            msg = f"Geração da tarefa {current_task_id} em andamento. Aguardando conclusão do vídeo..."
            _set_status(KEY_AUTONOMOUS_MESSAGE, msg)
            return {
                "status": "generating",
                "state": STATE_GENERATING,
                "task_id": current_task_id,
                "message": msg,
            }

        # 4. Evidência positiva de conclusão confirmada: avaliar Gates exatamente uma vez
        _set_status(KEY_AUTONOMOUS_STATE, STATE_REVIEWING)
        _set_status(KEY_AUTONOMOUS_MESSAGE, f"Avaliando Gates para tarefa {current_task_id}...")

        approved, reason, metrics = evaluate_completed_task_gates(
            current_task_id,
            db_path=db_path,
            task_base_dir=task_base_dir,
        )
        _set_status(KEY_AUTONOMOUS_CURRENT_TASK_ID, "")

        if approved:
            # Reseta contador de rejeições consecutivas e limpa tracking de rejeição narrativa isolada
            _set_cycle_setting(KEY_AUTONOMOUS_CONSECUTIVE_REJECTIONS, "0", profile_id=target_profile_id, db_path=db_path)
            _set_cycle_setting(KEY_AUTONOMOUS_REJECTED_NARRATIVE_STRUCTURE, "", profile_id=target_profile_id, db_path=db_path)

            operator_console.log_operational_event(
                component="autonomous_production",
                severity=operator_console.SEVERITY_INFO,
                event_type="generation_approved",
                task_id=current_task_id,
                message=f"Tarefa {current_task_id} aprovada nos Gates de Qualidade e Segurança.",
                metadata=metrics,
                db_path=db_path,
            )

            _set_status(KEY_AUTONOMOUS_STATE, STATE_SCHEDULING)
            planned_plats = resolve_autonomous_planned_platforms(target_profile_id, db_path=db_path)
            if not planned_plats:
                summary = f"Tarefa {current_task_id} aprovada nos Gates, mas nenhum destino elegível configurado."
                _set_status(KEY_AUTONOMOUS_LAST_RESULT, summary)
                _set_status(KEY_AUTONOMOUS_STATE, STATE_IDLE)
                _set_status(KEY_AUTONOMOUS_MESSAGE, summary)
                _set_status(KEY_AUTONOMOUS_LAST_TICK, now_iso)
                return {
                    "status": "no_destinations",
                    "task_id": current_task_id,
                    "scheduled_items": 0,
                    "metrics": metrics,
                    "message": summary,
                }
            scheduler.adopt_tasks_into_scheduler([current_task_id], planned_plats, db_path=db_path)

            from app.services import state as sm
            task_data = dict(sm.state.get_task(current_task_id) or {})
            task_data["task_id"] = current_task_id
            if not task_data.get("video_file") and video_path:
                task_data["video_file"] = video_path
            task_data["state"] = const.TASK_STATE_COMPLETE
            task_data["planned_platforms"] = planned_plats
            task_data["profile_id"] = target_profile_id
            if target_channel_id:
                task_data["channel_id"] = target_channel_id

            scheduler.save_task_platforms(current_task_id, planned_plats, db_path=db_path)

            scheduled_items = scheduler.plan_schedule(
                tasks=[task_data], now=current_time, db_path=db_path, task_base_dir=task_base_dir
            )

            if scheduled_items:
                operator_console.log_operational_event(
                    component="autonomous_production",
                    severity=operator_console.SEVERITY_INFO,
                    event_type="task_approved_and_scheduled",
                    task_id=current_task_id,
                    message=f"Tarefa {current_task_id} aprovada nos Gates e agendada para {', '.join(planned_plats)}.",
                    metadata=metrics,
                    db_path=db_path,
                )
                summary = f"Tarefa {current_task_id} aprovada (Score {metrics.get('quality_score', 0):.1f}) e agendada."
                _set_status(KEY_AUTONOMOUS_LAST_RESULT, summary)
                _set_status(KEY_AUTONOMOUS_STATE, STATE_IDLE)
                _set_status(KEY_AUTONOMOUS_MESSAGE, summary)
                _set_status(KEY_AUTONOMOUS_LAST_TICK, now_iso)
                return {
                    "status": "scheduled",
                    "task_id": current_task_id,
                    "scheduled_items": len(scheduled_items),
                    "metrics": metrics,
                }
            else:
                # Aprovado mas sem slot imediato no Growth Mode -> waiting_schedule
                _set_status(KEY_AUTONOMOUS_WAITING_TASK_ID, current_task_id)
                _set_status(KEY_AUTONOMOUS_STATE, STATE_WAITING_SCHEDULE)
                msg = f"Tarefa {current_task_id} aprovada (Score {metrics.get('quality_score', 0):.1f}) aguardando slot de agendamento no Growth Mode."
                _set_status(KEY_AUTONOMOUS_MESSAGE, msg)
                _set_status(KEY_AUTONOMOUS_LAST_RESULT, msg)
                operator_console.log_operational_event(
                    component="autonomous_production",
                    severity=operator_console.SEVERITY_INFO,
                    event_type="task_waiting_schedule",
                    task_id=current_task_id,
                    message=msg,
                    metadata=metrics,
                    db_path=db_path,
                )
                return {
                    "status": "waiting_schedule",
                    "task_id": current_task_id,
                    "scheduled_items": 0,
                    "metrics": metrics,
                }
        else:
            rejected_task_id = current_task_id
            q_score_val = metrics.get("quality_score")
            is_sub_55 = (
                isinstance(q_score_val, (int, float))
                and math.isfinite(q_score_val)
                and q_score_val < 55.0
            )

            is_review_hold = False
            if not is_sub_55:
                is_review_hold = bool(
                    metrics.get("is_safety_review")
                    or metrics.get("is_quality_review")
                    or metrics.get("safety_status") == const.SAFETY_STATUS_REVIEW
                    or metrics.get("quality_label") in ("REVIEW", quality_score.LABEL_REVIEW)
                    or metrics.get("borderline_candidate")
                    or (
                        isinstance(q_score_val, (int, float))
                        and 55.0 <= q_score_val < MIN_QUALITY_SCORE_FOR_AUTONOMOUS
                        and metrics.get("safety_status") == const.SAFETY_STATUS_PASS
                    )
                )
            else:
                # CF-3B-03: q_score finito < 55.0 é rejeição definitiva.
                # Só retém se houver motivo explícito de Safety Review:
                if metrics.get("is_safety_review") or metrics.get("safety_status") == const.SAFETY_STATUS_REVIEW:
                    is_review_hold = True

            if is_review_hold:
                # RN-03: Vídeos em REVIEW ficam retidos para avaliação humana (HELD_FOR_REVIEW / HELD_SAFETY_REVIEW).
                # NÃO contar como rejeição definitiva: NÃO incrementar consecutive_rejections nem inflar Circuit Breaker.
                review_stage = (
                    "HELD_SAFETY_REVIEW"
                    if metrics.get("safety_status") == const.SAFETY_STATUS_REVIEW
                    else "HELD_FOR_REVIEW"
                )
                try:
                    from app.services import state as sm
                    sm.state.patch_task(
                        rejected_task_id,
                        gate_status="held_for_review",
                        gate_reason=reason,
                        stage=review_stage,
                    )
                except Exception:
                    pass

                # CF-3B-03: Persistir stage e gate_status de retenção em script.json via task_artifacts.patch_script_data
                try:
                    from app.services import task_artifacts
                    task_artifacts.patch_script_data(
                        rejected_task_id,
                        stage=review_stage,
                        gate_status="held_for_review",
                        gate_reason=reason,
                    )
                except Exception as art_exc:
                    logger.warning(f"[AUTONOMOUS_PRODUCTION] Erro ao persistir retenção em script.json: {art_exc}")

                operator_console.log_operational_event(
                    component="autonomous_production",
                    severity=operator_console.SEVERITY_INFO,
                    event_type="task_held_for_review",
                    task_id=current_task_id,
                    message=f"Tarefa {current_task_id} retida para avaliação humana ({review_stage}): {reason}",
                    metadata=metrics,
                    db_path=db_path,
                )
                hold_summary = f"Tarefa {current_task_id} retida para revisão ({review_stage}): {reason}"
                _set_status(KEY_AUTONOMOUS_LAST_RESULT, hold_summary)
                _set_status(KEY_AUTONOMOUS_STATE, STATE_IDLE)
                _set_status(KEY_AUTONOMOUS_MESSAGE, hold_summary)
                _set_status(KEY_AUTONOMOUS_LAST_TICK, now_iso)
                return {
                    "status": "rejected",
                    "held_for_review": True,
                    "stage": review_stage,
                    "task_id": rejected_task_id,
                    "reason": reason,
                    "metrics": metrics,
                    "message": hold_summary,
                }
            else:
                consec = get_consecutive_rejections(db_path=db_path, profile_id=target_profile_id) + 1
                _set_cycle_setting(KEY_AUTONOMOUS_CONSECUTIVE_REJECTIONS, str(consec), profile_id=target_profile_id, db_path=db_path)

                try:
                    from app.services import state as sm
                    sm.state.patch_task(rejected_task_id, gate_status="rejected", gate_reason=reason)
                except Exception:
                    pass

                from app.services import state as sm
                rej_task = sm.state.get_task(rejected_task_id) or {}
                rej_struct = rej_task.get("narrative_structure") or metrics.get("narrative_structure")
                is_narrative_repetition = any(
                    term in str(reason).lower()
                    for term in ["repetição", "repetida", "mesma estrutura", "estrutura narrativa", "narrative_fit"]
                )
                if is_narrative_repetition and rej_struct:
                    rej_profile_id = rej_task.get("profile_id") or profile_manager.get_task_profile_id(rejected_task_id, db_path=db_path)
                    rej_channel_id = resolve_autonomous_youtube_channel(rej_profile_id, db_path=db_path)
                    set_channel_rejected_narrative_structure(rej_profile_id, rej_channel_id, str(rej_struct), db_path=db_path)

                operator_console.log_operational_event(
                    component="autonomous_production",
                    severity=operator_console.SEVERITY_WARNING,
                    event_type="task_gate_rejected",
                    task_id=current_task_id,
                    message=f"Tarefa {current_task_id} reprovada nos Gates: {reason}",
                    metadata=metrics,
                    db_path=db_path,
                )
                rejection_summary = f"Tarefa {current_task_id} retida: {reason}"
                _set_status(KEY_AUTONOMOUS_LAST_RESULT, rejection_summary)
                _set_status(KEY_AUTONOMOUS_STATE, STATE_IDLE)
                _set_status(KEY_AUTONOMOUS_MESSAGE, rejection_summary)
                _set_status(KEY_AUTONOMOUS_LAST_TICK, now_iso)
                return {
                    "status": "rejected",
                    "task_id": rejected_task_id,
                    "reason": reason,
                    "metrics": metrics,
                    "message": rejection_summary,
                }

    # Select exactly one action. A blocked publication destination is not a
    # generation lock; all persisted approvals remain discoverable after restart.
    stock_info = get_autonomous_ready_stock(task_base_dir=task_base_dir, db_path=db_path, profile_id=target_profile_id, channel_id=target_channel_id)

    if is_sched_enabled:
        waiting_task_id = _get_status(KEY_AUTONOMOUS_WAITING_TASK_ID, None)
        if waiting_task_id:
            wait_prof = profile_manager.get_task_profile_id(waiting_task_id, db_path=db_path)
            is_default_target = not target_profile_id or target_profile_id in (profile_manager.DEFAULT_PROFILE_ID, "default")
            is_default_wait = not wait_prof or wait_prof in (profile_manager.DEFAULT_PROFILE_ID, "default")
            if (is_default_target and not is_default_wait) or (not is_default_target and wait_prof != target_profile_id):
                waiting_task_id = None

        if waiting_task_id:
            try:
                _recover_waiting_task(waiting_task_id, db_path=db_path, task_base_dir=task_base_dir)
            except (ValueError, TypeError, OSError) as exc:
                _set_status(KEY_AUTONOMOUS_WAITING_TASK_ID, "")
                _set_status(KEY_AUTONOMOUS_STATE, STATE_WAITING_SCHEDULE)
                _set_status(KEY_AUTONOMOUS_MESSAGE, str(exc))
                return {"status": "waiting_schedule", "task_id": waiting_task_id,
                        "reason": "waiting_recovery_failed", "message": str(exc), "scheduled_items": 0}

        pending = []
        for task_data in (stock_info.get("ready_tasks") or stock_info.get("youtube_ready", [])):
            t_prof = task_data.get("profile_id") or target_profile_id
            target_plats = resolve_autonomous_planned_platforms(t_prof, db_path=db_path)
            if not target_plats:
                continue
            channels = profile_manager.resolve_task_channels(
                task_data["task_id"], platforms=target_plats, db_path=db_path)
            if not channels:
                continue
            # Avaliação estrita POR DESTINO (task_id + platform + channel_id):
            # A existência de agendamento em uma plataforma (ex: YouTube) NÃO pode bloquear o destino faltante (ex: TikTok)
            missing_channels = []
            with scheduler.get_connection(db_path) as conn:
                for c in channels:
                    plat = c.get("platform", "youtube").lower().strip()
                    cid = c.get("channel_id")
                    if not scheduler.has_existing_or_terminal_destination(
                        task_data["task_id"], plat, cid, conn
                    ):
                        missing_channels.append(c)
            if missing_channels:
                missing_plats = list(dict.fromkeys(c.get("platform", "youtube").lower().strip() for c in missing_channels))
                task_data["planned_platforms"] = missing_plats
                task_data["target_platforms"] = target_plats
                pending.append(task_data)
        # This pointer is scoped per profile for display and recovery
        _set_status(KEY_AUTONOMOUS_WAITING_TASK_ID, pending[0]["task_id"] if pending else "")
        for task_data in pending:
            t_prof = task_data.get("profile_id") or target_profile_id
            t_chan = task_data.get("channel_id") or target_channel_id
            missing_plats = task_data.get("planned_platforms", [])

            # Validação de capacidade por destino faltante: YouTube cheio ou pausado NÃO bloqueia TikTok
            has_capacity = False
            for plat in missing_plats:
                rate = scheduler.get_platform_rate_limits(
                    plat, now=current_time, profile_id=t_prof, channel_id=t_chan, db_path=db_path)
                if rate.get("enabled") and rate.get("available_slots", 0) > 0:
                    has_capacity = True
                else:
                    scheduler.log_growth_limit_block(
                        task_data["task_id"], t_prof, plat, rate,
                        now=current_time, db_path=db_path)
            if not has_capacity:
                continue

            retry_key = "autonomous_schedule_retry:" + task_data["task_id"]
            retry_at = get_autonomous_setting(retry_key, None, db_path=db_path)
            if retry_at:
                try:
                    if current_time < scheduler._from_iso(retry_at):
                        continue
                except (ValueError, TypeError):
                    pass  # Malformed retry metadata must not block the whole buffer.
            set_autonomous_setting(retry_key, scheduler._to_iso(current_time + timedelta(minutes=15)), db_path=db_path)
            # Salva o conjunto completo de plataformas no mapeamento permanente da task
            scheduler.save_task_platforms(task_data["task_id"], task_data.get("target_platforms") or missing_plats, db_path=db_path)
            scheduled = scheduler.plan_schedule(tasks=[task_data], now=current_time, db_path=db_path, task_base_dir=task_base_dir)
            status = "scheduled" if scheduled else "waiting_schedule"
            _set_status(KEY_AUTONOMOUS_STATE, STATE_IDLE if scheduled else STATE_WAITING_SCHEDULE)
            message = f"Task {task_data['task_id']}: {status} ({len(scheduled)} scheduled items)."
            _set_status(KEY_AUTONOMOUS_MESSAGE, message)
            _set_status(KEY_AUTONOMOUS_LAST_RESULT, message)
            if scheduled:
                set_autonomous_setting(retry_key, "", db_path=db_path)
                _set_status(KEY_AUTONOMOUS_WAITING_TASK_ID, "")
                operator_console.log_operational_event(
                    component="autonomous_production", severity=operator_console.SEVERITY_INFO,
                    event_type="task_approved_and_scheduled", task_id=task_data["task_id"],
                    message="Persisted approval scheduled.",
                    metadata={"scheduled_items": len(scheduled)}, db_path=db_path)
            return {"status": status, "task_id": task_data["task_id"],
                    "scheduled_items": len(scheduled), "message": message}

    ready_total = stock_info["ready_count"]
    target_stock = stock_info["target_stock"]

    if not is_prod_enabled:
        _set_status(KEY_AUTONOMOUS_STATE, STATE_IDLE)
        msg = f"Produção autônoma pausada para perfil '{target_profile_id}'. Agendamento ativo (estoque pronto: {ready_total}/{target_stock}). Nenhuma nova geração iniciada."
        _set_status(KEY_AUTONOMOUS_MESSAGE, msg)
        _set_status(KEY_AUTONOMOUS_LAST_RESULT, msg)
        _set_status(KEY_AUTONOMOUS_LAST_TICK, now_iso)
        return {
            "status": "production_paused",
            "profile_id": target_profile_id,
            "ready_stock": ready_total,
            "target_stock": target_stock,
            "message": msg,
        }

    if ready_total >= target_stock:
        _set_status(KEY_AUTONOMOUS_STATE, STATE_IDLE)
        msg = f"Estoque pronto suficiente ({ready_total}/{target_stock}). Nenhuma nova geração necessária."
        _set_status(KEY_AUTONOMOUS_MESSAGE, msg)
        _set_status(KEY_AUTONOMOUS_LAST_RESULT, msg)
        return {
            "status": "idle",
            "ready_stock": ready_total,
            "target_stock": target_stock,
            "message": msg,
        }

    # -----------------------------------------------------------------------
    # Guarda 4: Cooldown Timer (a menos que force=True ou one_shot=True)
    # -----------------------------------------------------------------------
    last_tick_iso = _get_status(KEY_AUTONOMOUS_LAST_TICK, None)
    interval_min = get_cycle_interval_minutes(db_path=db_path)
    if not force and not one_shot and last_tick_iso:
        try:
            last_dt = scheduler._from_iso(last_tick_iso)
            diff_min = (current_time - last_dt).total_seconds() / 60.0
            if diff_min < interval_min:
                rem_min = int(interval_min - diff_min)
                _set_status(KEY_AUTONOMOUS_STATE, STATE_COOLDOWN)
                msg = f"Em cooldown. Próximo ciclo em aprox. {rem_min} min."
                _set_status(KEY_AUTONOMOUS_MESSAGE, msg)
                return {
                    "status": "cooldown",
                    "remaining_minutes": rem_min,
                    "message": msg,
                }
        except Exception:
            pass

    _set_status(KEY_AUTONOMOUS_LAST_TICK, now_iso)

    # -----------------------------------------------------------------------
    # Guarda 5: Limite Diário de Gerações Aprovadas e Proteção contra Loop de Custo
    # -----------------------------------------------------------------------
    # 5.1 Proteção contra loop infinito de falhas consecutivas (Circuit Breaker)
    consecutive_rejections = get_consecutive_rejections(db_path=db_path, profile_id=target_profile_id)
    if consecutive_rejections >= DEFAULT_AUTONOMOUS_MAX_CONSECUTIVE_REJECTIONS:
        _set_status(KEY_AUTONOMOUS_STATE, STATE_BLOCKED)
        msg = (
            f"Proteção de custo ativada: {consecutive_rejections} rejeições consecutivas nos Gates. "
            f"Produção pausada para evitar loop/gasto descontrolado."
        )
        _set_status(KEY_AUTONOMOUS_MESSAGE, msg)
        return {"status": "blocked", "reason": "consecutive_rejections_limit", "message": msg}

    # 5.2 Teto de tentativas totais em 24h do perfil (para evitar consumo excessivo de API)
    max_attempts_24h = get_max_attempts_24h(profile_id=target_profile_id, db_path=db_path)
    attempts_today = count_generation_attempts_in_last_24h(now=current_time, db_path=db_path, profile_id=target_profile_id)
    if attempts_today >= max_attempts_24h:
        _set_status(KEY_AUTONOMOUS_STATE, STATE_BLOCKED)
        msg = f"Teto diário de tentativas atingido para perfil '{target_profile_id}' ({attempts_today}/{max_attempts_24h} em 24h). Aguardando liberação da janela."
        _set_status(KEY_AUTONOMOUS_MESSAGE, msg)
        return {"status": "blocked", "reason": "daily_attempt_limit_reached", "message": msg, "profile_id": target_profile_id}

    # 5.3 Limite diário de gerações APROVADAS do perfil (máximo de vídeos prontos por 24h)
    max_24h = get_max_generations_24h(profile_id=target_profile_id, db_path=db_path)
    gen_today = count_generations_in_last_24h(now=current_time, db_path=db_path, profile_id=target_profile_id, channel_id=target_channel_id)
    if gen_today >= max_24h:
        _set_status(KEY_AUTONOMOUS_STATE, STATE_BLOCKED)
        msg = f"Limite diário de gerações aprovadas atingido para perfil '{target_profile_id}' ({gen_today}/{max_24h} em 24h). Aguardando liberação da janela."
        _set_status(KEY_AUTONOMOUS_MESSAGE, msg)
        return {"status": "blocked", "reason": "daily_limit_reached", "message": msg, "profile_id": target_profile_id}

    # 5.4 Global Cost Guard (Teto Agregado de Todos os Perfis)
    global_max_att = get_global_max_attempts_24h(db_path=db_path)
    global_att = count_all_profiles_attempts_24h(now=current_time, db_path=db_path)
    if global_att >= global_max_att:
        _set_status(KEY_AUTONOMOUS_STATE, STATE_BLOCKED)
        msg = f"Global Cost Guard: teto global de tentativas atingido ({global_att}/{global_max_att} em 24h). Nenhuma nova geração iniciada."
        _set_status(KEY_AUTONOMOUS_MESSAGE, msg)
        return {"status": "blocked", "reason": "global_attempt_limit_reached", "message": msg, "profile_id": target_profile_id}

    global_max_gen = get_global_max_generations_24h(db_path=db_path)
    global_gen = count_all_profiles_generations_24h(now=current_time, db_path=db_path)
    if global_gen >= global_max_gen:
        _set_status(KEY_AUTONOMOUS_STATE, STATE_BLOCKED)
        msg = f"Global Cost Guard: teto global de gerações aprovadas atingido ({global_gen}/{global_max_gen} em 24h). Nenhuma nova geração iniciada."
        _set_status(KEY_AUTONOMOUS_MESSAGE, msg)
        return {"status": "blocked", "reason": "global_generation_limit_reached", "message": msg, "profile_id": target_profile_id}

    # -----------------------------------------------------------------------
    # Guarda 6: Provedores Críticos Requeridos (FFmpeg, Storage, LLM, TTS, Media)
    # -----------------------------------------------------------------------
    try:
        probe_params = build_autonomous_video_params(
            topic="probe",
            profile_id=target_profile_id,
            db_path=db_path,
        )
    except AutonomousConfigError as cfg_err:
        _set_status(KEY_AUTONOMOUS_STATE, STATE_BLOCKED)
        _set_status(KEY_AUTONOMOUS_MESSAGE, str(cfg_err))
        operator_console.log_operational_event(
            component="autonomous_production",
            severity=operator_console.SEVERITY_ERROR,
            event_type="configuration_contract_block",
            message=str(cfg_err),
            metadata={"error": str(cfg_err)},
            db_path=db_path,
        )
        return {"status": "blocked", "reason": "invalid_configuration", "message": str(cfg_err)}

    probe_flow_enabled = bool(getattr(probe_params, "flow_enabled", False))
    probe_scene_count = getattr(probe_params, "flow_scene_count", 6)
    probe_web_search = bool(getattr(probe_params, "web_search", False))

    # Guarda de cooldown por perfil para Pesquisa na Web indisponível (20 min)
    saved_wr_until = str(_get_status(KEY_AUTONOMOUS_WEB_RESEARCH_COOLDOWN_UNTIL, "") or "").strip()
    if not probe_web_search:
        if saved_wr_until:
            _set_status(KEY_AUTONOMOUS_WEB_RESEARCH_COOLDOWN_UNTIL, "")
            _set_status(KEY_AUTONOMOUS_WEB_RESEARCH_BLOCK_MSG, "")
    elif saved_wr_until:
        try:
            wr_until_dt = scheduler._from_iso(saved_wr_until)
            if current_time < wr_until_dt:
                rem_min = max(1, int(math.ceil((wr_until_dt - current_time).total_seconds() / 60.0)))
                cached_wr_msg = (
                    str(_get_status(KEY_AUTONOMOUS_WEB_RESEARCH_BLOCK_MSG, "") or "").strip()
                    or f"Pesquisa na web indisponível. Aguardando cooldown ({rem_min} min restantes)."
                )
                return _record_web_research_unavailable(
                    profile_id=target_profile_id,
                    message=cached_wr_msg,
                    stage="cooldown",
                    now=current_time,
                    db_path=db_path,
                    log_event=False,
                    set_cooldown=False,
                    return_status="idle",
                    cooldown_remaining_minutes=rem_min,
                )
        except Exception:
            pass
        _set_status(KEY_AUTONOMOUS_WEB_RESEARCH_COOLDOWN_UNTIL, "")
        _set_status(KEY_AUTONOMOUS_WEB_RESEARCH_BLOCK_MSG, "")

    saved_flow_block_sig = str(_get_status(KEY_AUTONOMOUS_FLOW_CREDITS_BLOCK_SIG, "") or "").strip()
    if not probe_flow_enabled:
        if saved_flow_block_sig:
            _set_status(KEY_AUTONOMOUS_FLOW_CREDITS_BLOCK_SIG, "")
            _set_status(KEY_AUTONOMOUS_FLOW_CREDITS_BLOCK_MSG, "")
    elif saved_flow_block_sig:
        current_flow_sig = _compute_flow_pool_credit_signature(flow_scene_count=probe_scene_count)
        if saved_flow_block_sig == current_flow_sig:
            cached_msg = (
                str(_get_status(KEY_AUTONOMOUS_FLOW_CREDITS_BLOCK_MSG, "") or "").strip()
                or f"Créditos Flow insuficientes no pool para {probe_scene_count} cenas; aguardando recarga, reconciliação ou redução de cenas."
            )
            return _record_flow_insufficient_credits_block(
                profile_id=target_profile_id,
                message=cached_msg,
                flow_scene_count=probe_scene_count,
                db_path=db_path,
                log_event=False,
            )
        _set_status(KEY_AUTONOMOUS_FLOW_CREDITS_BLOCK_SIG, "")
        _set_status(KEY_AUTONOMOUS_FLOW_CREDITS_BLOCK_MSG, "")

    prov_ok, prov_msg, prov_details = check_required_providers_preflight(
        video_source=probe_params.video_source,
        voice_name=probe_params.voice_name,
        db_path=db_path,
        flow_enabled=probe_flow_enabled,
        flow_scene_count=probe_scene_count,
    )
    if not prov_ok:
        if prov_details.get("Flow") == "INSUFFICIENT_CREDITS":
            return _record_flow_insufficient_credits_block(
                profile_id=target_profile_id,
                message=prov_msg,
                flow_scene_count=probe_scene_count,
                details=prov_details,
                db_path=db_path,
                log_event=True,
            )
        _set_status(KEY_AUTONOMOUS_STATE, STATE_BLOCKED)
        _set_status(KEY_AUTONOMOUS_MESSAGE, prov_msg)
        operator_console.log_operational_event(
            component="autonomous_production",
            severity=operator_console.SEVERITY_ERROR,
            event_type="provider_unavailable_block",
            message=prov_msg,
            metadata=prov_details,
            db_path=db_path,
        )
        return {"status": "blocked", "reason": "provider_unavailable", "message": prov_msg}

    # -----------------------------------------------------------------------
    # Etapa B: Cálculo do Estoque Pronto YouTube vs Meta (get_autonomous_ready_stock)
    # -----------------------------------------------------------------------
    deficit = target_stock - ready_total
    max_per_cycle = get_max_tasks_per_cycle(db_path=db_path)
    tasks_to_create = min(deficit, max_per_cycle, 1)  # Fase V12-E.1: máximo efetivo = 1

    # -----------------------------------------------------------------------
    # Etapa C: Planejamento e Seleção de Temas (Planning)
    # -----------------------------------------------------------------------
    _set_status(KEY_AUTONOMOUS_STATE, STATE_PLANNING)
    _set_status(KEY_AUTONOMOUS_MESSAGE, f"Estoque abaixo da meta ({ready_total}/{target_stock}). Selecionando {tasks_to_create} tema(s)...")

    from app.services import llm as llm_service

    try:
        candidate = discover_candidate_topic(
            niche=probe_params.niche,
            language=probe_params.video_language,
            db_path=db_path,
            topic_brief=probe_params.topic_brief,
            web_search=bool(getattr(probe_params, "web_search", False)),
            short_growth_mode=bool(getattr(probe_params, "short_growth_mode", False)),
            target_duration_seconds=getattr(probe_params, "target_duration_seconds", None),
            outliers_file=getattr(probe_params, "outliers_file", None),
            profile_id=target_profile_id,
        )
    except llm_service.WebResearchUnavailableError as web_err:
        msg = (
            f"Pesquisa na web indisponível ({web_err.reason}). "
            f"Vídeo adiado por {WEB_RESEARCH_COOLDOWN_MINUTES} min."
        )
        return _record_web_research_unavailable(
            profile_id=target_profile_id,
            message=msg,
            stage="ideias",
            now=current_time,
            details={
                "WebResearch": "UNAVAILABLE",
                "reason": "web_research_unavailable",
                "stage": "ideias",
                "detail": web_err.reason,
            },
            db_path=db_path,
            log_event=True,
            set_cooldown=True,
            return_status="idle",
        )
    if not candidate or not candidate.get("topic"):
        _set_status(KEY_AUTONOMOUS_STATE, STATE_IDLE)
        msg = "Nenhum candidato a tema elegível encontrado sem duplicação."
        _set_status(KEY_AUTONOMOUS_MESSAGE, msg)
        return {"status": "idle", "reason": "no_candidate", "message": msg}

    chosen_topic = candidate["topic"]
    trend_id = candidate.get("trend_id")

    # Resolve canal primário e YouTube com segurança para o perfil alvo
    target_primary_channel_id = target_channel_id or resolve_autonomous_primary_channel(target_profile_id, db_path=db_path)
    yt_channel_id = resolve_autonomous_youtube_channel(target_profile_id, db_path=db_path)

    # Recomenda estrutura narrativa diversificada evitando repetições (isolada por perfil e canal)
    # Mas se o canal tiver formato fixo configurado (ex: quiz_dilemma), honra estritamente o formato (Fase Q5-C1)
    rejected_struct = None
    prof_ctx = profile_manager.get_generation_profile_context(profile_id=target_profile_id, db_path=db_path)
    fixed_format = prof_ctx.get("video_format") or prof_ctx.get("content_style")
    if fixed_format and fixed_format not in ("traditional", "standard", "auto", ""):
        rec_struct = fixed_format
    else:
        last_struct = get_channel_last_narrative_structure(target_profile_id, target_primary_channel_id, db_path=db_path)
        rejected_struct = get_channel_rejected_narrative_structure(target_profile_id, target_primary_channel_id, db_path=db_path)

        rec_struct, _ = content_strategy.recommend_narrative_structure(
            topic=chosen_topic,
            niche=probe_params.niche,
            last_used_structure=rejected_struct or last_struct,
        )
        if rejected_struct and rec_struct == rejected_struct:
            for alt_st in const.NARRATIVE_STRUCTURES:
                if alt_st != rejected_struct:
                    rec_struct = alt_st
                    break

    set_channel_last_narrative_structure(target_profile_id, target_primary_channel_id, rec_struct, db_path=db_path)
    if rejected_struct:
        set_channel_rejected_narrative_structure(target_profile_id, target_primary_channel_id, "", db_path=db_path)

    # -----------------------------------------------------------------------
    # Etapa D: Criação da Task e Submissão ao Pipeline Existente (Generating)
    # -----------------------------------------------------------------------
    new_task_id = str(uuid.uuid4())
    chosen_topic = candidate["topic"]
    trend_id = candidate.get("trend_id")
    baseline_topic = chosen_topic
    baseline_struct = rec_struct

    closed_loop_decision_recorded = False
    closed_loop_meta = None

    try:
        if operator_console.get_closed_feedback_loop_enabled_op(db_path=db_path):
            if yt_channel_id:
                evidence = analytics.get_learning_evidence(
                    platform="youtube",
                    profile_id=target_profile_id,
                    channel_id=yt_channel_id,
                    cutoff_time=current_time,
                    db_path=db_path,
                )
                alt_items = trend_radar.get_trend_items(db_path=db_path) or []
                candidates = []
                for it in alt_items:
                    t = it.get("title") or it.get("topic")
                    if t:
                        candidates.append({
                            "topic": t,
                            "trend_data": {"opportunity_score": it.get("opportunity_score", 50.0)},
                        })

                recent_subs = operator_console.get_closed_loop_submissions(
                    platform="youtube",
                    profile_id=target_profile_id,
                    channel_id=yt_channel_id,
                    db_path=db_path,
                )

                baseline_candidate = {
                    "topic": baseline_topic,
                    "origin": candidate.get("origin", "unknown"),
                    "trend_data": candidate.get("trend_data") or {"opportunity_score": 50.0},
                    "narrative_structure": baseline_struct,
                }

                selection = content_strategy.select_closed_loop_candidate(
                    baseline_candidate=baseline_candidate,
                    candidates=candidates,
                    evidence=evidence,
                    recent_submissions=recent_subs,
                    niche=probe_params.niche,
                )

                if selection.get("adapted"):
                    chosen_topic = selection["selected_candidate"]["topic"]
                    rec_struct = selection["selected_candidate"]["narrative_structure"]
                    for it in alt_items:
                        if (it.get("title") or it.get("topic")) == chosen_topic and it.get("id"):
                            trend_id = it.get("id")
                            break

                cand_ranks = [
                    {
                        "topic": baseline_candidate["topic"],
                        "baseline_rank": float((baseline_candidate.get("trend_data") or {}).get("opportunity_score", 50.0)),
                    }
                ]
                for c in candidates:
                    cand_ranks.append({
                        "topic": c["topic"],
                        "baseline_rank": float((c.get("trend_data") or {}).get("opportunity_score", 50.0)),
                    })

                temp_params = build_autonomous_video_params(
                    topic=chosen_topic,
                    profile_id=target_profile_id,
                    narrative_structure=rec_struct,
                    db_path=db_path,
                )

                audit_metadata = {
                    "platform": "youtube",
                    "profile_id": target_profile_id,
                    "channel_id": yt_channel_id,
                    "task_id": new_task_id,
                    "adapted": bool(selection.get("adapted")),
                    "baseline_topic": baseline_topic,
                    "baseline_structure": baseline_struct,
                    "selected_topic": chosen_topic,
                    "selected_structure": rec_struct,
                    "candidate_ranks": cand_ranks,
                    "evidence": evidence,
                    "snapshot_ids": evidence.get("eligible_snapshot_ids", []),
                    "recent_submissions": recent_subs[:5],
                    "history_bonus": selection.get("history_bonus", 0.0),
                    "reason": selection.get("reason", "baseline"),
                    "policy_version": selection.get("policy_version", analytics.LEARNING_POLICY_VERSION),
                    "applied_video_params": temp_params.model_dump(),
                }

                operator_console.record_closed_loop_decision(
                    new_task_id,
                    audit_metadata,
                    db_path=db_path,
                )
                closed_loop_decision_recorded = True
                closed_loop_meta = {
                    "platform": "youtube",
                    "profile_id": target_profile_id,
                    "channel_id": yt_channel_id,
                    "task_id": new_task_id,
                    "adapted": bool(selection.get("adapted")),
                    "topic_cluster": content_strategy.classify_topic_cluster(chosen_topic),
                    "narrative_structure": rec_struct,
                }
            else:
                logger.info(f"[AUTONOMOUS] Closed feedback loop: channel unresolvable for profile '{target_profile_id}' (using baseline).")
    except Exception as cl_exc:
        logger.warning(f"[AUTONOMOUS] Closed feedback loop fallback to baseline: {cl_exc}")
        chosen_topic = baseline_topic
        rec_struct = baseline_struct
        closed_loop_decision_recorded = False
        closed_loop_meta = None

    rejected_struct = None
    if fixed_format and fixed_format not in ("traditional", "standard", "auto", ""):
        rec_struct = fixed_format

    set_channel_last_narrative_structure(target_profile_id, yt_channel_id, rec_struct, db_path=db_path)
    params = build_autonomous_video_params(
        topic=chosen_topic,
        profile_id=target_profile_id,
        narrative_structure=rec_struct,
        db_path=db_path,
    )

    # Validação estrita do mesmo conjunto de parâmetros construídos
    final_flow_scene_count = getattr(params, "flow_scene_count", 6)
    final_ok, final_msg, final_details = check_required_providers_preflight(
        video_source=params.video_source,
        voice_name=params.voice_name,
        db_path=db_path,
        flow_enabled=bool(getattr(params, "flow_enabled", False)),
        flow_scene_count=final_flow_scene_count,
    )
    if not final_ok:
        if final_details.get("Flow") == "INSUFFICIENT_CREDITS":
            return _record_flow_insufficient_credits_block(
                profile_id=target_profile_id,
                message=final_msg,
                flow_scene_count=final_flow_scene_count,
                details=final_details,
                db_path=db_path,
                log_event=True,
            )
        _set_status(KEY_AUTONOMOUS_STATE, STATE_BLOCKED)
        _set_status(KEY_AUTONOMOUS_MESSAGE, final_msg)
        operator_console.log_operational_event(
            component="autonomous_production",
            severity=operator_console.SEVERITY_ERROR,
            event_type="provider_unavailable_block",
            message=final_msg,
            metadata=final_details,
            db_path=db_path,
        )
        return {"status": "blocked", "reason": "provider_unavailable", "message": final_msg}

    # Verificação ativa de disponibilidade do serviço de voz (probe curto 10s, cache 5min)
    voice_ok, voice_err = voice.check_voice_availability(params.voice_name)
    if not voice_ok:
        msg = f"Serviço de voz indisponível ({params.voice_name}): {voice_err}"
        _set_status(KEY_AUTONOMOUS_STATE, STATE_BLOCKED)
        _set_status(KEY_AUTONOMOUS_MESSAGE, msg)
        _set_status(KEY_AUTONOMOUS_LAST_RESULT, msg)
        logger.warning(f"[AUTONOMOUS_PRODUCTION] {msg}")
        return {
            "status": "tts_indisponivel",
            "reason": "tts_indisponivel",
            "message": msg,
            "profile_id": target_profile_id,
        }

    _set_status(KEY_AUTONOMOUS_CURRENT_TASK_ID, new_task_id)
    _set_status(KEY_AUTONOMOUS_STATE, STATE_GENERATING)
    # Persistência antecipada dos destinos planejados no SQLite (Missão G):
    planned_dests = resolve_autonomous_planned_platforms(target_profile_id, db_path=db_path)
    if planned_dests:
        scheduler.save_task_platforms(new_task_id, planned_dests, db_path=db_path)
    msg = f"Iniciando geração autônoma: '{chosen_topic}' (task_id={new_task_id})"
    _set_status(KEY_AUTONOMOUS_MESSAGE, msg)

    aspect_val = params.video_aspect.value if hasattr(params.video_aspect, "value") else str(params.video_aspect)
    concat_val = params.video_concat_mode.value if hasattr(params.video_concat_mode, "value") else str(params.video_concat_mode)
    trans_val = params.video_transition_mode.value if hasattr(params.video_transition_mode, "value") else (str(params.video_transition_mode) if params.video_transition_mode else "None")

    param_snapshot = {
        "topic": chosen_topic,
        "niche": params.niche,
        "language": params.video_language,
        "region": params.region,
        "preset": params.monetization_preset,
        "profile_id": params.profile_id,
        "narrative_structure": params.narrative_structure,
        "video_source": params.video_source,
        "voice_name": params.voice_name,
        "voice_volume": params.voice_volume,
        "voice_rate": params.voice_rate,
        "video_aspect": aspect_val,
        "video_concat_mode": concat_val,
        "video_transition_mode": trans_val,
        "match_materials_to_script": params.match_materials_to_script,
        "subtitle_enabled": params.subtitle_enabled,
        "subtitle_position": params.subtitle_position,
        "subtitle_display_mode": params.subtitle_display_mode,
        "subtitle_animation": params.subtitle_animation,
        "font_name": params.font_name,
        "font_size": params.font_size,
        "bgm_type": params.bgm_type,
        "bgm_volume": params.bgm_volume,
        "video_clip_duration": params.video_clip_duration,
        "video_count": params.video_count,
        "origin": candidate.get("origin"),
    }

    operator_console.log_operational_event(
        component="autonomous_production",
        severity=operator_console.SEVERITY_INFO,
        event_type="generation_started",
        task_id=new_task_id,
        message=msg,
        metadata=param_snapshot,
        db_path=db_path,
    )

    try:
        webui_task.submit_generation(
            task_id=new_task_id,
            params=params,
            profile_id=target_profile_id,
            db_path=db_path,
        )
    except Exception as g_exc:
        _set_status(KEY_AUTONOMOUS_CURRENT_TASK_ID, "")
        _set_status(KEY_AUTONOMOUS_STATE, STATE_ERROR)
        err_msg = f"Falha ao submeter geração autônoma: {g_exc}"
        _set_status(KEY_AUTONOMOUS_LAST_ERROR, err_msg)
        _set_status(KEY_AUTONOMOUS_MESSAGE, err_msg)
        operator_console.log_operational_event(
            component="autonomous_production",
            severity=operator_console.SEVERITY_ERROR,
            event_type="generation_submission_failed",
            task_id=new_task_id,
            message=err_msg,
            db_path=db_path,
        )
        return {"status": "error", "message": err_msg}

    # Trend USED SOMENTE APÓS SUCESSO DE SUBMISSÃO
    if trend_id:
        try:
            trend_radar.update_trend_item_status(trend_id, "USED", db_path=db_path)
        except Exception:
            pass

    if closed_loop_decision_recorded and closed_loop_meta:
        try:
            operator_console.log_operational_event(
                component="closed_loop",
                severity=operator_console.SEVERITY_INFO,
                event_type="CLOSED_LOOP_SUBMITTED",
                task_id=new_task_id,
                message="Closed feedback loop task submitted",
                metadata=closed_loop_meta,
                db_path=db_path,
            )
        except Exception as cl_sub_err:
            logger.warning(f"[AUTONOMOUS] Failed to log CLOSED_LOOP_SUBMITTED: {cl_sub_err}")

    res_summary = f"Tarefa {new_task_id} submetida com sucesso ao pipeline ('{chosen_topic}')"
    _set_status(KEY_AUTONOMOUS_LAST_RESULT, res_summary)
    return {
        "status": "generation_started",
        "task_id": new_task_id,
        "topic": chosen_topic,
        "niche": params.niche,
        "message": res_summary,
    }


def run_enabled_profiles_autonomous_cycle(
    now: Optional[datetime] = None,
    db_path: Optional[str] = None,
    task_base_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Executa um tick do worker para todos os perfis ativos com autonomous mode ativado.

    Contrato V12-F.5:
    1. ZERO dependência de get_active_profile_id(). O perfil visual do Console não interfere.
    2. Lista perfis ativos de forma determinística (ordenados por profile_id/id).
    3. Para cada perfil:
       - Se autonomous_mode_enabled estiver OFF, ignora com segurança.
       - Resolve o canal do perfil explicitamente.
       - Executa no máximo UMA transição de ciclo para aquele perfil.
    4. Falha em um perfil NÃO interrompe nem afeta o processamento dos demais (try/except isolado).
    5. current_task, waiting_task, state e messages permanecem 100% isolados por perfil.
    """
    scheduler.init_db(db_path)
    profile_manager.init_profile_db(db_path)

    if not operator_console.is_primary_instance(db_path=db_path):
        return {"status": "skipped", "reason": "secondary_view_only"}

    all_profiles = profile_manager.list_profiles(active_only=True, db_path=db_path)
    sorted_profiles = sorted(all_profiles, key=lambda p: str(p.get("id") or ""))

    scheduler_settings = scheduler.get_all_settings(db_path=db_path)
    sched_enabled = bool(scheduler_settings.get("scheduler_enabled", False))

    results: Dict[str, Any] = {}
    for prof in sorted_profiles:
        p_id = str(prof.get("id") or "").strip()
        if not p_id:
            continue

        prod_enabled = is_profile_autonomous_mode_enabled(p_id, db_path=db_path)
        if not prod_enabled and not sched_enabled:
            results[p_id] = {"status": "disabled", "skipped": True}
            continue

        chan_id = resolve_autonomous_youtube_channel(p_id, db_path=db_path)
        try:
            res = run_autonomous_cycle(
                force=False,
                one_shot=False,
                now=now,
                db_path=db_path,
                profile_id=p_id,
                channel_id=chan_id,
                task_base_dir=task_base_dir,
            )
            results[p_id] = res
        except Exception as exc:
            logger.exception(f"[AUTONOMOUS_PRODUCTION] Erro no ciclo do perfil '{p_id}': {exc}")
            results[p_id] = {
                "status": "error",
                "error": str(exc),
                "profile_id": p_id,
            }

    return {"status": "completed", "profiles_processed": len(results), "results": results}
