from __future__ import annotations

import base64
import glob
import html
import hmac
import json
import logging
import os
import threading
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Dict, List, Optional

from .ads.google_ads_adapter import GoogleAdsAdapter
from .ads.vk_ads_adapter import VkAdsAdapter
from .audit_store import AuditStore
from .bigquery_client import BigQueryAnalyticsClient
from .config import AppConfig
from .llm_client import OpenAICompatibleLLM
from .models import OptimizationAction
from .telegram_bot import TelegramNotifier

logger = logging.getLogger(__name__)

VERDICT_META: Dict[str, tuple[str, str]] = {
    "winner": ("🏆 潜力胜出", "ok"),
    "steady": ("⚖️ 持平观察", "info"),
    "fatigue": ("⚠️ 低CTR/建议换新", "warn"),
    "pending": ("⏳ 待起量/样本不足", "muted"),
    "moderation": ("🔍 审核/受限", "warn"),
    "paused": ("⏸️ 已暂停", "muted"),
}


def load_recent_creatives(creative_dir: str, limit: int = 8) -> List[Dict[str, str]]:
    if not os.path.isdir(creative_dir):
        return []
    files = sorted(glob.glob(os.path.join(creative_dir, "*.json")), key=os.path.getmtime, reverse=True)
    items: List[Dict[str, str]] = []
    for path in files:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            for v in data.get("variants") or []:
                if isinstance(v, dict):
                    items.append(
                        {
                            "creative_id": str(v.get("creative_id", "")),
                            "hook_type": str(v.get("hook_type", "")),
                            "headline": str(v.get("headline", "")),
                            "description": str(v.get("description", "")),
                            "source_file": os.path.basename(path),
                        }
                    )
                    if len(items) >= limit:
                        return items
        except (OSError, ValueError):
            continue
    return items


def diagnose_funnel(
    campaigns: List[Dict[str, object]],
    live_creatives: List[Dict[str, object]],
    guardrails: Dict[str, object],
    daily_trend: List[Dict[str, object]],
) -> Dict[str, object]:
    """First-principles acquisition funnel aggregation + automated bottleneck diagnosis."""
    total_spend = sum(float(c.get("spend_rmb", 0.0)) for c in campaigns)
    total_installs = sum(int(c.get("installs", 0)) for c in campaigns)
    total_attempts = sum(int(c.get("clone_attempts", 0)) for c in campaigns)
    total_successes = sum(int(c.get("clone_successes", 0)) for c in campaigns)
    total_activations = sum(int(c.get("first_clone_launched", 0)) for c in campaigns)

    shows_7d = sum(int(r.get("shows", 0)) for r in daily_trend) or sum(int(cr.get("shows", 0)) for cr in live_creatives)
    clicks_7d = sum(int(r.get("clicks", 0)) for r in daily_trend) or sum(int(cr.get("clicks", 0)) for cr in live_creatives)
    spend_7d = sum(float(r.get("spend_rmb", 0.0)) for r in daily_trend) or sum(float(cr.get("spend_rmb", 0.0)) for cr in live_creatives)

    ctr_pct = round((clicks_7d / shows_7d) * 100.0, 2) if shows_7d > 0 else None
    cpc_rmb = round(spend_7d / clicks_7d, 2) if clicks_7d > 0 else None
    cpi_rmb = round(total_spend / total_installs, 2) if total_installs > 0 else None
    act_cpa = round(total_spend / total_activations, 2) if total_activations > 0 else None
    act_rate = round((total_activations / total_installs) * 100.0, 1) if total_installs > 0 else None
    csr_pct = round((total_successes / total_attempts) * 100.0, 1) if total_attempts > 0 else None
    d1_pct = (
        round(
            sum(float(c.get("d1_retention", 0.0)) * int(c.get("installs", 0)) for c in campaigns) / total_installs * 100.0,
            1,
        )
        if total_installs > 0
        else None
    )
    avg_ltv90 = (
        round(sum(float(c.get("est_ltv_d90_rmb", 0.0)) for c in campaigns) / len(campaigns), 2)
        if campaigns
        else 0.0
    )
    avg_ltv30 = (
        round(sum(float(c.get("est_ltv_d30_rmb", 0.0)) for c in campaigns) / len(campaigns), 2)
        if campaigns
        else 0.0
    )
    ltv_cac_ratio = round(avg_ltv90 / act_cpa, 2) if (act_cpa and act_cpa > 0 and avg_ltv90 > 0) else None

    act_cap = float(guardrails.get("activation_hard_cap_rmb", 3.0))
    cpi_cap = float(guardrails.get("cpi_soft_cap_rmb", 2.0))
    csr_floor = float(guardrails.get("min_clone_success_rate", 0.70)) * 100.0

    if not campaigns and not live_creatives:
        level, title, advice = (
            "info",
            "尚未拉取到在投计划",
            "请确认 .env 中广告平台凭据已配置，点击右上角「立即刷新拉数」拉取实时数据。",
        )
    elif shows_7d == 0 and total_spend == 0:
        level, title, advice = (
            "warn",
            "账户尚未产生曝光与消耗（待充值/起量）",
            "当前 5 条素材审核与 ORD 均已就绪；请先在 VK 后台完成账户充值，起量后 30 分钟内这里会自动对比各素材 CTR/CPC 与激活成本。",
        )
    elif csr_pct is not None and total_attempts >= 20 and csr_pct < csr_floor:
        level, title, advice = (
            "err",
            f"瓶颈在【产品交付】：分身创建成功率 {csr_pct:.1f}% 低于 {csr_floor:.0f}% 红线",
            "暂停加量！先看 Crashlytics / 机型兼容问题，修完分身失败率再扩预算，否则买来的流量会白白流失。",
        )
    elif act_cpa is not None and act_cpa > act_cap:
        level, title, advice = (
            "err",
            f"瓶颈在【激活成本】：单激活 ¥{act_cpa:.2f} 超过 ¥{act_cap:.2f} 硬红线",
            "切到「素材对比」页淘汰低 CTR / 高 CPC 素材，同时核查首次欢迎页到首建分身的流失环节。",
        )
    elif ctr_pct is not None and shows_7d >= 1000 and ctr_pct < 0.8:
        level, title, advice = (
            "warn",
            f"瓶颈在【素材吸引力】：整体 CTR {ctr_pct:.2f}% 偏低",
            "重点更换首图视觉与标题钩子（俄区优先突出「无广告 / 0 ₽ / 热门社交双开」痛点），关停垫底素材。",
        )
    elif cpi_rmb is not None and cpi_rmb > cpi_cap:
        level, title, advice = (
            "warn",
            f"关注【商店转化与归因】：CPI ¥{cpi_rmb:.2f} 高于 ¥{cpi_cap:.2f} 软上限",
            "若 CTR 正常但 CPI 偏高，优先优化 RuStore 商店首图/评分；如未接 MyTracker/AppMetrica，请核对归因口径。",
        )
    else:
        level, title, advice = (
            "ok",
            "核心漏斗健康，持续观察素材分化与留存",
            "继续关注哪条素材拿走主要曝光以及 D1 留存趋势；连续 3 天稳定达标即可按配置步长放量。",
        )

    return {
        "shows_7d": shows_7d,
        "clicks_7d": clicks_7d,
        "spend_7d_rmb": round(spend_7d, 2),
        "ctr_pct": ctr_pct,
        "cpc_rmb": cpc_rmb,
        "spend_today_rmb": round(total_spend, 2),
        "installs": total_installs,
        "cpi_rmb": cpi_rmb,
        "clone_attempts": total_attempts,
        "clone_successes": total_successes,
        "clone_success_rate_pct": csr_pct,
        "activations": total_activations,
        "activation_rate_pct": act_rate,
        "activation_cpa_rmb": act_cpa,
        "d1_retention_pct": d1_pct,
        "est_ltv_d30_rmb": avg_ltv30,
        "est_ltv_d90_rmb": avg_ltv90,
        "ltv_cac_ratio": ltv_cac_ratio,
        "diagnosis": {"level": level, "title": title, "advice": advice},
    }


def build_status_payload(config: AppConfig, store: AuditStore) -> Dict[str, object]:
    overrides = store.load_config_overrides()
    effective = config.with_overrides(overrides)
    ads = GoogleAdsAdapter(effective)
    vk_ads = VkAdsAdapter(effective, store=store)
    bq = BigQueryAnalyticsClient(effective)
    llm = OpenAICompatibleLLM(effective)
    tg = TelegramNotifier(effective, dynamic_chat_id=store.get_flag("telegram_chat_id"))
    bq_key_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "")
    bq_ready = bq.is_configured() and bool(bq_key_path) and os.path.isfile(bq_key_path)

    snapshot = store.load_snapshot()
    campaigns = snapshot.get("campaigns") or []
    live_creatives = snapshot.get("live_creatives") or []
    daily_trend = snapshot.get("daily_trend") or []
    account_balances = snapshot.get("account_balances") or {}
    market_summaries = snapshot.get("market_summaries") or []

    guardrails = {
        "dry_run": effective.dry_run,
        "ad_platforms": list(effective.ad_platforms),
        "usd_to_rmb": effective.usd_to_rmb,
        "daily_budget_cap_rmb": effective.daily_budget_cap_rmb,
        "daily_hard_stop_rmb": effective.daily_hard_stop_rmb,
        "cpi_soft_cap_rmb": effective.cpi_soft_cap_rmb,
        "activation_hard_cap_rmb": effective.activation_hard_cap_rmb,
        "min_clone_success_rate": effective.min_clone_success_rate,
        "min_d1_retention_rate": effective.min_d1_retention_rate,
        "min_spend_for_hard_stop_rmb": effective.min_spend_for_hard_stop_rmb,
        "budget_step_pct": effective.budget_step_pct,
        "cooldown_hours": effective.cooldown_hours,
        "google_ads_currency": effective.google_ads_currency,
        "google_ads_customer_id": effective.google_ads_customer_id,
        "google_ads_login_customer_id": effective.google_ads_login_customer_id,
        "vk_ads_account_id": effective.vk_ads_account_id,
        "vk_ads_currency": effective.vk_ads_currency,
        "vk_ads_country": effective.vk_ads_country,
        "vk_ads_bq_channel_filter": effective.vk_ads_bq_channel_filter,
        "vk_ads_attribution_mode": effective.vk_ads_attribution_mode,
        "bq_dataset": effective.bq_dataset,
    }
    funnel = diagnose_funnel(campaigns, live_creatives, guardrails, daily_trend)

    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "mode": "DRY-RUN" if effective.dry_run else "LIVE",
        "kill_switch": store.is_killed(),
        "ad_platforms": list(effective.ad_platforms),
        "target_countries": list(effective.target_countries),
        "has_overrides": bool(overrides),
        "guardrails": guardrails,
        "funnel": funnel,
        "connections": {
            "vk_ads_api": {
                "ready": vk_ads.is_configured(),
                "detail": f"账户 {effective.vk_ads_account_id or '-'} ({effective.vk_ads_currency} · {effective.vk_ads_country}/{effective.vk_ads_bq_channel_filter} · {effective.vk_ads_attribution_mode})"
                + ("" if vk_ads.is_configured() else " · 待填 VK_ADS_CLIENT_ID + VK_ADS_CLIENT_SECRET"),
            },
            "google_ads_api": {
                "ready": ads.is_configured(),
                "detail": f"CID {effective.google_ads_customer_id or '-'} / MCC {effective.google_ads_login_customer_id or '-'} ({effective.google_ads_currency})"
                + ("" if ads.is_configured() else " · 待填 OAuth client_secret + refresh_token"),
            },
            "bigquery": {
                "ready": bq_ready,
                "detail": f"{effective.gcp_project_id}.{effective.bq_dataset or '-'}"
                + ("" if bq_ready else " · 待填 BQ_DATASET + 只读 Service Account JSON"),
            },
            "llm_engine": {
                "ready": llm.is_configured(),
                "detail": f"{effective.llm_model} @ {effective.llm_api_base}",
            },
            "telegram_bot": {
                "ready": tg.is_configured(),
                "detail": f"群 ID {tg.chat_id}" if tg.chat_id else "未绑定群",
            },
        },
        "snapshot": snapshot,
        "live_creatives": live_creatives,
        "daily_trend": daily_trend,
        "account_balances": account_balances,
        "market_summaries": market_summaries,
        "recent_actions": store.recent_actions(limit=25),
        "creatives": load_recent_creatives(effective.creative_output_dir, limit=8),
    }


def _render_trend_svg(daily_trend: List[Dict[str, object]]) -> str:
    if not daily_trend:
        return '<div class="empty-box">暂无近 7 日趋势数据（点击右上角「立即刷新拉数」拉取 VK Ads 分日报表）</div>'
    width, height = 760, 210
    pad_l, pad_r, pad_t, pad_b = 44, 44, 22, 34
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b
    n = len(daily_trend)
    max_spend = max([float(d.get("spend_rmb", 0.0)) for d in daily_trend] + [10.0])
    max_clicks = max([int(d.get("clicks", 0)) for d in daily_trend] + [10])
    step = plot_w / max(1, n)
    bar_w = min(38.0, step * 0.48)

    bars = []
    pts = []
    labels = []
    for idx, row in enumerate(daily_trend):
        cx = pad_l + step * idx + step / 2.0
        spend = float(row.get("spend_rmb", 0.0))
        clicks = int(row.get("clicks", 0))
        bh = (spend / max_spend) * plot_h
        by = pad_t + plot_h - bh
        bars.append(
            f'<rect x="{cx - bar_w/2:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{max(2.0, bh):.1f}" '
            f'rx="5" fill="#6366f1" opacity="0.82"><title>{html.escape(str(row.get("date")))}: 消耗 ¥{spend:.2f} / 点击 {clicks}</title></rect>'
        )
        cy = pad_t + plot_h - (clicks / max_clicks) * plot_h
        pts.append((cx, cy, clicks, str(row.get("date", ""))[-5:]))
        labels.append(
            f'<text x="{cx:.1f}" y="{height - 10}" text-anchor="middle" font-size="11" fill="#64748b">{html.escape(str(row.get("date", ""))[-5:])}</text>'
        )

    poly = " ".join(f"{x:.1f},{y:.1f}" for x, y, _, _ in pts)
    dots = "".join(
        f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4" fill="#10b981" stroke="#fff" stroke-width="1.5">'
        f'<title>{html.escape(lbl)}: 点击 {ck}</title></circle>'
        for x, y, ck, lbl in pts
    )
    grid = ""
    for frac in (0.0, 0.5, 1.0):
        gy = pad_t + plot_h * (1.0 - frac)
        val_l = max_spend * frac
        val_r = int(round(max_clicks * frac))
        grid += (
            f'<line x1="{pad_l}" y1="{gy:.1f}" x2="{width - pad_r}" y2="{gy:.1f}" stroke="#e2e8f0" stroke-dasharray="3,3" />'
            f'<text x="{pad_l - 6}" y="{gy + 4:.1f}" text-anchor="end" font-size="10" fill="#64748b">¥{val_l:.0f}</text>'
            f'<text x="{width - pad_r + 6}" y="{gy + 4:.1f}" text-anchor="start" font-size="10" fill="#059669">{val_r}</text>'
        )

    return (
        f'<svg viewBox="0 0 {width} {height}" style="width:100%;height:auto;display:block;">'
        f'{grid}{"".join(bars)}'
        f'<polyline fill="none" stroke="#10b981" stroke-width="2.4" points="{poly}" />'
        f'{dots}{"".join(labels)}'
        "</svg>"
        '<div class="legend"><span><i style="background:#6366f1"></i> 日消耗 (¥，左轴)</span>'
        '<span><i style="background:#10b981"></i> 日点击 (次，右轴)</span></div>'
    )


def _fmt_rmb(val: object) -> str:
    if val is None:
        return "--"
    return f"¥{float(val):.2f}"


def _fmt_pct(val: object) -> str:
    if val is None:
        return "--"
    return f"{float(val):.1f}%"


def render_dashboard_html(data: Dict[str, object], flash_msg: str = "") -> str:
    esc = html.escape
    killed = bool(data["kill_switch"])
    mode = str(data["mode"])
    g = data["guardrails"]
    f = data["funnel"]
    diag = f["diagnosis"]
    conns = data["connections"]
    snap = data["snapshot"] or {}
    campaigns = snap.get("campaigns") or []
    live_creatives = data.get("live_creatives") or []
    daily_trend = data.get("daily_trend") or []
    market_summaries = data.get("market_summaries") or []
    total_spend = float(snap.get("total_spend_rmb", 0.0))
    cap = float(g["daily_budget_cap_rmb"])
    hard_stop = float(g["daily_hard_stop_rmb"])
    pct = min(100.0, (total_spend / cap * 100.0) if cap > 0 else 0.0)
    hard_pct = min(100.0, (hard_stop / cap * 100.0) if cap > 0 else 97.5)

    def badge(ok: bool, yes: str = "已就绪", no: str = "待补凭据") -> str:
        cls = "ok" if ok else "warn"
        return f'<span class="pill {cls}">{yes if ok else no}</span>'

    # 1. Connections list
    conn_rows = ""
    labels = {
        "vk_ads_api": "VK Ads API",
        "google_ads_api": "Google Ads API",
        "bigquery": "Firebase BigQuery",
        "llm_engine": "AI 素材引擎",
        "telegram_bot": "Telegram 群通知",
    }
    for key, label in labels.items():
        if key not in conns:
            continue
        c = conns[key]
        conn_rows += (
            f'<div class="conn-item"><div><strong>{label}</strong>'
            f'<div class="muted">{esc(str(c["detail"]))}</div></div>'
            f'{badge(bool(c["ready"]))}</div>'
        )

    # 1.5 Focus markets side-by-side comparison cards (Russia & Brazil)
    market_cards_html = ""
    for m in market_summaries:
        bal_acc = m.get("balance_account")
        bal_rmb = m.get("balance_rmb")
        curr = str(m.get("currency") or "USD")
        if bal_acc is None:
            bal_txt = "未获取"
            bal_pill = '<span class="pill muted">待同步余额</span>'
        else:
            bal_val = float(bal_acc)
            rmb_val = float(bal_rmb or 0.0)
            bal_txt = f"{curr} {bal_val:,.2f}" + (f" (≈¥{rmb_val:,.2f})" if curr not in {"CNY", "RMB"} else "")
            if bal_val <= 0.01:
                bal_pill = '<span class="pill err">余额为 0 · 待充值</span>'
            elif m.get("runway_days") is not None:
                rw = float(m["runway_days"])
                rw_cls = "ok" if rw >= 5 else "warn"
                bal_pill = f'<span class="pill {rw_cls}">预计可烧 {rw:.1f} 天</span>'
            else:
                bal_pill = '<span class="pill ok">余额充足</span>'

        en_cnt = int(m.get("enabled_campaigns", 0))
        tot_cnt = int(m.get("total_campaigns", 0))
        status_pill = (
            f'<span class="pill ok">在投 {en_cnt}/{tot_cnt} 计划</span>'
            if en_cnt > 0
            else (f'<span class="pill warn">已暂停 0/{tot_cnt}</span>' if tot_cnt > 0 else '<span class="pill muted">暂未建计划</span>')
        )
        m_cc = str(m.get("country", ""))
        market_cards_html += (
            f'<div class="market-card">'
            f'  <div class="market-head">'
            f'    <div><div class="market-title">{esc(str(m.get("flag", "")))} {esc(str(m.get("label", m_cc)))}</div>'
            f'      <div class="muted">{esc(str(m.get("platform_label", "")))} · 账户 {esc(str(m.get("account_id", "-")))} ({esc(str(m.get("account_type", "")))}) · 渠道 {esc(str(m.get("channel", "")))}</div></div>'
            f'    <div style="display:flex;gap:6px;flex-wrap:wrap;justify-content:flex-end;">{status_pill}{bal_pill}</div>'
            f'  </div>'
            f'  <div class="market-bal-row">'
            f'    <div><span class="muted">账户剩余额</span><div class="bal-val">{esc(bal_txt)}</div></div>'
            f'    <div><span class="muted">今日消耗 / 日预算</span><div class="bal-sub">¥{float(m.get("spend_today_rmb", 0)):.2f} / ¥{float(m.get("daily_budget_rmb", 0)):.0f}</div></div>'
            f'    <div><span class="muted">在投素材 / 近7日CTR</span><div class="bal-sub">{int(m.get("live_creatives_count", 0))} 条 · {_fmt_pct(m.get("ctr_pct"))}</div></div>'
            f'  </div>'
            f'  <div class="market-metrics">'
            f'    <div><span class="muted">近7日安装</span><strong>{int(m.get("installs_7d", 0))}</strong></div>'
            f'    <div><span class="muted">首次激活</span><strong>{int(m.get("activations_7d", 0))} <small class="muted">({_fmt_pct(m.get("activation_rate_pct"))})</small></strong></div>'
            f'    <div><span class="muted">分身成功率</span><strong>{_fmt_pct(m.get("clone_success_rate_pct"))}</strong></div>'
            f'    <div><span class="muted">D1 留存</span><strong>{_fmt_pct(m.get("d1_retention_pct"))}</strong></div>'
            f'    <div><span class="muted">宿主深度</span><strong>{float(m.get("host_pv", 0)):.1f}页/{float(m.get("host_dwell_sec", 0)):.0f}s</strong></div>'
            f'    <div><span class="muted">预计 D90 LTV</span><strong>¥{float(m.get("est_ltv_d90_rmb", 0)):.2f}</strong></div>'
            f'  </div>'
            f'</div>'
        )
    if not market_cards_html:
        market_cards_html = '<div class="empty-box" style="grid-column:1/-1;">点击右上角「立即刷新拉数」加载俄罗斯（RU）与巴西（BR）双市场独立余额与 7 日数据。</div>'

    # 2. Campaign comparison rows (with per-campaign Start/Pause toggle button)
    camp_rows = ""
    for c in campaigns:
        cpi = _fmt_rmb(c.get("cpi_rmb"))
        act = _fmt_rmb(c.get("activation_cpa_rmb"))
        csr = f'{float(c["clone_success_rate"]) * 100:.1f}%' if c.get("clone_success_rate") is not None else "--"
        ltv90 = float(c.get("est_ltv_d90_rmb", 0.0))
        act_v = c.get("activation_cpa_rmb")
        roi_txt = f"{ltv90 / float(act_v):.2f}x" if (act_v and float(act_v) > 0 and ltv90 > 0) else "--"
        plat_code = str(c.get("platform", ""))
        plat_tag = "VK Ads" if plat_code == "vk_ads" else ("Google Ads" if plat_code == "google_ads" else plat_code)
        c_status = str(c.get("status", ""))
        c_id = str(c.get("campaign_id", ""))
        c_name = str(c.get("campaign_name", ""))
        c_country = str(c.get("country", "")).upper()
        is_enabled = c_status == "ENABLED"
        next_state = "pause" if is_enabled else "enable"
        btn_cls = "btn-sm btn-danger" if is_enabled else "btn-sm btn-ok"
        btn_lbl = "⏸ 关闭" if is_enabled else "▶ 开启"
        confirm_verb = "关闭（暂停投放）" if is_enabled else "开启（恢复投放）"
        mode_hint = "当前为 DRY-RUN，仅记录演练；" if mode == "DRY-RUN" else "将直接调用广告平台 API 生效！"
        toggle_form = (
            f'<form method="post" action="/api/campaign/toggle" style="display:inline;" '
            f'onsubmit="return confirm(\'确认{confirm_verb}计划 {esc(c_name)}？{mode_hint}\')">'
            f'<input type="hidden" name="platform" value="{esc(plat_code)}" />'
            f'<input type="hidden" name="campaign_id" value="{esc(c_id)}" />'
            f'<input type="hidden" name="campaign_name" value="{esc(c_name)}" />'
            f'<input type="hidden" name="target_state" value="{next_state}" />'
            f'<button class="btn {btn_cls}" type="submit">{btn_lbl}</button>'
            f"</form>"
        )
        camp_rows += (
            f'<tr data-country="{esc(c_country)}">'
            f'<td><span class="pill info" style="margin-right:6px;">{esc(plat_tag)}</span>'
            f'<strong>{esc(c_name)}</strong>'
            f'<div class="muted">#{esc(c_id)} · {esc(c_country)} · <span class="pill {"ok" if is_enabled else "warn"}">{esc(c_status)}</span></div></td>'
            f'<td><strong>¥{float(c.get("spend_rmb", 0)):.2f}</strong> / ¥{float(c.get("daily_budget_rmb", 0)):.0f}</td>'
            f'<td>{int(c.get("installs", 0))} <span class="muted">({cpi})</span></td>'
            f'<td>{int(c.get("first_clone_launched", 0))} <span class="muted">({act})</span></td>'
            f'<td>{csr}</td>'
            f'<td>{float(c.get("host_pv", 0)):.1f} 页 / {float(c.get("host_dwell_sec", 0)):.0f}s</td>'
            f'<td>D30 ¥{float(c.get("est_ltv_d30_rmb", 0)):.2f}<div class="muted">D90 ¥{ltv90:.2f} · ROI {roi_txt}</div></td>'
            f'<td>{toggle_form}</td>'
            "</tr>"
        )
    if not camp_rows:
        camp_rows = '<tr><td colspan="8" class="muted" style="text-align:center;padding:24px;">尚无真实在投计划数据（点击右上角「立即刷新拉数」或补齐凭据后每 30 分钟自动更新）</td></tr>'

    # 3. Live Creatives A/B Comparison (Cards + Comparison Table, sortable via JS)
    live_creative_cards = ""
    live_creative_rows = ""
    for cr in live_creatives:
        v_key = str(cr.get("verdict", "pending"))
        v_label, v_cls = VERDICT_META.get(v_key, ("观察中", "muted"))
        thumb = str(cr.get("thumbnail_url", ""))
        thumb_html = (
            f'<img src="{esc(thumb)}" alt="{esc(str(cr.get("name", "")))}" loading="lazy" />'
            if thumb
            else '<div class="thumb-placeholder">无预览图</div>'
        )
        ctr_val = float(cr.get("ctr_pct", 0.0))
        cpc_val = cr.get("cpc_rmb")
        cpm_val = cr.get("cpm_rmb")
        spend_val = float(cr.get("spend_rmb", 0.0))
        spend_share = float(cr.get("spend_share_pct", 0.0))
        shows_val = int(cr.get("shows", 0))
        clicks_val = int(cr.get("clicks", 0))
        goals_val = int(cr.get("goals", 0))
        delta = cr.get("ctr_vs_avg_pct")
        delta_html = ""
        if delta is not None:
            d_cls = "ok" if float(delta) >= 0 else "err"
            delta_html = f'<span class="pill {d_cls}">CTR {float(delta):+.0f}% vs均值</span>'

        mod = str(cr.get("moderation_status", ""))
        deliv = str(cr.get("delivery", ""))
        mod_pill = f'<span class="pill {"ok" if mod == "allowed" else "warn"}">审核:{esc(mod or "-")}</span>'
        deliv_pill = f'<span class="pill {"ok" if deliv == "delivering" else "muted"}">{esc("投放中" if deliv == "delivering" else (deliv or "未起量"))}</span>'

        data_attrs = (
            f'data-spend="{spend_val}" data-ctr="{ctr_val}" data-cpc="{float(cpc_val) if cpc_val is not None else 9999}" '
            f'data-clicks="{clicks_val}" data-shows="{shows_val}" data-goals="{goals_val}" data-verdict="{esc(v_key)}"'
        )
        live_creative_cards += (
            f'<div class="ad-card" {data_attrs}>'
            f'  <div class="ad-thumb">{thumb_html}<span class="pill {v_cls} thumb-badge">{v_label}</span></div>'
            f'  <div class="ad-body">'
            f'    <div class="ad-head"><strong>{esc(str(cr.get("name", "")))}</strong><span class="muted">#{esc(str(cr.get("banner_id", "")))}</span></div>'
            f'    <div class="ad-title">{esc(str(cr.get("headline", "") or "（无标题）"))}</div>'
            f'    <div class="ad-copy">{esc(str(cr.get("body", "") or "（无正文）"))}</div>'
            f'    <div class="ad-pills">{mod_pill} {deliv_pill} {delta_html}</div>'
            f'    <div class="ad-metrics">'
            f'      <div><span class="muted">近7日消耗</span><strong>¥{spend_val:.2f}</strong></div>'
            f'      <div><span class="muted">曝光 / 点击</span><strong>{shows_val:,} / {clicks_val:,}</strong></div>'
            f'      <div><span class="muted">CTR</span><strong>{ctr_val:.2f}%</strong></div>'
            f'      <div><span class="muted">CPC / 转化</span><strong>{_fmt_rmb(cpc_val)} / {goals_val}</strong></div>'
            f'    </div>'
            f'    <div class="share-row"><span class="muted">消耗占比 {spend_share:.1f}%</span>'
            f'      <div class="bar sm"><span style="width:{min(100.0, spend_share):.1f}%"></span></div></div>'
            f'  </div>'
            f'</div>'
        )

        mini_thumb_html = f'<img src="{esc(thumb)}" class="mini-thumb" loading="lazy" />' if thumb else ""
        live_creative_rows += (
            f'<tr {data_attrs}>'
            f'<td><div class="row-media">'
            f"{mini_thumb_html}"
            f'<div><strong>{esc(str(cr.get("name", "")))}</strong><div class="muted">{esc(str(cr.get("headline", "")))}</div></div></div></td>'
            f'<td><span class="pill {v_cls}">{v_label}</span><div class="muted" style="margin-top:4px;">{esc(mod)} · {esc(deliv)}</div></td>'
            f'<td><strong>¥{spend_val:.2f}</strong><div class="muted">占比 {spend_share:.1f}%</div></td>'
            f'<td>{shows_val:,}</td>'
            f'<td>{clicks_val:,}</td>'
            f'<td><strong>{ctr_val:.2f}%</strong></td>'
            f'<td>{_fmt_rmb(cpc_val)}</td>'
            f'<td>{_fmt_rmb(cpm_val)}</td>'
            f'<td>{goals_val}</td>'
            "</tr>"
        )

    if not live_creative_cards:
        live_creative_cards = '<div class="empty-box" style="grid-column:1/-1;">尚未拉取到线上在投素材（点击右上角「立即刷新拉数」即可同步 VK Ads 全部在投素材与数据对比）</div>'
        live_creative_rows = '<tr><td colspan="9" class="muted" style="text-align:center;padding:22px;">暂无线上素材数据</td></tr>'

    # 4. Audit trail rows
    audit_rows = ""
    for a in data["recent_actions"]:
        ts = datetime.fromtimestamp(float(a["created_at"])).strftime("%m-%d %H:%M")
        tag = "DRY-RUN" if a["dry_run"] else "LIVE"
        sev = str(a["severity"])
        p_cls = "err" if sev == "P0" else ("info" if sev == "INFO" else "ok")
        audit_rows += (
            "<tr>"
            f"<td>{ts}</td>"
            f'<td><span class="pill {p_cls}">{esc(sev)} · {esc(str(a["action_type"]))}</span></td>'
            f'<td>{esc(str(a["campaign_name"]))} <span class="muted">({tag})</span></td>'
            f'<td>{esc(str(a["reason"]))}</td>'
            "</tr>"
        )
    if not audit_rows:
        audit_rows = '<tr><td colspan="4" class="muted" style="text-align:center;padding:18px;">暂无自动调优与配置变更记录</td></tr>'

    # 5. Local backup creative draft cards
    draft_cards = ""
    for cr in data["creatives"]:
        draft_cards += (
            '<div class="creative">'
            f'<div class="muted">{esc(cr["hook_type"])} · {esc(cr["source_file"])}</div>'
            f'<strong>{esc(cr["headline"])}</strong>'
            f'<div>{esc(cr["description"])}</div>'
            "</div>"
        )
    if not draft_cards:
        draft_cards = '<div class="muted">暂无本地备用文案草稿</div>'

    kill_btn = (
        '<form method="post" action="/api/resume" style="display:inline;"><button class="btn btn-ok" type="submit">恢复自动执行</button></form>'
        if killed
        else '<form method="post" action="/api/kill" style="display:inline;"><button class="btn btn-danger" type="submit">一键全局急停 (Kill Switch)</button></form>'
    )
    refresh_btn = '<form method="post" action="/api/refresh" style="display:inline;"><button class="btn btn-ghost" type="submit">↻ 立即刷新拉数</button></form>'

    active_platforms = set(g.get("ad_platforms") or [])
    vk_checked = "checked" if "vk_ads" in active_platforms else ""
    ga_checked = "checked" if "google_ads" in active_platforms else ""
    dry_selected = "selected" if g.get("dry_run", True) else ""
    live_selected = "selected" if not g.get("dry_run", True) else ""
    agg_selected = "selected" if g.get("vk_ads_attribution_mode") == "channel_aggregate" else ""
    camp_selected = "selected" if g.get("vk_ads_attribution_mode") == "campaign_name" else ""
    override_note = (
        '<span class="pill info">已启用 Web 运行时覆盖配置</span>'
        if data.get("has_overrides")
        else '<span class="pill muted">当前使用 .env 默认配置</span>'
    )
    flash_html = f'<div class="flash">{esc(flash_msg)}</div>' if flash_msg else ""

    ltv_cac = f'{f["ltv_cac_ratio"]:.2f}x' if f.get("ltv_cac_ratio") is not None else "--"
    ltv_cls = (
        "ok" if (f.get("ltv_cac_ratio") or 0) >= 1.0 else ("warn" if (f.get("ltv_cac_ratio") or 0) >= 0.6 else "muted")
    )

    last_run = esc(str(snap.get("updated_at") or "等待首次拉数"))
    trend_svg = _render_trend_svg(daily_trend)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Twin Space 自动化投流监控台</title>
<style>
  :root {{
    --bg:#f4f6fb; --card:#ffffff; --border:#e2e8f0; --ink:#0f172a; --muted:#64748b;
    --brand:#4f46e5; --brand-dark:#1e1b4b; --ok:#059669; --ok-bg:#ecfdf5;
    --warn:#b45309; --warn-bg:#fffbeb; --err:#dc2626; --err-bg:#fef2f2; --info:#2563eb; --info-bg:#eff6ff;
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Segoe UI",sans-serif; background:var(--bg); color:var(--ink); font-size:14px; line-height:1.5; }}
  .wrap {{ max-width:1200px; margin:0 auto; padding:18px 18px 56px; }}
  .top {{ display:flex; justify-content:space-between; align-items:center; gap:14px; flex-wrap:wrap; background:linear-gradient(135deg,#1e1b4b 0%,#312e81 100%); color:#fff; padding:20px 24px; border-radius:16px; margin-bottom:14px; box-shadow:0 8px 24px rgba(30,27,75,.14); }}
  .top h1 {{ margin:0; font-size:20px; letter-spacing:-.2px; }}
  .sub {{ font-size:12.5px; opacity:.86; margin-top:5px; }}
  .top-actions {{ display:flex; gap:8px; align-items:center; flex-wrap:wrap; }}
  .tabs {{ display:flex; gap:6px; background:#fff; padding:6px; border-radius:12px; border:1px solid var(--border); margin-bottom:16px; overflow-x:auto; }}
  .tab-btn {{ border:none; background:transparent; padding:9px 16px; border-radius:8px; font-weight:700; font-size:13.5px; color:var(--muted); cursor:pointer; white-space:nowrap; transition:.15s; }}
  .tab-btn:hover {{ color:var(--ink); background:#f8fafc; }}
  .tab-btn.active {{ background:var(--brand); color:#fff; }}
  .tab-panel {{ display:none; }}
  .tab-panel.active {{ display:block; }}
  .flash {{ background:#ecfdf5; border:1px solid #a7f3d0; color:#065f46; padding:10px 14px; border-radius:10px; margin-bottom:14px; font-weight:600; }}
  .diag {{ display:flex; justify-content:space-between; align-items:center; gap:12px; padding:14px 18px; border-radius:12px; margin-bottom:16px; border:1px solid; }}
  .diag.ok {{ background:var(--ok-bg); border-color:#a7f3d0; color:#065f46; }}
  .diag.warn {{ background:var(--warn-bg); border-color:#fde68a; color:#92400e; }}
  .diag.err {{ background:var(--err-bg); border-color:#fecaca; color:#991b1b; }}
  .diag.info {{ background:var(--info-bg); border-color:#bfdbfe; color:#1e40af; }}
  .diag-title {{ font-weight:800; font-size:14px; }}
  .diag-sub {{ font-size:13px; margin-top:2px; opacity:.92; }}
  .kpi-grid {{ display:grid; grid-template-columns:repeat(5,minmax(0,1fr)); gap:12px; margin-bottom:16px; }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:14px; padding:16px 18px; margin-bottom:16px; }}
  .card h3 {{ margin:0 0 12px; font-size:15px; display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap; }}
  .kpi {{ margin:0; position:relative; }}
  .kpi .lbl {{ font-size:12px; color:var(--muted); font-weight:600; }}
  .kpi .val {{ font-size:21px; font-weight:800; margin:4px 0 3px; letter-spacing:-.3px; }}
  .bar {{ height:8px; background:#e2e8f0; border-radius:99px; overflow:hidden; margin-top:8px; position:relative; }}
  .bar.sm {{ height:6px; margin-top:4px; }}
  .bar > span {{ display:block; height:100%; background:var(--brand); border-radius:99px; }}
  .bar .marker {{ position:absolute; top:0; bottom:0; width:2px; background:#dc2626; }}
  .funnel {{ display:grid; grid-template-columns:repeat(6,minmax(0,1fr)); gap:10px; }}
  .f-step {{ background:#f8fafc; border:1px solid var(--border); border-radius:12px; padding:12px; position:relative; }}
  .f-step .f-k {{ font-size:11.5px; color:var(--muted); font-weight:600; }}
  .f-step .f-v {{ font-size:20px; font-weight:800; margin:4px 0 2px; }}
  .f-step .f-r {{ font-size:12px; color:var(--brand); font-weight:700; }}
  .split-2 {{ display:grid; grid-template-columns:1.25fr 1fr; gap:16px; }}
  .legend {{ display:flex; gap:16px; font-size:12px; color:var(--muted); margin-top:6px; justify-content:flex-end; }}
  .legend i {{ display:inline-block; width:10px; height:10px; border-radius:3px; margin-right:5px; vertical-align:middle; }}
  .toolbar {{ display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap; margin-bottom:14px; }}
  .toolbar-group {{ display:flex; gap:8px; align-items:center; flex-wrap:wrap; }}
  select, input[type="number"], input[type="text"] {{ border:1px solid #cbd5e1; border-radius:8px; padding:7px 10px; font-size:13px; background:#fff; color:var(--ink); }}
  .ad-grid {{ display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:14px; }}
  .ad-card {{ border:1px solid var(--border); border-radius:14px; overflow:hidden; background:#fff; display:flex; flex-direction:column; transition:transform .12s,box-shadow .12s; }}
  .ad-card:hover {{ transform:translateY(-2px); box-shadow:0 8px 20px rgba(15,23,42,.08); }}
  .ad-thumb {{ position:relative; aspect-ratio:16/9; background:#0f172a; overflow:hidden; }}
  .ad-thumb img {{ width:100%; height:100%; object-fit:cover; display:block; }}
  .thumb-placeholder {{ color:#94a3b8; display:flex; align-items:center; justify-content:center; height:100%; font-size:13px; }}
  .thumb-badge {{ position:absolute; top:10px; left:10px; box-shadow:0 2px 8px rgba(0,0,0,.22); }}
  .ad-body {{ padding:14px; display:flex; flex-direction:column; gap:8px; flex:1; }}
  .ad-head {{ display:flex; justify-content:space-between; align-items:baseline; gap:6px; font-size:13px; }}
  .ad-title {{ font-weight:800; font-size:14.5px; color:#1e1b4b; }}
  .ad-copy {{ font-size:12.5px; color:#475569; min-height:36px; }}
  .ad-pills {{ display:flex; gap:5px; flex-wrap:wrap; }}
  .ad-metrics {{ display:grid; grid-template-columns:repeat(2,1fr); gap:8px; background:#f8fafc; border-radius:10px; padding:10px; font-size:12.5px; }}
  .ad-metrics strong {{ display:block; font-size:14px; color:var(--ink); }}
  .share-row {{ margin-top:auto; }}
  .row-media {{ display:flex; align-items:center; gap:10px; }}
  .mini-thumb {{ width:64px; height:36px; object-fit:cover; border-radius:6px; background:#0f172a; flex-shrink:0; }}
  .conn-grid {{ display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:10px; }}
  .conn-item {{ display:flex; justify-content:space-between; align-items:center; gap:10px; padding:12px 14px; border:1px solid var(--border); border-radius:10px; background:#f8fafc; }}
  .cfg-grid {{ display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:14px; }}
  .field {{ display:flex; flex-direction:column; gap:5px; }}
  .field label {{ font-size:12.5px; font-weight:700; color:#334155; }}
  .field .hint {{ font-size:11.5px; color:var(--muted); }}
  .checks {{ display:flex; gap:14px; align-items:center; padding:6px 0; }}
  .checks label {{ display:flex; align-items:center; gap:6px; font-weight:600; cursor:pointer; }}
  .pill {{ display:inline-block; padding:3px 9px; border-radius:999px; font-size:11.5px; font-weight:700; white-space:nowrap; }}
  .pill.ok {{ background:var(--ok-bg); color:var(--ok); }}
  .pill.warn {{ background:var(--warn-bg); color:var(--warn); }}
  .pill.err {{ background:var(--err-bg); color:var(--err); }}
  .pill.info {{ background:var(--info-bg); color:var(--info); }}
  .pill.muted {{ background:#f1f5f9; color:#64748b; }}
  .muted {{ color:var(--muted); font-size:12px; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th,td {{ text-align:left; padding:10px 10px; border-bottom:1px solid #eef2f7; vertical-align:middle; }}
  th {{ color:#475569; font-size:12px; background:#f8fafc; font-weight:700; }}
  .creatives {{ display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:10px; }}
  .creative {{ border:1px solid var(--border); border-radius:10px; padding:12px 14px; background:#f8fafc; font-size:13px; }}
  .creative strong {{ display:block; margin:4px 0; color:#312e81; }}
  .empty-box {{ padding:24px; text-align:center; color:var(--muted); background:#f8fafc; border:1px dashed #cbd5e1; border-radius:12px; }}
  .btn {{ border:none; border-radius:9px; padding:8px 14px; font-weight:700; font-size:13px; cursor:pointer; transition:.15s; }}
  .btn-sm {{ padding:5px 10px; font-size:12px; border-radius:7px; }}
  .market-grid {{ display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:14px; margin-bottom:16px; }}
  .market-card {{ background:#fff; border:1px solid var(--border); border-radius:14px; padding:16px 18px; display:flex; flex-direction:column; gap:12px; }}
  .market-head {{ display:flex; justify-content:space-between; align-items:flex-start; gap:10px; flex-wrap:wrap; }}
  .market-title {{ font-size:16px; font-weight:800; color:var(--ink); }}
  .market-bal-row {{ display:grid; grid-template-columns:1.25fr 1fr 1fr; gap:10px; background:#f8fafc; border:1px solid #e2e8f0; border-radius:10px; padding:10px 12px; }}
  .bal-val {{ font-size:17px; font-weight:800; color:#1e1b4b; margin-top:2px; }}
  .bal-sub {{ font-size:14px; font-weight:700; color:var(--ink); margin-top:2px; }}
  .market-metrics {{ display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:8px; font-size:12.5px; }}
  .market-metrics > div {{ background:#f8fafc; border-radius:8px; padding:8px 10px; }}
  .market-metrics strong {{ display:block; font-size:14px; margin-top:2px; color:var(--ink); }}
  @media (max-width:900px) {{ .market-grid {{ grid-template-columns:1fr; }} }}
  .btn-primary {{ background:var(--brand); color:#fff; }}
  .btn-primary:hover {{ background:#4338ca; }}
  .btn-danger {{ background:#ef4444; color:#fff; }}
  .btn-ok {{ background:#10b981; color:#fff; }}
  .btn-ghost {{ background:rgba(255,255,255,.14); color:#fff; border:1px solid rgba(255,255,255,.25); }}
  .btn-ghost:hover {{ background:rgba(255,255,255,.24); }}
  .btn-outline {{ background:#fff; color:var(--ink); border:1px solid #cbd5e1; }}
  .btn-outline.active {{ background:#eef2ff; border-color:var(--brand); color:var(--brand); }}
  @media (max-width:1040px) {{ .kpi-grid {{ grid-template-columns:repeat(2,1fr); }} .funnel {{ grid-template-columns:repeat(3,1fr); }} .ad-grid,.cfg-grid,.creatives {{ grid-template-columns:repeat(2,1fr); }} .split-2 {{ grid-template-columns:1fr; }} }}
  @media (max-width:680px) {{ .kpi-grid,.funnel,.ad-grid,.cfg-grid,.conn-grid,.creatives {{ grid-template-columns:1fr; }} }}
</style>
</head>
<body>
<div class="wrap">
  <div class="top">
    <div>
      <h1>Twin Space 自动化投流监控台</h1>
      <div class="sub">
        重点市场: <strong>🇷🇺 俄罗斯 (RU) · 🇧🇷 巴西 (BR)</strong>
        · 启用平台: <strong>{esc(",".join(data.get("ad_platforms") or []))}</strong>
        · 模式: <strong>{esc(mode)}</strong>
        · 状态: <strong>{"已急停 🛑" if killed else "运行中 ✅"}</strong>
        · 最近拉数: {last_run}
      </div>
    </div>
    <div class="top-actions">
      {refresh_btn}
      {kill_btn}
    </div>
  </div>

  {flash_html}

  <div class="tabs" role="tablist">
    <button class="tab-btn active" data-tab="overview" onclick="switchTab('overview')">📊 双市场总览 &amp; 漏斗</button>
    <button class="tab-btn" data-tab="creatives" onclick="switchTab('creatives')">🎨 在投素材对比 ({len(live_creatives)})</button>
    <button class="tab-btn" data-tab="config" onclick="switchTab('config')">⚙️ 策略与红线配置</button>
    <button class="tab-btn" data-tab="audit" onclick="switchTab('audit')">🧾 自动执行审计 ({len(data['recent_actions'])})</button>
  </div>

  <!-- TAB 1: OVERVIEW & FUNNEL -->
  <section id="tab-overview" class="tab-panel active">
    <div class="diag {esc(str(diag['level']))}">
      <div>
        <div class="diag-title">第一性原理瓶颈诊断：{esc(str(diag['title']))}</div>
        <div class="diag-sub">{esc(str(diag['advice']))}</div>
      </div>
      <span class="pill {esc(str(diag['level']))}">实时诊断</span>
    </div>

    <div class="market-grid">{market_cards_html}</div>

    <div class="kpi-grid">
      <div class="card kpi">
        <div class="lbl">当日消耗 / 日总上限</div>
        <div class="val">¥{total_spend:.2f} / ¥{cap:.0f}</div>
        <div class="bar"><span style="width:{pct:.1f}%"></span><div class="marker" style="left:{hard_pct:.1f}%" title="硬熔断线 ¥{hard_stop:.0f}"></div></div>
        <div class="muted" style="margin-top:4px;">硬熔断线 ¥{hard_stop:.0f} · 剩余 ¥{max(0.0, cap - total_spend):.2f}</div>
      </div>
      <div class="card kpi">
        <div class="lbl">前端获客（CTR / CPC / CPI）</div>
        <div class="val">{_fmt_pct(f['ctr_pct'])} · {_fmt_rmb(f['cpc_rmb'])}</div>
        <div class="muted">CPI <strong>{_fmt_rmb(f['cpi_rmb'])}</strong>（软上限 ≤ ¥{float(g['cpi_soft_cap_rmb']):.2f}）</div>
      </div>
      <div class="card kpi">
        <div class="lbl">首次激活成本 (CPA)</div>
        <div class="val" style="color:var(--err);">{_fmt_rmb(f['activation_cpa_rmb'])}</div>
        <div class="muted">绝对硬红线 ≤ ¥{float(g['activation_hard_cap_rmb']):.2f} · 激活率 {_fmt_pct(f['activation_rate_pct'])}</div>
      </div>
      <div class="card kpi">
        <div class="lbl">分身成功率 / D1 留存</div>
        <div class="val">{_fmt_pct(f['clone_success_rate_pct'])} / {_fmt_pct(f['d1_retention_pct'])}</div>
        <div class="muted">质量底线 ≥ {float(g['min_clone_success_rate'])*100:.0f}% · 留存底线 ≥ {float(g['min_d1_retention_rate'])*100:.0f}%</div>
      </div>
      <div class="card kpi">
        <div class="lbl">预估回本比 (D90 LTV / CPA)</div>
        <div class="val">{ltv_cac} <span class="pill {ltv_cls}" style="vertical-align:middle;">D90 ¥{float(f['est_ltv_d90_rmb']):.2f}</span></div>
        <div class="muted">预计 D30 Ad-LTV ¥{float(f['est_ltv_d30_rmb']):.2f}</div>
      </div>
    </div>

    <div class="card">
      <h3>全链路转化漏斗（曝光 → 点击 → 安装 → 创建分身 → 首次激活 → 留存）<span class="muted">一眼定位哪个环节掉量</span></h3>
      <div class="funnel">
        <div class="f-step"><div class="f-k">1. 近7日曝光</div><div class="f-v">{int(f['shows_7d']):,}</div><div class="f-r">素材触达</div></div>
        <div class="f-step"><div class="f-k">2. 近7日点击</div><div class="f-v">{int(f['clicks_7d']):,}</div><div class="f-r">CTR {_fmt_pct(f['ctr_pct'])}</div></div>
        <div class="f-step"><div class="f-k">3. 商店安装</div><div class="f-v">{int(f['installs']):,}</div><div class="f-r">CPI {_fmt_rmb(f['cpi_rmb'])}</div></div>
        <div class="f-step"><div class="f-k">4. 分身创建成功</div><div class="f-v">{int(f['clone_successes']):,}/{int(f['clone_attempts']):,}</div><div class="f-r">成功率 {_fmt_pct(f['clone_success_rate_pct'])}</div></div>
        <div class="f-step"><div class="f-k">5. 首次启动分身</div><div class="f-v">{int(f['activations']):,}</div><div class="f-r">激活CPA {_fmt_rmb(f['activation_cpa_rmb'])}</div></div>
        <div class="f-step"><div class="f-k">6. 次日功能留存</div><div class="f-v">{_fmt_pct(f['d1_retention_pct'])}</div><div class="f-r">D90 LTV ¥{float(f['est_ltv_d90_rmb']):.2f}</div></div>
      </div>
    </div>

    <div class="split-2">
      <div class="card">
        <h3>近 7 日消耗与点击趋势<span class="muted">观察起量节奏与素材疲劳</span></h3>
        {trend_svg}
      </div>
      <div class="card">
        <h3>外部链路健康状态<span class="muted">点击「策略与红线配置」调参</span></h3>
        <div style="display:flex;flex-direction:column;gap:8px;">{conn_rows}</div>
      </div>
    </div>

    <div class="card" style="overflow-x:auto;">
      <h3>
        <span>在投计划控制与对比（支持单计划开启 / 关闭）</span>
        <span class="toolbar-group">
          <button type="button" class="btn btn-sm btn-outline active" data-mfilter="ALL" onclick="filterMarket('ALL')">全部市场</button>
          <button type="button" class="btn btn-sm btn-outline" data-mfilter="RU" onclick="filterMarket('RU')">🇷🇺 俄罗斯</button>
          <button type="button" class="btn btn-sm btn-outline" data-mfilter="BR" onclick="filterMarket('BR')">🇧🇷 巴西</button>
        </span>
      </h3>
      <table>
        <thead><tr><th>计划</th><th>消耗 / 日预算</th><th>安装 (CPI)</th><th>首次激活 (CPA)</th><th>分身成功率</th><th>宿主停留</th><th>预计广告 LTV</th><th>启停操作</th></tr></thead>
        <tbody id="campaigns-tbody">{camp_rows}</tbody>
      </table>
    </div>
  </section>

  <!-- TAB 2: LIVE CREATIVES A/B COMPARISON -->
  <section id="tab-creatives" class="tab-panel">
    <div class="card">
      <h3>线上在投广告素材 A/B 数据对比（近 7 日）<span class="muted">看清哪张图/哪句俄语文案吸量、谁在吃预算</span></h3>
      <div class="toolbar">
        <div class="toolbar-group">
          <label class="muted">排序：</label>
          <select id="creative-sort" onchange="sortCreatives()">
            <option value="spend">按消耗从高到低</option>
            <option value="ctr">按 CTR 从高到低</option>
            <option value="cpc">按 CPC 从低到高</option>
            <option value="clicks">按点击数从高到低</option>
            <option value="shows">按曝光量从高到低</option>
          </select>
          <label class="muted">筛选：</label>
          <select id="creative-filter" onchange="sortCreatives()">
            <option value="all">全部素材</option>
            <option value="winner">🏆 胜出素材</option>
            <option value="fatigue">⚠️ 低CTR/需迭代</option>
            <option value="pending">⏳ 待起量</option>
            <option value="paused">⏸️ 已暂停</option>
          </select>
        </div>
        <div class="toolbar-group">
          <button type="button" class="btn btn-outline active" id="view-cards-btn" onclick="setCreativeView('cards')">卡片预览对比</button>
          <button type="button" class="btn btn-outline" id="view-table-btn" onclick="setCreativeView('table')">横向指标对比表</button>
        </div>
      </div>

      <div id="creative-cards-wrap" class="ad-grid">{live_creative_cards}</div>

      <div id="creative-table-wrap" style="display:none;overflow-x:auto;">
        <table>
          <thead><tr><th>素材 &amp; 标题</th><th>状态 / 判定</th><th>消耗 (占比)</th><th>曝光</th><th>点击</th><th>CTR</th><th>CPC</th><th>CPM</th><th>转化</th></tr></thead>
          <tbody id="creative-table-body">{live_creative_rows}</tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <h3>本地待上新备用素材库（已过商标合规预检）</h3>
      <div class="creatives">{draft_cards}</div>
    </div>
  </section>

  <!-- TAB 3: RUNTIME STRATEGY & GUARDRAILS CONFIG -->
  <section id="tab-config" class="tab-panel">
    <div class="card">
      <h3>策略与风控红线配置（保存即生效，无需改 .env 重启）{override_note}</h3>
      <form method="post" action="/api/config" onsubmit="return confirmConfigSubmit(this)">
        <div class="cfg-grid">
          <div class="field">
            <label for="cfg-dry-run">运行模式</label>
            <select id="cfg-dry-run" name="dry_run">
              <option value="true" {dry_selected}>DRY-RUN（仅巡检/推日报，不调写 API）</option>
              <option value="false" {live_selected}>LIVE 全自动（超红线自动停/调预算）</option>
            </select>
            <div class="hint">建议新账户/新归因前 24–48 小时保持 DRY-RUN 核数</div>
          </div>

          <div class="field">
            <label>启用广告平台</label>
            <div class="checks">
              <label><input type="checkbox" name="ad_platforms" value="vk_ads" {vk_checked} /> VK Ads（俄区 RuStore）</label>
              <label><input type="checkbox" name="ad_platforms" value="google_ads" {ga_checked} /> Google Ads（Play）</label>
            </div>
            <div class="hint">可单跑 VK Ads，也可双平台并行巡检</div>
          </div>

          <div class="field">
            <label for="cfg-attr-mode">VK Ads 归因口径</label>
            <select id="cfg-attr-mode" name="vk_ads_attribution_mode">
              <option value="channel_aggregate" {agg_selected}>channel_aggregate（俄区 RuStore 渠道总激活）</option>
              <option value="campaign_name" {camp_selected}>campaign_name（按计划名精准匹配）</option>
            </select>
            <div class="hint">未接 MyTracker/AppMetrica 前务必保持 channel_aggregate 防误熔断</div>
          </div>

          <div class="field">
            <label for="cfg-daily-cap">日总预算上限 (¥)</label>
            <input id="cfg-daily-cap" type="number" step="1" min="10" max="10000" name="daily_budget_cap_rmb" value="{float(g['daily_budget_cap_rmb']):.2f}" />
            <div class="hint">全账户自动扩量绝不超过此上限</div>
          </div>

          <div class="field">
            <label for="cfg-hard-stop">日消耗硬熔断线 (¥)</label>
            <input id="cfg-hard-stop" type="number" step="1" min="5" max="10000" name="daily_hard_stop_rmb" value="{float(g['daily_hard_stop_rmb']):.2f}" />
            <div class="hint">达到此金额立即暂停全部在投计划</div>
          </div>

          <div class="field">
            <label for="cfg-cpi-cap">CPI 软上限 (¥)</label>
            <input id="cfg-cpi-cap" type="number" step="0.1" min="0.2" max="100" name="cpi_soft_cap_rmb" value="{float(g['cpi_soft_cap_rmb']):.2f}" />
            <div class="hint">超软上限时结合激活成本与预计 D90 LTV 弹性评估</div>
          </div>

          <div class="field">
            <label for="cfg-act-cap">单激活成本绝对硬红线 (¥)</label>
            <input id="cfg-act-cap" type="number" step="0.1" min="0.5" max="200" name="activation_hard_cap_rmb" value="{float(g['activation_hard_cap_rmb']):.2f}" />
            <div class="hint">消耗 / 首次启动分身人数 超此红线直接熔断暂停</div>
          </div>

          <div class="field">
            <label for="cfg-csr">最低分身创建成功率 (%)</label>
            <input id="cfg-csr" type="number" step="1" min="10" max="99" name="min_clone_success_rate_pct" value="{float(g['min_clone_success_rate'])*100:.0f}" />
            <div class="hint">低于底线先降价 25%，低超 10 个百分点直接暂停</div>
          </div>

          <div class="field">
            <label for="cfg-d1">最低 D1 功能留存 (%)</label>
            <input id="cfg-d1" type="number" step="1" min="1" max="80" name="min_d1_retention_rate_pct" value="{float(g['min_d1_retention_rate'])*100:.0f}" />
            <div class="hint">跑满 72 小时且安装≥60 后淘汰低留存垃圾流量</div>
          </div>

          <div class="field">
            <label for="cfg-step">单次自动扩量步长 (%)</label>
            <input id="cfg-step" type="number" step="1" min="5" max="50" name="budget_step_pct_num" value="{float(g['budget_step_pct'])*100:.0f}" />
            <div class="hint">连续 3 天达标后每次加预算幅度（建议 15% 防打乱学习期）</div>
          </div>

          <div class="field">
            <label for="cfg-cool">防抖冷却时长 (小时)</label>
            <input id="cfg-cool" type="number" step="1" min="1" max="168" name="cooldown_hours" value="{int(g['cooldown_hours'])}" />
            <div class="hint">同计划两次非 P0 调优之间的最短间隔</div>
          </div>

          <div class="field">
            <label for="cfg-fx">美元兑人民币汇率 (USD→RMB)</label>
            <input id="cfg-fx" type="number" step="0.01" min="1" max="20" name="usd_to_rmb" value="{float(g['usd_to_rmb']):.2f}" />
            <div class="hint">VK Ads USD 消耗与预算按此汇率折算人民币红线</div>
          </div>
        </div>

        <div style="display:flex;gap:10px;margin-top:18px;flex-wrap:wrap;">
          <button class="btn btn-primary" type="submit">💾 保存配置并立即生效</button>
          <button class="btn btn-outline" type="submit" formaction="/api/config/reset" onclick="return confirm('确认恢复为 .env 默认配置？')">↺ 恢复 .env 默认值</button>
        </div>
      </form>
    </div>

    <div class="card">
      <h3>外部链路凭据与状态总览（密钥仅通过 .env 管理，页面不可读写密钥）</h3>
      <div class="conn-grid">{conn_rows}</div>
    </div>
  </section>

  <!-- TAB 4: AUDIT TRAIL -->
  <section id="tab-audit" class="tab-panel">
    <div class="card" style="overflow-x:auto;">
      <h3>全自动 API 操作与配置变更审计日志（最近 25 条）</h3>
      <table>
        <thead><tr><th>时间</th><th>级别 · 动作</th><th>对象</th><th>触发原因 / 变更详情</th></tr></thead>
        <tbody>{audit_rows}</tbody>
      </table>
    </div>
  </section>
</div>

<script>
function switchTab(name) {{
  document.querySelectorAll('.tab-panel').forEach(el => el.classList.remove('active'));
  document.querySelectorAll('.tab-btn').forEach(el => el.classList.toggle('active', el.dataset.tab === name));
  const panel = document.getElementById('tab-' + name);
  if (panel) panel.classList.add('active');
  if (history.replaceState) history.replaceState(null, '', '#' + name);
}}

function setCreativeView(mode) {{
  const isCards = mode === 'cards';
  document.getElementById('creative-cards-wrap').style.display = isCards ? 'grid' : 'none';
  document.getElementById('creative-table-wrap').style.display = isCards ? 'none' : 'block';
  document.getElementById('view-cards-btn').classList.toggle('active', isCards);
  document.getElementById('view-table-btn').classList.toggle('active', !isCards);
}}

function sortCreatives() {{
  const sortBy = document.getElementById('creative-sort').value;
  const filterBy = document.getElementById('creative-filter').value;
  const asc = sortBy === 'cpc';
  const reorder = (container, selector) => {{
    if (!container) return;
    const items = Array.from(container.querySelectorAll(selector));
    items.sort((a, b) => {{
      const av = parseFloat(a.dataset[sortBy] || '0');
      const bv = parseFloat(b.dataset[sortBy] || '0');
      return asc ? (av - bv) : (bv - av);
    }});
    items.forEach(el => {{
      const show = filterBy === 'all' || el.dataset.verdict === filterBy;
      el.style.display = show ? '' : 'none';
      container.appendChild(el);
    }});
  }};
  reorder(document.getElementById('creative-cards-wrap'), '.ad-card');
  reorder(document.getElementById('creative-table-body'), 'tr[data-verdict]');
}}

function filterMarket(country) {{
  document.querySelectorAll('[data-mfilter]').forEach(btn => {{
    btn.classList.toggle('active', btn.dataset.mfilter === country);
  }});
  const tbody = document.getElementById('campaigns-tbody');
  if (!tbody) return;
  tbody.querySelectorAll('tr[data-country]').forEach(row => {{
    row.style.display = (country === 'ALL' || row.dataset.country === country) ? '' : 'none';
  }});
}}

function confirmConfigSubmit(form) {{
  const modeSel = document.getElementById('cfg-dry-run');
  if (modeSel && modeSel.value === 'false') {{
    return confirm('确认切换到 LIVE 全自动模式？超红线时将自动调用广告平台 API 暂停计划或调整预算。');
  }}
  return true;
}}

(function initTab() {{
  const hash = (location.hash || '').replace('#', '');
  if (['overview', 'creatives', 'config', 'audit'].includes(hash)) switchTab(hash);
}})();
</script>
</body>
</html>"""


def parse_config_form(form: Dict[str, List[str]]) -> Dict[str, object]:
    """Parse HTML form fields from POST /api/config into validated override dictionary."""
    overrides: Dict[str, object] = {}
    if "dry_run" in form:
        overrides["dry_run"] = form["dry_run"][0].strip().lower() == "true"
    platforms = [p.strip().lower() for p in form.get("ad_platforms", []) if p.strip().lower() in {"vk_ads", "google_ads"}]
    if platforms:
        overrides["ad_platforms"] = platforms
    if "vk_ads_attribution_mode" in form:
        overrides["vk_ads_attribution_mode"] = form["vk_ads_attribution_mode"][0].strip().lower()

    for key in ("daily_budget_cap_rmb", "daily_hard_stop_rmb", "cpi_soft_cap_rmb", "activation_hard_cap_rmb", "usd_to_rmb", "cooldown_hours"):
        if key in form and form[key][0].strip() != "":
            overrides[key] = form[key][0].strip()

    if "min_clone_success_rate_pct" in form and form["min_clone_success_rate_pct"][0].strip() != "":
        overrides["min_clone_success_rate"] = round(float(form["min_clone_success_rate_pct"][0]) / 100.0, 4)
    if "min_d1_retention_rate_pct" in form and form["min_d1_retention_rate_pct"][0].strip() != "":
        overrides["min_d1_retention_rate"] = round(float(form["min_d1_retention_rate_pct"][0]) / 100.0, 4)
    if "budget_step_pct_num" in form and form["budget_step_pct_num"][0].strip() != "":
        overrides["budget_step_pct"] = round(float(form["budget_step_pct_num"][0]) / 100.0, 4)
    return overrides


def verify_basic_auth(auth_header: Optional[str], expected_password: str) -> bool:
    if not expected_password:
        return True
    if not auth_header or not auth_header.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
    except Exception:
        return False
    if ":" not in decoded:
        return False
    _, password = decoded.split(":", 1)
    return hmac.compare_digest(password, expected_password)


def start_dashboard_server(
    config: AppConfig,
    store: AuditStore,
    on_refresh: Optional[Callable[[AppConfig], None]] = None,
    on_toggle_campaign: Optional[Callable[[AppConfig, str, str, str, str], tuple[bool, str]]] = None,
) -> Optional[ThreadingHTTPServer]:
    if not config.dashboard_enabled:
        return None
    is_loopback = config.dashboard_host in {"127.0.0.1", "localhost", "::1"}
    if not config.dashboard_password and not is_loopback:
        logger.warning("DASHBOARD_PASSWORD is empty; refusing to expose dashboard on %s without password.", config.dashboard_host)
        return None

    class DashboardHandler(BaseHTTPRequestHandler):
        def _require_auth(self) -> bool:
            if verify_basic_auth(self.headers.get("Authorization"), config.dashboard_password):
                return True
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="TwinSpace Growth Monitor"')
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Authentication required")
            return False

        def _redirect(self, location: str) -> None:
            self.send_response(303)
            self.send_header("Location", location)
            self.end_headers()

        def do_GET(self):
            if not self._require_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            flash = qs.get("msg", [""])[0]
            payload = build_status_payload(config, store)
            if parsed.path == "/api/status":
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)
                return
            body = render_dashboard_html(payload, flash_msg=flash).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if not self._require_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw_body = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else ""

            if parsed.path == "/api/kill":
                store.set_killed(True)
                self._redirect("/?msg=" + urllib.parse.quote("已触发全局急停（Kill Switch）") + "#overview")
                return
            if parsed.path == "/api/resume":
                store.set_killed(False)
                self._redirect("/?msg=" + urllib.parse.quote("已解除急停，恢复自动巡检") + "#overview")
                return
            if parsed.path == "/api/config":
                form = urllib.parse.parse_qs(raw_body)
                overrides = parse_config_form(form)
                store.save_config_overrides(overrides)
                store.record_action(
                    OptimizationAction(
                        platform="system",
                        campaign_id="config",
                        campaign_name="策略与红线配置",
                        action_type="CONFIG_UPDATED",
                        severity="INFO",
                        reason=f"Web 配置已更新: {json.dumps(overrides, ensure_ascii=False)}",
                    ),
                    executed=True,
                    dry_run=bool(overrides.get("dry_run", config.dry_run)),
                )
                self._redirect("/?msg=" + urllib.parse.quote("配置已保存并在本轮及后续巡检生效") + "#config")
                return
            if parsed.path == "/api/config/reset":
                store.clear_config_overrides()
                store.record_action(
                    OptimizationAction(
                        platform="system",
                        campaign_id="config",
                        campaign_name="策略与红线配置",
                        action_type="CONFIG_RESET",
                        severity="INFO",
                        reason="已重置为 .env 默认配置",
                    ),
                    executed=True,
                    dry_run=config.dry_run,
                )
                self._redirect("/?msg=" + urllib.parse.quote("已恢复为 .env 默认配置") + "#config")
                return
            if parsed.path == "/api/campaign/toggle":
                form = urllib.parse.parse_qs(raw_body)
                plat = (form.get("platform", [""])[0] or "").strip().lower()
                cid = (form.get("campaign_id", [""])[0] or "").strip()
                cname = (form.get("campaign_name", [""])[0] or "").strip()
                tstate = (form.get("target_state", [""])[0] or "").strip().lower()
                if on_toggle_campaign is not None and plat and cid and tstate:
                    try:
                        _, msg = on_toggle_campaign(config, plat, cid, cname, tstate)
                    except Exception as exc:
                        logger.error("Manual campaign toggle failed: %s", exc)
                        msg = f"启停失败: {exc}"
                else:
                    msg = "参数不完整或未绑定启停回调"
                self._redirect("/?msg=" + urllib.parse.quote(msg) + "#overview")
                return
            if parsed.path == "/api/refresh":
                if on_refresh is not None:
                    try:
                        on_refresh(config)
                        msg = "已拉取最新广告计划、素材与分日趋势数据"
                    except Exception as exc:
                        logger.error("Manual refresh failed: %s", exc)
                        msg = f"拉取失败: {exc}"
                else:
                    msg = "当前模式未绑定实时拉数回调"
                self._redirect("/?msg=" + urllib.parse.quote(msg) + "#overview")
                return
            self._redirect("/")

        def log_message(self, fmt, *args):
            logger.debug("dashboard %s", fmt % args)

    server = ThreadingHTTPServer((config.dashboard_host, config.dashboard_port), DashboardHandler)
    thread = threading.Thread(target=server.serve_forever, name="growth-dashboard", daemon=True)
    thread.start()
    logger.info("Started operations dashboard on http://%s:%d", config.dashboard_host, config.dashboard_port)
    return server
