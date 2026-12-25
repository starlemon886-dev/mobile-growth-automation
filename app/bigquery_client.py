from __future__ import annotations

import logging
from typing import Dict, List

from .config import AppConfig
from .models import HostUsageMetrics

logger = logging.getLogger(__name__)

# Firebase BigQuery exports store English country names in geo.country (e.g. 'Brazil', 'Russia').
COUNTRY_CODE_TO_BQ_NAMES: Dict[str, List[str]] = {
    "BR": ["BR", "BRAZIL"],
    "RU": ["RU", "RUSSIA", "RUSSIAN FEDERATION"],
    "SA": ["SA", "SAUDI ARABIA"],
    "AE": ["AE", "UNITED ARAB EMIRATES"],
    "EG": ["EG", "EGYPT"],
    "MA": ["MA", "MOROCCO"],
    "IQ": ["IQ", "IRAQ"],
    "ID": ["ID", "INDONESIA"],
    "IN": ["IN", "INDIA"],
    "MX": ["MX", "MEXICO"],
    "TR": ["TR", "TURKEY", "TÜRKIYE"],
}


def expand_country_names(countries: List[str]) -> List[str]:
    names: List[str] = []
    for raw in countries:
        code = raw.strip().upper()
        if not code:
            continue
        for alias in COUNTRY_CODE_TO_BQ_NAMES.get(code, [code]):
            if alias not in names:
                names.append(alias)
    return names or ["BR", "BRAZIL"]


def aggregate_channel_quality(
    quality_map: Dict[str, Dict[str, object]],
    country: str,
) -> Dict[str, object]:
    """
    Aggregate all campaign buckets into a channel-level cohort summary.
    Used for stores without Play Install Referrer / MMP campaign attribution (e.g. RuStore + VK Ads)
    so the rules engine reads true channel activations instead of falsely seeing 0 activations.
    """
    if not quality_map:
        return {}
    total_installs = 0
    total_attempts = 0
    total_successes = 0
    total_quota = 0
    total_activations = 0
    d1_weighted = 0.0
    d7_weighted = 0.0
    sessions_weighted = 0.0
    pv_weighted = 0.0
    dwell_weighted = 0.0
    launches_weighted = 0.0

    for item in quality_map.values():
        inst = int(item.get("installs", 0))
        total_installs += inst
        total_attempts += int(item.get("clone_attempts", 0))
        total_successes += int(item.get("clone_successes", 0))
        total_quota += int(item.get("quota_hits", 0))
        total_activations += int(item.get("first_clone_launched", 0))
        d1_weighted += float(item.get("d1_retention", 0.0)) * inst
        d7_weighted += float(item.get("d7_retention", 0.0)) * inst
        usage = item.get("host_usage")
        if isinstance(usage, HostUsageMetrics):
            weight = max(1, inst)
            sessions_weighted += usage.avg_host_sessions_per_day * weight
            pv_weighted += usage.avg_host_page_views_per_day * weight
            dwell_weighted += usage.avg_host_dwell_sec_per_day * weight
            launches_weighted += usage.avg_clone_launches_per_day * weight

    denom_inst = total_installs if total_installs > 0 else 1
    denom_usage = sum(max(1, int(v.get("installs", 0))) for v in quality_map.values()) or 1
    d1_rate = (d1_weighted / denom_inst) if total_installs > 0 else 0.0
    d7_rate = (d7_weighted / denom_inst) if total_installs > 0 else 0.0
    return {
        "installs": total_installs,
        "clone_attempts": total_attempts,
        "clone_successes": total_successes,
        "quota_hits": total_quota,
        "first_clone_launched": total_activations,
        "d1_retention": d1_rate,
        "d7_retention": d7_rate,
        "host_usage": HostUsageMetrics(
            country=country.upper(),
            dau=total_installs,
            avg_host_sessions_per_day=sessions_weighted / denom_usage,
            avg_host_page_views_per_day=pv_weighted / denom_usage,
            avg_host_dwell_sec_per_day=dwell_weighted / denom_usage,
            avg_clone_launches_per_day=launches_weighted / denom_usage,
            d1_retention=d1_rate,
            d7_retention=d7_rate,
        ),
    }


def build_country_quality_sql(
    project_id: str,
    dataset: str,
    countries: List[str],
    lookback_days: int = 7,
    channel_filter: str = "play",
) -> str:
    """
    Build BigQuery Standard SQL aggregating Twin Space Firebase Analytics exports:
    - Installs (first_open)
    - Technical clone creation attempts & success rate (clone_create_result excluding 'quota' paywall blocks)
    - First clone activations (first_clone_launched)
    - Host-only daily sessions, page views, dwell duration (host_daily_usage)
    - D1 & D7 functional retention (clone_active_launch)
    - Optional first_channel isolation (default 'play') using both user_properties and event_params
    """
    expanded_countries = expand_country_names(countries)
    country_list = ", ".join(f"'{c}'" for c in expanded_countries)
    table = f"`{project_id}.{dataset}.events_*`"
    channel_clause = (
        f"AND LOWER(b.first_channel) = '{channel_filter.strip().lower()}'"
        if channel_filter and channel_filter.strip()
        else ""
    )
    return f"""
    WITH base AS (
      SELECT
        event_date,
        user_pseudo_id,
        event_name,
        UPPER(COALESCE(geo.country, 'UNKNOWN')) AS country_name,
        COALESCE(
          (SELECT value.string_value FROM UNNEST(user_properties) WHERE key = 'first_channel'),
          (SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'first_channel'),
          'unknown'
        ) AS first_channel,
        (SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'outcome') AS outcome,
        (SELECT value.int_value FROM UNNEST(event_params) WHERE key = 'host_sessions') AS host_sessions,
        (SELECT value.int_value FROM UNNEST(event_params) WHERE key = 'host_total_sec') AS host_total_sec,
        (SELECT value.int_value FROM UNNEST(event_params) WHERE key = 'host_total_pv') AS host_total_pv,
        (SELECT value.int_value FROM UNNEST(event_params) WHERE key = 'clone_launches') AS clone_launches,
        (SELECT value.int_value FROM UNNEST(event_params) WHERE key = 'days_since_install') AS days_since_install,
        (SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'screen_name') AS screen_name,
        (SELECT value.int_value FROM UNNEST(event_params) WHERE key = 'dwell_ms') AS dwell_ms,
        traffic_source.name AS campaign_name
      FROM {table}
      WHERE _TABLE_SUFFIX BETWEEN FORMAT_DATE('%Y%m%d', DATE_SUB(CURRENT_DATE(), INTERVAL {lookback_days} DAY))
                              AND FORMAT_DATE('%Y%m%d', CURRENT_DATE())
    ),
    daily_host AS (
      SELECT
        event_date,
        user_pseudo_id,
        ANY_VALUE(campaign_name) AS campaign_name,
        MAX(COALESCE(host_sessions, 0)) AS host_sessions,
        MAX(COALESCE(host_total_sec, 0)) AS host_total_sec,
        MAX(COALESCE(host_total_pv, 0)) AS host_total_pv,
        MAX(COALESCE(clone_launches, 0)) AS clone_launches
      FROM base
      WHERE event_name = 'host_daily_usage'
      GROUP BY event_date, user_pseudo_id
    )
    SELECT
      COALESCE(b.campaign_name, '(direct)') AS campaign_name,
      COUNT(DISTINCT IF(b.event_name = 'first_open', b.user_pseudo_id, NULL)) AS installs,
      COUNTIF(b.event_name = 'clone_create_result' AND b.outcome IN ('success', 'failed')) AS clone_attempts,
      COUNTIF(b.event_name = 'clone_create_result' AND b.outcome = 'success') AS clone_successes,
      COUNTIF(b.event_name = 'clone_create_result' AND b.outcome = 'quota') AS quota_hits,
      COUNT(DISTINCT IF(b.event_name = 'first_clone_launched', b.user_pseudo_id, NULL)) AS first_clone_launched,
      COUNT(DISTINCT IF(b.event_name = 'clone_active_launch' AND b.days_since_install = 1, b.user_pseudo_id, NULL)) AS d1_retained,
      COUNT(DISTINCT IF(b.event_name = 'clone_active_launch' AND b.days_since_install = 7, b.user_pseudo_id, NULL)) AS d7_retained,
      AVG(h.host_sessions) AS avg_host_sessions,
      AVG(h.host_total_pv) AS avg_host_pv,
      AVG(h.host_total_sec) AS avg_host_dwell_sec,
      AVG(h.clone_launches) AS avg_clone_launches
    FROM base b
    LEFT JOIN daily_host h
      ON b.event_date = h.event_date AND b.user_pseudo_id = h.user_pseudo_id
    WHERE b.country_name IN ({country_list})
      {channel_clause}
    GROUP BY campaign_name
    """


class BigQueryAnalyticsClient:
    def __init__(self, config: AppConfig):
        self.config = config

    def is_configured(self) -> bool:
        return bool(self.config.bq_dataset) and "REPLACE_ME" not in self.config.bq_dataset

    def fetch_campaign_quality(
        self,
        lookback_days: int = 7,
        countries: List[str] | None = None,
        channel_filter: str | None = None,
    ) -> Dict[str, Dict[str, object]]:
        if not self.is_configured():
            logger.warning("BigQuery dataset not configured yet; skipping remote query.")
            return {}

        from google.cloud import bigquery  # lazy import for offline tests
        from google.api_core.exceptions import NotFound

        target_countries = list(countries) if countries else list(self.config.target_countries)
        effective_channel = self.config.bq_channel_filter if channel_filter is None else channel_filter

        client = bigquery.Client(project=self.config.gcp_project_id)
        sql = build_country_quality_sql(
            self.config.gcp_project_id,
            self.config.bq_dataset,
            target_countries,
            lookback_days=lookback_days,
            channel_filter=effective_channel,
        )
        results: Dict[str, Dict[str, object]] = {}
        primary_country = target_countries[0]
        try:
            query_rows = list(client.query(sql).result())
        except NotFound:
            logger.info(
                "BigQuery dataset %s.%s is not created yet (waiting for first Firebase daily export); continuing with empty quality map.",
                self.config.gcp_project_id,
                self.config.bq_dataset,
            )
            return {}
        for row in query_rows:
            installs = int(row.installs or 0)
            d1_rate = (int(row.d1_retained or 0) / installs) if installs > 0 else 0.0
            d7_rate = (int(row.d7_retained or 0) / installs) if installs > 0 else 0.0
            results[row.campaign_name] = {
                "installs": installs,
                "clone_attempts": int(row.clone_attempts or 0),
                "clone_successes": int(row.clone_successes or 0),
                "quota_hits": int(getattr(row, "quota_hits", 0) or 0),
                "first_clone_launched": int(row.first_clone_launched or 0),
                "d1_retention": d1_rate,
                "d7_retention": d7_rate,
                "host_usage": HostUsageMetrics(
                    country=primary_country,
                    dau=installs,
                    avg_host_sessions_per_day=float(row.avg_host_sessions or 0.0),
                    avg_host_page_views_per_day=float(row.avg_host_pv or 0.0),
                    avg_host_dwell_sec_per_day=float(row.avg_host_dwell_sec or 0.0),
                    avg_clone_launches_per_day=float(row.avg_clone_launches or 0.0),
                    d1_retention=d1_rate,
                    d7_retention=d7_rate,
                ),
            }
        return results
