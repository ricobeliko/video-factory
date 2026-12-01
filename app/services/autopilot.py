import re
import string
from datetime import datetime
from typing import Any, Dict, List, Optional
import unicodedata
from loguru import logger

from app.models import const
from app.services import llm

MIN_IDEAS_COUNT = 1
MAX_IDEAS_COUNT = 30
DEFAULT_IDEAS_COUNT = 15

DEFAULT_TIKTOK_TARGET = 15
MAX_TIKTOK_TARGET = 15
DEFAULT_YOUTUBE_TARGET = 10
MAX_YOUTUBE_TARGET = 10
DEFAULT_DESIRED_STOCK = 30

_NORMALIZE_PUNCT_RE = re.compile(r"[" + re.escape(string.punctuation) + r"".join(re.escape(p) for p in const.PUNCTUATIONS) + r"]")


def normalize_topic(text: str) -> str:
    """Normaliza um tema para comparação e deduplicação barata.
    
    Regras:
    - trim
    - lowercase
    - remover acentos (NFKD)
    - remover pontuação básica (incluindo pontuações do app.models.const)
    - remover espaços múltiplos
    """
    if not text:
        return ""
    cleaned = text.strip().lower()
    cleaned = "".join(
        c for c in unicodedata.normalize("NFKD", cleaned)
        if not unicodedata.combining(c)
    )
    cleaned = _NORMALIZE_PUNCT_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def deduplicate_ideas(ideas: List[str]) -> List[str]:
    """Remove duplicatas exatas normalizadas e linhas vazias, preservando ordem original."""
    seen = set()
    result = []
    for idea in ideas:
        cleaned = (idea or "").strip()
        if not cleaned:
            continue
        normalized = normalize_topic(cleaned)
        if not normalized:
            continue
        if normalized not in seen:
            seen.add(normalized)
            result.append(cleaned)
    return result


def _clean_idea_line(line: str) -> str:
    """Remove numerações, marcadores e aspas do início/fim de cada linha de ideia."""
    line = line.strip()
    # Remove marcação tipo 1., 1 -, - , *, •
    line = re.sub(r"^(\d+[\.\-\)]\s*|[\*\-•\>]\s*)", "", line).strip()
    # Remove aspas externas se houver
    if (line.startswith('"') and line.endswith('"')) or (line.startswith("'") and line.endswith("'")):
        line = line[1:-1].strip()
    return line


def build_ideas_prompt(
    niche: str,
    count: int,
    language: str = "",
    topic_brief: Optional[str] = None,
    web_search: bool = False,
    short_growth_mode: bool = False,
    target_duration_seconds: Optional[int] = None,
    outliers_file: Optional[str] = None,
    profile_slug: Optional[str] = None,
    profile_id: Optional[str] = None,
) -> str:
    """Constrói o prompt curto para geração de ideias em uma única chamada ao LLM."""
    count = max(MIN_IDEAS_COUNT, min(MAX_IDEAS_COUNT, int(count)))
    normalized_lang = (language or "").strip().lower().replace("_", "-")
    is_pt = normalized_lang in {
        "pt",
        "pt-br",
        "português",
        "portugues",
        "português (brasil)",
        "portugues (brasil)",
        "portuguese (brazil)",
    }

    brief_clause = ""
    if topic_brief and str(topic_brief).strip():
        brief_clean = str(topic_brief).strip()
        brief_clause = f'\n\nDiretriz editorial e foco temático obrigatório: "{brief_clean}". Todos os temas gerados DEVEM se ater estritamente a este foco editorial.'

    if is_pt:
        prompt = f"""Você é um especialista em criação de conteúdo viral para vídeos curtos (Shorts, TikTok, Reels).

Gere exatamente {count} ideias de temas para vídeos no nicho: "{niche}".{brief_clause}

Regras obrigatórias:
1. Gere APENAS temas/títulos conceituais, NÃO gere roteiros.
2. Cada tema deve ser compreensível em 3 segundos e despertar alta curiosidade.
3. Evite clickbait enganoso ou falso.
4. Varie as estruturas dos temas para não repetir o mesmo formato em todos. Use formatos como:
   - "Você sabia..."
   - "Por que..."
   - "O que aconteceria se..."
   - "3 fatos sobre..."
   - "A verdade sobre..."
   - pergunta direta
   - comparação surpreendente
   - mito vs realidade
5. Escreva em português do Brasil (pt-BR), natural e direto.
6. Responda APENAS com a lista numerada de 1 a {count}, uma ideia por linha, sem introdução, sem explicações e sem comentários adicionais.
""".strip()
        if web_search:
            today_iso = datetime.now().date().isoformat()
            prompt += (
                f"\n\nPesquisa na Web ativa (Data de hoje: {today_iso}):\n"
                "- Priorize ideias sobre notícias e fatos recentes verificáveis relacionados ao nicho e à diretriz editorial.\n"
                "- Regra factual: use somente fatos encontrados na pesquisa; se algo não estiver confirmado por fonte, diga 'segundo relatos' ou omita; nunca apresente rumor como fato confirmado; nunca invente datas, números, nomes ou imagens."
            )
        if short_growth_mode:
            from app.services import short_growth
            outliers_data = short_growth.load_channel_outliers(
                outliers_file=outliers_file,
                profile_slug=profile_slug,
                profile_id=profile_id,
            )
            prompt += "\n\n" + short_growth.build_ideas_growth_instructions(
                outliers_data=outliers_data,
                target_duration_seconds=target_duration_seconds,
            )
        return prompt

    prompt = f"""You are an expert short-form viral content creator (Shorts, TikTok, Reels).

Generate exactly {count} video topic ideas for the niche: "{niche}".{brief_clause}

Mandatory rules:
1. Generate ONLY topic titles/themes, DO NOT generate scripts.
2. Each topic must be instantly understandable and trigger curiosity.
3. Avoid misleading clickbait.
4. Vary topic structures across the list. Use formats like:
   - "Did you know..."
   - "Why..."
   - "What would happen if..."
   - "3 facts about..."
   - "The truth about..."
   - direct questions
   - surprising comparisons
   - myth vs reality
5. Write in the requested language: {language or "English"}.
6. Output ONLY the numbered list from 1 to {count}, one idea per line, with no introductory or concluding text.
""".strip()
    if web_search:
        today_iso = datetime.now().date().isoformat()
        prompt += (
            f"\n\nWeb Search active (Today's date: {today_iso}):\n"
            "- Prioritize topic ideas about recent, verifiable news and facts related to the niche and editorial brief.\n"
            "- Factual rule: use somente fatos encontrados na pesquisa; se algo não estiver confirmado por fonte, diga 'segundo relatos' ou omita; nunca apresente rumor como fato confirmado; nunca invente datas, números, nomes ou imagens."
        )
    return prompt


def generate_ideas(
    niche: str,
    count: int = DEFAULT_IDEAS_COUNT,
    language: str = "pt-BR",
    app_config: Optional[Any] = None,
    topic_brief: Optional[str] = None,
    web_search: bool = False,
    short_growth_mode: bool = False,
    target_duration_seconds: Optional[int] = None,
    outliers_file: Optional[str] = None,
    profile_slug: Optional[str] = None,
    profile_id: Optional[str] = None,
) -> List[str]:
    """Gera ideias de temas usando o LLM configurado, deduplica e retorna a lista."""
    niche = (niche or "").strip()
    if not niche:
        return []

    count = max(MIN_IDEAS_COUNT, min(MAX_IDEAS_COUNT, int(count)))
    prompt = build_ideas_prompt(
        niche=niche,
        count=count,
        language=language,
        topic_brief=topic_brief,
        web_search=bool(web_search),
        short_growth_mode=bool(short_growth_mode),
        target_duration_seconds=target_duration_seconds,
        outliers_file=outliers_file,
        profile_slug=profile_slug,
        profile_id=profile_id,
    )

    logger.info(
        f"[Autopilot] Generating {count} ideas for niche='{niche}', lang='{language}', "
        f"web_search={bool(web_search)}, short_growth_mode={bool(short_growth_mode)}"
    )
    try:
        gen_kwargs: Dict[str, Any] = {"prompt": prompt, "app_config": app_config}
        if web_search:
            gen_kwargs["web_search"] = True
            gen_kwargs["web_search_stage"] = "ideias"
        response = llm._generate_response(**gen_kwargs)
    except llm.WebResearchUnavailableError:
        raise
    except Exception as exc:
        logger.error(f"[Autopilot] LLM idea generation failed: {exc}")
        raise exc

    if not response:
        logger.warning("[Autopilot] LLM returned empty response for ideas generation")
        return []

    if response.strip().startswith("Error: "):
        logger.error(f"[Autopilot] LLM idea generation returned error: {response}")
        raise RuntimeError(response)

    raw_lines = response.strip().splitlines()
    parsed_ideas = []
    for line in raw_lines:
        cleaned = _clean_idea_line(line)
        if cleaned and short_growth_mode:
            from app.services import short_growth
            cleaned = short_growth.sanitize_growth_title(cleaned, max_chars=60)
        if cleaned:
            parsed_ideas.append(cleaned)

    unique_ideas = deduplicate_ideas(parsed_ideas)
    return unique_ideas[:count]


def calculate_stock(tasks: List[Dict[str, Any]], desired_stock: int = DEFAULT_DESIRED_STOCK) -> Dict[str, Any]:
    """Calcula o estoque de vídeos a partir do histórico/TaskManager existente.
    
    Separa:
    - prontos: tarefas concluídas e com vídeo que NÃO foram publicadas (cross_post_state != 'complete')
    - processando: tarefas em processamento (TASK_STATE_PROCESSING)
    - pendentes: tarefas na fila (TASK_STATE_PENDING)
    
    Estoque atual: prontos + processando + pendentes
    Déficit: max(0, estoque_desejado - estoque_atual)
    """
    ready_count = 0
    processing_count = 0
    pending_count = 0

    for task in tasks:
        state = task.get("state")
        cross_post_state = task.get("cross_post_state")
        has_video = bool(task.get("video_file"))

        # Publicados são excluídos do estoque pronto
        if cross_post_state == const.CROSS_POST_STATE_COMPLETE:
            continue

        if state == const.TASK_STATE_COMPLETE or (has_video and state != const.TASK_STATE_FAILED and state != const.TASK_STATE_PROCESSING):
            ready_count += 1
        elif state == const.TASK_STATE_PROCESSING:
            processing_count += 1
        elif state == const.TASK_STATE_PENDING:
            pending_count += 1

    total = ready_count + processing_count + pending_count
    deficit = max(0, desired_stock - total)
    is_sufficient = total >= desired_stock

    return {
        "desired": desired_stock,
        "ready": ready_count,
        "processing": processing_count,
        "pending": pending_count,
        "total": total,
        "deficit": deficit,
        "is_sufficient": is_sufficient,
    }


def plan_distribution(
    selected_count: int,
    tiktok_active: bool = True,
    tiktok_target: int = DEFAULT_TIKTOK_TARGET,
    youtube_active: bool = True,
    youtube_target: int = DEFAULT_YOUTUBE_TARGET,
) -> List[List[str]]:
    """Planeja as plataformas de destino para cada vídeo selecionado.
    
    Regras:
    - Se TikTok + YouTube ativos:
      1 a 10 (até meta YouTube): ["tiktok", "youtube"]
      11 a 15 (até meta TikTok): ["tiktok"]
    - Se só TikTok: todos ["tiktok"] até meta TikTok
    - Se só YouTube: todos ["youtube"] até meta YouTube
    - Se quantidade < metas: distribui apenas o necessário
    
    O planejamento NÃO publica nada, apenas retorna a lista de plataformas por vídeo.
    """
    if selected_count <= 0:
        return []

    # Limitar metas às cotas permitidas nesta fase
    effective_tiktok_target = min(MAX_TIKTOK_TARGET, max(0, int(tiktok_target))) if tiktok_active else 0
    effective_youtube_target = min(MAX_YOUTUBE_TARGET, max(0, int(youtube_target))) if youtube_active else 0

    plan: List[List[str]] = []
    assigned_tiktok = 0
    assigned_youtube = 0

    for _ in range(selected_count):
        item_platforms: List[str] = []
        if assigned_tiktok < effective_tiktok_target:
            item_platforms.append("tiktok")
            assigned_tiktok += 1

        if assigned_youtube < effective_youtube_target:
            item_platforms.append("youtube")
            assigned_youtube += 1

        plan.append(item_platforms)

    return plan


def assign_batch_narrative_structures(
    selected_count: int,
    recent_structures: Optional[List[str]] = None,
    performance_context: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """Distribui estruturas narrativas entre os itens do lote de forma variada.

    Garante que itens consecutivos nunca usem a mesma estrutura e evita repetir
    a última estrutura registrada no histórico.
    Se performance_context for fornecido, utiliza como sinal adicional leve para
    priorizar estruturas com melhor histórico, preservando a variedade e
    a regra de não-repetição consecutiva.
    """
    if selected_count <= 0:
        return []

    from app.services import safety_gate

    assigned: List[str] = []
    current_history = list(recent_structures or [])

    preferred_order = list(const.NARRATIVE_STRUCTURES)
    if performance_context and isinstance(performance_context, dict):
        struct_data = performance_context.get("structures", {})
        if struct_data:
            def _score(s: str) -> float:
                return float(struct_data.get(s, {}).get("relative_diff", 0.0))
            preferred_order = sorted(const.NARRATIVE_STRUCTURES, key=_score, reverse=True)

    for i in range(selected_count):
        last_struct = current_history[0] if current_history else None

        if performance_context and preferred_order:
            candidate = preferred_order[i % len(preferred_order)]
            if candidate == last_struct:
                candidate = preferred_order[(i + 1) % len(preferred_order)]
            struct = candidate
        else:
            struct = safety_gate.get_next_narrative_structure(
                recent_structures=current_history,
                current_index=i,
            )
        assigned.append(struct)
        current_history = [struct] + current_history[:5]

    return assigned


def evaluate_idea_quality(
    topic: str,
    niche: Optional[str] = None,
    preset: Optional[str] = None,
    narrative_structure: Optional[str] = None,
    trend_data: Optional[Dict[str, Any]] = None,
    persist: bool = False,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Avalia o potencial de qualidade de uma ideia de tema do Autopilot."""
    from app.services import quality_score

    t_id = None
    t_score = None
    opp_score = None
    rel_score = None
    src_conf = None
    source = None
    source_count = 1
    verification = None

    if trend_data:
        t_id = trend_data.get("trend_id")
        t_score = trend_data.get("trend_score")
        opp_score = trend_data.get("opportunity_score")
        rel_score = trend_data.get("relevance_score")
        src_conf = trend_data.get("source_confidence")
        source = trend_data.get("source")
        source_count = trend_data.get("source_count") or 1
        verification = trend_data.get("verification")

    return quality_score.evaluate_quality(
        topic=topic,
        niche=niche,
        preset=preset,
        narrative_structure=narrative_structure,
        trend_id=t_id,
        trend_score=t_score,
        opportunity_score=opp_score,
        relevance_score=rel_score,
        source_confidence=src_conf,
        source=source,
        source_count=source_count,
        verification=verification,
        persist=persist,
        db_path=db_path,
    )


def evaluate_idea_strategy(
    topic: str,
    niche: Optional[str] = None,
    preset: Optional[str] = None,
    trend_data: Optional[Dict[str, Any]] = None,
    quality_data: Optional[Dict[str, Any]] = None,
    recent_history: Optional[List[Dict[str, Any]]] = None,
    last_used_structure: Optional[str] = None,
    task_id: Optional[str] = None,
    persist: bool = False,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Avalia estrategicamente uma ideia combinando sinais de qualidade, tendência, analytics e diversidade."""
    from app.services import content_strategy

    return content_strategy.evaluate_strategy(
        topic=topic,
        niche=niche,
        preset=preset,
        trend_data=trend_data,
        quality_data=quality_data,
        recent_history=recent_history,
        last_used_structure=last_used_structure,
        task_id=task_id,
        persist=persist,
        db_path=db_path,
    )


def build_strategy_batch(
    evaluated_ideas: List[Dict[str, Any]],
    target_count: int = 10,
    has_sufficient_history: bool = False,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Organiza lote diversificado de ideias com base em estratégia de mix."""
    from app.services import content_strategy

    return content_strategy.build_strategy_batch(
        evaluated_ideas=evaluated_ideas,
        target_count=target_count,
        has_sufficient_history=has_sufficient_history,
        db_path=db_path,
    )
