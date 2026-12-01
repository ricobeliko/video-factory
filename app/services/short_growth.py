"""Motor de Crescimento Orgânico para YouTube Shorts (Etapa 3).

Fonte única para:
1. Carregamento seguro de bancos de outliers por canal (`docs/growth/outliers_*.json`).
2. Diretrizes de Shorts curtos (padrão 32-48s, ~85-125 palavras, teto duro 52s) e
   blindagem de monetização YouTube (YPP — conteúdo 100% original e factual).
3. Bloqueio e sanitização determinística de clichês de título desgastados.
4. Derivação determinística do texto do Frame-Capa (0,0s-1,6s, 2 a 4 palavras gigantes).

Garantia de isolamento:
- Todos os recursos são estritamente OPT-IN via `EditorialSettings.short_growth_mode=True`
  (ou `VideoParams.short_growth_mode=True` / `hook_cover_text`).
- Canais com `short_growth_mode=False` (default) não sofrem nenhuma alteração.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
GROWTH_DIR = PROJECT_ROOT / "docs" / "growth"

DEFAULT_SHORT_TARGET_DURATION_SECONDS = 40
MIN_TARGET_DURATION_SECONDS = 20
MAX_TARGET_DURATION_SECONDS = 120
DEFAULT_HOOK_COVER_DURATION_SECONDS = 1.6

# Clichês desgastados proibidos em títulos do motor de crescimento
BLOCKED_TITLE_CLICHES: Tuple[str, ...] = (
    "A verdade revelada!",
    "A verdade vai te chocar!",
    "A verdade que ninguém te conta!",
    "A verdade chocante!",
    "A verdade científica!",
    "Você não vai acreditar!",
)

_BLOCKED_CLICHE_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"[\s\-–—:|]*a\s+verdade\s+revelada[!?.…]*", re.IGNORECASE),
    re.compile(r"[\s\-–—:|]*a\s+verdade\s+vai\s+te\s+chocar[!?.…]*", re.IGNORECASE),
    re.compile(r"[\s\-–—:|]*a\s+verdade\s+que\s+ningu[eé]m\s+te\s+conta[!?.…]*", re.IGNORECASE),
    re.compile(r"[\s\-–—:|]*a\s+verdade\s+chocante(\s+sobre)?[!?.…]*", re.IGNORECASE),
    re.compile(r"[\s\-–—:|]*a\s+verdade\s+cient[ií]fica[!?.…]*", re.IGNORECASE),
    re.compile(r"[\s\-–—:|]*voc[eê]\s+n[aã]o\s+vai\s+acreditar[!?.…]*", re.IGNORECASE),
    re.compile(r"[\s\-–—:|]*\bep\.?\s*\d+\b", re.IGNORECASE),
)

# Stopwords PT-BR/EN removidas ao compactar um título em manchete de 2 a 4 palavras
_STOPWORDS = {
    "a", "as", "o", "os", "um", "uma", "uns", "umas",
    "de", "da", "do", "das", "dos", "em", "na", "no", "nas", "nos",
    "para", "pra", "por", "pelo", "pela", "com", "sem", "sobre",
    "que", "qual", "quais", "como", "quando", "onde", "porque", "porquê",
    "e", "ou", "se", "é", "são", "ser", "vai", "vão", "você", "voce", "seu", "sua", "seus", "suas",
    "ele", "ela", "eles", "elas", "isso", "esse", "essa", "este", "esta",
    "todo", "toda", "todos", "todas", "muito", "mais", "menos", "meio", "vez", "toda",
    "the", "of", "in", "on", "to", "for", "with", "why", "how", "what", "if", "you", "your",
}

_SLUG_OUTLIERS_ALIASES: Dict[str, str] = {
    "default": "outliers_dose_diaria_internet.json",
    "dose-diaria-de-internet": "outliers_dose_diaria_internet.json",
    "dose_diaria_de_internet": "outliers_dose_diaria_internet.json",
    "dose-diaria-internet": "outliers_dose_diaria_internet.json",
    "dose_diaria_internet": "outliers_dose_diaria_internet.json",
}


def normalize_target_duration(target_duration_seconds: Optional[int]) -> int:
    """Normaliza a duração-alvo em segundos para a faixa segura [20, 120]."""
    if target_duration_seconds is None:
        return DEFAULT_SHORT_TARGET_DURATION_SECONDS
    try:
        val = int(target_duration_seconds)
    except (TypeError, ValueError):
        return DEFAULT_SHORT_TARGET_DURATION_SECONDS
    return max(MIN_TARGET_DURATION_SECONDS, min(MAX_TARGET_DURATION_SECONDS, val))


def compute_duration_and_word_bounds(
    target_duration_seconds: Optional[int] = None,
) -> Dict[str, int]:
    """Calcula janela de duração e faixa de palavras (pt-BR ~2,5-2,7 palavras/s)."""
    target = normalize_target_duration(target_duration_seconds)
    min_sec = max(15, target - 8)
    max_sec = min(MAX_TARGET_DURATION_SECONDS, target + 8)
    hard_cap_sec = min(MAX_TARGET_DURATION_SECONDS + 5, max_sec + 4)

    # Para o alvo padrão de 40s (32-48s), resulta em ~85-125 palavras
    min_words = max(45, int(round(target * 2.125)))
    max_words = max(min_words + 20, int(round(target * 3.125)))
    return {
        "target_seconds": target,
        "min_seconds": min_sec,
        "max_seconds": max_sec,
        "hard_cap_seconds": hard_cap_sec,
        "min_words": min_words,
        "max_words": max_words,
    }


def resolve_outliers_path(
    outliers_file: Optional[str] = None,
    profile_slug: Optional[str] = None,
    profile_id: Optional[str] = None,
) -> Optional[Path]:
    """Resolve com segurança o arquivo JSON de outliers do canal dentro do repositório."""
    if outliers_file and str(outliers_file).strip():
        raw = Path(str(outliers_file).strip())
        cand = raw if raw.is_absolute() else (PROJECT_ROOT / raw)
        try:
            resolved = cand.resolve()
            resolved.relative_to(PROJECT_ROOT.resolve())
        except Exception:
            logger.warning(f"[SHORT_GROWTH] Caminho de outliers fora do projeto ignorado: {outliers_file}")
            return None
        return resolved if resolved.is_file() else None

    for key in (profile_slug, profile_id):
        clean = str(key or "").strip().lower()
        if not clean:
            continue
        alias_name = _SLUG_OUTLIERS_ALIASES.get(clean)
        if alias_name:
            cand = GROWTH_DIR / alias_name
            if cand.is_file():
                return cand
        norm = re.sub(r"[^a-z0-9]+", "_", clean).strip("_")
        if norm:
            cand = GROWTH_DIR / f"outliers_{norm}.json"
            if cand.is_file():
                return cand
            # Tenta também removendo "de_" (ex: dose_diaria_de_internet -> dose_diaria_internet)
            norm_no_de = norm.replace("_de_", "_")
            cand2 = GROWTH_DIR / f"outliers_{norm_no_de}.json"
            if cand2.is_file():
                return cand2
    return None


def load_channel_outliers(
    outliers_file: Optional[str] = None,
    profile_slug: Optional[str] = None,
    profile_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Carrega o JSON de outliers do canal de forma fail-safe (retorna None se ausente/inválido)."""
    path = resolve_outliers_path(
        outliers_file=outliers_file,
        profile_slug=profile_slug,
        profile_id=profile_id,
    )
    if not path:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        return data
    except Exception as exc:
        logger.warning(f"[SHORT_GROWTH] Falha ao ler outliers '{path.name}': {exc}")
        return None


def _extract_blocked_cliches(outliers_data: Optional[Dict[str, Any]]) -> List[str]:
    seen = set()
    items: List[str] = []
    sources: List[str] = list(BLOCKED_TITLE_CLICHES)
    if isinstance(outliers_data, dict):
        extra = outliers_data.get("blockedTitleCliches")
        if isinstance(extra, list):
            sources.extend(str(x).strip() for x in extra if str(x).strip())
    for c in sources:
        k = c.lower().strip()
        if k and k not in seen:
            seen.add(k)
            items.append(c)
    return items


def _extract_top_outlier_examples(
    outliers_data: Optional[Dict[str, Any]],
    limit: int = 5,
) -> List[str]:
    if not isinstance(outliers_data, dict):
        return []
    raw_list = outliers_data.get("outliers")
    if not isinstance(raw_list, list):
        return []
    examples: List[str] = []
    for item in raw_list[:limit]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        views = str(item.get("viewsDisplay") or "").strip()
        pillar = str(item.get("pillar") or "").strip()
        if title:
            suffix = f" ({views}, pilar: {pillar})" if views else ""
            examples.append(f'"{title}"{suffix}')
    return examples


def _extract_core_formulas(
    outliers_data: Optional[Dict[str, Any]],
    limit: int = 5,
) -> List[str]:
    if not isinstance(outliers_data, dict):
        return []
    formulas = outliers_data.get("coreFormulas")
    if not isinstance(formulas, list):
        return []
    return [str(f).strip() for f in formulas[:limit] if str(f).strip()]


def build_ideas_growth_instructions(
    outliers_data: Optional[Dict[str, Any]] = None,
    target_duration_seconds: Optional[int] = None,
) -> str:
    """Gera bloco de diretrizes de pautas com base nos outliers reais e regras YPP."""
    bounds = compute_duration_and_word_bounds(target_duration_seconds)
    formulas = _extract_core_formulas(outliers_data, limit=5)
    examples = _extract_top_outlier_examples(outliers_data, limit=5)
    blocked = _extract_blocked_cliches(outliers_data)

    lines: List[str] = [
        f"Motor de Crescimento Shorts & Monetização YPP (duração-alvo {bounds['min_seconds']}s-{bounds['max_seconds']}s):",
        "- Priorize títulos curtos de 25 a 55 caracteres com lacuna de curiosidade, bastidor oculto, número concreto, escala impossível, desafio interativo ou duelo direto.",
        "- Pilares prioritários para público masculino adulto (55-65+ BR, alto RPM e alta retenção): (1) engenharia, máquinas colossais e aviação extrema, (2) corpo humano/coração/cérebro em 3D com ciência verificável, (3) predadores, natureza brutal e duelos extremos, (4) história oculta, militar, bunkers e lugares proibidos.",
        f"- PROIBIDO usar clichês desgastados ou numeração de episódio: {', '.join(blocked[:6])}.",
        "- Conformidade YPP obrigatória: somente temas factuais verificáveis e 100% autorais (zero desinformação médica/perigosa, zero apelo sexual/+18/biquíni, zero clickbait mentiroso, zero reciclagem de memes/edits).",
    ]
    if formulas:
        lines.append("- Fórmulas validadas em outliers reais BR:")
        for f in formulas:
            lines.append(f"  * {f}")
    if examples:
        lines.append("- Exemplos reais de alta tração no YouTube BR (use como referência de embalagem, sem copiar literalmente):")
        for ex in examples:
            lines.append(f"  * {ex}")
    return "\n".join(lines)


def build_script_growth_instructions(
    outliers_data: Optional[Dict[str, Any]] = None,
    target_duration_seconds: Optional[int] = None,
) -> str:
    """Gera bloco de diretrizes de roteiro curto (32-48s) + gancho 0-1,5s + YPP."""
    bounds = compute_duration_and_word_bounds(target_duration_seconds)
    formulas = _extract_core_formulas(outliers_data, limit=4)
    lines: List[str] = [
        f"# Shorts Growth & YPP Contract ({bounds['min_seconds']}-{bounds['max_seconds']}s):",
        f"- Duração-alvo OBRIGATÓRIA: {bounds['min_seconds']} a {bounds['max_seconds']} segundos (teto absoluto {bounds['hard_cap_seconds']}s). Escreva um roteiro enxuto entre {bounds['min_words']} e {bounds['max_words']} palavras no máximo.",
        "- Gancho imediato (0,0s a 1,5s): a PRIMEIRA frase deve abrir direto no paradoxo, escala colossal, proibição ('NUNCA...') ou pergunta irresistível pensada para prender o público adulto masculino (55-65+) no 1º segundo. ZERO saudações, ZERO 'Você sabia que...'.",
        "- Ritmo visual e retenção: frases curtas, diretas e concretas que induzam cenas 3D dramáticas de alto impacto (1 revelação real a cada 3-4 segundos), sem enrolação e sem repetição.",
        "- Blindagem de monetização YouTube (YPP): entregue sempre explicação real, verificável e original; zero desinformação médica, zero apelo +18/sexual, zero alarmismo falso e zero linguagem sensacionalista enganosa.",
        "- Fechamento de alto engajamento: encerre com um corte limpo em loop OU com uma pergunta curta e polarizadora (1 frase) que incentive o público a comentar.",
    ]
    if formulas:
        lines.append("- Padrões de embalagem vencedores (referência de ritmo):")
        for f in formulas:
            lines.append(f"  * {f}")
    return "\n".join(lines)


def build_metadata_growth_instructions(
    outliers_data: Optional[Dict[str, Any]] = None,
) -> str:
    """Diretrizes extras de título curto, zero clichê e descrição limpa para metadados."""
    blocked = _extract_blocked_cliches(outliers_data)
    return (
        "\n\n## Shorts Growth & CTR Rules (Mandatory)\n"
        "- \"title\": MUST be 25 to 55 characters max, direct curiosity/contrast/number/duel hook.\n"
        f"- NEVER include worn-out cliches or episode numbering in title: {', '.join(blocked[:6])}.\n"
        "- \"caption\": concise 2-block description (1-line narrative hook + short CTA question to spark comments). No hashtags inside caption.\n"
        "- Keep facts accurate and YPP advertiser-friendly (no deceptive clickbait)."
    )


def sanitize_growth_title(
    title: str,
    fallback_subject: str = "",
    max_chars: int = 60,
) -> str:
    """Remove clichês desgastados e limpa pontuação residual do título de Short."""
    raw = str(title or "").strip()
    cleaned = raw
    for pat in _BLOCKED_CLICHE_PATTERNS:
        cleaned = pat.sub("", cleaned)

    # Limpa espaços duplicados e conectores soltos no início/fim
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    cleaned = re.sub(r"^[\s\-–—:|,.;]+|[\s\-–—:|,;]+$", "", cleaned).strip()

    if len(cleaned) < 8 and fallback_subject:
        fb = str(fallback_subject).strip()
        for pat in _BLOCKED_CLICHE_PATTERNS:
            fb = pat.sub("", fb)
        fb = re.sub(r"\s{2,}", " ", fb).strip()
        fb = re.sub(r"^[\s\-–—:|,.;]+|[\s\-–—:|,;]+$", "", fb).strip()
        if len(fb) >= 8:
            cleaned = fb

    if not cleaned:
        cleaned = raw or str(fallback_subject or "").strip()

    if max_chars and len(cleaned) > max_chars:
        cut = cleaned[:max_chars].rstrip()
        # Evita cortar palavra no meio quando houver espaço próximo
        last_space = cut.rfind(" ")
        if last_space >= int(max_chars * 0.6):
            cut = cut[:last_space].rstrip(" -–—:|,.;")
        cleaned = cut
    return cleaned


def _strip_emojis_and_hashtags(text: str) -> str:
    # Remove hashtags (#shorts, #curiosidades)
    s = re.sub(r"#\S+", "", str(text or ""))
    # Mantém letras latinas/acentuadas, números, espaço, hífen, % e ?/!
    s = re.sub(r"[^\w\sÀ-ÿ%?!\-]", " ", s, flags=re.UNICODE)
    s = re.sub(r"\s{2,}", " ", s).strip()
    return s


def derive_hook_cover_text(
    title_or_subject: str,
    explicit_text: Optional[str] = None,
    max_words: int = 4,
) -> str:
    """Gera manchete curta de 2 a 4 palavras GIGANTES para o Frame-Capa (0,0s-1,6s)."""
    max_w = max(2, min(4, int(max_words)))

    if explicit_text and str(explicit_text).strip():
        clean_exp = _strip_emojis_and_hashtags(str(explicit_text).strip())
        words = [w for w in clean_exp.split() if w]
        if words:
            return " ".join(words[:max_w]).upper()

    base = sanitize_growth_title(str(title_or_subject or ""), max_chars=90)
    clean = _strip_emojis_and_hashtags(base)
    if not clean:
        return ""

    raw_tokens = [t.strip("?!-") for t in clean.split() if t.strip("?!-")]
    if not raw_tokens:
        return ""

    # 1. Prioriza trecho já enfatizado em CAIXA ALTA no título (ex.: 'QUARTO SECRETO', 'NUNCA', '200')
    #    mas só se formar de 2 a 4 palavras fortes.
    strong_tokens = [
        t for t in raw_tokens
        if t.lower() not in _STOPWORDS and (len(t) > 1 or t.isdigit())
    ]

    chosen = strong_tokens[:max_w] if len(strong_tokens) >= 2 else raw_tokens[:max_w]
    result = " ".join(chosen).upper()

    # Preserva '?' final se o tema for pergunta curta e couber limpo
    if "?" in base and not result.endswith("?") and len(result) <= 26:
        result = f"{result}?"
    return result


def resolve_hook_cover_text(params: Any) -> str:
    """Resolve o texto do Frame-Capa para uma instância de VideoParams (vazio se desligado)."""
    explicit = getattr(params, "hook_cover_text", None)
    if explicit and str(explicit).strip():
        return derive_hook_cover_text("", explicit_text=str(explicit))

    if not bool(getattr(params, "short_growth_mode", False)):
        return ""

    # Nunca aplica em formatos de Quiz (possuem canvas visual próprio)
    v_fmt = str(getattr(params, "video_format", "") or "").strip().lower()
    n_struct = str(getattr(params, "narrative_structure", "") or "").strip().lower()
    if "quiz" in v_fmt or "quiz" in n_struct:
        return ""

    subject = str(getattr(params, "video_subject", "") or "").strip()
    return derive_hook_cover_text(subject)


SHORT_GROWTH_VISUAL_HOOK_SUMMARY = (
    "Hyper-realistic 3D cinematic pop-out style, extreme forced-perspective close-ups, "
    "colossal scale, dramatic high-contrast lighting, saturated colors, single bold focal subject, "
    "zero embedded text, strictly YouTube YPP advertiser-friendly."
)


def enhance_visual_style_brief(
    base_brief: str = "",
    short_growth_mode: bool = False,
) -> str:
    """Enriquece visual_style_brief com estética 3D de alto impacto somente quando opt-in."""
    clean = str(base_brief or "").strip()
    if not short_growth_mode:
        return clean
    if not clean:
        return SHORT_GROWTH_VISUAL_HOOK_SUMMARY
    if "pop-out" in clean.lower():
        return clean
    return f"{clean}. {SHORT_GROWTH_VISUAL_HOOK_SUMMARY}"


def build_visual_hook_scene1_instructions() -> str:
    """Diretriz de Cena 1 'Thumb Viva 3D Saindo da Tela' para o Visual Director (YPP Safe)."""
    return (
        "\n\nSPECIAL DIRECTIVE FOR SHORT GROWTH MODE (THUMB-STOPPER SCENE 1 — YPP SAFE):\n"
        "- SCENE 1 (scene_index=1) IS THE LIVE THUMBNAIL / SCROLL-STOPPER (0.0s-2.0s): design it as an "
        "exaggerated, hyper-realistic 3D pop-out composition with forced perspective lunging toward the camera "
        "('coming out of the screen'), dramatic rim lighting, extreme depth of field, and vivid high contrast.\n"
        "- TARGET AUDIENCE APPEAL (adult 55-65+ high-RPM curiosity): showcase colossal machinery, aircraft "
        "cutaways, massive ships/oceans, dramatic 3D anatomical/heart/brain cross-sections, fierce predators, "
        "or secret underground bunkers/historical mysteries with 1 single giant focal subject filling 50-65% of the frame.\n"
        "- FRAME-COVER SAFE ZONE: keep the upper third of Scene 1 clean and uncluttered (dark sky, deep water, "
        "or clean moody background) so our large yellow HookCover title overlays cleanly without covering the focal object.\n"
        "- ZERO TEXT IN GENERATED IMAGE/VIDEO: NEVER render letters, numbers, labels, or watermarks inside the AI visuals.\n"
        "- STRICT YOUTUBE MONETIZATION (YPP GREEN ICON): strictly advertiser-friendly — NO nudity, NO bikinis, "
        "NO sexualized or +18 clickbait, NO graphic gore or medical shock imagery."
    )

