from __future__ import annotations

from typing import Dict, List, Optional

from .ad_ltv_estimator import estimate_future_ad_ltv
from .config import AppConfig
from .models import AdLtvEstimate, CampaignPerformance, OptimizationAction


def evaluate_account_guardrails(
    campaigns: List[CampaignPerformance],
    config: AppConfig,
    in_cooldown_ids: Optional[set] = None,
) -> tuple[List[OptimizationAction], Dict[str, AdLtvEstimate]]:
    """
    Fully automated optimization engine strictly enforcing:
    1. Daily account spend hard stop (<= ¥200 cap, freeze at ¥195).
    2. Hard activation CPA cap (<= ¥3.00 per first_clone_launched).
    3. Clone creation success rate floor (>= 70%).
    4. Soft CPI cap (¥2.00) with elasticity when clone quality & estimated Ad-LTV are strong.
    5. Retention + Ad-LTV scaling with anti-flap cooldown and <= +15-20% budget steps.
    """
    cooldowns = in_cooldown_ids or set()
    actions: List[OptimizationAction] = []
    ltv_by_campaign: Dict[str, AdLtvEstimate] = {}

    for c in campaigns:
        ltv_by_campaign[c.campaign_id] = estimate_future_ad_ltv(c.host_usage, config.usd_to_rmb)

    # P0-1: Account-wide daily spend cap hard fuse (¥195 / ¥200)
    total_spend_rmb = sum(c.spend_rmb for c in campaigns)
    if total_spend_rmb >= config.daily_hard_stop_rmb:
        for c in campaigns:
            if c.status == "ENABLED":
                actions.append(
                    OptimizationAction(
                        platform=c.platform,
                        campaign_id=c.campaign_id,
                        campaign_name=c.campaign_name,
                        action_type="PAUSE_CAMPAIGN",
                        severity="P0",
                        reason=(
                            f"当日总消耗 ¥{total_spend_rmb:.2f} 已达硬熔断线 ¥{config.daily_hard_stop_rmb:.2f}"
                            f"（上限 ¥{config.daily_budget_cap_rmb:.2f}），自动冻结待次日恢复"
                        ),
                        metrics_snapshot={"total_spend_rmb": round(total_spend_rmb, 2)},
                    )
                )
        return actions, ltv_by_campaign

    enabled_campaigns = [c for c in campaigns if c.status == "ENABLED"]
    if not enabled_campaigns:
        return actions, ltv_by_campaign

    # Average estimated D90 Ad-LTV across active campaigns for soft CPI elasticity check
    avg_d90_ltv = sum(ltv_by_campaign[c.campaign_id].estimated_ltv_d90_rmb for c in enabled_campaigns) / len(enabled_campaigns)

    for c in enabled_campaigns:
        ltv = ltv_by_campaign[c.campaign_id]
        cpi = c.cpi_rmb
        act_cpa = c.activation_cpa_rmb
        csr = c.clone_success_rate

        snapshot = {
            "country": c.country,
            "spend_rmb": round(c.spend_rmb, 2),
            "installs": c.installs,
            "cpi_rmb": round(cpi, 2) if cpi is not None else None,
            "activation_cpa_rmb": round(act_cpa, 2) if act_cpa is not None else None,
            "clone_success_rate": round(csr, 3) if csr is not None else None,
            "d1_retention": round(c.d1_retention, 3),
            "host_pv": round(c.host_usage.avg_host_page_views_per_day, 1),
            "host_dwell_sec": round(c.host_usage.avg_host_dwell_sec_per_day, 0),
            "est_ltv_d30_rmb": ltv.estimated_ltv_d30_rmb,
            "est_ltv_d90_rmb": ltv.estimated_ltv_d90_rmb,
        }

        # P0-2: Absolute activation cost hard cap (> ¥3.00 or spent >= ¥9 with 0 activations)
        if c.first_clone_launched == 0 and c.spend_rmb >= max(9.0, config.activation_hard_cap_rmb * 3.0):
            actions.append(
                OptimizationAction(
                    platform=c.platform,
                    campaign_id=c.campaign_id,
                    campaign_name=c.campaign_name,
                    action_type="PAUSE_CAMPAIGN",
                    severity="P0",
                    reason=f"已消耗 ¥{c.spend_rmb:.2f} 但首次分身激活为 0，触发 ¥{config.activation_hard_cap_rmb:.2f} 激活绝对红线熔断",
                    metrics_snapshot=snapshot,
                )
            )
            continue

        if (
            act_cpa is not None
            and act_cpa > config.activation_hard_cap_rmb
            and (c.spend_rmb >= config.min_spend_for_hard_stop_rmb or c.installs >= config.min_installs_for_hard_stop)
        ):
            actions.append(
                OptimizationAction(
                    platform=c.platform,
                    campaign_id=c.campaign_id,
                    campaign_name=c.campaign_name,
                    action_type="PAUSE_CAMPAIGN",
                    severity="P0",
                    reason=(
                        f"单激活成本 ¥{act_cpa:.2f} 超过绝对红线 ¥{config.activation_hard_cap_rmb:.2f}"
                        f"（消耗 ¥{c.spend_rmb:.2f} / 激活 {c.first_clone_launched} 人），自动暂停"
                    ),
                    metrics_snapshot=snapshot,
                )
            )
            continue

        # P0-3: Clone creation success rate floor (< 70%)
        if (
            csr is not None
            and c.clone_attempts >= config.min_clone_attempts_for_quality_rule
            and csr < config.min_clone_success_rate
        ):
            if csr < (config.min_clone_success_rate - 0.10):
                actions.append(
                    OptimizationAction(
                        platform=c.platform,
                        campaign_id=c.campaign_id,
                        campaign_name=c.campaign_name,
                        action_type="PAUSE_CAMPAIGN",
                        severity="P0",
                        reason=(
                            f"分身创建成功率 {csr * 100:.1f}% 严重低于 {config.min_clone_success_rate * 100:.0f}% 红线"
                            f"（{c.clone_successes}/{c.clone_attempts}），立即暂停并通知研发排查机型/系统失败码"
                        ),
                        metrics_snapshot=snapshot,
                    )
                )
            else:
                actions.append(
                    OptimizationAction(
                        platform=c.platform,
                        campaign_id=c.campaign_id,
                        campaign_name=c.campaign_name,
                        action_type="ADJUST_BID",
                        severity="P0",
                        bid_delta_pct=-0.25,
                        reason=(
                            f"分身创建成功率 {csr * 100:.1f}% 低于 {config.min_clone_success_rate * 100:.0f}% 红线，"
                            "自动降出价 25% 并推送研发告警"
                        ),
                        metrics_snapshot=snapshot,
                    )
                )
            continue

        # Cooldown protects non-P0 tuning from thrashing Google UAC learning phase
        if c.campaign_id in cooldowns:
            continue

        # P1-1: Soft CPI cap (> ¥2.00) with quality & host Ad-LTV elasticity
        if cpi is not None and cpi > config.cpi_soft_cap_rmb and c.installs >= config.min_installs_for_cpi_rule:
            high_value_override = (
                (csr is None or csr >= config.min_clone_success_rate)
                and (act_cpa is not None and act_cpa <= config.activation_hard_cap_rmb)
                and c.host_usage.avg_host_page_views_per_day >= 5.0
                and c.host_usage.avg_host_dwell_sec_per_day >= 60.0
                and ltv.estimated_ltv_d90_rmb >= avg_d90_ltv
                and ltv.estimated_ltv_d90_rmb >= (act_cpa * 0.60)
            )
            if high_value_override:
                actions.append(
                    OptimizationAction(
                        platform=c.platform,
                        campaign_id=c.campaign_id,
                        campaign_name=c.campaign_name,
                        action_type="ADJUST_BID",
                        severity="P1",
                        bid_delta_pct=-0.10,
                        reason=(
                            f"CPI ¥{cpi:.2f} 略超 ¥{config.cpi_soft_cap_rmb:.2f} 软上限，但激活成本 ¥{act_cpa:.2f}≤¥3、"
                            f"成功率 {(csr or 0)*100:.1f}% 且预计 D90 广告 LTV ¥{ltv.estimated_ltv_d90_rmb:.2f} 优异，"
                            "弹性保留并仅微降出价 10%"
                        ),
                        metrics_snapshot=snapshot,
                    )
                )
            else:
                actions.append(
                    OptimizationAction(
                        platform=c.platform,
                        campaign_id=c.campaign_id,
                        campaign_name=c.campaign_name,
                        action_type="PAUSE_CAMPAIGN",
                        severity="P1",
                        reason=(
                            f"CPI ¥{cpi:.2f} 超过 ¥{config.cpi_soft_cap_rmb:.2f} 软上限且预计 D90 广告 LTV "
                            f"¥{ltv.estimated_ltv_d90_rmb:.2f} 不足以支撑溢价，自动暂停"
                        ),
                        metrics_snapshot=snapshot,
                    )
                )
            continue

        # P1-2: Cheap-but-low-quality traffic filter (low D1 retention or near-zero host dwell)
        if c.installs >= config.min_installs_for_retention_rule and c.hours_running >= 72.0:
            if c.d1_retention < config.min_d1_retention_rate or (
                c.host_usage.avg_host_dwell_sec_per_day < 20.0 and ltv.estimated_ltv_d30_rmb < 1.0
            ):
                actions.append(
                    OptimizationAction(
                        platform=c.platform,
                        campaign_id=c.campaign_id,
                        campaign_name=c.campaign_name,
                        action_type="PAUSE_CAMPAIGN",
                        severity="P1",
                        reason=(
                            f"低质流量淘汰：D1 留存 {c.d1_retention * 100:.1f}%、宿主日均停留 "
                            f"{c.host_usage.avg_host_dwell_sec_per_day:.0f}s、预计 D30 Ad-LTV ¥{ltv.estimated_ltv_d30_rmb:.2f}，自动暂停"
                        ),
                        metrics_snapshot=snapshot,
                    )
                )
                continue

        # P2: Scale winning campaigns within ¥200 total daily budget guardrail
        if (
            cpi is not None
            and act_cpa is not None
            and csr is not None
            and c.days_stable >= 3
            and cpi <= config.cpi_soft_cap_rmb
            and act_cpa <= (config.activation_hard_cap_rmb * 0.85)
            and csr >= max(config.min_clone_success_rate, 0.75)
            and c.d1_retention >= max(config.min_d1_retention_rate, 0.22)
            and c.host_usage.avg_host_dwell_sec_per_day >= 45.0
            and ltv.estimated_ltv_d90_rmb >= (cpi * 0.80)
        ):
            total_budget_rmb = sum(item.daily_budget_rmb for item in enabled_campaigns)
            headroom = max(0.0, config.daily_budget_cap_rmb - total_budget_rmb)
            step = round(c.daily_budget_rmb * config.budget_step_pct, 2)
            increase = min(step, headroom)
            if increase >= 5.0:
                new_budget = round(c.daily_budget_rmb + increase, 2)
                actions.append(
                    OptimizationAction(
                        platform=c.platform,
                        campaign_id=c.campaign_id,
                        campaign_name=c.campaign_name,
                        action_type="ADJUST_BUDGET",
                        severity="P2",
                        new_budget_rmb=new_budget,
                        reason=(
                            f"优质放量：CPI ¥{cpi:.2f}、激活 ¥{act_cpa:.2f}、成功率 {csr * 100:.1f}%、"
                            f"预计 D90 Ad-LTV ¥{ltv.estimated_ltv_d90_rmb:.2f}，按步长扩预算至 ¥{new_budget:.2f}/天"
                        ),
                        metrics_snapshot=snapshot,
                    )
                )

    return actions, ltv_by_campaign
