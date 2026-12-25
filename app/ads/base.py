from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Dict, List


class AdPlatformAdapter(ABC):
    """Unified interface so Meta Ads and X Ads can plug in cleanly after Google Ads."""

    platform_name: str = "base"

    @abstractmethod
    def fetch_campaign_spend(self, days: int = 1) -> List[Dict[str, object]]:
        """Fetch spend, installs, budget, status, and campaign metadata."""

    @abstractmethod
    def pause_campaign(self, campaign_id: str, reason: str) -> bool:
        """Pause a campaign immediately."""

    def resume_campaign(self, campaign_id: str, reason: str) -> bool:
        """Resume/enable a paused campaign."""
        raise NotImplementedError(f"{self.platform_name} does not implement resume_campaign")

    def fetch_account_balance(self) -> Dict[str, object]:
        """Fetch live wallet/prepaid remaining balance for the ad account."""
        return {}

    @abstractmethod
    def update_daily_budget(self, campaign_id: str, new_budget_rmb: float, reason: str) -> bool:
        """Update campaign daily budget (converted to platform currency)."""

    @abstractmethod
    def adjust_target_bid(self, campaign_id: str, delta_pct: float, reason: str) -> bool:
        """Adjust target CPA/CPI bid by relative percentage (e.g. -0.10 for -10%)."""
