from __future__ import annotations

import argparse
import logging
import time
from datetime import datetime
from typing import Dict, List, Union

from .ad_ltv_estimator import estimate_future_ad_ltv
from .ads.base import AdPlatformAdapter
from .ads.google_ads_adapter import GoogleAdsAdapter
from .ads.vk_ads_adapter import VkAdsAdapter
from .audit_store import AuditStore
from .bigquery_client import BigQueryAnalyticsClient, aggregate_channel_quality
from .config import AppConfig
from .creative_pipeline import export_verified_brazil_pack, generate_brazil_ai_variants
from .dashboard import start_dashboard_server
from .models import CampaignPerformance, HostUsageMetrics, OptimizationAction
from .rules_engine import evaluate_account_guardrails
from .telegram_bot import TelegramNotifier, format_daily_report

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("growth-automation")


def build_demo_campaigns() -> List[CampaignPerformance]:
    """Synthetic Brazil campaigns to verify rules, Ad-LTV estimation, and Telegram reporting offline."""
    return [
        CampaignPerformance(
            platform="google_ads",
            campaign_id="br_uac_001",
            campaign_name="ga_br_pt_worklife_clone_v1",
            country="BR",
            status="ENABLED",
            daily_budget_rmb=100.0,
            spend_rmb=92.0,
            installs=58,
            clone_attempts=52,
            clone_successes=42,
            first_clone_launched=40,
            d1_retention=0.31,
            d7_retention=0.14,
            hours_running=96.0,
            days_stable=4,
            host_usage=HostUsageMetrics(
                country="BR",
                dau=58,
                avg_host_sessions_per_day=3.8,
                avg_host_page_views_per_day=7.6,
                avg_host_dwell_sec_per_day=105.0,
                avg_clone_launches_per_day=3.4,
                d1_retention=0.31,
                d7_retention=0.14,
            ),
        ),
        CampaignPerformance(
            platform="google_ads",
            campaign_id="br_uac_002",
            campaign_name="ga_br_pt_broad_test_v2",
            country="BR",
            status="ENABLED",
            daily_budget_rmb=80.0,
            spend_rmb=64.0,
            installs=24,
            clone_attempts=22,
            clone_successes=16,
            first_clone_launched=15,
            d1_retention=0.22,
            d7_retention=0.08,
            hours_running=48.0,
            days_stable=2,
            host_usage=HostUsageMetrics(
                country="BR",
                dau=24,
                avg_host_sessions_per_day=2.1,
                avg_host_page_views_per_day=4.2,
                avg_host_dwell_sec_per_day=48.0,
                avg_clone_launches_per_day=1.8,
                d1_retention=0.22,
                d7_retention=0.08,
            ),
        ),
    ]


def build_adapters(config: AppConfig, store: AuditStore) -> Dict[str, AdPlatformAdapter]:
    adapters: Dict[str, AdPlatformAdapter] = {}
    for name in config.ad_platforms:
        if name == "google_ads":
            adapters["google_ads"] = GoogleAdsAdapter(config)
        elif name == "vk_ads":
            adapters["vk_ads"] = VkAdsAdapter(config, store=store)
        else:
            logger.warning("Unknown ad platform in AD_PLATFORMS: %s (ignored)", name)
    if not adapters:
        adapters["google_ads"] = GoogleAdsAdapter(config)
    return adapters


def _apportion_channel_quality(
    agg: Dict[str, object],
    share: float,
    country: str,
) -> Dict[str, object]:
    if not agg:
        return {}
    return {
        "installs": int(round(int(agg.get("installs", 0)) * share)),
        "clone_attempts": int(round(int(agg.get("clone_attempts", 0)) * share)),
        "clone_successes": int(round(int(agg.get("clone_successes", 0)) * share)),
        "first_clone_launched": int(round(int(agg.get("first_clone_launched", 0)) * share)),
        "d1_retention": float(agg.get("d1_retention", 0.0)),
        "d7_retention": float(agg.get("d7_retention", 0.0)),
        "host_usage": agg.get("host_usage") or HostUsageMetrics(country=country),
    }


def collect_live_campaigns(
    config: AppConfig,
    ads: Union[AdPlatformAdapter, Dict[str, AdPlatformAdapter]],
    bq: BigQueryAnalyticsClient,
) -> List[CampaignPerformance]:
    adapters: Dict[str, AdPlatformAdapter] = (
        ads if isinstance(ads, dict) else {ads.platform_name: ads}
    )
    campaigns: List[CampaignPerformance] = []
    for platform_name, adapter in adapters.items():
        spend_rows = adapter.fetch_campaign_spend(days=1)
        if not spend_rows:
            continue
        if platform_name == "vk_ads":
            platform_country = config.vk_ads_country
            channel_filter = config.vk_ads_bq_channel_filter
            use_channel_agg = config.vk_ads_attribution_mode == "channel_aggregate"
        else:
            platform_country = config.target_countries[0]
            channel_filter = config.bq_channel_filter
            use_channel_agg = False

        quality_map = bq.fetch_campaign_quality(
            lookback_days=7,
            countries=[platform_country],
            channel_filter=channel_filter,
        )
        agg_quality = aggregate_channel_quality(quality_map, platform_country) if use_channel_agg else {}
        active_rows = [r for r in spend_rows if str(r.get("status", "")) == "ENABLED"] or spend_rows
        total_active_spend = sum(float(r.get("spend_rmb", 0.0)) for r in active_rows)

        for row in spend_rows:
            name = str(row["campaign_name"])
            q = quality_map.get(name, {})
            if not q and use_channel_agg and agg_quality:
                if len(active_rows) <= 1:
                    share = 1.0 if row in active_rows else 0.0
                elif total_active_spend > 0:
                    share = float(row.get("spend_rmb", 0.0)) / total_active_spend
                else:
                    share = (1.0 / len(active_rows)) if row in active_rows else 0.0
                q = _apportion_channel_quality(agg_quality, share, platform_country)
            host_usage = q.get("host_usage") or HostUsageMetrics(country=platform_country)
            campaigns.append(
                CampaignPerformance(
                    platform=str(row.get("platform") or platform_name),
                    campaign_id=str(row["campaign_id"]),
                    campaign_name=name,
                    country=platform_country,
                    status=str(row["status"]),
                    daily_budget_rmb=float(row["daily_budget_rmb"]),
                    spend_rmb=float(row["spend_rmb"]),
                    installs=int(q.get("installs", 0)),
                    clone_attempts=int(q.get("clone_attempts", 0)),
                    clone_successes=int(q.get("clone_successes", 0)),
                    first_clone_launched=int(q.get("first_clone_launched", 0)),
                    d1_retention=float(q.get("d1_retention", 0.0)),
                    d7_retention=float(q.get("d7_retention", 0.0)),
                    host_usage=host_usage,
                )
            )
    return campaigns


def collect_platform_extras(
    adapters: Dict[str, AdPlatformAdapter],
    days: int = 7,
) -> tuple[List[Dict[str, object]], List[Dict[str, object]], Dict[str, Dict[str, object]]]:
    """Collect live ad creative comparisons, 7-day trend points, and real-time account balances."""
    live_creatives: List[Dict[str, object]] = []
    daily_trend: List[Dict[str, object]] = []
    account_balances: Dict[str, Dict[str, object]] = {}
    for name, adapter in adapters.items():
        if hasattr(adapter, "fetch_creative_performance"):
            try:
                live_creatives.extend(adapter.fetch_creative_performance(days=days))
            except Exception as exc:
                logger.warning("Failed to fetch live creative performance from %s: %s", name, exc)
        if hasattr(adapter, "fetch_daily_trend"):
            try:
                daily_trend.extend(adapter.fetch_daily_trend(days=days))
            except Exception as exc:
                logger.warning("Failed to fetch daily trend from %s: %s", name, exc)
        if hasattr(adapter, "fetch_account_balance"):
            try:
                bal = adapter.fetch_account_balance()
                if bal:
                    account_balances[name] = bal
            except Exception as exc:
                logger.warning("Failed to fetch account balance from %s: %s", name, exc)
    return live_creatives, daily_trend, account_balances


def build_market_summaries(
    config: AppConfig,
    bq: BigQueryAnalyticsClient,
    campaigns: List[CampaignPerformance],
    live_creatives: List[Dict[str, object]],
    account_balances: Dict[str, Dict[str, object]],
) -> List[Dict[str, object]]:
    """
    Build clear per-market cards for both focus markets (RU · VK Ads/RuStore and BR · Google Ads/Play),
    always showing live wallet balance, campaign status, and 7-day BigQuery funnel metrics even when 0 campaigns are active.
    """
    market_specs = [
        {
            "country": config.vk_ads_country or "RU",
            "label": "俄罗斯 · RuStore",
            "flag": "🇷🇺",
            "platform": "vk_ads",
            "platform_label": "VK Ads",
            "channel": config.vk_ads_bq_channel_filter or "rustore",
            "attribution_mode": config.vk_ads_attribution_mode,
        },
        {
            "country": (config.target_countries[0] if config.target_countries else "BR"),
            "label": "巴西 · Google Play",
            "flag": "🇧🇷",
            "platform": "google_ads",
            "platform_label": "Google Ads",
            "channel": config.bq_channel_filter or "play",
            "attribution_mode": "campaign_name",
        },
    ]

    summaries: List[Dict[str, object]] = []
    for spec in market_specs:
        plat = spec["platform"]
        cc = spec["country"]
        m_camps = [c for c in campaigns if c.platform == plat or c.country.upper() == cc.upper()]
        m_creatives = [cr for cr in live_creatives if cr.get("platform") == plat]
        bal = account_balances.get(plat) or {}

        q_map = bq.fetch_campaign_quality(lookback_days=7, countries=[cc], channel_filter=spec["channel"])
        agg = aggregate_channel_quality(q_map, cc) if q_map else {}
        usage = agg.get("host_usage") if isinstance(agg.get("host_usage"), HostUsageMetrics) else HostUsageMetrics(country=cc)
        ltv = estimate_future_ad_ltv(usage, config.usd_to_rmb)

        enabled_camps = [c for c in m_camps if c.status == "ENABLED"]
        daily_budget_rmb = round(sum(c.daily_budget_rmb for c in enabled_camps), 2)
        spend_today_rmb = round(sum(c.spend_rmb for c in m_camps), 2)
        shows_7d = sum(int(cr.get("shows", 0)) for cr in m_creatives)
        clicks_7d = sum(int(cr.get("clicks", 0)) for cr in m_creatives)
        ctr_pct = round((clicks_7d / shows_7d) * 100.0, 2) if shows_7d > 0 else None

        installs_7d = int(agg.get("installs", 0))
        attempts_7d = int(agg.get("clone_attempts", 0))
        successes_7d = int(agg.get("clone_successes", 0))
        activations_7d = int(agg.get("first_clone_launched", 0))
        csr_pct = round((successes_7d / attempts_7d) * 100.0, 1) if attempts_7d > 0 else None
        act_rate_pct = round((activations_7d / installs_7d) * 100.0, 1) if installs_7d > 0 else None
        d1_pct = round(float(agg.get("d1_retention", 0.0)) * 100.0, 1) if installs_7d > 0 else None

        balance_rmb = bal.get("balance_rmb")
        runway_days = (
            round(float(balance_rmb) / daily_budget_rmb, 1)
            if (balance_rmb is not None and daily_budget_rmb > 0)
            else None
        )
        summaries.append(
            {
                "country": cc,
                "label": spec["label"],
                "flag": spec["flag"],
                "platform": plat,
                "platform_label": spec["platform_label"],
                "platform_enabled": plat in config.ad_platforms,
                "channel": spec["channel"],
                "attribution_mode": spec["attribution_mode"],
                "account_id": str(bal.get("account_id") or (config.vk_ads_account_id if plat == "vk_ads" else config.google_ads_customer_id)),
                "account_type": str(bal.get("account_type") or ("自然人" if plat == "vk_ads" else "企业")),
                "currency": str(bal.get("currency") or (config.vk_ads_currency if plat == "vk_ads" else config.google_ads_currency)),
                "balance_account": bal.get("available_account"),
                "balance_rmb": balance_rmb,
                "runway_days": runway_days,
                "total_campaigns": len(m_camps),
                "enabled_campaigns": len(enabled_camps),
                "live_creatives_count": len(m_creatives),
                "daily_budget_rmb": daily_budget_rmb,
                "spend_today_rmb": spend_today_rmb,
                "shows_7d": shows_7d,
                "clicks_7d": clicks_7d,
                "ctr_pct": ctr_pct,
                "installs_7d": installs_7d,
                "activations_7d": activations_7d,
                "activation_rate_pct": act_rate_pct,
                "clone_success_rate_pct": csr_pct,
                "d1_retention_pct": d1_pct,
                "host_pv": round(usage.avg_host_page_views_per_day, 1),
                "host_dwell_sec": round(usage.avg_host_dwell_sec_per_day, 0),
                "est_ltv_d30_rmb": ltv.estimated_ltv_d30_rmb,
                "est_ltv_d90_rmb": ltv.estimated_ltv_d90_rmb,
            }
        )
    return summaries


def toggle_campaign_state(
    config: AppConfig,
    store: AuditStore,
    platform: str,
    campaign_id: str,
    campaign_name: str,
    target_state: str,
) -> tuple[bool, str]:
    """Manually pause or resume a single campaign from the web console (respects DRY_RUN)."""
    effective = config.with_overrides(store.load_config_overrides())
    adapters = build_adapters(effective, store)
    adapter = adapters.get(platform)
    if adapter is None:
        return False, f"平台 {platform} 未启用，请先在「策略与红线配置」中勾选启用"

    want_enable = target_state.strip().lower() in {"enable", "enabled", "resume", "active", "start"}
    action_type = "MANUAL_RESUME_CAMPAIGN" if want_enable else "MANUAL_PAUSE_CAMPAIGN"
    verb = "开启" if want_enable else "关闭"
    reason = f"运营在 Web 控制台手动{verb}计划"
    ok = (
        adapter.resume_campaign(campaign_id, reason)
        if want_enable
        else adapter.pause_campaign(campaign_id, reason)
    )
    store.record_action(
        OptimizationAction(
            platform=platform,
            campaign_id=campaign_id,
            campaign_name=campaign_name or campaign_id,
            action_type=action_type,
            severity="INFO",
            reason=reason + ("（DRY-RUN 演练，未改动远端）" if effective.dry_run else "（已调用平台 API 生效）"),
        ),
        executed=ok,
        dry_run=effective.dry_run,
    )
    if effective.dry_run:
        return ok, f"[DRY-RUN 演练] 已模拟{verb}计划 {campaign_name or campaign_id}；如需真实启停请先在「策略与红线配置」切为 LIVE 模式。"
    if ok:
        run_cycle(config, demo=False, send_report=False)
        return True, f"已向 {platform} 发送{verb}指令（#{campaign_id}）并刷新最新状态。"
    return False, f"{verb}计划 #{campaign_id} 失败，请查看服务日志。"


def execute_actions(
    actions: List[OptimizationAction],
    ads: Union[AdPlatformAdapter, Dict[str, AdPlatformAdapter]],
    store: AuditStore,
    config: AppConfig,
) -> List[OptimizationAction]:
    if store.is_killed():
        logger.warning("Kill Switch is ACTIVE; skipping all automated write actions.")
        return []

    adapters: Dict[str, AdPlatformAdapter] = (
        ads if isinstance(ads, dict) else {ads.platform_name: ads}
    )
    executed_list: List[OptimizationAction] = []
    for action in actions:
        adapter = adapters.get(action.platform)
        if adapter is None:
            logger.error("No ad adapter registered for platform '%s'; skipping action on %s", action.platform, action.campaign_id)
            store.record_action(action, executed=False, dry_run=config.dry_run)
            continue
        ok = False
        if action.action_type == "PAUSE_CAMPAIGN":
            ok = adapter.pause_campaign(action.campaign_id, action.reason)
        elif action.action_type == "ADJUST_BUDGET" and action.new_budget_rmb is not None:
            ok = adapter.update_daily_budget(action.campaign_id, action.new_budget_rmb, action.reason)
        elif action.action_type == "ADJUST_BID" and action.bid_delta_pct is not None:
            ok = adapter.adjust_target_bid(action.campaign_id, action.bid_delta_pct, action.reason)
        store.record_action(action, executed=ok, dry_run=config.dry_run)
        if ok:
            executed_list.append(action)
    return executed_list


def handle_telegram_commands(notifier: TelegramNotifier, store: AuditStore, config: AppConfig) -> None:
    for chat_id, cmd in notifier.poll_commands():
        if not notifier.chat_id and chat_id:
            notifier.chat_id = chat_id
            store.set_flag("telegram_chat_id", chat_id)
            notifier.send_message(
                f"✅ Twin Space 投流系统已自动绑定本群（chat_id: {chat_id}）！\n"
                f"当前模式: {'DRY-RUN 演练' if config.dry_run else 'LIVE 全自动'} | 目标国: {','.join(config.target_countries)}\n"
                "随时可发：/status 查看状态 | /demo 发一条模拟日报 | /gen AI生成巴葡素材 | /kill 一键急停 | /resume 恢复"
            )
            if cmd == "/bind":
                continue
        if cmd == "/kill":
            store.set_killed(True)
            notifier.send_message(
                f"🛑 已触发全局急停（Kill Switch）：暂停所有广告平台 ({','.join(config.ad_platforms)}) 自动写操作，发送 /resume 恢复。"
            )
        elif cmd == "/resume":
            store.set_killed(False)
            notifier.send_message("✅ 已解除全局急停，恢复自动投流巡检与调优。")
        elif cmd == "/demo":
            demo_campaigns = build_demo_campaigns()
            demo_actions, demo_ltv = evaluate_account_guardrails(demo_campaigns, config)
            notifier.send_message(format_daily_report(demo_campaigns, demo_ltv, demo_actions, config))
        elif cmd == "/gen":
            notifier.send_message(f"🤖 正在调用 {config.llm_model} 生成合规巴葡(pt-BR)素材变体...")
            variants, saved = generate_brazil_ai_variants(config, count=3)
            if not variants:
                notifier.send_message("⚠️ AI 素材生成失败或未通过商标合规校验，请检查服务端日志。")
            else:
                lines = [f"✨ 已生成 {len(variants)} 条合规巴葡(pt-BR)素材（已存档）："]
                for idx, v in enumerate(variants, start=1):
                    lines.append(
                        f"\n{idx}. [{v.hook_type}]\n"
                        f"标题({len(v.headline)}字): {v.headline}\n"
                        f"描述({len(v.description)}字): {v.description}\n"
                        f"脚本: {v.video_script}"
                    )
                if saved:
                    lines.append(f"\n存档路径: {saved}")
                notifier.send_message("\n".join(lines))
        elif cmd == "/status":
            killed = "已急停 🛑" if store.is_killed() else "运行中 ✅"
            mode = "DRY-RUN" if config.dry_run else "LIVE 全自动"
            notifier.send_message(
                f"Twin Space 投流系统状态: {killed}\n模式: {mode}\n平台: {','.join(config.ad_platforms)}\n目标国: {','.join(config.target_countries)}\n"
                f"红线: 日耗≤¥{config.daily_budget_cap_rmb:.0f} | CPI≤¥{config.cpi_soft_cap_rmb:.2f} | "
                f"激活≤¥{config.activation_hard_cap_rmb:.2f} | 创建率≥{config.min_clone_success_rate*100:.0f}%"
            )


def run_cycle(config: AppConfig, demo: bool = False, send_report: bool = True, poll_tg: bool = False) -> str:
    store = AuditStore(config.state_db_path)
    effective_config = config.with_overrides(store.load_config_overrides())
    adapters = build_adapters(effective_config, store)
    bq = BigQueryAnalyticsClient(effective_config)
    notifier = TelegramNotifier(effective_config, dynamic_chat_id=store.get_flag("telegram_chat_id"))

    if poll_tg:
        handle_telegram_commands(notifier, store, effective_config)
    campaigns = build_demo_campaigns() if demo else collect_live_campaigns(effective_config, adapters, bq)
    live_creatives: List[Dict[str, object]] = []
    daily_trend: List[Dict[str, object]] = []
    account_balances: Dict[str, Dict[str, object]] = {}
    market_summaries: List[Dict[str, object]] = []
    if not demo:
        live_creatives, daily_trend, account_balances = collect_platform_extras(adapters, days=7)
        market_summaries = build_market_summaries(effective_config, bq, campaigns, live_creatives, account_balances)
    cooldowns = store.campaigns_in_cooldown(effective_config.cooldown_hours)
    actions, ltv_map = evaluate_account_guardrails(campaigns, effective_config, in_cooldown_ids=cooldowns)
    executed = execute_actions(actions, adapters, store, effective_config)

    store.save_snapshot(
        {
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "total_spend_rmb": round(sum(c.spend_rmb for c in campaigns), 2),
            "campaigns": [
                {
                    "platform": c.platform,
                    "campaign_id": c.campaign_id,
                    "campaign_name": c.campaign_name,
                    "country": c.country,
                    "status": c.status,
                    "daily_budget_rmb": c.daily_budget_rmb,
                    "spend_rmb": c.spend_rmb,
                    "installs": c.installs,
                    "cpi_rmb": c.cpi_rmb,
                    "clone_attempts": c.clone_attempts,
                    "clone_successes": c.clone_successes,
                    "first_clone_launched": c.first_clone_launched,
                    "activation_cpa_rmb": c.activation_cpa_rmb,
                    "clone_success_rate": c.clone_success_rate,
                    "d1_retention": c.d1_retention,
                    "d7_retention": c.d7_retention,
                    "host_pv": c.host_usage.avg_host_page_views_per_day,
                    "host_dwell_sec": c.host_usage.avg_host_dwell_sec_per_day,
                    "est_ltv_d30_rmb": ltv_map[c.campaign_id].estimated_ltv_d30_rmb,
                    "est_ltv_d90_rmb": ltv_map[c.campaign_id].estimated_ltv_d90_rmb,
                }
                for c in campaigns
            ],
            "live_creatives": live_creatives,
            "daily_trend": daily_trend,
            "account_balances": account_balances,
            "market_summaries": market_summaries,
        }
    )

    report = format_daily_report(campaigns, ltv_map, executed, effective_config)
    if send_report:
        notifier.send_message(report)
    elif executed:
        # Push real-time alert immediately whenever an automatic API action fires during 30-min guard checks.
        alert_lines = [f"⚡ Twin Space 自动执行回执 ({len(executed)} 项)："]
        for a in executed:
            alert_lines.append(f"- [{a.severity}] {a.action_type} · {a.campaign_name}: {a.reason}")
        notifier.send_message("\n".join(alert_lines))

    # Automatically replenish Brazil pt-BR creatives whenever a campaign is paused for inefficiency.
    if not demo and any(a.action_type == "PAUSE_CAMPAIGN" for a in executed):
        auto_replenish_creatives(effective_config, notifier, reason="检测到低效计划自动暂停，已自动补充新巴葡素材")
    return report


def auto_replenish_creatives(config: AppConfig, notifier: TelegramNotifier, reason: str = "每周定时刷新素材") -> None:
    variants, saved = generate_brazil_ai_variants(config, count=3)
    if not variants:
        return
    lines = [f"🎨 {reason}（共 {len(variants)} 条，已过商标合规预检）："]
    for idx, v in enumerate(variants, start=1):
        lines.append(f"{idx}. {v.headline} — {v.description}")
    if saved:
        lines.append(f"存档: {saved}")
    notifier.send_message("\n".join(lines))


def run_vk_check(config: AppConfig) -> str:
    """Strictly read-only verification of VK Ads OAuth2 token, cabinet identity, and campaigns."""
    store = AuditStore(config.state_db_path)
    vk = VkAdsAdapter(config, store=store)
    if not vk.is_configured():
        return "VK Ads 未配置：请在 .env 中填入 VK_ADS_CLIENT_ID 和 VK_ADS_CLIENT_SECRET。"
    user = vk.verify_account()
    rows = vk.fetch_campaign_spend(days=7)
    lines = [
        f"VK Ads 只读连通性检查通过 ({config.vk_ads_api_base})",
        f"- 账户 ID: {user.get('id')} | 用户名: {user.get('username')} | 状态: {user.get('status')}",
        f"- 币种: {user.get('currency')} | 目标国: {config.vk_ads_country} | BigQuery 渠道: {config.vk_ads_bq_channel_filter} | 归因模式: {config.vk_ads_attribution_mode}",
        f"- 运行模式: {'DRY-RUN (只读演练)' if config.dry_run else 'LIVE (允许写操作)'}",
        f"- 在查计划数 (active/blocked): {len(rows)}",
    ]
    for r in rows:
        lines.append(
            f"  * #{r['campaign_id']} {r['campaign_name']} [{r['status']}]"
            f" | 日预算 {r['currency']} {r['daily_budget_account']:.2f} (¥{r['daily_budget_rmb']:.2f})"
            f" | 近7日消耗 {r['currency']} {r['spend_account']:.2f} (¥{r['spend_rmb']:.2f})"
            f" | 曝光 {r['shows']} / 点击 {r['clicks']} / 转化 {r['conversions']:.0f}"
            f" | 出价模式 {r['autobidding_mode']} (max_price={r['max_price']:.2f})"
        )
    return "\n".join(lines)


def _load_dotenv_file(path: str = ".env") -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv(path)
        return
    except ImportError:
        pass
    import os

    if not os.path.isfile(path):
        return
    with open(path, "r", encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


def main() -> None:
    _load_dotenv_file(".env")

    parser = argparse.ArgumentParser(description="Twin Space Automated Growth Engine (Google Ads & VK Ads)")
    parser.add_argument("--demo", action="store_true", help="Run offline simulation with sample Brazil campaigns")
    parser.add_argument("--once", action="store_true", help="Run a single evaluation cycle and exit")
    parser.add_argument("--vk-check", action="store_true", help="Run strictly read-only VK Ads API connectivity check")
    parser.add_argument("--serve", action="store_true", help="Run initial data sync and start local web dashboard")
    parser.add_argument("--export-creatives", action="store_true", help="Validate & export Brazil pt-BR starter pack")
    parser.add_argument("--generate-creatives", action="store_true", help="Generate new pt-BR creatives via configured LLM")
    parser.add_argument("--daemon", action="store_true", help="Run continuously on schedule (30-min guard + daily report)")
    args = parser.parse_args()

    config = AppConfig.from_env()

    if args.vk_check:
        print(run_vk_check(config))
        return

    if args.export_creatives:
        path = export_verified_brazil_pack(config)
        print(f"Exported policy-checked Brazil pt-BR creative pack: {path}")
        return

    if args.generate_creatives:
        variants, path = generate_brazil_ai_variants(config, count=3)
        print(f"Generated {len(variants)} compliant pt-BR variants -> {path}")
        for v in variants:
            print(f"- [{v.hook_type}] {v.headline} | {v.description}")
        return

    if args.demo or args.once:
        report = run_cycle(config, demo=args.demo, send_report=not args.demo)
        print(report)
        return

    if args.serve:
        store = AuditStore(config.state_db_path)
        if not store.load_snapshot():
            run_cycle(config, demo=False, send_report=False)
        server = start_dashboard_server(
            config,
            store,
            on_refresh=lambda cfg: run_cycle(cfg, demo=False, send_report=False),
            on_toggle_campaign=lambda cfg, plat, cid, cname, state: toggle_campaign_state(cfg, store, plat, cid, cname, state),
        )
        if server is None:
            raise SystemExit("Dashboard failed to start (check DASHBOARD_ENABLED / DASHBOARD_PASSWORD).")
        print(f"Operations dashboard running at http://{config.dashboard_host}:{config.dashboard_port} (Ctrl+C to stop)")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            server.shutdown()
        return

    if args.daemon:
        import schedule

        store = AuditStore(config.state_db_path)
        notifier = TelegramNotifier(config, dynamic_chat_id=store.get_flag("telegram_chat_id"))
        start_dashboard_server(
            config,
            store,
            on_refresh=lambda cfg: run_cycle(cfg, demo=False, send_report=False),
            on_toggle_campaign=lambda cfg, plat, cid, cname, state: toggle_campaign_state(cfg, store, plat, cid, cname, state),
        )
        logger.info("Starting Twin Space growth automation daemon (countries=%s, dry_run=%s)", config.target_countries, config.dry_run)
        schedule.every(30).minutes.do(run_cycle, config=config, demo=False, send_report=False)
        schedule.every().day.at("09:00").do(run_cycle, config=config, demo=False, send_report=True)
        schedule.every().day.at("21:00").do(run_cycle, config=config, demo=False, send_report=True)
        schedule.every().monday.at("10:00").do(auto_replenish_creatives, config=config, notifier=notifier)
        while True:
            handle_telegram_commands(notifier, store, config)
            schedule.run_pending()
            time.sleep(5)

    parser.print_help()


if __name__ == "__main__":
    main()
