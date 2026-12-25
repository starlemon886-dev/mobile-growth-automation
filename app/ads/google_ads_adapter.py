from __future__ import annotations

import logging
from typing import Dict, List, Optional

from ..config import AppConfig
from .base import AdPlatformAdapter

logger = logging.getLogger(__name__)


class GoogleAdsAdapter(AdPlatformAdapter):
    """
    Google Ads API adapter for App Campaigns (UAC).
    Operates in safe dry-run mode when DRY_RUN=true or credentials are incomplete.
    """

    platform_name = "google_ads"

    def __init__(self, config: AppConfig):
        self.config = config
        self._client = None

    def is_configured(self) -> bool:
        return all(
            [
                self.config.google_ads_client_id,
                self.config.google_ads_client_secret,
                self.config.google_ads_refresh_token,
                self.config.google_ads_customer_id,
            ]
        ) and all(
            "REPLACE_ME" not in v
            for v in (
                self.config.google_ads_client_id,
                self.config.google_ads_client_secret,
                self.config.google_ads_refresh_token,
            )
        )

    def _get_client(self):
        if self._client is not None:
            return self._client
        from google.ads.googleads.client import GoogleAdsClient  # lazy import for offline tests

        cfg = {
            "client_id": self.config.google_ads_client_id,
            "client_secret": self.config.google_ads_client_secret,
            "refresh_token": self.config.google_ads_refresh_token,
            "use_proto_plus": True,
        }
        if self.config.google_ads_developer_token and "REPLACE_ME" not in self.config.google_ads_developer_token:
            cfg["developer_token"] = self.config.google_ads_developer_token
        if self.config.google_ads_login_customer_id:
            cfg["login_customer_id"] = self.config.google_ads_login_customer_id
        self._client = GoogleAdsClient.load_from_dict(cfg)
        return self._client

    def fetch_campaign_spend(self, days: int = 1) -> List[Dict[str, object]]:
        if not self.is_configured():
            logger.warning("Google Ads credentials not configured yet; returning empty spend list.")
            return []

        client = self._get_client()
        ga_service = client.get_service("GoogleAdsService")
        date_range = "TODAY" if days <= 1 else f"LAST_{days}_DAYS"
        query = f"""
            SELECT
                campaign.id,
                campaign.name,
                campaign.status,
                campaign_budget.resource_name,
                campaign_budget.amount_micros,
                metrics.cost_micros,
                metrics.conversions
            FROM campaign
            WHERE campaign.advertising_channel_type = 'MULTI_CHANNEL'
              AND campaign.status IN ('ENABLED', 'PAUSED')
              AND segments.date DURING {date_range}
        """
        rows: Dict[str, Dict[str, object]] = {}
        response = ga_service.search(customer_id=self.config.google_ads_customer_id, query=query)
        for row in response:
            cid = str(row.campaign.id)
            spend_account = row.metrics.cost_micros / 1_000_000.0
            budget_account = row.campaign_budget.amount_micros / 1_000_000.0
            rate = self.config.ads_currency_to_rmb
            entry = rows.setdefault(
                cid,
                {
                    "campaign_id": cid,
                    "campaign_name": row.campaign.name,
                    "status": row.campaign.status.name,
                    "budget_resource": row.campaign_budget.resource_name,
                    "daily_budget_rmb": round(budget_account * rate, 2),
                    "spend_rmb": 0.0,
                    "conversions": 0.0,
                },
            )
            entry["spend_rmb"] = round(float(entry["spend_rmb"]) + spend_account * rate, 2)
            entry["conversions"] = float(entry["conversions"]) + float(row.metrics.conversions)
        return list(rows.values())

    def fetch_account_balance(self) -> Dict[str, object]:
        if not self.is_configured():
            return {}
        try:
            client = self._get_client()
            ga_service = client.get_service("GoogleAdsService")
            query = """
                SELECT
                    account_budget.status,
                    account_budget.approved_spending_limit_micros,
                    account_budget.amount_served_micros
                FROM account_budget
                WHERE account_budget.status = 'APPROVED'
                LIMIT 5
            """
            currency = self.config.google_ads_currency.upper()
            rate = self.config.currency_to_rmb(currency)
            remaining_acc = 0.0
            served_acc = 0.0
            approved_acc = 0.0
            for row in ga_service.search(customer_id=self.config.google_ads_customer_id, query=query):
                approved = (row.account_budget.approved_spending_limit_micros or 0) / 1_000_000.0
                served = (row.account_budget.amount_served_micros or 0) / 1_000_000.0
                approved_acc += approved
                served_acc += served
                remaining_acc += max(0.0, approved - served)
            return {
                "platform": self.platform_name,
                "account_id": self.config.google_ads_customer_id,
                "account_type": "企业预付费",
                "currency": currency,
                "balance_account": round(remaining_acc, 2),
                "available_account": round(remaining_acc, 2),
                "balance_rmb": round(remaining_acc * rate, 2),
                "approved_account": round(approved_acc, 2),
                "served_account": round(served_acc, 2),
                "status": "active",
            }
        except Exception as exc:
            logger.warning("Failed to fetch Google Ads account_budget balance: %s", exc)
            return {}

    def pause_campaign(self, campaign_id: str, reason: str) -> bool:
        if self.config.dry_run or not self.is_configured():
            logger.info("[DRY-RUN] Pause Google Ads campaign %s: %s", campaign_id, reason)
            return True

        client = self._get_client()
        campaign_service = client.get_service("CampaignService")
        operation = client.get_type("CampaignOperation")
        campaign = operation.update
        campaign.resource_name = campaign_service.campaign_path(self.config.google_ads_customer_id, campaign_id)
        campaign.status = client.enums.CampaignStatusEnum.PAUSED
        operation.update_mask.paths.append("status")
        campaign_service.mutate_campaigns(customer_id=self.config.google_ads_customer_id, operations=[operation])
        logger.info("Paused Google Ads campaign %s: %s", campaign_id, reason)
        return True

    def resume_campaign(self, campaign_id: str, reason: str) -> bool:
        if self.config.dry_run or not self.is_configured():
            logger.info("[DRY-RUN] Resume Google Ads campaign %s: %s", campaign_id, reason)
            return True

        client = self._get_client()
        campaign_service = client.get_service("CampaignService")
        operation = client.get_type("CampaignOperation")
        campaign = operation.update
        campaign.resource_name = campaign_service.campaign_path(self.config.google_ads_customer_id, campaign_id)
        campaign.status = client.enums.CampaignStatusEnum.ENABLED
        operation.update_mask.paths.append("status")
        campaign_service.mutate_campaigns(customer_id=self.config.google_ads_customer_id, operations=[operation])
        logger.info("Resumed Google Ads campaign %s: %s", campaign_id, reason)
        return True

    def update_daily_budget(self, campaign_id: str, new_budget_rmb: float, reason: str) -> bool:
        capped_rmb = min(new_budget_rmb, self.config.daily_budget_cap_rmb)
        new_budget_account = capped_rmb / self.config.ads_currency_to_rmb
        if self.config.dry_run or not self.is_configured():
            logger.info(
                "[DRY-RUN] Update Google Ads campaign %s budget -> ¥%.2f (%s %.2f): %s",
                campaign_id,
                capped_rmb,
                self.config.google_ads_currency,
                new_budget_account,
                reason,
            )
            return True

        budget_resource = self._find_budget_resource(campaign_id)
        if not budget_resource:
            logger.error("Could not locate campaign_budget resource for campaign %s", campaign_id)
            return False

        client = self._get_client()
        budget_service = client.get_service("CampaignBudgetService")
        operation = client.get_type("CampaignBudgetOperation")
        budget = operation.update
        budget.resource_name = budget_resource
        budget.amount_micros = int(round(new_budget_account * 1_000_000))
        operation.update_mask.paths.append("amount_micros")
        budget_service.mutate_campaign_budgets(customer_id=self.config.google_ads_customer_id, operations=[operation])
        logger.info("Updated campaign %s budget -> ¥%.2f", campaign_id, capped_rmb)
        return True

    def adjust_target_bid(self, campaign_id: str, delta_pct: float, reason: str) -> bool:
        clamped = max(-0.25, min(0.20, delta_pct))
        if self.config.dry_run or not self.is_configured():
            logger.info("[DRY-RUN] Adjust Google Ads campaign %s bid by %+.0f%%: %s", campaign_id, clamped * 100, reason)
            return True

        client = self._get_client()
        ga_service = client.get_service("GoogleAdsService")
        query = f"""
            SELECT campaign.resource_name, campaign.target_cpa.target_cpa_micros
            FROM campaign
            WHERE campaign.id = {campaign_id}
            LIMIT 1
        """
        current_micros: Optional[int] = None
        resource_name: Optional[str] = None
        for row in ga_service.search(customer_id=self.config.google_ads_customer_id, query=query):
            resource_name = row.campaign.resource_name
            current_micros = row.campaign.target_cpa.target_cpa_micros
        if not resource_name or not current_micros:
            logger.warning("Campaign %s has no target_cpa_micros to adjust.", campaign_id)
            return False

        new_micros = max(10_000, int(round(current_micros * (1.0 + clamped))))
        # Never exceed ¥3.00 activation hard cap when raising bid.
        max_micros = int(round(self.config.activation_hard_cap_ads_currency * 1_000_000))
        new_micros = min(new_micros, max_micros)

        campaign_service = client.get_service("CampaignService")
        operation = client.get_type("CampaignOperation")
        campaign = operation.update
        campaign.resource_name = resource_name
        campaign.target_cpa.target_cpa_micros = new_micros
        operation.update_mask.paths.append("target_cpa.target_cpa_micros")
        campaign_service.mutate_campaigns(customer_id=self.config.google_ads_customer_id, operations=[operation])
        logger.info("Adjusted campaign %s target CPA micros %d -> %d", campaign_id, current_micros, new_micros)
        return True

    def _find_budget_resource(self, campaign_id: str) -> Optional[str]:
        client = self._get_client()
        ga_service = client.get_service("GoogleAdsService")
        query = f"SELECT campaign.campaign_budget FROM campaign WHERE campaign.id = {campaign_id} LIMIT 1"
        for row in ga_service.search(customer_id=self.config.google_ads_customer_id, query=query):
            return row.campaign.campaign_budget
        return None
