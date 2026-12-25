from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .config import AppConfig
from .llm_client import OpenAICompatibleLLM

logger = logging.getLogger(__name__)

# Prohibited third-party trademarks and policy-risk terms for Google Ads / Meta app ads.
FORBIDDEN_TRADEMARKS = (
    "whatsapp",
    "instagram",
    "facebook",
    "tiktok",
    "telegram",
    "snapchat",
    "messenger",
)

FORBIDDEN_POLICY_TERMS = (
    "bypass ban",
    "anti-ban",
    "hack",
    "spy",
    "stealth spy",
    "burle banimento",
    "espionar",
    "desbloquear ban",
    "تخطي الحظر",
    "تجسس",
)

BRAZIL_COMPETITOR_WATCHLIST = (
    "Parallel Space",
    "Dual Space",
    "Multiple Accounts",
    "2Accounts",
    "Clone App",
)


@dataclass(frozen=True)
class CreativeCopyVariant:
    creative_id: str
    country: str
    language: str
    hook_type: str
    headline: str        # <= 30 chars for Google App Campaigns
    description: str     # <= 90 chars for Google App Campaigns
    video_script: str


def check_creative_compliance(text: str) -> Tuple[bool, List[str]]:
    """Reject third-party trademarks or policy-violating terms before pushing to Google Ads."""
    lowered = text.lower()
    violations: List[str] = []
    for brand in FORBIDDEN_TRADEMARKS:
        if re.search(rf"\b{re.escape(brand)}\b", lowered):
            violations.append(f"trademark:{brand}")
    for term in FORBIDDEN_POLICY_TERMS:
        if term in lowered:
            violations.append(f"policy:{term}")
    return len(violations) == 0, violations


def default_brazil_seed_variants() -> List[CreativeCopyVariant]:
    """Policy-safe, native pt-BR starter ad variants for Google App Campaigns in Brazil."""
    return [
        CreativeCopyVariant(
            creative_id="ts_br_pt_worklife_v1",
            country="BR",
            language="pt-BR",
            hook_type="work_life_separation",
            headline="2 Contas no Mesmo Celular",
            description="Separe trabalho e vida pessoal em segundos. Troque de conta sem sair e sem travar.",
            video_script="Cansado de misturar trabalho e vida pessoal? Com o Twin Space, use 2 contas ao mesmo tempo com um toque.",
        ),
        CreativeCopyVariant(
            creative_id="ts_br_pt_fast_switch_v2",
            country="BR",
            language="pt-BR",
            hook_type="one_tap_switch",
            headline="Duas Contas, Um Só Toque",
            description="Abra dois perfis dos seus apps favoritos ao mesmo tempo com ícones claros e rápidos.",
            video_script="Chega de sair e digitar senha toda hora. Crie seu espaço duplo em segundos no Twin Space.",
        ),
        CreativeCopyVariant(
            creative_id="ts_br_pt_privacy_v3",
            country="BR",
            language="pt-BR",
            hook_type="privacy_lock",
            headline="Espaço Duplo com Senha",
            description="Mantenha sua segunda conta organizada e protegida com bloqueio de PIN integrado.",
            video_script="Organize suas contas paralelas com selo colorido e proteção por senha no Twin Space.",
        ),
    ]


def build_ffmpeg_overlay_command(
    source_screen_recording: str,
    output_mp4: str,
    headline: str,
    rtl: bool = False,
) -> List[str]:
    """Build a deterministic FFmpeg command that turns a real host recording into an ad clip."""
    safe_text = headline.replace(":", r"\:").replace("'", "")
    align_expr = "w-text_w-48" if rtl else "(w-text_w)/2"
    drawtext = (
        f"drawtext=text='{safe_text}':fontcolor=white:fontsize=52:"
        f"box=1:boxcolor=0x5B4CE6@0.88:boxborderw=18:x={align_expr}:y=96"
    )
    return [
        "ffmpeg",
        "-y",
        "-i",
        source_screen_recording,
        "-t",
        "15",
        "-vf",
        f"scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2,{drawtext}",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        output_mp4,
    ]


def export_verified_brazil_pack(config: AppConfig) -> str:
    """Validate and export Brazil pt-BR ad copy pack to creative_output_dir."""
    os.makedirs(config.creative_output_dir, exist_ok=True)
    approved: List[Dict[str, str]] = []
    for variant in default_brazil_seed_variants():
        combined = f"{variant.headline} {variant.description} {variant.video_script}"
        ok, violations = check_creative_compliance(combined)
        if not ok:
            raise ValueError(f"Creative {variant.creative_id} failed compliance: {violations}")
        if len(variant.headline) > 30:
            raise ValueError(f"Headline exceeds Google Ads 30-char limit: {variant.headline}")
        if len(variant.description) > 90:
            raise ValueError(f"Description exceeds Google Ads 90-char limit: {variant.description}")
        approved.append(
            {
                "creative_id": variant.creative_id,
                "country": variant.country,
                "language": variant.language,
                "hook_type": variant.hook_type,
                "headline": variant.headline,
                "description": variant.description,
                "video_script": variant.video_script,
            }
        )
    out_path = os.path.join(config.creative_output_dir, "brazil_pt_br_pack.json")
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "country": "BR",
                "language": "pt-BR",
                "competitor_watchlist": list(BRAZIL_COMPETITOR_WATCHLIST),
                "variants": approved,
            },
            fh,
            ensure_ascii=False,
            indent=2,
        )
    return out_path


def parse_ai_creative_json(raw_text: str, prefix: str = "ts_br_pt_ai") -> List[CreativeCopyVariant]:
    """Parse LLM JSON array output and filter strictly by Google Ads limits and compliance rules."""
    if not raw_text:
        return []
    cleaned = raw_text.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned)
    if fence:
        cleaned = fence.group(1).strip()
    start = cleaned.find("[")
    end = cleaned.rfind("]")
    if start == -1 or end == -1 or end <= start:
        return []
    try:
        items = json.loads(cleaned[start : end + 1])
    except ValueError:
        return []
    if not isinstance(items, list):
        return []

    stamp = int(time.time())
    approved: List[CreativeCopyVariant] = []
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        headline = str(item.get("headline", "")).strip()
        description = str(item.get("description", "")).strip()
        video_script = str(item.get("video_script", "")).strip()
        hook_type = str(item.get("hook_type", "general")).strip() or "general"
        if not headline or not description or len(headline) > 30 or len(description) > 90:
            continue
        ok, violations = check_creative_compliance(f"{headline} {description} {video_script}")
        if not ok:
            logger.warning("Filtered non-compliant AI creative #%d: %s", idx, violations)
            continue
        approved.append(
            CreativeCopyVariant(
                creative_id=f"{prefix}_{stamp}_{idx}",
                country="BR",
                language="pt-BR",
                hook_type=hook_type,
                headline=headline,
                description=description,
                video_script=video_script,
            )
        )
    return approved


def generate_brazil_ai_variants(config: AppConfig, count: int = 3) -> Tuple[List[CreativeCopyVariant], Optional[str]]:
    """Call configured OpenAI-compatible LLM to produce compliant native pt-BR Google UAC ad variants."""
    llm = OpenAICompatibleLLM(config)
    prompt = (
        f"Você é um redator sênior de mídia paga mobile no Brasil. Crie {count} variações de anúncio "
        "para o aplicativo Android 'Twin Space' (app de espaço duplo / múltiplas contas no mesmo celular) "
        "para campanhas Google App Campaigns (UAC) no Brasil, em português do Brasil (pt-BR) natural e direto.\n"
        "REGRAS OBRIGATÓRIAS:\n"
        "1. NUNCA mencione marcas de terceiros (WhatsApp, Instagram, Facebook, TikTok, Telegram, Snapchat, Messenger).\n"
        "2. NUNCA mencione burlar banimento, espionar ou hackear.\n"
        "3. Foque em: separar trabalho e vida pessoal, alternar 2 contas com um toque, organização com selo colorido e bloqueio por senha (PIN).\n"
        "4. Retorne APENAS um JSON array válido com objetos contendo exatamente as chaves: "
        "hook_type, headline (máximo 30 caracteres), description (máximo 90 caracteres), video_script (roteiro curto de 12-15s)."
    )
    raw = llm.chat(
        [
            {"role": "system", "content": "Responda somente com um JSON array válido, sem texto extra."},
            {"role": "user", "content": prompt},
        ],
        temperature=0.75,
    )
    variants = parse_ai_creative_json(raw or "")
    if not variants:
        return [], None

    os.makedirs(config.creative_output_dir, exist_ok=True)
    out_path = os.path.join(config.creative_output_dir, f"brazil_ai_pack_{int(time.time())}.json")
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "country": "BR",
                "language": "pt-BR",
                "model": config.llm_model,
                "variants": [v.__dict__ for v in variants],
            },
            fh,
            ensure_ascii=False,
            indent=2,
        )
    return variants, out_path
