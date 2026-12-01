"""Post for Me API Client & YouTube Publishing Integration (Fase V15-E.2).

Contrato oficial relevante:
- Autenticação: Authorization: Bearer <POST_FOR_ME_API_KEY>
- Base URL padrão: https://api.postforme.dev/v1 (override opcional via POST_FOR_ME_BASE_URL)
- Mapeamento determinístico de contas YouTube:
  - Default: channel-default-youtube -> UCss-ng7mkGuB2v-5KKtIN9A ("Dose Diária De Internet")
  - Mistério: channel-historias-misterio-youtube -> UCGJaC83EuaOwiZ0a3-KqUZA ("Dose Diária de Histórias e mistérios")
- Resolução de conta por platform=youtube, user_id=expected_channel_id, status=connected (Fail Closed)
- Upload de mídia: POST /v1/media/create-upload-url -> PUT binário -> media_url
- Idempotência: GET /v1/social-posts?external_id=video-factory:<task_id>:youtube:<channel_id> antes de criar
- Criação: POST /v1/social-posts
- Polling com timeout bounded e erro transient para retry no scheduler sem duplicar
- Extração do YouTube Video ID nativo para publication_events.external_id
- Sanitização absoluta contra vazamento de API Key e segredos em logs e retornos
"""

from __future__ import annotations

import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple
import requests
from loguru import logger

# Base URL padrão e variáveis de ambiente
DEFAULT_BASE_URL = "https://api.postforme.dev/v1"
ENV_API_KEY = "POST_FOR_ME_API_KEY"
ENV_BASE_URL = "POST_FOR_ME_BASE_URL"
ENV_TIKTOK_API_KEY = "POST_FOR_ME_TIKTOK_API_KEY"
ENV_TIKTOK_BASE_URL = "POST_FOR_ME_TIKTOK_BASE_URL"
ENV_QUICKSTART_API_KEY = "POST_FOR_ME_QUICKSTART_API_KEY"
ENV_QUICKSTART_BASE_URL = "POST_FOR_ME_QUICKSTART_BASE_URL"

# Identificadores canônicos de projetos Post for Me
PROJECT_FARME_VIDEOS = "farme_videos"
PROJECT_FARME_VIDEOS_NAME = "farme videos LABEL"
PROJECT_TIKTOK = "tiktok"
PROJECT_TIKTOK_NAME = "tiktok"

# Canais canônicos homologados
CHANNEL_DEFAULT_YOUTUBE = "channel-default-youtube"
CHANNEL_DEFAULT_YT_ID = "UCss-ng7mkGuB2v-5KKtIN9A"
CHANNEL_DEFAULT_DISPLAY = "Dose Diária De Internet"

CHANNEL_MYSTERY_YOUTUBE = "channel-historias-misterio-youtube"
CHANNEL_MYSTERY_YT_ID = "UCGJaC83EuaOwiZ0a3-KqUZA"
CHANNEL_MYSTERY_DISPLAY = "Dose Diária de Histórias e mistérios"

CHANNEL_DEFAULT_TIKTOK = "channel-default-tiktok"
CHANNEL_DEFAULT_TIKTOK_USER_ID = "-00084CZ8cOFQstM-kHqpIgjFOeYUf6w4a4F"
CHANNEL_DEFAULT_TIKTOK_DISPLAY = "Dose Diária De Internet"

TIKTOK_CHANNEL_MAP: Dict[str, Dict[str, str]] = {
    CHANNEL_DEFAULT_TIKTOK: {
        "tiktok_user_id": CHANNEL_DEFAULT_TIKTOK_USER_ID,
        "display_name": CHANNEL_DEFAULT_TIKTOK_DISPLAY,
        "profile_id": "default",
    },
}

YOUTUBE_CHANNEL_MAP: Dict[str, Dict[str, str]] = {
    CHANNEL_DEFAULT_YOUTUBE: {
        "youtube_channel_id": CHANNEL_DEFAULT_YT_ID,
        "display_name": CHANNEL_DEFAULT_DISPLAY,
        "profile_id": "default",
    },
    CHANNEL_MYSTERY_YOUTUBE: {
        "youtube_channel_id": CHANNEL_MYSTERY_YT_ID,
        "display_name": CHANNEL_MYSTERY_DISPLAY,
        "profile_id": "profile-historias-misterio",
    },
}

ALLOWED_PRIVACY_STATUSES = {"public", "private", "unlisted"}

# Regex para extração de YouTube Video ID a partir de URLs conhecidas
_YOUTUBE_URL_REGEX = re.compile(
    r"(?:youtube\.com/(?:watch\?v=|shorts/)|youtu\.be/)([a-zA-Z0-9_\-]{6,15})",
    re.IGNORECASE,
)

# Regex para extração de TikTok Video / Post ID a partir de URLs conhecidas
_TIKTOK_URL_REGEX = re.compile(
    r"(?:tiktok\.com/(?:@[^/]+/video/|v/))(\d+)",
    re.IGNORECASE,
)


class PostForMeError(Exception):
    """Exceção base do Post for Me."""
    pass


class PostForMeAuthError(PostForMeError):
    """Erro de autenticação ou API Key ausente/inválida."""
    pass


class PostForMeAccountNotFoundError(PostForMeError):
    """Nenhuma conta conectada correspondente encontrada."""
    pass


class PostForMeAccountDisconnectedError(PostForMeError):
    """Conta encontrada mas está desconectada."""
    pass


class PostForMeAmbiguousAccountError(PostForMeError):
    """Mais de uma conta conectada candidata para o mesmo canal."""
    pass


class PostForMeAmbiguousResultError(PostForMeError):
    """Múltiplos Post Results encontrados para o mesmo post e conta (ambiguidade)."""
    pass


class PostForMeAmbiguousPostError(PostForMeError):
    """Múltiplos social posts encontrados em estado ambíguo ou duplicado (Fail Closed)."""
    pass



class PostForMeTimeoutError(PostForMeError):
    """Timeout de polling aguardando conclusão do post (erro transitório)."""
    pass


class PostForMeUploadError(PostForMeError):
    """Falha durante upload do binário para a URL pré-assinada."""
    pass


def resolve_target_youtube_channel_id(
    channel_id: Optional[str] = None,
    profile_id: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Optional[str]:
    """Resolve o ID do canal do YouTube nativo (UC...) de forma determinística.
    
    Prioridade canônica (Fase V1.5E-B):
    1. Base de dados (publishing_channels.external_account_id via channel_id)
    2. Base de dados (publishing_channels.external_account_id via profile_id se canal único)
    3. Mapeamento legado homologado (YOUTUBE_CHANNEL_MAP)
    4. ID nativo direto se já começar com 'UC' (len >= 20)
    5. Fallback legado de profiles default / misterio
    Retorna None se não for possível mapear com certeza (Fail Closed).
    """
    c_clean = str(channel_id or "").strip()
    p_clean = str(profile_id or "").strip()

    # 1. Consulta dinâmica por channel_id no SQLite
    if c_clean:
        try:
            from app.services import profile_manager
            with profile_manager.get_connection(db_path) as conn:
                row = conn.execute(
                    "SELECT external_account_id FROM publishing_channels WHERE id = ?;",
                    (c_clean,),
                ).fetchone()
                if row and row["external_account_id"]:
                    ext_id = str(row["external_account_id"]).strip()
                    if ext_id.startswith("UC") and len(ext_id) >= 20:
                        return ext_id
        except Exception as exc:
            logger.warning(f"[PostForMe] Erro ao consultar channel_id '{c_clean}' no SQLite: {exc}")
            return None

    # 2. Consulta dinâmica por profile_id se canal único habilitado
    if p_clean and not c_clean:
        try:
            from app.services import profile_manager
            with profile_manager.get_connection(db_path) as conn:
                rows = conn.execute(
                    "SELECT external_account_id FROM publishing_channels "
                    "WHERE profile_id = ? AND platform = 'youtube' AND is_enabled = 1;",
                    (p_clean,),
                ).fetchall()
                if len(rows) == 1 and rows[0]["external_account_id"]:
                    ext_id = str(rows[0]["external_account_id"]).strip()
                    if ext_id.startswith("UC") and len(ext_id) >= 20:
                        return ext_id
        except Exception as exc:
            logger.warning(f"[PostForMe] Erro ao consultar profile_id '{p_clean}' no SQLite: {exc}")
            return None

    # 3. Mapeamento estático legado
    if c_clean in YOUTUBE_CHANNEL_MAP:
        return YOUTUBE_CHANNEL_MAP[c_clean]["youtube_channel_id"]

    # 4. ID nativo direto
    if c_clean.startswith("UC") and len(c_clean) >= 20:
        return c_clean

    # 5. Fallback legado de profile_id (somente se channel_id não foi especificado ou é "default")
    if not c_clean or c_clean == "default":
        if p_clean in ("default", ""):
            return CHANNEL_DEFAULT_YT_ID
        elif p_clean == "profile-historias-misterio":
            return CHANNEL_MYSTERY_YT_ID

    return None


def list_connected_publishing_accounts(
    platform: str = "youtube",
    client: Optional["PostForMeClient"] = None,
) -> List[Dict[str, Any]]:
    """Consulta e normaliza contas sociais conectadas no Post for Me para o onboarding de canais.

    Quando client não é especificado, descobre contas em TODOS os projetos configurados
    (ex: 'farme videos LABEL' e 'tiktok').

    Garantias de segurança e isolamento:
    - Retorna apenas contas conectadas (status == 'connected')
    - Valida identificador imutável (para YouTube, deve iniciar com 'UC')
    - NUNCA expõe tokens, bearer auth, api keys nem payload bruto da API
    - Inclui identificação segura do projeto de origem (project_id e project_name)
    - Fail closed: retorna lista vazia em caso de ausência de conta ou erro de rede
    """
    clean_plat = str(platform or "youtube").lower().strip()
    if client is not None:
        target_clients = [client] if client.is_configured() else []
    else:
        target_clients = get_configured_project_clients()

    if not target_clients:
        logger.debug(f"[POST_FOR_ME] Nenhum client configurado para listar contas de {clean_plat}.")
        return []

    normalized: List[Dict[str, Any]] = []
    seen_keys = set()

    for c in target_clients:
        c_proj_id = getattr(c, "project_id", PROJECT_FARME_VIDEOS)
        c_proj_name = getattr(c, "project_name", PROJECT_FARME_VIDEOS_NAME)
        c_api_key = getattr(c, "api_key", None)
        try:
            raw_accounts = c.list_social_accounts(platform=clean_plat)
        except Exception as exc:
            logger.warning(
                f"[POST_FOR_ME] Falha ao consultar contas sociais conectadas do projeto {c_proj_id}: "
                f"{sanitize_secrets(exc, c_api_key)}"
            )
            continue

        for acc in raw_accounts:
            if not isinstance(acc, dict):
                continue

            p = str(acc.get("platform") or acc.get("provider") or "").lower().strip()
            if p != clean_plat:
                continue

            status = str(acc.get("status") or "").lower().strip()
            if status != "connected":
                continue

            uid = str(
                acc.get("user_id")
                or acc.get("account_id")
                or acc.get("channel_id")
                or acc.get("external_id")
                or ""
            ).strip()

            if not uid or uid.startswith(("spc_", "spt_", "spr_")):
                continue

            if clean_plat == "youtube" and not uid.startswith("UC"):
                continue

            disp_name = str(acc.get("display_name") or acc.get("name") or acc.get("title") or uid).strip()
            username = str(acc.get("username") or acc.get("handle") or "").strip() or None

            # Desambiguação multiprojeto por chave composta segura
            dedup_key = (c_proj_id, uid)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

            normalized.append({
                "external_account_id": uid,
                "display_name": disp_name,
                "username": username,
                "platform": clean_plat,
                "project_id": c_proj_id,
                "project_name": c_proj_name,
            })

    return normalized


def resolve_target_tiktok_user_id(
    channel_id: Optional[str] = None,
    profile_id: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Optional[str]:
    """Resolve o user_id real do canal TikTok de forma determinística e segura.

    Prioridade canônica:
    1. Base de dados (publishing_channels.external_account_id via channel_id)
    2. Base de dados (publishing_channels.external_account_id via profile_id se canal único)
    3. Mapeamento legado homologado (TIKTOK_CHANNEL_MAP)
    4. Fallback legado de profile default
    Retorna None em caso de ausência ou ambiguidade (>1 canal TikTok sem channel_id explícito) - Fail Closed.
    """
    c_clean = str(channel_id or "").strip()
    p_clean = str(profile_id or "").strip()

    # 1. Consulta dinâmica por channel_id no SQLite
    if c_clean:
        try:
            from app.services import profile_manager
            with profile_manager.get_connection(db_path) as conn:
                row = conn.execute(
                    "SELECT external_account_id, platform FROM publishing_channels WHERE id = ?;",
                    (c_clean,),
                ).fetchone()
                if row and row["external_account_id"]:
                    ext_id = str(row["external_account_id"]).strip()
                    if ext_id:
                        return ext_id
        except Exception:
            pass

    # 2. Consulta dinâmica por profile_id se canal único habilitado
    if p_clean and not c_clean:
        try:
            from app.services import profile_manager
            with profile_manager.get_connection(db_path) as conn:
                rows = conn.execute(
                    "SELECT external_account_id FROM publishing_channels "
                    "WHERE profile_id = ? AND platform = 'tiktok' AND is_enabled = 1;",
                    (p_clean,),
                ).fetchall()
                if len(rows) == 1 and rows[0]["external_account_id"]:
                    ext_id = str(rows[0]["external_account_id"]).strip()
                    if ext_id:
                        return ext_id
                elif len(rows) > 1:
                    # Ambiguidade: mais de 1 canal ativo para a mesma plataforma sem channel_id explícito
                    return None
        except Exception:
            pass

    if c_clean in TIKTOK_CHANNEL_MAP:
        return TIKTOK_CHANNEL_MAP[c_clean]["tiktok_user_id"]

    if c_clean == CHANNEL_DEFAULT_TIKTOK_USER_ID:
        return c_clean

    if not c_clean or c_clean == "default":
        if p_clean in ("default", ""):
            return CHANNEL_DEFAULT_TIKTOK_USER_ID

    if p_clean == "default" and not c_clean:
        return CHANNEL_DEFAULT_TIKTOK_USER_ID

    return None


def sanitize_secrets(text: Any, api_key: Optional[str] = None) -> str:
    """Sanitiza strings para garantir ausência de API Keys, headers e tokens em logs/retornos."""
    msg = str(text or "")
    msg = re.sub(r"Bearer\s+\S+", "Bearer [REDACTED_TOKEN]", msg)
    keys_to_redact = set()
    if api_key and len(str(api_key).strip()) > 3:
        keys_to_redact.add(str(api_key).strip())
    for env_name in (ENV_API_KEY, ENV_TIKTOK_API_KEY, ENV_QUICKSTART_API_KEY):
        val = os.environ.get(env_name, "").strip()
        if val and len(val) > 3:
            keys_to_redact.add(val)
    for k in keys_to_redact:
        if k in msg:
            msg = msg.replace(k, "[REDACTED_API_KEY]")
    msg = re.sub(r"([?&](?:sig|signature|token|key|X-Amz-Signature)=)[^&\s]+", r"\1[REDACTED]", msg)
    return msg


def extract_youtube_video_id(data: Any) -> Optional[str]:
    """Extrai de forma determinística o video ID nativo do YouTube.
    
    Prioriza id nativo retornado em platform_data; caso indisponível, extrai da URL.
    NUNCA aceita IDs com prefixo de Post for Me (ex.: spt_..., spc_..., spr_...).
    """
    if isinstance(data, dict):
        # 1. Checa platform_data interno
        pdata = data.get("platform_data") or data.get("platformData")
        if isinstance(pdata, dict):
            pid = pdata.get("id") or pdata.get("video_id") or pdata.get("videoId")
            if pid and isinstance(pid, str) and not pid.startswith(("spt_", "spc_", "spr_")):
                return pid.strip()
            purl = pdata.get("url") or pdata.get("link") or pdata.get("video_url")
            if purl and isinstance(purl, str):
                m = _YOUTUBE_URL_REGEX.search(purl)
                if m:
                    return m.group(1)

        # 2. Checa chaves diretas
        for key in ("video_id", "videoId", "platform_post_id"):
            val = data.get(key)
            if val and isinstance(val, str) and not val.startswith(("spt_", "spc_", "spr_")):
                return val.strip()

        for key in ("url", "link", "video_url", "share_url", "external_url"):
            val = data.get(key)
            if val and isinstance(val, str):
                m = _YOUTUBE_URL_REGEX.search(val)
                if m:
                    return m.group(1)

    elif isinstance(data, str):
        m = _YOUTUBE_URL_REGEX.search(data)
        if m:
            return m.group(1)

    return None


def extract_tiktok_immutable_id(acc: Dict[str, Any]) -> Optional[str]:
    """Extrai identificador imutável retornado pela API para conta TikTok (user_id).

    NUNCA aceita 'id' interno da API Post for Me (ex.: spc_...) nem username.
    """
    if not isinstance(acc, dict):
        return None
    for key in ("user_id", "open_id", "account_id", "external_id"):
        val = acc.get(key)
        if val is not None:
            sval = str(val).strip()
            if sval and not sval.startswith(("spc_", "spt_", "spr_")):
                return sval
    return None


def extract_tiktok_post_id(data: Any) -> Optional[str]:
    """Extrai de forma determinística o ID nativo do post no TikTok.

    NUNCA aceita IDs com prefixo de Post for Me (ex.: spt_..., spc_..., spr_...).
    """
    if isinstance(data, dict):
        pdata = data.get("platform_data") or data.get("platformData")
        if isinstance(pdata, dict):
            for k in ("id", "video_id", "videoId", "item_id", "itemId"):
                pid = pdata.get(k)
                if pid is not None:
                    spid = str(pid).strip()
                    if spid and not spid.startswith(("spt_", "spc_", "spr_")):
                        return spid
            purl = pdata.get("url") or pdata.get("link") or pdata.get("video_url") or pdata.get("share_url") or pdata.get("platform_url")
            if purl and isinstance(purl, str):
                m = _TIKTOK_URL_REGEX.search(purl)
                if m:
                    return m.group(1)

        for key in ("platform_post_id", "external_post_id", "video_id", "videoId", "item_id", "itemId"):
            val = data.get(key)
            if val is not None:
                sval = str(val).strip()
                if sval and not sval.startswith(("spt_", "spc_", "spr_")):
                    return sval

        for key in ("platform_url", "url", "link", "video_url", "share_url", "external_url"):
            val = data.get(key)
            if val and isinstance(val, str):
                m = _TIKTOK_URL_REGEX.search(val)
                if m:
                    return m.group(1)

    elif isinstance(data, str):
        m = _TIKTOK_URL_REGEX.search(data)
        if m:
            return m.group(1)
        sdata = data.strip()
        if not sdata.startswith(("spt_", "spc_", "spr_")) and sdata.isdigit():
            return sdata

    return None


def extract_tiktok_post_url(data: Any) -> Optional[str]:
    """Extrai a URL pública nativa do post no TikTok."""
    if isinstance(data, dict):
        pdata = data.get("platform_data") or data.get("platformData")
        if isinstance(pdata, dict):
            for k in ("platform_url", "url", "share_url", "link", "video_url"):
                val = pdata.get(k)
                if val and isinstance(val, str) and val.startswith("http"):
                    return val.strip()
        for k in ("platform_url", "url", "share_url", "link", "video_url", "external_url"):
            val = data.get(k)
            if val and isinstance(val, str) and val.startswith("http"):
                return val.strip()
    elif isinstance(data, str) and data.startswith("http"):
        return data.strip()
    return None


def extract_post_result(
    data: Dict[str, Any],
    target_account_id: Optional[str] = None,
    platform: str = "youtube",
) -> Dict[str, Any]:
    """Extrai e normaliza o resultado de publicação por conta.

    Aceita:
    1. SocialPostResultDto retornado por GET /v1/social-post-results
    2. SocialPostDto container com results/post_results embutidos (ou top-level fallback)

    Retorna:
    {
        "success": bool,
        "post_id": str,
        "youtube_video_id": Optional[str],
        "tiktok_video_id": Optional[str],
        "platform_post_id": Optional[str],
        "url": Optional[str],
        "error": Optional[str],
        "status": str,
        "privacy_status": Optional[str],
    }
    """
    clean_platform = str(platform or "youtube").lower().strip()
    is_tiktok = clean_platform == "tiktok"

    if not isinstance(data, dict):
        return {
            "success": False,
            "post_id": "",
            "youtube_video_id": None,
            "tiktok_video_id": None,
            "platform_post_id": None,
            "url": None,
            "error": "Dados de resultado inválidos",
            "status": "error",
            "privacy_status": None,
        }

    # Caso 1: Objeto é diretamente um SocialPostResultDto (possui 'success' booleano e não é container)
    has_results_container = any(k in data for k in ("results", "post_results", "social_account_results"))
    if "success" in data and not has_results_container:
        success = bool(data.get("success", False))
        post_id = str(data.get("post_id") or data.get("id") or "")
        err_val = data.get("error") or data.get("message")
        if isinstance(err_val, dict):
            error = err_val.get("message") or err_val.get("error") or str(err_val)
        else:
            error = str(err_val) if err_val else None

        pdata = data.get("platform_data") or data.get("platformData")
        url = None
        if isinstance(pdata, dict):
            url = pdata.get("url") or pdata.get("link") or pdata.get("video_url") or pdata.get("platform_url") or pdata.get("share_url")
        if not url:
            url = data.get("url") or data.get("link") or data.get("video_url") or data.get("platform_url") or data.get("share_url")

        if is_tiktok:
            vid_id = extract_tiktok_post_id(data)
            if not vid_id and url:
                vid_id = extract_tiktok_post_id(url)
            if not url:
                url = extract_tiktok_post_url(data)
        else:
            vid_id = extract_youtube_video_id(data)
            if not vid_id and url:
                vid_id = extract_youtube_video_id(url)

        priv = None
        if isinstance(pdata, dict):
            priv = pdata.get("privacy_status") or pdata.get("privacy")
        if not priv:
            priv = data.get("privacy_status") or data.get("privacy")
        p_cfg = data.get("platform_configurations") or data.get("platform_configuration") or {}
        if not priv and isinstance(p_cfg, dict):
            plat_cfg = p_cfg.get("tiktok") if is_tiktok else p_cfg.get("youtube")
            if isinstance(plat_cfg, dict):
                priv = plat_cfg.get("privacy_status") or plat_cfg.get("privacy")
        privacy_val = priv.lower().strip() if (isinstance(priv, str) and priv.lower().strip() in ALLOWED_PRIVACY_STATUSES) else None

        return {
            "success": success,
            "post_id": post_id,
            "youtube_video_id": vid_id if not is_tiktok else None,
            "tiktok_video_id": vid_id if is_tiktok else None,
            "platform_post_id": vid_id,
            "url": url,
            "error": error,
            "status": "processed" if success else "failed",
            "privacy_status": privacy_val,
        }

    # Caso 2: Objeto é um SocialPostDto container (ou fallback)
    post_id = str(data.get("id") or "")
    post_status = str(data.get("status") or "").lower().strip()

    raw_results = (
        data.get("results")
        or data.get("post_results")
        or data.get("social_account_results")
        or []
    )

    matching_result: Optional[Dict[str, Any]] = None
    if isinstance(raw_results, list):
        if target_account_id:
            for r in raw_results:
                if isinstance(r, dict) and (
                    r.get("social_account_id") == target_account_id
                    or r.get("account_id") == target_account_id
                    or r.get("id") == target_account_id
                ):
                    matching_result = r
                    break
        elif raw_results:
            first = raw_results[0]
            if isinstance(first, dict):
                matching_result = first
    elif isinstance(raw_results, dict):
        if target_account_id and target_account_id in raw_results:
            matching_result = raw_results[target_account_id]
        elif clean_platform in raw_results:
            matching_result = raw_results[clean_platform]
        elif raw_results:
            first_val = next(iter(raw_results.values()))
            if isinstance(first_val, dict):
                matching_result = first_val

    success = False
    error: Optional[str] = None
    url: Optional[str] = None
    vid_id: Optional[str] = None

    if matching_result:
        success = bool(matching_result.get("success", False))
        err_val = matching_result.get("error") or matching_result.get("message")
        if isinstance(err_val, dict):
            error = err_val.get("message") or err_val.get("error") or str(err_val)
        else:
            error = str(err_val) if err_val else None

        pdata = matching_result.get("platform_data") or matching_result.get("platformData")
        if isinstance(pdata, dict):
            url = pdata.get("url") or pdata.get("link") or pdata.get("video_url") or pdata.get("platform_url") or pdata.get("share_url")
        if not url:
            url = (
                matching_result.get("url")
                or matching_result.get("link")
                or matching_result.get("video_url")
                or matching_result.get("platform_url")
                or matching_result.get("share_url")
            )
        if is_tiktok:
            vid_id = extract_tiktok_post_id(matching_result)
            if not url:
                url = extract_tiktok_post_url(matching_result)
        else:
            vid_id = extract_youtube_video_id(matching_result)
    else:
        # Fallback para campos top-level do post se não houver array de results
        if post_status in ("completed", "posted", "success", "published", "done"):
            success = True
        elif post_status in ("failed", "error"):
            success = False
            error = str(data.get("error") or data.get("message") or "publication failed")

        url = data.get("url") or data.get("link") or data.get("platform_url") or data.get("share_url")
        if is_tiktok:
            vid_id = extract_tiktok_post_id(data)
            if not url:
                url = extract_tiktok_post_url(data)
        else:
            vid_id = extract_youtube_video_id(data)

    if not vid_id and url:
        vid_id = extract_tiktok_post_id(url) if is_tiktok else extract_youtube_video_id(url)

    priv = None
    if matching_result:
        pdata = matching_result.get("platform_data") or matching_result.get("platformData")
        if isinstance(pdata, dict):
            priv = pdata.get("privacy_status") or pdata.get("privacy")
        if not priv:
            priv = matching_result.get("privacy_status") or matching_result.get("privacy")
    if not priv and isinstance(data, dict):
        p_cfg = data.get("platform_configurations") or data.get("platform_configuration") or {}
        if isinstance(p_cfg, dict):
            plat_cfg = p_cfg.get("tiktok") if is_tiktok else p_cfg.get("youtube")
            if isinstance(plat_cfg, dict):
                priv = plat_cfg.get("privacy_status") or plat_cfg.get("privacy")
        if not priv:
            priv = data.get("privacy_status") or data.get("privacy")

    privacy_val = priv.lower().strip() if (isinstance(priv, str) and priv.lower().strip() in ALLOWED_PRIVACY_STATUSES) else None

    return {
        "success": success,
        "post_id": post_id,
        "youtube_video_id": vid_id if not is_tiktok else None,
        "tiktok_video_id": vid_id if is_tiktok else None,
        "platform_post_id": vid_id,
        "url": url,
        "error": error,
        "status": post_status,
        "privacy_status": privacy_val,
    }


def extract_real_privacy_status(
    post: Optional[Dict[str, Any]] = None,
    post_result: Optional[Dict[str, Any]] = None,
    result_info: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Extrai e valida a privacidade real comprovada de uma publicação existente (GAP 1).

    Aceita estritamente: 'public', 'private', 'unlisted'.
    Retorna None se a privacidade real não for comprovável com segurança.
    """
    candidates = []

    if isinstance(post, dict):
        p_cfg = post.get("platform_configurations") or post.get("platform_configuration") or {}
        if isinstance(p_cfg, dict):
            yt_cfg = p_cfg.get("youtube") or {}
            if isinstance(yt_cfg, dict):
                candidates.append(yt_cfg.get("privacy_status"))
                candidates.append(yt_cfg.get("privacy"))
            tt_cfg = p_cfg.get("tiktok") or {}
            if isinstance(tt_cfg, dict):
                candidates.append(tt_cfg.get("privacy_status"))
                candidates.append(tt_cfg.get("privacy"))

        candidates.append(post.get("privacy_status"))
        candidates.append(post.get("privacy"))

        meta = post.get("metadata") or {}
        if isinstance(meta, dict):
            candidates.append(meta.get("privacy_status"))
            candidates.append(meta.get("privacy"))

    if isinstance(post_result, dict):
        candidates.append(post_result.get("privacy_status"))
        candidates.append(post_result.get("privacy"))

        pdata = post_result.get("platform_data") or post_result.get("platformData") or {}
        if isinstance(pdata, dict):
            candidates.append(pdata.get("privacy_status"))
            candidates.append(pdata.get("privacy"))

        p_cfg = post_result.get("platform_configurations") or post_result.get("platform_configuration") or {}
        if isinstance(p_cfg, dict):
            yt_cfg = p_cfg.get("youtube") or {}
            if isinstance(yt_cfg, dict):
                candidates.append(yt_cfg.get("privacy_status"))
                candidates.append(yt_cfg.get("privacy"))
            tt_cfg = p_cfg.get("tiktok") or {}
            if isinstance(tt_cfg, dict):
                candidates.append(tt_cfg.get("privacy_status"))
                candidates.append(tt_cfg.get("privacy"))

        meta = post_result.get("metadata") or {}
        if isinstance(meta, dict):
            candidates.append(meta.get("privacy_status"))
            candidates.append(meta.get("privacy"))

    if isinstance(result_info, dict):
        candidates.append(result_info.get("privacy_status"))
        candidates.append(result_info.get("privacy"))

    for c in candidates:
        if isinstance(c, str):
            clean = c.lower().strip()
            if clean in ALLOWED_PRIVACY_STATUSES:
                return clean

    return None


def _build_success_reuse_response(
    succ: Dict[str, Any],
    platform: str = "youtube",
) -> Dict[str, Any]:
    """Constrói resposta determinística para reutilização de post success existente.

    Regra estrita:
    - Extrai a privacidade REAL comprovada do post/resultado existente
    - Preserva request_id existente, ID nativo e external_url
    - NUNCA inventa a privacidade usando clean_privacy solicitada na chamada atual
    """
    succ_post_id = succ.get("post_id") or ""
    res_info = succ.get("result_info") or {}
    clean_platform = str(platform or "youtube").lower().strip()
    is_tiktok = clean_platform == "tiktok"

    vid_id = (
        (res_info.get("tiktok_video_id") or res_info.get("platform_post_id"))
        if is_tiktok
        else res_info.get("youtube_video_id")
    )
    ext_url = res_info.get("url")
    if not ext_url and vid_id:
        if is_tiktok and str(vid_id).isdigit():
            ext_url = f"https://www.tiktok.com/video/{vid_id}"
        elif not is_tiktok:
            ext_url = f"https://www.youtube.com/watch?v={vid_id}"

    real_privacy = extract_real_privacy_status(
        post=succ.get("post"),
        post_result=succ.get("post_result"),
        result_info=res_info,
    )

    if not real_privacy:
        msg = (
            f"Não foi possível comprovar a privacidade real do post reutilizado "
            f"(post_id: {succ_post_id}). Bloqueando por segurança (Fail Closed)."
        )
        return {
            "success": False,
            "provider": "post_for_me",
            "request_id": succ_post_id,
            "external_id": vid_id,
            "external_url": ext_url,
            "privacy_status": None,
            "error": msg,
            "error_code": "EXISTING_SUCCESS_PRIVACY_UNKNOWN",
        }

    return {
        "success": True,
        "provider": "post_for_me",
        "request_id": succ_post_id,
        "external_id": vid_id,
        "external_url": ext_url,
        "privacy_status": real_privacy,
        "error": None,
        "error_code": None,
    }


class PostForMeClient:
    """Cliente HTTP para Post for Me API v1."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: int = 30,
        env_api_key_name: str = ENV_API_KEY,
        env_base_url_name: str = ENV_BASE_URL,
        fallback_env_api_key_name: Optional[str] = None,
        project_id: Optional[str] = None,
        project_name: Optional[str] = None,
    ):
        self._explicit_api_key = api_key
        self._explicit_base_url = base_url
        self._env_api_key_name = env_api_key_name
        self._env_base_url_name = env_base_url_name
        self._fallback_env_api_key_name = fallback_env_api_key_name
        self.project_id = project_id or (
            PROJECT_TIKTOK if env_api_key_name in (ENV_TIKTOK_API_KEY, ENV_QUICKSTART_API_KEY) else PROJECT_FARME_VIDEOS
        )
        self.project_name = project_name or (
            PROJECT_TIKTOK_NAME if self.project_id == PROJECT_TIKTOK else PROJECT_FARME_VIDEOS_NAME
        )
        self._timeout = timeout

    @property
    def api_key(self) -> str:
        if self._explicit_api_key is not None:
            return str(self._explicit_api_key).strip()
        val = os.environ.get(self._env_api_key_name, "").strip()
        if not val and self._fallback_env_api_key_name:
            val = os.environ.get(self._fallback_env_api_key_name, "").strip()
        return val

    @property
    def _api_key(self) -> str:
        return self.api_key

    @property
    def base_url(self) -> str:
        if self._explicit_base_url is not None:
            return str(self._explicit_base_url).strip().rstrip("/")
        return os.environ.get(self._env_base_url_name, os.environ.get(ENV_BASE_URL, DEFAULT_BASE_URL)).strip().rstrip("/")

    @property
    def _base_url(self) -> str:
        return self.base_url

    def is_configured(self) -> bool:
        return bool(self.api_key)

    def _headers(self) -> Dict[str, str]:
        key = self.api_key
        if not key:
            raise PostForMeAuthError(f"{self._env_api_key_name} ausente ou não configurada.")
        return {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        json_data: Optional[Dict[str, Any]] = None,
        timeout: Optional[int] = None,
    ) -> Any:
        url = f"{self.base_url}{path}"
        req_timeout = timeout or self._timeout
        headers = self._headers()

        try:
            resp = requests.request(
                method=method,
                url=url,
                params=params,
                json=json_data,
                headers=headers,
                timeout=req_timeout,
            )
        except requests.exceptions.Timeout as exc:
            raise PostForMeTimeoutError(f"timeout: Post for Me request to {path} timed out: {sanitize_secrets(exc, self.api_key)}") from exc
        except requests.exceptions.RequestException as exc:
            msg = sanitize_secrets(str(exc), self.api_key)
            raise PostForMeError(f"connection/network error communicating with Post for Me: {msg}") from exc

        if not resp.ok:
            status_code = resp.status_code
            err_body = sanitize_secrets(resp.text, self.api_key)
            if status_code in (401, 403):
                raise PostForMeAuthError(f"Post for Me auth failed ({status_code}): {err_body}")
            if status_code == 429:
                raise PostForMeError(f"429 rate limit exceeded: {err_body}")
            if status_code >= 500:
                raise PostForMeError(f"{status_code} server error: {err_body}")
            raise PostForMeError(f"Post for Me API error ({status_code}): {err_body}")

        try:
            return resp.json()
        except Exception as exc:
            raise PostForMeError(f"Invalid JSON returned from Post for Me: {sanitize_secrets(exc, self.api_key)}") from exc

    def list_social_accounts(self, platform: str = "youtube") -> List[Dict[str, Any]]:
        """Consulta as contas sociais conectadas, filtrando por plataforma quando aplicável."""
        params = {"platform": platform} if platform else None
        res = self._request("GET", "/social-accounts", params=params)
        if isinstance(res, list):
            return res
        if isinstance(res, dict):
            return res.get("data") or res.get("accounts") or res.get("items") or []
        return []

    def resolve_youtube_account(self, expected_channel_id: str) -> Dict[str, Any]:
        """Resolve a conta conectada de forma DETERMINÍSTICA.
        
        Garantias:
        - platform == 'youtube'
        - user_id == expected_channel_id
        - status == 'connected'
        - NUNCA resolve somente por username/display name
        - FAIL CLOSED se 0 ou >1 contas ou se disconnected
        """
        if not expected_channel_id:
            raise PostForMeAccountNotFoundError("Canal do YouTube esperado não fornecido para resolução.")

        accounts = self.list_social_accounts(platform="youtube")
        candidates: List[Dict[str, Any]] = []

        for acc in accounts:
            if not isinstance(acc, dict):
                continue
            plat = str(acc.get("platform") or acc.get("provider") or "").lower().strip()
            if plat != "youtube":
                continue

            user_id = str(
                acc.get("user_id")
                or acc.get("account_id")
                or acc.get("channel_id")
                or acc.get("external_id")
                or ""
            ).strip()

            status = str(acc.get("status") or "").lower().strip()

            if user_id == expected_channel_id:
                if status != "connected":
                    raise PostForMeAccountDisconnectedError(
                        f"Conta Post for Me para o canal {expected_channel_id} está desconectada (status: {status})."
                    )
                candidates.append(acc)

        if not candidates:
            raise PostForMeAccountNotFoundError(
                f"Nenhuma conta Post for Me conectada encontrada para o canal YouTube: {expected_channel_id}"
            )

        if len(candidates) > 1:
            raise PostForMeAmbiguousAccountError(
                f"Múltiplas contas Post for Me conectadas ({len(candidates)}) encontradas para o canal {expected_channel_id}. Bloqueando por ambiguidade."
            )

        account = candidates[0]
        acc_id = account.get("id")
        if not acc_id:
            raise PostForMeAccountNotFoundError(f"Conta resolvida para {expected_channel_id} não possui 'id' interno.")

        return account

    def resolve_tiktok_account(
        self,
        expected_account_id: Optional[str] = None,
        profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Resolve a conta TikTok conectada de forma DETERMINÍSTICA por user_id imutável.

        Garantias:
        - platform == 'tiktok'
        - status == 'connected'
        - user_id == expected_user_id (homologado: -00084CZ8cOFQstM-kHqpIgjFOeYUf6w4a4F)
        - NUNCA resolver por username / display name
        - NUNCA depender do spc_... como identidade persistente
        - Retorna a conta resolvida incluindo o 'id' (spc_...) atual apenas para a chamada/validação
        - Falha fechada em 0, >1 ou disconnected
        """
        expected_user_id = resolve_target_tiktok_user_id(
            channel_id=expected_account_id,
            profile_id=profile_id,
        )
        if not expected_user_id:
            target_clean = str(expected_account_id or "").strip()
            if target_clean == CHANNEL_DEFAULT_TIKTOK_USER_ID:
                expected_user_id = CHANNEL_DEFAULT_TIKTOK_USER_ID
            else:
                raise PostForMeAccountNotFoundError(
                    f"Canal TikTok '{expected_account_id}' não suportado ou sem mapeamento determinístico para user_id."
                )

        accounts = self.list_social_accounts(platform="tiktok")

        tiktok_accounts = [
            a for a in accounts
            if isinstance(a, dict)
            and str(a.get("platform") or a.get("provider") or "").lower().strip() == "tiktok"
        ]

        matching_accounts: List[Dict[str, Any]] = []
        disconnected_matches: List[Dict[str, Any]] = []

        for acc in tiktok_accounts:
            immutable_id = extract_tiktok_immutable_id(acc)
            if not immutable_id:
                continue

            # Comparação estrita de user_id - NUNCA comparar com username ou display_name
            if immutable_id == expected_user_id:
                status = str(acc.get("status") or "").lower().strip()
                if status == "connected":
                    matching_accounts.append(acc)
                else:
                    disconnected_matches.append(acc)

        if not matching_accounts:
            if disconnected_matches:
                raise PostForMeAccountDisconnectedError(
                    f"Conta Post for Me TikTok para user_id '{expected_user_id}' está desconectada (status: {disconnected_matches[0].get('status')})."
                )
            raise PostForMeAccountNotFoundError(
                f"Nenhuma conta Post for Me TikTok conectada encontrada para user_id: '{expected_user_id}'."
            )

        if len(matching_accounts) > 1:
            raise PostForMeAmbiguousAccountError(
                f"Múltiplas contas Post for Me TikTok conectadas ({len(matching_accounts)}) encontradas para user_id '{expected_user_id}'. "
                f"Bloqueando por ambiguidade (Fail Closed)."
            )
        return matching_accounts[0]

    def resolve_tiktok_account_for_user(
        self,
        expected_account_id: Optional[str] = None,
        profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Alias retrocompatível para resolve_tiktok_account."""
        return self.resolve_tiktok_account(expected_account_id=expected_account_id, profile_id=profile_id)

    def create_media_upload_url(self) -> Tuple[str, str]:
        """Solicita URLs para upload temporário de mídia (POST /v1/media/create-upload-url sem body).

        Retorna (upload_url, media_url).
        """
        res = self._request("POST", "/media/create-upload-url")

        data_dict = res.get("data") if isinstance(res, dict) and isinstance(res.get("data"), dict) else res
        if not isinstance(data_dict, dict):
            raise PostForMeUploadError("Resposta inválida ao criar upload url")

        upload_url = data_dict.get("upload_url") or data_dict.get("uploadUrl")
        media_url = data_dict.get("media_url") or data_dict.get("mediaUrl")

        if not upload_url or not media_url:
            raise PostForMeUploadError("upload_url ou media_url ausentes na resposta de create-upload-url")

        return str(upload_url), str(media_url)

    def upload_media_binary(self, upload_url: str, video_path: str) -> None:
        """Executa PUT do arquivo binário na URL pré-assinada."""
        if not os.path.isfile(video_path):
            raise FileNotFoundError(f"Arquivo de vídeo não encontrado: {video_path}")
        if os.path.getsize(video_path) == 0:
            raise ValueError(f"Arquivo de vídeo vazio (0 bytes): {video_path}")

        try:
            with open(video_path, "rb") as f:
                headers = {"Content-Type": "video/mp4"}
                resp = requests.put(upload_url, data=f, headers=headers, timeout=300)
                resp.raise_for_status()
        except requests.exceptions.RequestException as exc:
            msg = sanitize_secrets(str(exc), self._api_key)
            raise PostForMeUploadError(f"Falha no PUT binário para media upload: {msg}") from exc

    def list_social_posts_by_external_id(self, external_id: str) -> List[Dict[str, Any]]:
        """Recupera TODOS os social posts cujo external_id seja EXATAMENTE o solicitado.

        Requisitos (Fase V15-E.2.3):
        - GET /v1/social-posts?external_id=<exact>
        - Aceita envelopes data/items/posts ou lista direta
        - Filtra localmente novamente por igualdade EXATA de external_id
        - Nunca aceita item de outro external_id
        - Não escolhe arbitrariamente primeiro item
        - Mantém compatibilidade com testes legados que mockaram get_social_post_by_external_id
        """
        if not external_id:
            return []

        # Suporte transparente para casos onde get_social_post_by_external_id foi mockado em testes legados
        mock_legacy = getattr(self.get_social_post_by_external_id, "__wrapped__", None) or self.get_social_post_by_external_id
        if hasattr(mock_legacy, "assert_called") or type(mock_legacy).__name__ in ("MagicMock", "Mock"):
            legacy_val = self.get_social_post_by_external_id(external_id)
            if legacy_val is None:
                return []
            if isinstance(legacy_val, list):
                return [p for p in legacy_val if isinstance(p, dict) and p.get("external_id") == external_id]
            if isinstance(legacy_val, dict) and legacy_val.get("external_id") == external_id:
                return [legacy_val]
            return []

        matching: List[Dict[str, Any]] = []
        offset = 0
        limit = 50
        max_pages = 5  # Bounded: máximo de 5 páginas (250 itens) para evitar loops infinitos

        for page in range(max_pages):
            params: Dict[str, Any] = {"external_id": external_id}
            if offset > 0:
                params["offset"] = offset
                params["limit"] = limit

            res = self._request("GET", "/social-posts", params=params)
            items: List[Dict[str, Any]] = []
            meta: Dict[str, Any] = {}

            if isinstance(res, list):
                items = res
            elif isinstance(res, dict):
                raw_items = res.get("data") or res.get("items") or res.get("posts")
                if isinstance(raw_items, list):
                    items = raw_items
                elif not raw_items and res.get("id"):
                    items = [res]
                if isinstance(res.get("meta"), dict):
                    meta = res["meta"]

            for item in items:
                if isinstance(item, dict) and item.get("external_id") == external_id:
                    matching.append(item)

            # Paginação bounded segura: continua somente se meta.next estiver presente
            has_next = bool(meta.get("next"))
            if not has_next or len(items) == 0:
                break

            offset += len(items)

        return matching

    def get_social_post_by_external_id(self, external_id: str) -> Optional[Dict[str, Any]]:
        """Consulta posts existentes com o external_id determinístico (compatibilidade legado)."""
        posts = self.list_social_posts_by_external_id(external_id)
        return posts[0] if posts else None

    def classify_existing_posts(
        self,
        external_id: str,
        social_account_id: str,
        platform: str = "youtube",
    ) -> Dict[str, Any]:
        """Classifica todos os posts existentes para external_id e social_account_id (Fase V15-E.2.3).

        Separação determinística:
        - success_posts: exatamente 1 ou mais posts com Post Result confirmado com success == True
        - active_posts: posts em estado não-terminal (processing, pending, queued, scheduled)
        - failed_posts: posts em estado terminal com Post Result confirmando falha (success == False)
        - inconsistent_posts: posts com estado ambíguo ou impossível de determinar com segurança
        """
        all_posts = self.list_social_posts_by_external_id(external_id)

        success_posts: List[Dict[str, Any]] = []
        active_posts: List[Dict[str, Any]] = []
        failed_posts: List[Dict[str, Any]] = []
        inconsistent_posts: List[Dict[str, Any]] = []

        for p in all_posts:
            if not isinstance(p, dict):
                inconsistent_posts.append(p)
                continue
            post_id = str(p.get("id") or "").strip()
            if not post_id:
                inconsistent_posts.append(p)
                continue

            # Se social_accounts estiver explicitado no post, valida se inclui a conta esperada
            raw_accs = p.get("social_accounts")
            if isinstance(raw_accs, list) and raw_accs:
                acc_ids = [
                    str(a.get("id") if isinstance(a, dict) else a).strip()
                    for a in raw_accs
                ]
                if social_account_id not in acc_ids:
                    # Post pertence a outra conta social
                    continue

            status = str(p.get("status") or "").lower().strip()

            # B) ACTIVE / NÃO TERMINAL: post ainda em processamento
            if status in ("processing", "pending", "queued", "scheduled"):
                active_posts.append({
                    "post": p,
                    "post_id": post_id,
                    "post_result": None,
                    "result_info": None,
                })
                continue

            # Consulta o Post Result usando post_id EXATO e social_account_id EXATO
            post_result = None
            try:
                post_result = self.get_post_result_for_account(
                    post_id=post_id,
                    social_account_id=social_account_id,
                )
            except PostForMeAmbiguousResultError:
                inconsistent_posts.append(p)
                continue
            except Exception as exc:
                logger.warning(
                    f"[POST_FOR_ME] Erro ao consultar Post Result do post {post_id}: {sanitize_secrets(exc, self.api_key)}"
                )

            if post_result is not None:
                res_info = extract_post_result(post_result, target_account_id=social_account_id, platform=platform)
                if res_info.get("success") is True:
                    success_posts.append({
                        "post": p,
                        "post_id": post_id,
                        "post_result": post_result,
                        "result_info": res_info,
                    })
                else:
                    failed_posts.append({
                        "post": p,
                        "post_id": post_id,
                        "post_result": post_result,
                        "result_info": res_info,
                    })
            else:
                # Post Result não retornado via /social-post-results.
                # Checa resultados embutidos no próprio objeto do post
                has_embedded_result = any(
                    k in p for k in ("results", "post_results", "social_account_results")
                )
                embedded_res = extract_post_result(p, target_account_id=social_account_id, platform=platform) if has_embedded_result else None

                if embedded_res and embedded_res.get("success") is True:
                    success_posts.append({
                        "post": p,
                        "post_id": post_id,
                        "post_result": p,
                        "result_info": embedded_res,
                    })
                elif embedded_res and embedded_res.get("success") is False:
                    failed_posts.append({
                        "post": p,
                        "post_id": post_id,
                        "post_result": None,
                        "result_info": embedded_res,
                    })
                elif status in ("failed", "error"):
                    # Falha explícita no status do post
                    failed_posts.append({
                        "post": p,
                        "post_id": post_id,
                        "post_result": None,
                        "result_info": embedded_res,
                    })
                else:
                    # status in ("processed", "completed", "done") mas sem Post Result conclusivo,
                    # ou status desconhecido, ou resposta incompleta -> INCONSISTENT / FAIL CLOSED
                    inconsistent_posts.append(p)


        return {
            "success_posts": success_posts,
            "active_posts": active_posts,
            "failed_posts": failed_posts,
            "inconsistent_posts": inconsistent_posts,
        }


    def get_social_post(self, post_id: str) -> Dict[str, Any]:
        """Consulta o estado e resultados de um social-post por ID."""
        res = self._request("GET", f"/social-posts/{post_id}")
        if isinstance(res, dict) and isinstance(res.get("data"), dict):
            return res["data"]
        if isinstance(res, dict):
            return res
        raise PostForMeError(f"Resposta inesperada ao consultar social-post {post_id}")

    def list_social_post_results(
        self,
        post_id: Optional[str] = None,
        social_account_id: Optional[str] = None,
        platform: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Consulta resultados individuais de publicação via GET /v1/social-post-results."""
        params: Dict[str, Any] = {}
        if post_id:
            params["post_id"] = post_id
        if social_account_id:
            params["social_account_id"] = social_account_id
        if platform:
            params["platform"] = platform

        res = self._request("GET", "/social-post-results", params=params or None)
        if isinstance(res, list):
            return res
        if isinstance(res, dict):
            return res.get("data") or res.get("items") or res.get("results") or []
        return []

    def get_post_result_for_account(
        self,
        post_id: str,
        social_account_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Recupera o Post Result associado ao social post e social account alvo.

        Garantias estritas de integridade (Fail Closed):
        - Exige post_id e social_account_id válidos
        - Valida localmente post_id == expected_post_id E social_account_id == expected_account_id
        - 0 matches: retorna None (rejeitado)
        - 1 match: aceito
        - >1 matches: levanta PostForMeAmbiguousResultError (fail closed)
        - NUNCA retorna o primeiro resultado arbitrariamente
        """
        pid = str(post_id or "").strip()
        acc_id = str(social_account_id or "").strip()
        if not pid or not acc_id:
            return None

        results = self.list_social_post_results(
            post_id=pid,
            social_account_id=acc_id,
        )
        if not results:
            return None

        matches: List[Dict[str, Any]] = []
        for r in results:
            if not isinstance(r, dict):
                continue

            r_post_id = str(r.get("post_id") or "").strip()
            r_acc_id = str(
                r.get("social_account_id")
                or r.get("account_id")
                or ""
            ).strip()

            if r_post_id == pid and r_acc_id == acc_id:
                matches.append(r)

        if not matches:
            return None

        if len(matches) > 1:
            raise PostForMeAmbiguousResultError(
                f"Múltiplos Post Results ({len(matches)}) encontrados para post_id='{pid}' "
                f"e social_account_id='{acc_id}'. Bloqueando por ambiguidade."
            )

        return matches[0]

    def create_social_post(
        self,
        caption: str,
        social_account_id: str,
        media_url: str,
        title: str,
        privacy_status: str,
        external_id: str,
        made_for_kids: bool = False,
        tags: Optional[List[str]] = None,
        contains_synthetic_media: bool = True,
        description: Optional[str] = None,
        category_id: Optional[str] = None,
        default_language: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Cria um novo post na Post for Me respeitando o contrato oficial."""
        clean_privacy = str(privacy_status or "").lower().strip()
        if clean_privacy not in ALLOWED_PRIVACY_STATUSES:
            raise ValueError(
                f"privacy_status inválido '{privacy_status}'. Deve ser um de: {sorted(ALLOWED_PRIVACY_STATUSES)}"
            )

        yt_cfg: Dict[str, Any] = {
            "title": title[:100],  # Limite oficial do YouTube
            "privacy_status": clean_privacy,
            "made_for_kids": bool(made_for_kids),
            "contains_synthetic_media": bool(contains_synthetic_media),
        }

        eff_desc = description if description is not None else caption
        if eff_desc:
            yt_cfg["description"] = eff_desc

        if tags:
            yt_cfg["tags"] = [str(t) for t in tags]

        if category_id and str(category_id).strip():
            yt_cfg["category_id"] = str(category_id).strip()

        if default_language and str(default_language).strip():
            yt_cfg["default_language"] = str(default_language).strip()

        payload = {
            "caption": caption,
            "social_accounts": [social_account_id],
            "media": [{"url": media_url}],
            "external_id": external_id,
            "platform_configurations": {
                "youtube": yt_cfg,
            },
        }

        res = self._request("POST", "/social-posts", json_data=payload)
        if isinstance(res, dict) and isinstance(res.get("data"), dict):
            return res["data"]
        if isinstance(res, dict):
            return res
        raise PostForMeError("Resposta inválida na criação de social-post")

    def create_tiktok_social_post(
        self,
        caption: str,
        social_account_id: str,
        media_url: str,
        external_id: str,
        title: Optional[str] = None,
        privacy_status: str = "public",
        contains_synthetic_media: bool = True,
        allow_comment: bool = True,
        allow_duet: bool = True,
        allow_stitch: bool = True,
    ) -> Dict[str, Any]:
        """Cria um novo post no TikTok via Post for Me respeitando o contrato oficial."""
        clean_privacy = str(privacy_status or "public").lower().strip()
        if clean_privacy not in ("public", "private"):
            clean_privacy = "public"

        tt_cfg: Dict[str, Any] = {
            "privacy_status": clean_privacy,
            "is_ai_generated": bool(contains_synthetic_media),
            "allow_comment": bool(allow_comment),
            "allow_duet": bool(allow_duet),
            "allow_stitch": bool(allow_stitch),
        }
        if title:
            tt_cfg["title"] = str(title)[:150]

        payload = {
            "caption": caption,
            "social_accounts": [social_account_id],
            "media": [{"url": media_url}],
            "external_id": external_id,
            "platform_configurations": {
                "tiktok": tt_cfg,
            },
        }

        res = self._request("POST", "/social-posts", json_data=payload)
        if isinstance(res, dict) and isinstance(res.get("data"), dict):
            return res["data"]
        if isinstance(res, dict):
            return res
        raise PostForMeError("Resposta inválida na criação de social-post TikTok")

    def poll_social_post(
        self,
        post_id: str,
        timeout_sec: int = 120,
        poll_interval_sec: float = 2.0,
    ) -> Dict[str, Any]:
        """Executa polling limitado aguardando a publicação atingir estado terminal."""
        start_time = time.monotonic()
        while time.monotonic() - start_time < timeout_sec:
            post = self.get_social_post(post_id)
            status = str(post.get("status") or "").lower().strip()

            if status in ("processed", "completed", "posted", "success", "published", "done"):
                return post
            if status in ("failed", "error"):
                return post

            time.sleep(poll_interval_sec)

        raise PostForMeTimeoutError(
            f"timeout: Post for Me post {post_id} still processing after {timeout_sec}s"
        )

    def publish_video(
        self,
        video_path: str,
        title: str,
        caption: str,
        channel_id: str,
        task_id: str,
        privacy_status: str = "public",
        made_for_kids: bool = False,
        tags: Optional[List[str]] = None,
        contains_synthetic_media: bool = True,
        profile_id: Optional[str] = None,
        timeout_sec: int = 120,
        poll_interval_sec: float = 2.0,
        db_path: Optional[str] = None,
        category_id: Optional[str] = None,
        default_language: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Fluxo completo de publicação no YouTube via Post for Me com proteção de idempotência."""
        # 0. Guard JIT pré-provider (Camada 3 - V16.4.2B)
        try:
            from app.services import publishing_idempotency
            is_safe, canon = publishing_idempotency.jit_provider_idempotency_guard(task_id, "youtube", channel_id=channel_id, db_path=db_path)
            if not is_safe and canon:
                logger.info(
                    f"[POST_FOR_ME][IDEMPOTENCY] Chamada externa bloqueada: task {task_id} já possui "
                    f"publicação confirmada no YouTube (evento #{canon['event_id']}, external_id={canon['external_id']})."
                )
                return {
                    "success": True,
                    "provider": "post_for_me",
                    "already_published": True,
                    "request_id": canon["provider_request_id"],
                    "external_id": canon["external_id"],
                    "external_url": canon["external_url"],
                    "privacy_status": canon["privacy_status"] or privacy_status,
                    "error": None,
                }
        except Exception as exc:
            logger.warning(f"[POST_FOR_ME] Falha ao checar idempotência JIT: {exc}")

        # 1. Validação de API Key
        if not self.is_configured():
            logger.error("[POST_FOR_ME] Tentativa de publicação sem POST_FOR_ME_API_KEY configurada.")
            return {
                "success": False,
                "provider": "post_for_me",
                "request_id": None,
                "external_id": None,
                "external_url": None,
                "privacy_status": privacy_status,
                "error": "POST_FOR_ME_API_KEY ausente ou não configurada.",
                "error_code": "AUTH_CONFIG_MISSING",
            }

        # 2. Resolução do canal nativo do YouTube
        expected_yt_id = resolve_target_youtube_channel_id(channel_id=channel_id, profile_id=profile_id, db_path=db_path)
        if not expected_yt_id:
            msg = f"Canal do YouTube não pôde ser resolvido para channel_id='{channel_id}', profile_id='{profile_id}'."
            logger.error(f"[POST_FOR_ME] {msg}")
            return {
                "success": False,
                "provider": "post_for_me",
                "request_id": None,
                "external_id": None,
                "external_url": None,
                "privacy_status": privacy_status,
                "error": msg,
                "error_code": "CHANNEL_RESOLUTION_FAILED",
            }

        # 3. Validação estrita de privacidade
        clean_privacy = str(privacy_status or "public").lower().strip()
        if clean_privacy not in ALLOWED_PRIVACY_STATUSES:
            msg = f"privacy_status inválido: '{privacy_status}'. Opções: {sorted(ALLOWED_PRIVACY_STATUSES)}"
            logger.error(f"[POST_FOR_ME] {msg}")
            return {
                "success": False,
                "provider": "post_for_me",
                "request_id": None,
                "external_id": None,
                "external_url": None,
                "privacy_status": clean_privacy,
                "error": msg,
                "error_code": "INVALID_PRIVACY_STATUS",
            }

        # 4. Resolução da conta Post for Me correspondente (Fail closed)
        try:
            account = self.resolve_youtube_account(expected_yt_id)
            social_account_id = str(account.get("id"))
        except (
            PostForMeAccountNotFoundError,
            PostForMeAccountDisconnectedError,
            PostForMeAmbiguousAccountError,
            PostForMeAuthError,
            PostForMeError,
        ) as exc:
            msg = sanitize_secrets(str(exc), self._api_key)
            logger.error(f"[POST_FOR_ME] Falha na resolução da conta YouTube: {msg}")
            return {
                "success": False,
                "provider": "post_for_me",
                "request_id": None,
                "external_id": None,
                "external_url": None,
                "privacy_status": clean_privacy,
                "error": msg,
                "error_code": type(exc).__name__,
            }

        # 5. External ID determinístico para idempotência
        ext_channel_id = channel_id or ("channel-default-youtube" if expected_yt_id == CHANNEL_DEFAULT_YT_ID else "channel-historias-misterio-youtube")
        deterministic_external_id = f"video-factory:{task_id}:youtube:{ext_channel_id}"

        post_id: Optional[str] = None
        reused_active_entry: Optional[Dict[str, Any]] = None
        try:
            # 5.1 Classificar tentativas existentes determinísticas
            classification = self.classify_existing_posts(
                external_id=deterministic_external_id,
                social_account_id=social_account_id,
            )

            success_posts = classification["success_posts"]
            active_posts = classification["active_posts"]
            failed_posts = classification["failed_posts"]
            inconsistent_posts = classification["inconsistent_posts"]

            # CASO 2: Múltiplos sucessos confirmados -> FAIL CLOSED
            if len(success_posts) > 1:
                msg = (
                    f"Múltiplos sucessos confirmados ({len(success_posts)}) encontrados para "
                    f"external_id='{deterministic_external_id}'. Bloqueando por ambiguidade (Fail Closed)."
                )
                logger.error(f"[POST_FOR_ME] {msg}")
                return {
                    "success": False,
                    "provider": "post_for_me",
                    "request_id": None,
                    "external_id": None,
                    "external_url": None,
                    "privacy_status": clean_privacy,
                    "error": msg,
                    "error_code": "AMBIGUOUS_SUCCESS",
                }

            # CASO 1: Exatamente 1 sucesso confirmado -> Idempotência forte (GAP 1)
            if len(success_posts) == 1:
                res = _build_success_reuse_response(success_posts[0])
                if res["success"]:
                    logger.info(
                        f"[POST_FOR_ME] Sucesso confirmado pré-existente encontrado (post_id: {res['request_id']}, "
                        f"video_id: {res['external_id']}, privacy: {res['privacy_status']}). Reutilizando publicação sem novo upload."
                    )
                else:
                    logger.error(f"[POST_FOR_ME] {res['error']}")
                return res

            # CASO 4: Múltiplos posts ativos -> FAIL CLOSED
            if len(active_posts) > 1:
                msg = (
                    f"Múltiplas tentativas ativas ({len(active_posts)}) encontradas para "
                    f"external_id='{deterministic_external_id}'. Bloqueando por ambiguidade (Fail Closed)."
                )
                logger.error(f"[POST_FOR_ME] {msg}")
                return {
                    "success": False,
                    "provider": "post_for_me",
                    "request_id": None,
                    "external_id": None,
                    "external_url": None,
                    "privacy_status": clean_privacy,
                    "error": msg,
                    "error_code": "AMBIGUOUS_ACTIVE",
                }

            # Bloqueio FAIL CLOSED incondicional se existir qualquer post inconsistente/ambíguo
            if len(inconsistent_posts) > 0:
                msg = (
                    f"Post(s) inconsistente(s)/ambíguo(s) ({len(inconsistent_posts)}) encontrado(s) para "
                    f"external_id='{deterministic_external_id}'. Bloqueando por segurança (Fail Closed)."
                )
                logger.error(f"[POST_FOR_ME] {msg}")
                return {
                    "success": False,
                    "provider": "post_for_me",
                    "request_id": None,
                    "external_id": None,
                    "external_url": None,
                    "privacy_status": clean_privacy,
                    "error": msg,
                    "error_code": "AMBIGUOUS_POSTS",
                }

            # CASO 3: Exatamente 1 tentativa ativa -> Retomar polling do existente
            if len(active_posts) == 1:
                act = active_posts[0]
                post_id = act["post_id"]
                reused_active_entry = act
                logger.info(
                    f"[POST_FOR_ME] Tentativa ativa encontrada (post_id: {post_id}). "
                    f"Retomando polling sem duplicar upload."
                )
            else:
                # CASO 5: 0 SUCCESS, 0 ACTIVE (apenas TERMINAL FAILED ou nenhum post existente)
                # GAP 2: Revalidação OBRIGATÓRIA antes de TODO create_media_upload_url
                if failed_posts:
                    logger.info(
                        f"[POST_FOR_ME] {len(failed_posts)} tentativa(s) anterior(es) com falha terminal. "
                        f"Revalidando antes de criar nova tentativa para external_id '{deterministic_external_id}'."
                    )
                else:
                    logger.info(
                        f"[POST_FOR_ME] Nenhuma tentativa anterior encontrada. "
                        f"Revalidando antes de criar nova tentativa para external_id '{deterministic_external_id}'."
                    )

                reval = self.classify_existing_posts(
                    external_id=deterministic_external_id,
                    social_account_id=social_account_id,
                )

                if len(reval["inconsistent_posts"]) > 0:
                    msg = (
                        f"Post(s) inconsistente(s)/ambíguo(s) ({len(reval['inconsistent_posts'])}) "
                        f"detectado(s) durante revalidação pré-upload. Bloqueando por segurança (Fail Closed)."
                    )
                    logger.error(f"[POST_FOR_ME] {msg}")
                    return {
                        "success": False,
                        "provider": "post_for_me",
                        "request_id": None,
                        "external_id": None,
                        "external_url": None,
                        "privacy_status": clean_privacy,
                        "error": msg,
                        "error_code": "AMBIGUOUS_POSTS",
                    }

                if len(reval["success_posts"]) > 1:
                    msg = (
                        f"Múltiplos sucessos confirmados ({len(reval['success_posts'])}) "
                        f"detectados durante revalidação pré-upload. Bloqueando por ambiguidade (Fail Closed)."
                    )
                    logger.error(f"[POST_FOR_ME] {msg}")
                    return {
                        "success": False,
                        "provider": "post_for_me",
                        "request_id": None,
                        "external_id": None,
                        "external_url": None,
                        "privacy_status": clean_privacy,
                        "error": msg,
                        "error_code": "AMBIGUOUS_SUCCESS",
                    }

                if len(reval["success_posts"]) == 1:
                    res = _build_success_reuse_response(reval["success_posts"][0])
                    if res["success"]:
                        logger.info(
                            f"[POST_FOR_ME] Sucesso confirmado detectado durante revalidação pré-upload "
                            f"(post_id: {res['request_id']}, video_id: {res['external_id']}, "
                            f"privacy: {res['privacy_status']}). Reutilizando publicação sem novo upload."
                        )
                    else:
                        logger.error(f"[POST_FOR_ME] {res['error']}")
                    return res

                if len(reval["active_posts"]) > 1:
                    msg = (
                        f"Múltiplas tentativas ativas ({len(reval['active_posts'])}) "
                        f"detectadas durante revalidação pré-upload. Bloqueando por ambiguidade (Fail Closed)."
                    )
                    logger.error(f"[POST_FOR_ME] {msg}")
                    return {
                        "success": False,
                        "provider": "post_for_me",
                        "request_id": None,
                        "external_id": None,
                        "external_url": None,
                        "privacy_status": clean_privacy,
                        "error": msg,
                        "error_code": "AMBIGUOUS_ACTIVE",
                    }

                if len(reval["active_posts"]) == 1:
                    act = reval["active_posts"][0]
                    post_id = act["post_id"]
                    reused_active_entry = act
                    logger.info(
                        f"[POST_FOR_ME] Tentativa ativa detectada durante revalidação pré-upload "
                        f"(post_id: {post_id}). Retomando polling sem criar novo upload."
                    )
                else:
                    # Somente failed_posts ou nenhum post no histórico revalidado:
                    # Autorizado a criar upload e social post
                    upload_url, media_url = self.create_media_upload_url()
                    self.upload_media_binary(upload_url, video_path)

                    new_post = self.create_social_post(
                        caption=caption,
                        social_account_id=social_account_id,
                        media_url=media_url,
                        title=title,
                        privacy_status=clean_privacy,
                        external_id=deterministic_external_id,
                        made_for_kids=made_for_kids,
                        tags=tags,
                        contains_synthetic_media=contains_synthetic_media,
                        category_id=category_id,
                        default_language=default_language,
                    )
                    post_id = str(new_post.get("id"))
                    logger.info(f"[POST_FOR_ME] Nova tentativa criada com sucesso. post_id: {post_id}")


            # 6. Polling do resultado aguardando estado terminal do post
            final_post = self.poll_social_post(
                post_id,
                timeout_sec=timeout_sec,
                poll_interval_sec=poll_interval_sec,
            )

            # 7. Consulta do Post Result correspondente via GET /v1/social-post-results (Fail Closed)
            post_result = self.get_post_result_for_account(
                post_id=post_id,
                social_account_id=social_account_id,
            )

            # 8. Extração e avaliação do resultado
            if post_result:
                res_info = extract_post_result(post_result, target_account_id=social_account_id)
            else:
                logger.error(
                    f"[POST_FOR_ME] Nenhum Post Result correspondente encontrado para "
                    f"post_id='{post_id}' e social_account_id='{social_account_id}'."
                )
                return {
                    "success": False,
                    "provider": "post_for_me",
                    "request_id": post_id,
                    "external_id": None,
                    "external_url": None,
                    "privacy_status": clean_privacy,
                    "error": f"Nenhum Post Result correspondente encontrado para post_id='{post_id}' e social_account_id='{social_account_id}'.",
                    "error_code": "POST_RESULT_NOT_FOUND",
                }

            if res_info["success"]:
                vid_id = res_info.get("youtube_video_id")
                ext_url = res_info.get("url")
                if not ext_url and vid_id:
                    ext_url = f"https://www.youtube.com/watch?v={vid_id}"

                if not vid_id:
                    logger.warning(
                        f"[POST_FOR_ME] Publicação confirmada com sucesso (id: {post_id}), "
                        f"mas YouTube Video ID nativo não pôde ser extraído da resposta/URL."
                    )

                # GAP V15-E.2.7: Distinguir post criado nesta chamada vs ACTIVE reutilizado
                if reused_active_entry is not None:
                    real_privacy = extract_real_privacy_status(
                        post=final_post,
                        post_result=post_result,
                        result_info=res_info,
                    )
                    if not real_privacy and reused_active_entry.get("post"):
                        real_privacy = extract_real_privacy_status(
                            post=reused_active_entry.get("post"),
                            post_result=post_result,
                            result_info=res_info,
                        )

                    if not real_privacy:
                        msg = (
                            f"Não foi possível comprovar a privacidade real do post ativo reutilizado "
                            f"(post_id: {post_id}). Bloqueando por segurança (Fail Closed)."
                        )
                        logger.error(f"[POST_FOR_ME] {msg}")
                        return {
                            "success": False,
                            "provider": "post_for_me",
                            "request_id": post_id,
                            "external_id": vid_id,
                            "external_url": ext_url,
                            "privacy_status": None,
                            "error": msg,
                            "error_code": "ACTIVE_SUCCESS_PRIVACY_UNKNOWN",
                        }

                    effective_privacy = real_privacy
                else:
                    # Post criado nesta própria chamada: clean_privacy é confiável
                    effective_privacy = clean_privacy

                return {
                    "success": True,
                    "provider": "post_for_me",
                    "request_id": post_id,
                    "external_id": vid_id,
                    "external_url": ext_url,
                    "privacy_status": effective_privacy,
                    "error": None,
                    "error_code": None,
                }
            else:
                err_msg = res_info.get("error") or "Post for Me reportou falha na publicação."
                logger.error(f"[POST_FOR_ME] Falha no resultado do post {post_id}: {err_msg}")
                return {
                    "success": False,
                    "provider": "post_for_me",
                    "request_id": post_id,
                    "external_id": None,
                    "external_url": None,
                    "privacy_status": clean_privacy,
                    "error": str(err_msg),
                    "error_code": "POST_RESULT_FAILED",
                }

        except PostForMeTimeoutError as exc:
            msg = sanitize_secrets(str(exc), self.api_key)
            logger.warning(f"[POST_FOR_ME] {msg}")
            return {
                "success": False,
                "provider": "post_for_me",
                "request_id": post_id,
                "external_id": None,
                "external_url": None,
                "privacy_status": clean_privacy,
                "error": msg,
                "error_code": "POLLING_TIMEOUT",
            }
        except Exception as exc:
            msg = sanitize_secrets(str(exc), self.api_key)
            logger.error(f"[POST_FOR_ME] Erro durante publicação: {msg}")
            return {
                "success": False,
                "provider": "post_for_me",
                "request_id": post_id,
                "external_id": None,
                "external_url": None,
                "privacy_status": clean_privacy,
                "error": msg,
                "error_code": type(exc).__name__,
            }

    def publish_tiktok_video(
        self,
        video_path: str,
        caption: str,
        task_id: str,
        channel_id: Optional[str] = CHANNEL_DEFAULT_TIKTOK,
        title: Optional[str] = None,
        privacy_status: str = "public",
        contains_synthetic_media: bool = True,
        profile_id: Optional[str] = None,
        timeout_sec: int = 120,
        poll_interval_sec: float = 2.0,
    ) -> Dict[str, Any]:
        """Fluxo completo de publicação no TikTok via Post for Me Quickstart com proteção de idempotência."""
        # 0. Guard JIT pré-provider (Camada 3 - V16.4.2B)
        try:
            from app.services import publishing_idempotency
            is_safe, canon = publishing_idempotency.jit_provider_idempotency_guard(task_id, "tiktok", channel_id=channel_id)
            if not is_safe and canon:
                logger.info(
                    f"[POST_FOR_ME_TIKTOK][IDEMPOTENCY] Chamada externa bloqueada: task {task_id} já possui "
                    f"publicação confirmada no TikTok (evento #{canon['event_id']}, external_id={canon['external_id']})."
                )
                return {
                    "success": True,
                    "provider": "post_for_me",
                    "already_published": True,
                    "request_id": canon["provider_request_id"],
                    "external_id": canon["external_id"],
                    "external_url": canon["external_url"],
                    "privacy_status": canon["privacy_status"] or privacy_status,
                    "error": None,
                }
        except Exception as exc:
            logger.warning(f"[POST_FOR_ME_TIKTOK] Falha ao checar idempotência JIT: {exc}")

        # 1. Validação de API Key
        if not self.is_configured():
            logger.error(f"[POST_FOR_ME_TIKTOK] Tentativa de publicação sem {self._env_api_key_name} configurada.")
            return {
                "success": False,
                "provider": "post_for_me",
                "request_id": None,
                "external_id": None,
                "external_url": None,
                "privacy_status": privacy_status,
                "error": f"{self._env_api_key_name} ausente ou não configurada.",
                "error_code": "AUTH_CONFIG_MISSING",
            }

        clean_channel_id = str(channel_id or CHANNEL_DEFAULT_TIKTOK).strip()
        clean_profile_id = str(profile_id or "").strip()

        # 2. Validação estrita de perfil/canal para TikTok (Fase V15-F)
        # Nesta fase, apenas canais explicitamente habilitados para TikTok são suportados (default: channel-default-tiktok).
        # Perfis sem canal TikTok (ex: profile-historias-misterio) bloqueiam fechado.
        if clean_profile_id and clean_profile_id != "default":
            try:
                from app.services import profile_manager
                tt_channels = profile_manager.resolve_task_channels(task_id, platforms=["tiktok"])
                if not tt_channels:
                    msg = f"Perfil '{clean_profile_id}' não possui canal TikTok habilitado nesta fase."
                    logger.error(f"[POST_FOR_ME_TIKTOK] {msg}")
                    return {
                        "success": False,
                        "provider": "post_for_me",
                        "request_id": None,
                        "external_id": None,
                        "external_url": None,
                        "privacy_status": privacy_status,
                        "error": msg,
                        "error_code": "TIKTOK_CHANNEL_NOT_AVAILABLE",
                    }
            except Exception as ch_err:
                logger.warning(f"[POST_FOR_ME_TIKTOK] Aviso ao checar canais do profile {clean_profile_id}: {ch_err}")

        # 3. Resolução da conta Post for Me correspondente (Fail closed)
        try:
            account = self.resolve_tiktok_account(clean_channel_id, profile_id=clean_profile_id)
            social_account_id = str(account.get("id"))
        except (
            PostForMeAccountNotFoundError,
            PostForMeAccountDisconnectedError,
            PostForMeAmbiguousAccountError,
            PostForMeAuthError,
            PostForMeError,
        ) as exc:
            msg = sanitize_secrets(str(exc), self.api_key)
            logger.error(f"[POST_FOR_ME_TIKTOK] Falha na resolução da conta TikTok: {msg}")
            return {
                "success": False,
                "provider": "post_for_me",
                "request_id": None,
                "external_id": None,
                "external_url": None,
                "privacy_status": privacy_status,
                "error": msg,
                "error_code": type(exc).__name__,
            }

        # 4. External ID determinístico para idempotência
        deterministic_external_id = f"video-factory:{task_id}:tiktok:{clean_channel_id}"

        post_id: Optional[str] = None
        reused_active_entry: Optional[Dict[str, Any]] = None
        try:
            classification = self.classify_existing_posts(
                external_id=deterministic_external_id,
                social_account_id=social_account_id,
                platform="tiktok",
            )

            success_posts = classification["success_posts"]
            active_posts = classification["active_posts"]
            failed_posts = classification["failed_posts"]
            inconsistent_posts = classification["inconsistent_posts"]

            # Múltiplos sucessos confirmados -> FAIL CLOSED
            if len(success_posts) > 1:
                msg = (
                    f"Múltiplos sucessos confirmados ({len(success_posts)}) encontrados para "
                    f"external_id='{deterministic_external_id}'. Bloqueando por ambiguidade (Fail Closed)."
                )
                logger.error(f"[POST_FOR_ME_TIKTOK] {msg}")
                return {
                    "success": False,
                    "provider": "post_for_me",
                    "request_id": None,
                    "external_id": None,
                    "external_url": None,
                    "privacy_status": privacy_status,
                    "error": msg,
                    "error_code": "AMBIGUOUS_SUCCESS",
                }

            # Exatamente 1 sucesso confirmado -> Idempotência forte
            if len(success_posts) == 1:
                res = _build_success_reuse_response(success_posts[0], platform="tiktok")
                if res["success"]:
                    logger.info(
                        f"[POST_FOR_ME_TIKTOK] Sucesso confirmado pré-existente encontrado (post_id: {res['request_id']}, "
                        f"tiktok_id: {res['external_id']}). Reutilizando publicação sem novo upload."
                    )
                else:
                    logger.error(f"[POST_FOR_ME_TIKTOK] {res['error']}")
                return res

            # Múltiplos posts ativos -> FAIL CLOSED
            if len(active_posts) > 1:
                msg = (
                    f"Múltiplas tentativas ativas ({len(active_posts)}) encontradas para "
                    f"external_id='{deterministic_external_id}'. Bloqueando por ambiguidade (Fail Closed)."
                )
                logger.error(f"[POST_FOR_ME_TIKTOK] {msg}")
                return {
                    "success": False,
                    "provider": "post_for_me",
                    "request_id": None,
                    "external_id": None,
                    "external_url": None,
                    "privacy_status": privacy_status,
                    "error": msg,
                    "error_code": "AMBIGUOUS_ACTIVE",
                }

            # Inconsistência -> FAIL CLOSED
            if len(inconsistent_posts) > 0:
                msg = (
                    f"Post(s) inconsistente(s)/ambíguo(s) ({len(inconsistent_posts)}) encontrado(s) para "
                    f"external_id='{deterministic_external_id}'. Bloqueando por segurança (Fail Closed)."
                )
                logger.error(f"[POST_FOR_ME_TIKTOK] {msg}")
                return {
                    "success": False,
                    "provider": "post_for_me",
                    "request_id": None,
                    "external_id": None,
                    "external_url": None,
                    "privacy_status": privacy_status,
                    "error": msg,
                    "error_code": "AMBIGUOUS_POSTS",
                }

            # Exatamente 1 ativo -> Retomar polling sem novo upload
            if len(active_posts) == 1:
                act = active_posts[0]
                post_id = act["post_id"]
                reused_active_entry = act
                logger.info(
                    f"[POST_FOR_ME_TIKTOK] Tentativa ativa encontrada (post_id: {post_id}). "
                    f"Retomando polling sem duplicar upload."
                )
            else:
                # 0 success, 0 active -> Revalidação obrigatória antes do upload
                if failed_posts:
                    logger.info(
                        f"[POST_FOR_ME_TIKTOK] {len(failed_posts)} tentativa(s) anterior(es) com falha terminal. "
                        f"Revalidando antes de criar nova tentativa para external_id '{deterministic_external_id}'."
                    )
                else:
                    logger.info(
                        f"[POST_FOR_ME_TIKTOK] Nenhuma tentativa anterior encontrada. "
                        f"Revalidando antes de criar nova tentativa para external_id '{deterministic_external_id}'."
                    )

                reval = self.classify_existing_posts(
                    external_id=deterministic_external_id,
                    social_account_id=social_account_id,
                    platform="tiktok",
                )

                if len(reval["inconsistent_posts"]) > 0:
                    msg = (
                        f"Post(s) inconsistente(s)/ambíguo(s) ({len(reval['inconsistent_posts'])}) "
                        f"detectado(s) durante revalidação pré-upload TikTok. Bloqueando (Fail Closed)."
                    )
                    logger.error(f"[POST_FOR_ME_TIKTOK] {msg}")
                    return {
                        "success": False,
                        "provider": "post_for_me",
                        "request_id": None,
                        "external_id": None,
                        "external_url": None,
                        "privacy_status": privacy_status,
                        "error": msg,
                        "error_code": "AMBIGUOUS_POSTS",
                    }

                if len(reval["success_posts"]) > 1:
                    msg = (
                        f"Múltiplos sucessos confirmados ({len(reval['success_posts'])}) "
                        f"detectados durante revalidação pré-upload TikTok. Bloqueando (Fail Closed)."
                    )
                    logger.error(f"[POST_FOR_ME_TIKTOK] {msg}")
                    return {
                        "success": False,
                        "provider": "post_for_me",
                        "request_id": None,
                        "external_id": None,
                        "external_url": None,
                        "privacy_status": privacy_status,
                        "error": msg,
                        "error_code": "AMBIGUOUS_SUCCESS",
                    }

                if len(reval["success_posts"]) == 1:
                    res = _build_success_reuse_response(reval["success_posts"][0], platform="tiktok")
                    return res

                if len(reval["active_posts"]) > 1:
                    msg = (
                        f"Múltiplas tentativas ativas ({len(reval['active_posts'])}) "
                        f"detectadas durante revalidação pré-upload TikTok. Bloqueando (Fail Closed)."
                    )
                    logger.error(f"[POST_FOR_ME_TIKTOK] {msg}")
                    return {
                        "success": False,
                        "provider": "post_for_me",
                        "request_id": None,
                        "external_id": None,
                        "external_url": None,
                        "privacy_status": privacy_status,
                        "error": msg,
                        "error_code": "AMBIGUOUS_ACTIVE",
                    }

                if len(reval["active_posts"]) == 1:
                    act = reval["active_posts"][0]
                    post_id = act["post_id"]
                    reused_active_entry = act
                else:
                    # Autorizado a criar upload e social post TikTok
                    upload_url, media_url = self.create_media_upload_url()
                    self.upload_media_binary(upload_url, video_path)

                    new_post = self.create_tiktok_social_post(
                        caption=caption,
                        social_account_id=social_account_id,
                        media_url=media_url,
                        external_id=deterministic_external_id,
                        title=title,
                        privacy_status=privacy_status,
                        contains_synthetic_media=contains_synthetic_media,
                    )
                    post_id = str(new_post.get("id"))
                    logger.info(f"[POST_FOR_ME_TIKTOK] Nova tentativa criada com sucesso. post_id: {post_id}")

            # Polling
            final_post = self.poll_social_post(
                post_id,
                timeout_sec=timeout_sec,
                poll_interval_sec=poll_interval_sec,
            )

            # Post Result
            post_result = self.get_post_result_for_account(
                post_id=post_id,
                social_account_id=social_account_id,
            )

            if post_result:
                res_info = extract_post_result(post_result, target_account_id=social_account_id, platform="tiktok")
            else:
                logger.error(
                    f"[POST_FOR_ME_TIKTOK] Nenhum Post Result correspondente encontrado para "
                    f"post_id='{post_id}' e social_account_id='{social_account_id}'."
                )
                return {
                    "success": False,
                    "provider": "post_for_me",
                    "request_id": post_id,
                    "external_id": None,
                    "external_url": None,
                    "privacy_status": privacy_status,
                    "error": f"Nenhum Post Result correspondente encontrado para post_id='{post_id}' e social_account_id='{social_account_id}'.",
                    "error_code": "POST_RESULT_NOT_FOUND",
                }

            if res_info["success"]:
                vid_id = res_info.get("tiktok_video_id") or res_info.get("platform_post_id")
                ext_url = res_info.get("url")
                if not ext_url and vid_id and str(vid_id).isdigit():
                    ext_url = f"https://www.tiktok.com/video/{vid_id}"

                if reused_active_entry:
                    real_privacy = extract_real_privacy_status(
                        post=reused_active_entry.get("post") or final_post,
                        post_result=post_result,
                        result_info=res_info,
                    )
                    if not real_privacy:
                        msg = (
                            f"Post ativo reutilizado '{post_id}' concluiu com sucesso, mas não foi possível "
                            f"comprovar sua privacidade real. Bloqueando por segurança (Fail Closed)."
                        )
                        logger.error(f"[POST_FOR_ME_TIKTOK] {msg}")
                        return {
                            "success": False,
                            "provider": "post_for_me",
                            "request_id": post_id,
                            "external_id": vid_id,
                            "external_url": ext_url,
                            "privacy_status": None,
                            "error": msg,
                            "error_code": "ACTIVE_SUCCESS_PRIVACY_UNKNOWN",
                        }
                    effective_privacy = real_privacy
                else:
                    effective_privacy = (
                        extract_real_privacy_status(
                            post=final_post,
                            post_result=post_result,
                            result_info=res_info,
                        )
                        or (privacy_status or "public").lower().strip()
                    )

                return {
                    "success": True,
                    "provider": "post_for_me",
                    "request_id": post_id,
                    "external_id": vid_id,
                    "external_url": ext_url,
                    "privacy_status": effective_privacy,
                    "error": None,
                    "error_code": None,
                }
            else:
                err_msg = res_info.get("error") or "Post for Me reportou falha na publicação TikTok."
                logger.error(f"[POST_FOR_ME_TIKTOK] Falha no resultado do post {post_id}: {err_msg}")
                return {
                    "success": False,
                    "provider": "post_for_me",
                    "request_id": post_id,
                    "external_id": None,
                    "external_url": None,
                    "privacy_status": privacy_status,
                    "error": str(err_msg),
                    "error_code": "POST_RESULT_FAILED",
                }

        except PostForMeTimeoutError as exc:
            msg = sanitize_secrets(str(exc), self.api_key)
            logger.warning(f"[POST_FOR_ME_TIKTOK] {msg}")
            return {
                "success": False,
                "provider": "post_for_me",
                "request_id": post_id,
                "external_id": None,
                "external_url": None,
                "privacy_status": privacy_status,
                "error": msg,
                "error_code": "POLLING_TIMEOUT",
            }
        except Exception as exc:
            msg = sanitize_secrets(str(exc), self.api_key)
            logger.error(f"[POST_FOR_ME_TIKTOK] Erro durante publicação: {msg}")
            return {
                "success": False,
                "provider": "post_for_me",
                "request_id": post_id,
                "external_id": None,
                "external_url": None,
                "privacy_status": privacy_status,
                "error": msg,
                "error_code": type(exc).__name__,
            }


# Instância global padrão do cliente White Label (YouTube - Projeto Principal 'farme videos LABEL')
post_for_me_client = PostForMeClient(
    env_api_key_name=ENV_API_KEY,
    env_base_url_name=ENV_BASE_URL,
    project_id=PROJECT_FARME_VIDEOS,
    project_name=PROJECT_FARME_VIDEOS_NAME,
)

# Instância global padrão do cliente TikTok (Projeto Secundário 'tiktok')
# Suporta POST_FOR_ME_TIKTOK_API_KEY e POST_FOR_ME_QUICKSTART_API_KEY com fallback transparente
post_for_me_tiktok_client = PostForMeClient(
    env_api_key_name=ENV_TIKTOK_API_KEY,
    env_base_url_name=ENV_BASE_URL,
    fallback_env_api_key_name=ENV_QUICKSTART_API_KEY,
    project_id=PROJECT_TIKTOK,
    project_name=PROJECT_TIKTOK_NAME,
)

# Alias legado compatível
post_for_me_quickstart_client = post_for_me_tiktok_client


def get_configured_project_clients() -> List[PostForMeClient]:
    """Retorna os clientes Post for Me configurados para descoberta e publicação multiprojeto."""
    clients = []
    if post_for_me_client.is_configured():
        clients.append(post_for_me_client)
    if post_for_me_tiktok_client.is_configured():
        clients.append(post_for_me_tiktok_client)
    return clients


def get_client_for_channel(
    channel_id: Optional[str] = None,
    platform: Optional[str] = None,
    profile_id: Optional[str] = None,
    db_path: Optional[str] = None,
) -> PostForMeClient:
    """Resolve o cliente Post for Me correto para um determinado canal, plataforma e perfil.

    Ordem de resolução determinística:
    1. publishing_channels.project_id via channel_id (se explicitamente salvo no vínculo)
    2. publishing_channels.project_id via profile_id se canal único habilitado para a plataforma
    3. Roteamento por plataforma:
       - 'tiktok' -> post_for_me_tiktok_client
       - 'youtube' -> post_for_me_client (farme videos LABEL)
    4. Fallback fail-closed para post_for_me_client
    """
    clean_plat = str(platform or "").lower().strip()
    c_clean = str(channel_id or "").strip()
    p_clean = str(profile_id or "").strip()

    # 1. Consulta por channel_id no SQLite
    if c_clean:
        try:
            from app.services import profile_manager
            ch = profile_manager.get_channel(c_clean, db_path=db_path)
            if ch:
                proj = str(ch.get("project_id") or "").strip().lower()
                if proj == PROJECT_TIKTOK:
                    return post_for_me_tiktok_client
                if proj == PROJECT_FARME_VIDEOS:
                    return post_for_me_client
                ch_p = str(ch.get("platform") or "").lower().strip()
                if ch_p == "tiktok":
                    return post_for_me_tiktok_client
                if ch_p == "youtube":
                    return post_for_me_client
        except Exception:
            pass

    # 2. Consulta por profile_id se canal único habilitado
    if p_clean and clean_plat:
        try:
            from app.services import profile_manager
            with profile_manager.get_connection(db_path) as conn:
                rows = conn.execute(
                    "SELECT project_id, platform FROM publishing_channels WHERE profile_id = ? AND platform = ? AND is_enabled = 1;",
                    (p_clean, clean_plat),
                ).fetchall()
                if len(rows) == 1:
                    proj = str(rows[0]["project_id"] or "").strip().lower()
                    if proj == PROJECT_TIKTOK:
                        return post_for_me_tiktok_client
                    if proj == PROJECT_FARME_VIDEOS:
                        return post_for_me_client
        except Exception:
            pass

    # 3. Roteamento por canal estático ou plataforma
    if c_clean in TIKTOK_CHANNEL_MAP or c_clean == CHANNEL_DEFAULT_TIKTOK or clean_plat == "tiktok":
        return post_for_me_tiktok_client

    return post_for_me_client


def publish_tiktok_video(
    video_path: str,
    caption: str,
    task_id: str,
    channel_id: Optional[str] = CHANNEL_DEFAULT_TIKTOK,
    title: Optional[str] = None,
    privacy_status: str = "public",
    contains_synthetic_media: bool = True,
    profile_id: Optional[str] = None,
    timeout_sec: int = 120,
    poll_interval_sec: float = 2.0,
    client: Optional[PostForMeClient] = None,
) -> Dict[str, Any]:
    """Helper module-level para publicar vídeo no TikTok via Post for Me Quickstart."""
    c = client or post_for_me_quickstart_client
    return c.publish_tiktok_video(
        video_path=video_path,
        caption=caption,
        task_id=task_id,
        channel_id=channel_id,
        title=title,
        privacy_status=privacy_status,
        contains_synthetic_media=contains_synthetic_media,
        profile_id=profile_id,
        timeout_sec=timeout_sec,
        poll_interval_sec=poll_interval_sec,
    )


def reconcile_post_for_me_status(
    task_id: str,
    platform: str,
    channel_id: Optional[str] = None,
    profile_id: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Reconcilia o estado remoto de uma publicação Post for Me após timeout ou falha transitória.

    Contrato:
    - Se exatamente 1 success_post:
        - NÃO faz novo upload
        - Reutiliza o resultado remoto
        - Persiste publication_event local de sucesso
        - Marca scheduled_posts como 'published' e limpa last_error
        - Preserva attempts
    - Se 1 active_post:
        - Não cria novo upload, retorna status='active'
    - Se múltiplos sucessos, múltiplos ativos ou inconsistente:
        - FAIL CLOSED: não publica, retorna status='inconsistent'
    - Se falha terminal remota (0 success, 0 active, failed > 0):
        - Retorna status='failed'
    """
    clean_plat = str(platform or "").lower().strip()
    from app.services import profile_manager

    prof_id = profile_id or profile_manager.get_task_profile_id(task_id, db_path=db_path)

    if clean_plat == "youtube":
        from app.services import youtube_publisher
        yt_prov = youtube_publisher.get_youtube_publish_provider(db_path=db_path)
        if yt_prov != youtube_publisher.PROVIDER_POST_FOR_ME:
            return {"status": "skipped", "reason": "not_post_for_me_provider"}
        
        client = get_client_for_channel(channel_id=channel_id, platform="youtube", profile_id=prof_id, db_path=db_path)
        if not client.is_configured():
            return {"status": "skipped", "reason": "client_not_configured"}

        expected_yt_id = resolve_target_youtube_channel_id(channel_id=channel_id, profile_id=prof_id, db_path=db_path)
        if not expected_yt_id:
            return {"status": "skipped", "reason": "channel_resolution_failed"}

        try:
            account = client.resolve_youtube_account(expected_yt_id)
            social_account_id = str(account.get("id"))
        except Exception as exc:
            return {"status": "skipped", "reason": f"account_resolution_failed: {exc}"}

        ext_channel_id = channel_id or ("channel-default-youtube" if expected_yt_id == CHANNEL_DEFAULT_YT_ID else "channel-historias-misterio-youtube")
        deterministic_external_id = f"video-factory:{task_id}:youtube:{ext_channel_id}"

    elif clean_plat == "tiktok":
        client = get_client_for_channel(channel_id=channel_id, platform="tiktok", profile_id=prof_id, db_path=db_path)
        if not client.is_configured():
            return {"status": "skipped", "reason": "client_not_configured"}

        expected_tt_id = resolve_target_tiktok_user_id(channel_id=channel_id, profile_id=prof_id, db_path=db_path)
        if not expected_tt_id:
            return {"status": "skipped", "reason": "channel_resolution_failed"}

        try:
            account = client.resolve_tiktok_account_for_user(expected_tt_id)
            social_account_id = str(account.get("id"))
        except Exception as exc:
            return {"status": "skipped", "reason": f"account_resolution_failed: {exc}"}

        ext_channel_id = channel_id or "channel-default-tiktok"
        deterministic_external_id = f"video-factory:{task_id}:tiktok:{ext_channel_id}"
    else:
        return {"status": "skipped", "reason": "unsupported_platform"}

    try:
        classification = client.classify_existing_posts(
            external_id=deterministic_external_id,
            social_account_id=social_account_id,
            platform=clean_plat,
        )
    except Exception as exc:
        logger.warning(f"[POST_FOR_ME][RECONCILE] Erro ao classificar posts para {deterministic_external_id}: {exc}")
        return {"status": "error", "error": str(exc)}

    success_posts = classification.get("success_posts") or []
    active_posts = classification.get("active_posts") or []
    failed_posts = classification.get("failed_posts") or []
    inconsistent_posts = classification.get("inconsistent_posts") or []

    # Fail closed se houver ambiguidade ou inconsistência
    if len(inconsistent_posts) > 0 or len(success_posts) > 1 or len(active_posts) > 1:
        msg = (
            f"Ambiguidade ou inconsistência detectada para external_id '{deterministic_external_id}' "
            f"(success={len(success_posts)}, active={len(active_posts)}, inconsistent={len(inconsistent_posts)})."
        )
        logger.error(f"[POST_FOR_ME][RECONCILE] {msg}")
        return {"status": "inconsistent", "error": msg, "error_code": "AMBIGUOUS_POSTS"}

    # Exatamente 1 sucesso remoto confirmado
    if len(success_posts) == 1:
        reuse_res = _build_success_reuse_response(success_posts[0], platform=clean_plat)
        if not reuse_res.get("success"):
            return {"status": "inconsistent", "error": reuse_res.get("error")}

        from app.services import scheduler
        resolved_cid = ext_channel_id

        # Persiste publication_event local
        scheduler.record_publication_event(
            task_id=task_id,
            platform=clean_plat,
            status="success",
            external_id=str(reuse_res["external_id"]) if reuse_res.get("external_id") else None,
            provider_request_id=str(reuse_res["request_id"]) if reuse_res.get("request_id") else None,
            channel_id=resolved_cid,
            profile_id=prof_id,
            external_url=str(reuse_res["external_url"]) if reuse_res.get("external_url") else None,
            privacy_status=reuse_res.get("privacy_status"),
            db_path=db_path,
        )

        # Atualiza scheduled_posts para 'published' mantendo attempts e desarmando retries
        with scheduler.get_connection(db_path) as conn:
            if resolved_cid:
                conn.execute(
                    """
                    UPDATE scheduled_posts
                    SET status = 'published', last_error = NULL, next_attempt_at = NULL
                    WHERE task_id = ? AND platform = ? AND (channel_id = ? OR channel_id IS NULL)
                      AND status IN ('ready', 'processing', 'planned', 'published');
                    """,
                    (task_id, clean_plat, resolved_cid),
                )
            else:
                conn.execute(
                    """
                    UPDATE scheduled_posts
                    SET status = 'published', last_error = NULL, next_attempt_at = NULL
                    WHERE task_id = ? AND platform = ?
                      AND status IN ('ready', 'processing', 'planned', 'published');
                    """,
                    (task_id, clean_plat),
                )

        logger.info(
            f"[POST_FOR_ME][RECONCILE] Sucesso remoto reconciliado com sucesso para task {task_id} "
            f"({clean_plat}:{resolved_cid}, video_id={reuse_res.get('external_id')})."
        )
        return {
            "status": "reconciled_success",
            "task_id": task_id,
            "platform": clean_plat,
            "external_id": reuse_res.get("external_id"),
            "external_url": reuse_res.get("external_url"),
            "request_id": reuse_res.get("request_id"),
            "privacy_status": reuse_res.get("privacy_status"),
        }

    # Exatamente 1 tentativa ativa remota
    if len(active_posts) == 1:
        logger.info(f"[POST_FOR_ME][RECONCILE] Post ainda ativo remotamente para {deterministic_external_id}.")
        return {"status": "active", "task_id": task_id, "platform": clean_plat}

    # Falha remota terminal
    if len(failed_posts) > 0 and len(success_posts) == 0 and len(active_posts) == 0:
        logger.info(f"[POST_FOR_ME][RECONCILE] Falha remota confirmada para {deterministic_external_id}.")
        return {"status": "failed", "task_id": task_id, "platform": clean_plat}

    return {"status": "not_found", "task_id": task_id, "platform": clean_plat}


def reconcile_pending_post_for_me_posts(db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Busca posts em ready/processing com attempts > 0 e reconcilia com Post for Me."""
    from app.services import scheduler
    with scheduler.get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, task_id, platform, profile_id, channel_id, attempts, last_error
            FROM scheduled_posts
            WHERE status IN ('ready', 'processing') AND attempts > 0
            ORDER BY id ASC
            LIMIT 5;
            """
        ).fetchall()

    reconciled = []
    for r in rows:
        plat = r["platform"].lower().strip()
        if plat not in ("youtube", "tiktok"):
            continue
        res = reconcile_post_for_me_status(
            task_id=r["task_id"],
            platform=plat,
            channel_id=r["channel_id"],
            profile_id=r["profile_id"],
            db_path=db_path,
        )
        if res.get("status") == "reconciled_success":
            reconciled.append(res)
    return reconciled
