from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class HostUsageMetrics:
    """Host-only (Twin Space app itself) usage depth, strictly excluding guest app time."""

    country: str
    dau: int = 0
    avg_host_sessions_per_day: float = 0.0
    avg_host_page_views_per_day: float = 0.0
    avg_host_dwell_sec_per_day: float = 0.0
    avg_total_app_sec_per_day: float = 0.0
    avg_clone_launches_per_day: float = 0.0
    screen_dwell_sec: Dict[str, float] = field(default_factory=dict)
    d1_retention: float = 0.0
    d7_retention: float = 0.0


@dataclass
class AdFormatPlan:
    ad_format: str            # app_open | banner_native | interstitial | rewarded
    recommended_daily_imps: float
    ecpm_usd: float
    daily_revenue_usd: float
    rationale: str


@dataclass
class AdLtvEstimate:
    country: str
    total_safe_daily_imps: float
    arpdau_usd: float
    arpdau_rmb: float
    active_days_d30: float
    active_days_d90: float
    estimated_ltv_d30_usd: float
    estimated_ltv_d30_rmb: float
    estimated_ltv_d90_usd: float
    estimated_ltv_d90_rmb: float
    format_plans: List[AdFormatPlan]
    summary: str


@dataclass
class CampaignPerformance:
    platform: str             # google_ads (phase 1), meta_ads, x_ads
    campaign_id: str
    campaign_name: str
    country: str
    status: str               # ENABLED | PAUSED
    daily_budget_rmb: float
    spend_rmb: float
    installs: int
    clone_attempts: int
    clone_successes: int
    first_clone_launched: int
    d1_retention: float
    d7_retention: float
    host_usage: HostUsageMetrics
    hours_running: float = 72.0
    days_stable: int = 0

    @property
    def cpi_rmb(self) -> Optional[float]:
        if self.installs <= 0:
            return None
        return self.spend_rmb / self.installs

    @property
    def activation_cpa_rmb(self) -> Optional[float]:
        if self.first_clone_launched <= 0:
            return None
        return self.spend_rmb / self.first_clone_launched

    @property
    def clone_success_rate(self) -> Optional[float]:
        if self.clone_attempts <= 0:
            return None
        return self.clone_successes / self.clone_attempts

    @property
    def d1_retained_cost_rmb(self) -> Optional[float]:
        retained = self.installs * self.d1_retention
        if retained <= 0:
            return None
        return self.spend_rmb / retained


@dataclass
class OptimizationAction:
    platform: str
    campaign_id: str
    campaign_name: str
    action_type: str          # PAUSE_CAMPAIGN | ADJUST_BUDGET | ADJUST_BID | QUALITY_ALERT | HOLD_OBSERVE
    severity: str             # P0 | P1 | P2 | INFO
    reason: str
    new_budget_rmb: Optional[float] = None
    bid_delta_pct: Optional[float] = None
    metrics_snapshot: Dict[str, object] = field(default_factory=dict)
