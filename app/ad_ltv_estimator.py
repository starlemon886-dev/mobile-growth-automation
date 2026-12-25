from __future__ import annotations

from typing import Dict, List

from .models import AdFormatPlan, AdLtvEstimate, HostUsageMetrics

# Benchmark Android utility eCPM (USD) by country for future AdMob/mediation planning.
COUNTRY_ECPM_USD: Dict[str, Dict[str, float]] = {
    "BR": {"app_open": 4.50, "banner_native": 0.45, "interstitial": 3.20, "rewarded": 6.50},
    "RU": {"app_open": 2.40, "banner_native": 0.30, "interstitial": 1.85, "rewarded": 3.80},
    "EG": {"app_open": 1.80, "banner_native": 0.22, "interstitial": 1.40, "rewarded": 3.00},
    "MA": {"app_open": 2.10, "banner_native": 0.25, "interstitial": 1.65, "rewarded": 3.40},
    "IQ": {"app_open": 1.90, "banner_native": 0.23, "interstitial": 1.50, "rewarded": 3.10},
    "SA": {"app_open": 9.50, "banner_native": 1.10, "interstitial": 7.20, "rewarded": 14.00},
    "AE": {"app_open": 10.20, "banner_native": 1.20, "interstitial": 7.80, "rewarded": 15.00},
    "DEFAULT": {"app_open": 3.20, "banner_native": 0.35, "interstitial": 2.40, "rewarded": 5.00},
}


def estimate_future_ad_ltv(usage: HostUsageMetrics, usd_to_rmb: float = 7.20) -> AdLtvEstimate:
    """
    Estimate suitable future ad formats, safe daily impression caps, and D30/D90 Ad-LTV
    strictly from Twin Space host-side page views, dwell duration, open frequency, and retention.
    """
    ecpm = COUNTRY_ECPM_USD.get(usage.country.upper(), COUNTRY_ECPM_USD["DEFAULT"])

    sessions = max(0.0, usage.avg_host_sessions_per_day)
    host_pv = max(0.0, usage.avg_host_page_views_per_day)
    host_dwell = max(0.0, usage.avg_host_dwell_sec_per_day)
    clone_launches = max(0.0, usage.avg_clone_launches_per_day)
    d1 = min(0.80, max(0.0, usage.d1_retention))
    d7 = min(d1, max(0.0, usage.d7_retention))

    # 1. App Open: triggered on cold start / hot return to host with 30-min frequency cap.
    open_imps = round(min(2.5, max(0.0, sessions * 0.45)), 2) if sessions >= 1.0 else 0.0
    # 2. Banner / Native on host Home & picker: ~1 natural refresh per 40s of host dwell.
    banner_imps = round(min(6.0, max(0.0, (host_dwell / 40.0) * 0.95)), 2) if host_dwell >= 15.0 else 0.0
    # 3. Interstitial: only safe when user navigates >=3 host pages/day (avoid hurting first launch).
    inter_imps = round(min(2.5, max(0.0, (host_pv - 2.0) * 0.22)), 2) if host_pv >= 3.0 else 0.0
    # 4. Rewarded video: high-intent actions (multi-clone management, privacy lock / extra slots).
    reward_base = 0.16 if host_pv >= 6.0 else (0.08 if host_pv >= 3.5 else 0.03)
    reward_bonus = 0.08 if clone_launches >= 3.0 else 0.0
    reward_imps = round(min(0.60, reward_base + reward_bonus), 2) if sessions >= 1.0 else 0.0

    plans: List[AdFormatPlan] = [
        AdFormatPlan(
            ad_format="app_open",
            recommended_daily_imps=open_imps,
            ecpm_usd=ecpm["app_open"],
            daily_revenue_usd=(open_imps * ecpm["app_open"]) / 1000.0,
            rationale=f"基于宿主日均打开 {sessions:.1f} 次，冷启/切回宿主间隙 30 分钟频控展示",
        ),
        AdFormatPlan(
            ad_format="banner_native",
            recommended_daily_imps=banner_imps,
            ecpm_usd=ecpm["banner_native"],
            daily_revenue_usd=(banner_imps * ecpm["banner_native"]) / 1000.0,
            rationale=f"基于宿主页面日均停留 {host_dwell:.0f} 秒，首页/列表页每 40 秒自然曝光 1 轮",
        ),
        AdFormatPlan(
            ad_format="interstitial",
            recommended_daily_imps=inter_imps,
            ecpm_usd=ecpm["interstitial"],
            daily_revenue_usd=(inter_imps * ecpm["interstitial"]) / 1000.0,
            rationale=f"基于宿主日均浏览 {host_pv:.1f} 页，仅在创建完成/管理返回间隙控频插入，避免拦截首次启动",
        ),
        AdFormatPlan(
            ad_format="rewarded",
            recommended_daily_imps=reward_imps,
            ecpm_usd=ecpm["rewarded"],
            daily_revenue_usd=(reward_imps * ecpm["rewarded"]) / 1000.0,
            rationale="用于高意愿功能（第 2+ 分身、隐私锁/主题定制）按需解锁，eCPM 最高且不伤留存",
        ),
    ]

    total_imps = round(sum(p.recommended_daily_imps for p in plans), 2)
    arpdau_usd = sum(p.daily_revenue_usd for p in plans)
    arpdau_rmb = arpdau_usd * usd_to_rmb

    # Fit cumulative active days (D0=1 + retained active days) from D1 and optional D7 retention.
    if d7 > 0.0:
        # Blend empirical D1 & D7 retention into 30d / 90d active-day integrals.
        active_d30 = 1.0 + d1 * 6.5 + d7 * 24.0
        active_d90 = 1.0 + d1 * 8.0 + d7 * 58.0
    else:
        active_d30 = 1.0 + d1 * 17.2
        active_d90 = 1.0 + d1 * 32.0

    ltv30_usd = arpdau_usd * active_d30
    ltv90_usd = arpdau_usd * active_d90
    ltv30_rmb = ltv30_usd * usd_to_rmb
    ltv90_rmb = ltv90_usd * usd_to_rmb

    top_formats = [p.ad_format for p in plans if p.recommended_daily_imps >= 0.5]
    summary = (
        f"{usage.country.upper()} 宿主日均 {host_pv:.1f} 页 / {host_dwell:.0f}s，"
        f"建议主力广告位: {', '.join(top_formats) or 'banner_native'}（安全日展示 {total_imps:.1f} 次），"
        f"预计 D30 广告 LTV ¥{ltv30_rmb:.2f} / D90 ¥{ltv90_rmb:.2f}"
    )

    return AdLtvEstimate(
        country=usage.country.upper(),
        total_safe_daily_imps=total_imps,
        arpdau_usd=round(arpdau_usd, 5),
        arpdau_rmb=round(arpdau_rmb, 4),
        active_days_d30=round(active_d30, 2),
        active_days_d90=round(active_d90, 2),
        estimated_ltv_d30_usd=round(ltv30_usd, 4),
        estimated_ltv_d30_rmb=round(ltv30_rmb, 2),
        estimated_ltv_d90_usd=round(ltv90_usd, 4),
        estimated_ltv_d90_rmb=round(ltv90_rmb, 2),
        format_plans=plans,
        summary=summary,
    )
