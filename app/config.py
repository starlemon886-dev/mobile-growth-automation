from __future__ import annotations

import os
from dataclasses import dataclass, replace
from typing import Dict, Tuple


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _float(name: str, default: float) -> float:
    raw = os.getenv(name)
    return float(raw) if raw is not None and raw.strip() else default


def _int(name: str, default: int) -> int:
    raw = os.getenv(name)
    return int(raw) if raw is not None and raw.strip() else default


@dataclass(frozen=True)
class AppConfig:
    dry_run: bool = True
    ad_platforms: Tuple[str, ...] = ("google_ads",)
    target_countries: Tuple[str, ...] = ("BR",)
    primary_language: str = "pt-BR"

    # Currency & budget / cost guardrails (RMB primary, auto-converted per ad platform currency)
    usd_to_rmb: float = 7.20
    eur_to_rmb: float = 7.80
    rub_to_rmb: float = 0.08
    daily_budget_cap_rmb: float = 200.0
    daily_hard_stop_rmb: float = 195.0
    cpi_soft_cap_rmb: float = 2.00
    activation_hard_cap_rmb: float = 3.00
    min_clone_success_rate: float = 0.70
    min_d1_retention_rate: float = 0.15

    # Anti-flap guardrails
    min_spend_for_hard_stop_rmb: float = 15.0
    min_installs_for_hard_stop: int = 10
    min_installs_for_cpi_rule: int = 25
    min_installs_for_retention_rule: int = 60
    min_clone_attempts_for_quality_rule: int = 20
    cooldown_hours: int = 48
    budget_step_pct: float = 0.15

    # BigQuery
    gcp_project_id: str = "your-gcp-project-id"
    bq_dataset: str = ""
    bq_channel_filter: str = "play"

    # Google Ads
    google_ads_currency: str = "CNY"
    google_ads_developer_token: str = ""
    google_ads_client_id: str = ""
    google_ads_client_secret: str = ""
    google_ads_refresh_token: str = ""
    google_ads_login_customer_id: str = ""
    google_ads_customer_id: str = ""

    # VK Ads (ads.vk.ru / ads.vk.com API v2)
    vk_ads_api_base: str = "https://ads.vk.ru"
    vk_ads_client_id: str = ""
    vk_ads_client_secret: str = ""
    vk_ads_account_id: str = ""
    vk_ads_currency: str = "USD"
    vk_ads_country: str = "RU"
    vk_ads_bq_channel_filter: str = "rustore"
    vk_ads_attribution_mode: str = "channel_aggregate"

    # AI & Telegram (OpenAI-compatible chat completions endpoint)
    llm_api_base: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    # Storage & lightweight status dashboard
    state_db_path: str = "./data/growth_state.db"
    creative_output_dir: str = "./data/creatives"
    dashboard_enabled: bool = True
    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 8788
    dashboard_password: str = ""
    dashboard_public_url: str = ""

    def currency_to_rmb(self, currency: str) -> float:
        code = (currency or "USD").strip().upper()
        if code in {"CNY", "RMB"}:
            return 1.0
        if code == "EUR":
            return self.eur_to_rmb
        if code == "RUB":
            return self.rub_to_rmb
        return self.usd_to_rmb

    @property
    def ads_currency_to_rmb(self) -> float:
        return self.currency_to_rmb(self.google_ads_currency)

    @property
    def vk_ads_currency_to_rmb(self) -> float:
        return self.currency_to_rmb(self.vk_ads_currency)

    @property
    def daily_budget_cap_ads_currency(self) -> float:
        return round(self.daily_budget_cap_rmb / self.ads_currency_to_rmb, 2)

    @property
    def activation_hard_cap_ads_currency(self) -> float:
        return round(self.activation_hard_cap_rmb / self.ads_currency_to_rmb, 4)

    def with_overrides(self, overrides: Dict[str, object]) -> "AppConfig":
        """Apply safe web-editable operational guardrail overrides without ever touching credentials."""
        if not overrides:
            return self
        updates: Dict[str, object] = {}

        def _opt_float(key: str, lo: float, hi: float) -> None:
            if key in overrides and str(overrides[key]).strip() != "":
                try:
                    val = float(overrides[key])
                    updates[key] = max(lo, min(hi, val))
                except (TypeError, ValueError):
                    pass

        def _opt_int(key: str, lo: int, hi: int) -> None:
            if key in overrides and str(overrides[key]).strip() != "":
                try:
                    val = int(float(overrides[key]))
                    updates[key] = max(lo, min(hi, val))
                except (TypeError, ValueError):
                    pass

        if "dry_run" in overrides:
            raw = overrides["dry_run"]
            if isinstance(raw, bool):
                updates["dry_run"] = raw
            else:
                updates["dry_run"] = str(raw).strip().lower() in {"1", "true", "yes", "on"}

        if "ad_platforms" in overrides:
            raw_p = overrides["ad_platforms"]
            if isinstance(raw_p, (list, tuple)):
                parsed = tuple(str(x).strip().lower() for x in raw_p if str(x).strip().lower() in {"vk_ads", "google_ads"})
            else:
                parsed = tuple(x.strip().lower() for x in str(raw_p).split(",") if x.strip().lower() in {"vk_ads", "google_ads"})
            if parsed:
                updates["ad_platforms"] = parsed

        if "vk_ads_attribution_mode" in overrides:
            mode = str(overrides["vk_ads_attribution_mode"]).strip().lower()
            if mode in {"channel_aggregate", "campaign_name"}:
                updates["vk_ads_attribution_mode"] = mode

        _opt_float("usd_to_rmb", 1.0, 20.0)
        _opt_float("daily_budget_cap_rmb", 10.0, 10000.0)
        _opt_float("daily_hard_stop_rmb", 5.0, 10000.0)
        _opt_float("cpi_soft_cap_rmb", 0.2, 100.0)
        _opt_float("activation_hard_cap_rmb", 0.5, 200.0)
        _opt_float("min_clone_success_rate", 0.1, 0.99)
        _opt_float("min_d1_retention_rate", 0.01, 0.80)
        _opt_float("min_spend_for_hard_stop_rmb", 1.0, 1000.0)
        _opt_float("budget_step_pct", 0.05, 0.50)
        _opt_int("cooldown_hours", 1, 168)

        if "daily_budget_cap_rmb" in updates and "daily_hard_stop_rmb" in updates:
            if float(updates["daily_hard_stop_rmb"]) > float(updates["daily_budget_cap_rmb"]):
                updates["daily_hard_stop_rmb"] = updates["daily_budget_cap_rmb"]

        return replace(self, **updates) if updates else self

    @classmethod
    def from_env(cls) -> "AppConfig":
        platforms_raw = os.getenv("AD_PLATFORMS", "google_ads")
        platforms = tuple(p.strip().lower() for p in platforms_raw.split(",") if p.strip()) or ("google_ads",)
        countries_raw = os.getenv("TARGET_COUNTRIES", "BR")
        countries = tuple(c.strip().upper() for c in countries_raw.split(",") if c.strip()) or ("BR",)
        return cls(
            dry_run=_bool("DRY_RUN", True),
            ad_platforms=platforms,
            target_countries=countries,
            primary_language=os.getenv("PRIMARY_LANGUAGE", "pt-BR").strip() or "pt-BR",
            usd_to_rmb=_float("USD_TO_RMB", 7.20),
            eur_to_rmb=_float("EUR_TO_RMB", 7.80),
            rub_to_rmb=_float("RUB_TO_RMB", 0.08),
            daily_budget_cap_rmb=_float("DAILY_BUDGET_CAP_RMB", 200.0),
            daily_hard_stop_rmb=_float("DAILY_HARD_STOP_RMB", 195.0),
            cpi_soft_cap_rmb=_float("CPI_SOFT_CAP_RMB", 2.00),
            activation_hard_cap_rmb=_float("ACTIVATION_HARD_CAP_RMB", 3.00),
            min_clone_success_rate=_float("MIN_CLONE_SUCCESS_RATE", 0.70),
            min_d1_retention_rate=_float("MIN_D1_RETENTION_RATE", 0.15),
            min_spend_for_hard_stop_rmb=_float("MIN_SPEND_FOR_HARD_STOP_RMB", 15.0),
            min_installs_for_hard_stop=_int("MIN_INSTALLS_FOR_HARD_STOP", 10),
            min_installs_for_cpi_rule=_int("MIN_INSTALLS_FOR_CPI_RULE", 25),
            min_installs_for_retention_rule=_int("MIN_INSTALLS_FOR_RETENTION_RULE", 60),
            min_clone_attempts_for_quality_rule=_int("MIN_CLONE_ATTEMPTS_FOR_QUALITY_RULE", 20),
            cooldown_hours=_int("COOLDOWN_HOURS", 48),
            budget_step_pct=_float("BUDGET_STEP_PCT", 0.15),
            gcp_project_id=os.getenv("GCP_PROJECT_ID", "your-gcp-project-id").strip(),
            bq_dataset=os.getenv("BQ_DATASET", "").strip(),
            bq_channel_filter=os.getenv("BQ_CHANNEL_FILTER", "play").strip().lower(),
            google_ads_currency=os.getenv("GOOGLE_ADS_CURRENCY", "CNY").strip().upper() or "CNY",
            google_ads_developer_token=os.getenv("GOOGLE_ADS_DEVELOPER_TOKEN", "").strip(),
            google_ads_client_id=os.getenv("GOOGLE_ADS_CLIENT_ID", "").strip(),
            google_ads_client_secret=os.getenv("GOOGLE_ADS_CLIENT_SECRET", "").strip(),
            google_ads_refresh_token=os.getenv("GOOGLE_ADS_REFRESH_TOKEN", "").strip(),
            google_ads_login_customer_id=os.getenv("GOOGLE_ADS_LOGIN_CUSTOMER_ID", "").replace("-", "").strip(),
            google_ads_customer_id=os.getenv("GOOGLE_ADS_CUSTOMER_ID", "").replace("-", "").strip(),
            vk_ads_api_base=os.getenv("VK_ADS_API_BASE", "https://ads.vk.ru").strip().rstrip("/") or "https://ads.vk.ru",
            vk_ads_client_id=os.getenv("VK_ADS_CLIENT_ID", "").strip(),
            vk_ads_client_secret=os.getenv("VK_ADS_CLIENT_SECRET", "").strip(),
            vk_ads_account_id=os.getenv("VK_ADS_ACCOUNT_ID", "").strip(),
            vk_ads_currency=os.getenv("VK_ADS_CURRENCY", "USD").strip().upper() or "USD",
            vk_ads_country=os.getenv("VK_ADS_COUNTRY", "RU").strip().upper() or "RU",
            vk_ads_bq_channel_filter=os.getenv("VK_ADS_BQ_CHANNEL_FILTER", "rustore").strip().lower(),
            vk_ads_attribution_mode=os.getenv("VK_ADS_ATTRIBUTION_MODE", "channel_aggregate").strip().lower() or "channel_aggregate",
            llm_api_base=os.getenv("LLM_API_BASE", "https://api.openai.com/v1").strip(),
            llm_api_key=os.getenv("LLM_API_KEY", "").strip(),
            llm_model=os.getenv("LLM_MODEL", "gpt-4o-mini").strip(),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
            state_db_path=os.getenv("STATE_DB_PATH", "./data/growth_state.db").strip(),
            creative_output_dir=os.getenv("CREATIVE_OUTPUT_DIR", "./data/creatives").strip(),
            dashboard_enabled=_bool("DASHBOARD_ENABLED", True),
            dashboard_host=os.getenv("DASHBOARD_HOST", "127.0.0.1").strip() or "127.0.0.1",
            dashboard_port=_int("DASHBOARD_PORT", 8788),
            dashboard_password=os.getenv("DASHBOARD_PASSWORD", "").strip(),
            dashboard_public_url=os.getenv("DASHBOARD_PUBLIC_URL", "").strip(),
        )
