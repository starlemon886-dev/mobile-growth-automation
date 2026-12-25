from __future__ import annotations

import html
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Dict, List, Optional

from .config import AppConfig
from .models import AdLtvEstimate, CampaignPerformance, OptimizationAction

logger = logging.getLogger(__name__)

AD_FORMAT_LABELS = {
    "app_open": "开屏",
    "banner_native": "横幅/原生",
    "interstitial": "插屏",
    "rewarded": "激励",
}


PLATFORM_LABELS = {
    "google_ads": "Google Ads",
    "vk_ads": "VK Ads",
}


def _light_le(value: Optional[float], good: float, warn: float) -> str:
    if value is None:
        return "⚪"
    if value <= good:
        return "🟢"
    if value <= warn:
        return "🟡"
    return "🔴"


def _light_ge(value: Optional[float], good: float, warn: float) -> str:
    if value is None:
        return "⚪"
    if value >= good:
        return "🟢"
    if value >= warn:
        return "🟡"
    return "🔴"


def _progress_bar(ratio: float, width: int = 10) -> str:
    clamped = max(0.0, min(1.0, ratio))
    filled = int(round(clamped * width))
    return "█" * filled + "░" * (width - filled)


def format_daily_report(
    campaigns: List[CampaignPerformance],
    ltv_map: Dict[str, AdLtvEstimate],
    actions: List[OptimizationAction],
    config: AppConfig,
) -> str:
    esc = html.escape
    now_str = datetime.now().strftime("%m-%d %H:%M")
    mode_tag = "DRY-RUN 演练" if config.dry_run else "LIVE 全自动"

    total_spend = sum(c.spend_rmb for c in campaigns)
    total_installs = sum(c.installs for c in campaigns)
    total_activations = sum(c.first_clone_launched for c in campaigns)
    total_attempts = sum(c.clone_attempts for c in campaigns)
    total_successes = sum(c.clone_successes for c in campaigns)

    avg_cpi = (total_spend / total_installs) if total_installs > 0 else None
    avg_act = (total_spend / total_activations) if total_activations > 0 else None
    avg_csr = (total_successes / total_attempts) if total_attempts > 0 else None
    avg_d1 = (
        sum(c.d1_retention * c.installs for c in campaigns) / total_installs
        if total_installs > 0
        else None
    )

    spend_ratio = (total_spend / config.daily_budget_cap_rmb) if config.daily_budget_cap_rmb > 0 else 0.0
    cpi_light = _light_le(avg_cpi, config.cpi_soft_cap_rmb, config.activation_hard_cap_rmb)
    act_light = _light_le(avg_act, config.activation_hard_cap_rmb * 0.85, config.activation_hard_cap_rmb)
    csr_light = _light_ge(avg_csr, config.min_clone_success_rate, config.min_clone_success_rate - 0.10)
    d1_light = _light_ge(avg_d1, 0.22, config.min_d1_retention_rate)

    cpi_txt = f"¥{avg_cpi:.2f}" if avg_cpi is not None else "--"
    act_txt = f"¥{avg_act:.2f}" if avg_act is not None else "--"
    csr_txt = f"{avg_csr * 100:.1f}%" if avg_csr is not None else "--"
    d1_txt = f"{avg_d1 * 100:.1f}%" if avg_d1 is not None else "--"

    summary_block = "\n".join(
        [
            f"消耗  ¥{total_spend:>6.2f} / ¥{config.daily_budget_cap_rmb:.0f}  {_progress_bar(spend_ratio)} {spend_ratio * 100:>3.0f}%",
            f"安装  {total_installs:>6d}  | CPI  {cpi_txt:>6s} {cpi_light} (软≤¥{config.cpi_soft_cap_rmb:.0f})",
            f"激活  {total_activations:>6d}  | CPA  {act_txt:>6s} {act_light} (硬≤¥{config.activation_hard_cap_rmb:.0f})",
            f"成功  {csr_txt:>6s} {csr_light}| D1   {d1_txt:>6s} {d1_light} (底≥{config.min_clone_success_rate * 100:.0f}%)",
        ]
    )

    lines = [
        f"📊 <b>Twin Space 买量日报</b>  <code>{esc(mode_tag)}</code>",
        f"🌍 国家: <b>{esc(','.join(config.target_countries))}</b>  ·  🕒 {now_str}",
        f"<pre>{esc(summary_block)}</pre>",
    ]

    if campaigns:
        lines.append("<b>📌 分计划表现 &amp; 未来广告 LTV 预估</b>")
        for c in campaigns:
            ltv = ltv_map[c.campaign_id]
            c_cpi = f"¥{c.cpi_rmb:.2f}" if c.cpi_rmb is not None else "--"
            c_act = f"¥{c.activation_cpa_rmb:.2f}" if c.activation_cpa_rmb is not None else "--"
            c_csr = f"{c.clone_success_rate * 100:.1f}%" if c.clone_success_rate is not None else "--"
            c_light = _light_le(c.activation_cpa_rmb, config.activation_hard_cap_rmb * 0.85, config.activation_hard_cap_rmb)
            slots = " / ".join(
                f"{AD_FORMAT_LABELS.get(p.ad_format, p.ad_format)} {p.recommended_daily_imps:.1f}"
                for p in ltv.format_plans
                if p.recommended_daily_imps >= 0.2
            )
            plat = PLATFORM_LABELS.get(c.platform, c.platform)
            lines.append(
                f"{c_light} <b>[{esc(plat)}] {esc(c.campaign_name)}</b>  <code>{esc(c.status)}</code>\n"
                f"   ├ 买量: 消耗 <b>¥{c.spend_rmb:.2f}</b> · CPI <b>{c_cpi}</b> · 激活 <b>{c_act}</b>\n"
                f"   ├ 质量: 创建率 <b>{c_csr}</b> · D1 <b>{c.d1_retention * 100:.1f}%</b> · 宿主 <b>{c.host_usage.avg_host_page_views_per_day:.1f}页/{c.host_usage.avg_host_dwell_sec_per_day:.0f}s</b>\n"
                f"   └ 广告预估: {esc(slots or '待采集')} (共 {ltv.total_safe_daily_imps:.1f}次/天) → <b>D30 ¥{ltv.estimated_ltv_d30_rmb:.2f} / D90 ¥{ltv.estimated_ltv_d90_rmb:.2f}</b>"
            )
    else:
        lines.append(f"<i>📌 暂无在投计划（已启用平台: {esc(','.join(config.ad_platforms))}）</i>")

    if actions:
        lines.append(f"\n⚡ <b>本轮自动执行 ({len(actions)} 项)</b>")
        for a in actions:
            icon = "🛑" if a.action_type == "PAUSE_CAMPAIGN" else ("📈" if a.action_type == "ADJUST_BUDGET" else "🎛")
            lines.append(f"{icon} <b>[{esc(a.severity)}] {esc(a.campaign_name)}</b>\n   {esc(a.reason)}")
    else:
        lines.append("\n✅ <b>自动执行</b>: 各项指标正常，未触发红线调优。")

    if config.dashboard_public_url:
        lines.append(f'\n🔗 <a href="{esc(config.dashboard_public_url)}">打开实时监控台（HTTPS）</a>')

    return "\n".join(lines)


class TelegramNotifier:
    def __init__(self, config: AppConfig, dynamic_chat_id: str = ""):
        self.config = config
        self._last_update_id = 0
        self.chat_id = self._resolve_chat_id(config.telegram_chat_id, dynamic_chat_id)

    @staticmethod
    def _resolve_chat_id(env_chat_id: str, dynamic_chat_id: str) -> str:
        if env_chat_id and "REPLACE_ME" not in env_chat_id:
            return env_chat_id
        return dynamic_chat_id.strip()

    def has_token(self) -> bool:
        return bool(self.config.telegram_bot_token) and "REPLACE_ME" not in self.config.telegram_bot_token

    def is_configured(self) -> bool:
        return self.has_token() and bool(self.chat_id)

    def send_message(self, text: str, parse_mode: Optional[str] = "HTML") -> bool:
        if not self.is_configured():
            logger.info("[Telegram not configured] Message preview:\n%s", text)
            return False
        url = f"https://api.telegram.org/bot{self.config.telegram_bot_token}/sendMessage"
        body: Dict[str, object] = {
            "chat_id": self.chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        if parse_mode:
            body["parse_mode"] = parse_mode
        payload = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return 200 <= resp.status < 300
        except (urllib.error.URLError, OSError) as exc:
            logger.error("Failed to send Telegram message: %s", exc)
            return False

    def poll_commands(self) -> List[tuple[str, str]]:
        """Poll control commands (/bind, /kill, /resume, /status) and return (chat_id, command) tuples."""
        if not self.has_token():
            return []
        query = urllib.parse.urlencode({"offset": self._last_update_id + 1, "timeout": 1})
        url = f"https://api.telegram.org/bot{self.config.telegram_bot_token}/getUpdates?{query}"
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            logger.warning("Telegram command polling failed: %s", exc)
            return []

        commands: List[tuple[str, str]] = []
        for item in data.get("result", []):
            self._last_update_id = max(self._last_update_id, int(item.get("update_id", 0)))
            msg = item.get("message") or item.get("channel_post") or {}
            chat = msg.get("chat") or {}
            cid = str(chat.get("id", "")).strip()
            if not cid:
                mcm = item.get("my_chat_member") or {}
                mchat = mcm.get("chat") or {}
                mcid = str(mchat.get("id", "")).strip()
                if mcid and not self.chat_id:
                    commands.append((mcid, "/bind"))
                continue
            text = (msg.get("text") or "").strip()
            if not text:
                if not self.chat_id:
                    commands.append((cid, "/bind"))
                continue
            first_token = text.split()[0].split("@")[0].lower()
            if self.chat_id and cid != self.chat_id:
                continue
            if first_token.startswith("/"):
                commands.append((cid, first_token))
            elif not self.chat_id:
                commands.append((cid, "/bind"))
        return commands
