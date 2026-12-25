from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from ..audit_store import AuditStore
from ..config import AppConfig
from .base import AdPlatformAdapter

logger = logging.getLogger(__name__)

_TOKEN_FLAG_KEY = "vk_ads_oauth_token"
_PLAN_FIELDS = "id,name,status,budget_limit,budget_limit_day,autobidding_mode,date_start,date_end,objective,max_price,ad_groups"
_STATUS_TO_UNIFIED = {
    "active": "ENABLED",
    "blocked": "PAUSED",
}


class VkAdsAdapter(AdPlatformAdapter):
    """
    VK Ads API v2 (ads.vk.ru / ads.vk.com) adapter for mobile app campaigns (ad_plans).
    Persists OAuth2 access/refresh tokens in AuditStore so repeated runs never exhaust
    VK Ads' 5-active-token client_credentials limit.
    """

    platform_name = "vk_ads"

    def __init__(self, config: AppConfig, store: Optional[AuditStore] = None):
        self.config = config
        self.store = store
        self._token_cache: Optional[Dict[str, object]] = None
        self._verified_user: Optional[Dict[str, object]] = None

    def is_configured(self) -> bool:
        return bool(self.config.vk_ads_client_id and self.config.vk_ads_client_secret) and all(
            "REPLACE_ME" not in v for v in (self.config.vk_ads_client_id, self.config.vk_ads_client_secret)
        )

    def _http_request(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Dict[str, object]] = None,
        form_data: Optional[Dict[str, str]] = None,
        json_body: Optional[Dict[str, object]] = None,
        bearer_token: Optional[str] = None,
        timeout: int = 20,
    ) -> Tuple[int, object]:
        url = f"{self.config.vk_ads_api_base.rstrip('/')}{path}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        headers: Dict[str, str] = {"Accept": "application/json"}
        body: Optional[bytes] = None
        if bearer_token:
            headers["Authorization"] = f"Bearer {bearer_token}"
        if form_data is not None:
            body = urllib.parse.urlencode(form_data).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
        last_err: Optional[Exception] = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8")
                    return resp.status, (json.loads(raw) if raw.strip() else {})
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                try:
                    parsed = json.loads(err_body)
                except ValueError:
                    parsed = err_body
                return exc.code, parsed
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_err = exc
                if attempt < 2:
                    logger.warning("VK Ads transient network error on %s %s (attempt %d/3): %s", method, path, attempt + 1, exc)
                    time.sleep(1.0 * (attempt + 1))
                    continue
                raise
        raise RuntimeError(f"VK Ads HTTP request failed: {last_err}")

    def _load_persisted_token(self) -> Optional[Dict[str, object]]:
        if self._token_cache is not None:
            return self._token_cache
        if self.store is None:
            return None
        raw = self.store.get_flag(_TOKEN_FLAG_KEY, "")
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if isinstance(data, dict) and data.get("client_id") == self.config.vk_ads_client_id:
            self._token_cache = data
            return data
        return None

    def _save_persisted_token(self, token_data: Dict[str, object]) -> None:
        record: Dict[str, object] = {
            "client_id": self.config.vk_ads_client_id,
            "access_token": str(token_data.get("access_token", "")),
            "refresh_token": str(token_data.get("refresh_token", "")),
            "expires_at": float(token_data.get("expires_at", 0.0)),
        }
        self._token_cache = record
        if self.store is not None:
            self.store.set_flag(_TOKEN_FLAG_KEY, json.dumps(record))

    def _request_new_token(self, refresh_token: str = "") -> str:
        if refresh_token:
            code, payload = self._http_request(
                "POST",
                "/api/v2/oauth2/token.json",
                form_data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": self.config.vk_ads_client_id,
                    "client_secret": self.config.vk_ads_client_secret,
                },
            )
            if code == 200 and isinstance(payload, dict) and payload.get("access_token"):
                expires_in = int(payload.get("expires_in", 86400))
                self._save_persisted_token(
                    {
                        "access_token": payload["access_token"],
                        "refresh_token": payload.get("refresh_token") or refresh_token,
                        "expires_at": time.time() + expires_in,
                    }
                )
                return str(payload["access_token"])
            logger.warning("VK Ads refresh_token exchange failed (HTTP %s); falling back to client_credentials.", code)

        code, payload = self._http_request(
            "POST",
            "/api/v2/oauth2/token.json",
            form_data={
                "grant_type": "client_credentials",
                "client_id": self.config.vk_ads_client_id,
                "client_secret": self.config.vk_ads_client_secret,
            },
        )
        if code != 200 or not isinstance(payload, dict) or not payload.get("access_token"):
            raise RuntimeError(f"VK Ads OAuth2 token request failed (HTTP {code}): {payload}")
        expires_in = int(payload.get("expires_in", 86400))
        self._save_persisted_token(
            {
                "access_token": payload["access_token"],
                "refresh_token": payload.get("refresh_token", ""),
                "expires_at": time.time() + expires_in,
            }
        )
        return str(payload["access_token"])

    def _get_access_token(self, force_refresh: bool = False) -> str:
        cached = self._load_persisted_token()
        now = time.time()
        if not force_refresh and cached and cached.get("access_token"):
            expires_at = float(cached.get("expires_at", 0.0))
            if now < (expires_at - 600):
                return str(cached["access_token"])
        refresh_token = str(cached.get("refresh_token", "")) if cached else ""
        return self._request_new_token(refresh_token=refresh_token)

    def _api_call(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Dict[str, object]] = None,
        json_body: Optional[Dict[str, object]] = None,
    ) -> object:
        token = self._get_access_token(force_refresh=False)
        code, payload = self._http_request(method, path, query=query, json_body=json_body, bearer_token=token)
        if code == 401:
            token = self._get_access_token(force_refresh=True)
            code, payload = self._http_request(method, path, query=query, json_body=json_body, bearer_token=token)
        if not (200 <= code < 300):
            raise RuntimeError(f"VK Ads API {method} {path} failed (HTTP {code}): {payload}")
        return payload

    def verify_account(self) -> Dict[str, object]:
        """Read-only verification of VK Ads cabinet identity, currency, and wallet balance."""
        if self._verified_user is not None:
            return self._verified_user
        user = self._api_call(
            "GET",
            "/api/v2/user.json",
            query={"fields": "id,username,status,currency,info_currency,account,firstname,lastname"},
        )
        if not isinstance(user, dict):
            raise RuntimeError(f"Unexpected /api/v2/user.json payload: {user}")
        actual_id = str(user.get("id", "")).strip()
        expected_id = self.config.vk_ads_account_id.strip()
        if expected_id and actual_id != expected_id:
            raise RuntimeError(
                f"VK Ads account mismatch: expected cabinet {expected_id}, got {actual_id} ({user.get('username')})"
            )
        self._verified_user = user
        return user

    def fetch_account_balance(self) -> Dict[str, object]:
        if not self.is_configured():
            return {}
        self._verified_user = None
        user = self.verify_account()
        account = user.get("account") if isinstance(user.get("account"), dict) else {}
        currency = str(account.get("currency") or user.get("currency") or self.config.vk_ads_currency).upper()
        rate = self.config.currency_to_rmb(currency)
        balance_acc = _safe_float(account.get("balance"))
        hold_acc = _safe_float(account.get("currency_balance_hold"))
        available_acc = max(0.0, balance_acc - hold_acc)
        acc_type = str(account.get("type") or "")
        return {
            "platform": self.platform_name,
            "account_id": str(user.get("id", "")),
            "account_type": "自然人" if acc_type == "physical" else (acc_type or "unknown"),
            "currency": currency,
            "balance_account": round(balance_acc, 2),
            "hold_account": round(hold_acc, 2),
            "available_account": round(available_acc, 2),
            "balance_rmb": round(available_acc * rate, 2),
            "is_nonresident": bool(account.get("is_nonresident", False)),
            "status": str(user.get("status", "")),
        }

    def _account_currency(self) -> str:
        if self._verified_user and self._verified_user.get("currency"):
            return str(self._verified_user["currency"]).upper()
        return self.config.vk_ads_currency.upper()

    def fetch_campaign_spend(self, days: int = 1) -> List[Dict[str, object]]:
        if not self.is_configured():
            logger.warning("VK Ads credentials not configured yet; returning empty spend list.")
            return []

        user = self.verify_account()
        currency = str(user.get("currency") or self.config.vk_ads_currency).upper()
        rate = self.config.currency_to_rmb(currency)

        plans_resp = self._api_call("GET", "/api/v2/ad_plans.json", query={"fields": _PLAN_FIELDS})
        raw_plans = plans_resp.get("items", []) if isinstance(plans_resp, dict) else []
        plans: List[Dict[str, object]] = [
            p for p in raw_plans if isinstance(p, dict) and str(p.get("status", "")).lower() in _STATUS_TO_UNIFIED
        ]
        if not plans:
            return []

        today = _vk_today()
        start_date = today - timedelta(days=max(0, days - 1))
        ids_csv = ",".join(str(p["id"]) for p in plans)
        stats_resp = self._api_call(
            "GET",
            "/api/v2/statistics/ad_plans/day.json",
            query={
                "id": ids_csv,
                "date_from": start_date.isoformat(),
                "date_to": today.isoformat(),
                "metrics": "base",
            },
        )
        stats_by_id: Dict[str, Dict[str, object]] = {}
        raw_items = stats_resp.get("items", []) if isinstance(stats_resp, dict) else []
        for idx, item in enumerate(raw_items):
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or (plans[idx]["id"] if idx < len(plans) else ""))
            total_base = (item.get("total") or {}).get("base") or {}
            stats_by_id[item_id] = total_base

        rows: List[Dict[str, object]] = []
        for p in plans:
            pid = str(p["id"])
            base = stats_by_id.get(pid, {})
            spent_account = _safe_float(base.get("spent"))
            budget_account = _safe_float(p.get("budget_limit_day"))
            max_price = _safe_float(p.get("max_price"))
            rows.append(
                {
                    "platform": self.platform_name,
                    "campaign_id": pid,
                    "campaign_name": str(p.get("name", pid)),
                    "status": _STATUS_TO_UNIFIED[str(p.get("status", "")).lower()],
                    "daily_budget_rmb": round(budget_account * rate, 2),
                    "daily_budget_account": round(budget_account, 2),
                    "spend_rmb": round(spent_account * rate, 2),
                    "spend_account": round(spent_account, 2),
                    "currency": currency,
                    "shows": int(_safe_float(base.get("shows"))),
                    "clicks": int(_safe_float(base.get("clicks"))),
                    "conversions": _safe_float(base.get("goals")),
                    "autobidding_mode": str(p.get("autobidding_mode", "")),
                    "max_price": max_price,
                    "objective": str(p.get("objective", "")),
                    "ad_groups": p.get("ad_groups") or [],
                }
            )
        return rows

    def fetch_daily_trend(self, days: int = 7) -> List[Dict[str, object]]:
        """Fetch aggregated daily spend, impressions, clicks, CTR, CPC across active/blocked plans."""
        if not self.is_configured():
            return []
        user = self.verify_account()
        currency = str(user.get("currency") or self.config.vk_ads_currency).upper()
        rate = self.config.currency_to_rmb(currency)
        plans_resp = self._api_call("GET", "/api/v2/ad_plans.json", query={"fields": "id,status"})
        raw_plans = plans_resp.get("items", []) if isinstance(plans_resp, dict) else []
        plan_ids = [
            str(p["id"]) for p in raw_plans
            if isinstance(p, dict) and str(p.get("status", "")).lower() in _STATUS_TO_UNIFIED
        ]
        if not plan_ids:
            return []

        today = _vk_today()
        start_date = today - timedelta(days=max(0, days - 1))
        stats_resp = self._api_call(
            "GET",
            "/api/v2/statistics/ad_plans/day.json",
            query={
                "id": ",".join(plan_ids),
                "date_from": start_date.isoformat(),
                "date_to": today.isoformat(),
                "metrics": "base",
            },
        )
        by_date: Dict[str, Dict[str, float]] = {}
        for i in range(days):
            d = (start_date + timedelta(days=i)).isoformat()
            by_date[d] = {"spend_rmb": 0.0, "spend_account": 0.0, "shows": 0.0, "clicks": 0.0, "goals": 0.0}

        for item in (stats_resp.get("items", []) if isinstance(stats_resp, dict) else []):
            if not isinstance(item, dict):
                continue
            for row in item.get("rows") or []:
                if not isinstance(row, dict) or not row.get("date"):
                    continue
                d = str(row["date"])
                bucket = by_date.setdefault(d, {"spend_rmb": 0.0, "spend_account": 0.0, "shows": 0.0, "clicks": 0.0, "goals": 0.0})
                base = row.get("base") or {}
                spent_acc = _safe_float(base.get("spent"))
                bucket["spend_account"] += spent_acc
                bucket["spend_rmb"] += spent_acc * rate
                bucket["shows"] += _safe_float(base.get("shows"))
                bucket["clicks"] += _safe_float(base.get("clicks"))
                bucket["goals"] += _safe_float(base.get("goals"))

        trend: List[Dict[str, object]] = []
        for d in sorted(by_date.keys()):
            b = by_date[d]
            shows = int(b["shows"])
            clicks = int(b["clicks"])
            spend_rmb = round(b["spend_rmb"], 2)
            ctr = round((clicks / shows) * 100.0, 2) if shows > 0 else 0.0
            cpc_rmb = round(spend_rmb / clicks, 2) if clicks > 0 else 0.0
            trend.append(
                {
                    "date": d,
                    "spend_rmb": spend_rmb,
                    "spend_account": round(b["spend_account"], 2),
                    "currency": currency,
                    "shows": shows,
                    "clicks": clicks,
                    "goals": int(b["goals"]),
                    "ctr_pct": ctr,
                    "cpc_rmb": cpc_rmb,
                }
            )
        return trend

    def fetch_creative_performance(self, days: int = 7) -> List[Dict[str, object]]:
        """Fetch live VK Ads banners (copy, thumbnail, moderation/delivery) joined with N-day performance."""
        if not self.is_configured():
            return []
        user = self.verify_account()
        currency = str(user.get("currency") or self.config.vk_ads_currency).upper()
        rate = self.config.currency_to_rmb(currency)

        banners_resp = self._api_call(
            "GET",
            "/api/v2/banners.json",
            query={"fields": "id,name,ad_group_id,status,moderation_status,delivery,textblocks,content"},
        )
        raw_banners = [
            b for b in (banners_resp.get("items", []) if isinstance(banners_resp, dict) else [])
            if isinstance(b, dict) and str(b.get("status", "")).lower() != "deleted"
        ]
        if not raw_banners:
            return []

        today = _vk_today()
        start_date = today - timedelta(days=max(0, days - 1))
        ids_csv = ",".join(str(b["id"]) for b in raw_banners)
        stats_resp = self._api_call(
            "GET",
            "/api/v2/statistics/banners/day.json",
            query={
                "id": ids_csv,
                "date_from": start_date.isoformat(),
                "date_to": today.isoformat(),
                "metrics": "base",
            },
        )
        stats_by_id: Dict[str, Dict[str, object]] = {}
        for idx, item in enumerate(stats_resp.get("items", []) if isinstance(stats_resp, dict) else []):
            if not isinstance(item, dict):
                continue
            bid = str(item.get("id") or (raw_banners[idx]["id"] if idx < len(raw_banners) else ""))
            stats_by_id[bid] = (item.get("total") or {}).get("base") or {}

        rows: List[Dict[str, object]] = []
        total_spend_rmb = 0.0
        total_shows = 0
        total_clicks = 0

        for b in raw_banners:
            bid = str(b["id"])
            base = stats_by_id.get(bid, {})
            shows = int(_safe_float(base.get("shows")))
            clicks = int(_safe_float(base.get("clicks")))
            goals = int(_safe_float(base.get("goals")))
            spent_acc = _safe_float(base.get("spent"))
            spend_rmb = round(spent_acc * rate, 2)
            ctr_pct = round((clicks / shows) * 100.0, 2) if shows > 0 else 0.0
            cpc_rmb = round(spend_rmb / clicks, 2) if clicks > 0 else None
            cpm_rmb = round((spend_rmb / shows) * 1000.0, 2) if shows > 0 else None
            cpa_rmb = round(spend_rmb / goals, 2) if goals > 0 else None

            total_spend_rmb += spend_rmb
            total_shows += shows
            total_clicks += clicks

            headline, body_text, cta = _extract_banner_copy(b.get("textblocks"))
            thumb_url = _extract_banner_thumbnail(b.get("content"))
            rows.append(
                {
                    "platform": self.platform_name,
                    "banner_id": bid,
                    "ad_group_id": str(b.get("ad_group_id", "")),
                    "name": str(b.get("name") or f"Ad #{bid}"),
                    "status": _STATUS_TO_UNIFIED.get(str(b.get("status", "")).lower(), str(b.get("status", "")).upper()),
                    "moderation_status": str(b.get("moderation_status", "")),
                    "delivery": str(b.get("delivery", "")),
                    "headline": headline,
                    "body": body_text,
                    "cta": cta,
                    "thumbnail_url": thumb_url,
                    "shows": shows,
                    "clicks": clicks,
                    "goals": goals,
                    "spend_account": round(spent_acc, 2),
                    "spend_rmb": spend_rmb,
                    "currency": currency,
                    "ctr_pct": ctr_pct,
                    "cpc_rmb": cpc_rmb,
                    "cpm_rmb": cpm_rmb,
                    "cpa_rmb": cpa_rmb,
                    "window_days": days,
                }
            )

        avg_ctr = (total_clicks / total_shows * 100.0) if total_shows > 0 else 0.0
        avg_cpc = (total_spend_rmb / total_clicks) if total_clicks > 0 else 0.0

        for r in rows:
            r["spend_share_pct"] = round((r["spend_rmb"] / total_spend_rmb * 100.0), 1) if total_spend_rmb > 0 else 0.0
            r["impr_share_pct"] = round((r["shows"] / total_shows * 100.0), 1) if total_shows > 0 else 0.0
            r["ctr_vs_avg_pct"] = (
                round(((r["ctr_pct"] - avg_ctr) / avg_ctr) * 100.0, 1)
                if avg_ctr > 0 and r["shows"] >= 100
                else None
            )
            r["verdict"] = _classify_creative_verdict(r, avg_ctr, avg_cpc)

        return rows

    def pause_campaign(self, campaign_id: str, reason: str) -> bool:
        if self.config.dry_run or not self.is_configured():
            logger.info("[DRY-RUN] Pause VK Ads plan %s: %s", campaign_id, reason)
            return True
        self.verify_account()
        self._api_call("POST", f"/api/v2/ad_plans/{campaign_id}.json", json_body={"status": "blocked"})
        logger.info("Paused VK Ads plan %s: %s", campaign_id, reason)
        return True

    def resume_campaign(self, campaign_id: str, reason: str) -> bool:
        if self.config.dry_run or not self.is_configured():
            logger.info("[DRY-RUN] Resume VK Ads plan %s: %s", campaign_id, reason)
            return True
        self.verify_account()
        self._api_call("POST", f"/api/v2/ad_plans/{campaign_id}.json", json_body={"status": "active"})
        logger.info("Resumed VK Ads plan %s: %s", campaign_id, reason)
        return True

    def update_daily_budget(self, campaign_id: str, new_budget_rmb: float, reason: str) -> bool:
        capped_rmb = min(new_budget_rmb, self.config.daily_budget_cap_rmb)
        currency = self._account_currency()
        rate = self.config.currency_to_rmb(currency)
        new_budget_account = max(1.0, round(capped_rmb / rate, 2))
        if self.config.dry_run or not self.is_configured():
            logger.info(
                "[DRY-RUN] Update VK Ads plan %s budget -> ¥%.2f (%s %.2f): %s",
                campaign_id,
                capped_rmb,
                currency,
                new_budget_account,
                reason,
            )
            return True
        self.verify_account()
        self._api_call(
            "POST",
            f"/api/v2/ad_plans/{campaign_id}.json",
            json_body={"budget_limit_day": new_budget_account},
        )
        logger.info("Updated VK Ads plan %s daily budget -> %s %.2f (¥%.2f)", campaign_id, currency, new_budget_account, capped_rmb)
        return True

    def adjust_target_bid(self, campaign_id: str, delta_pct: float, reason: str) -> bool:
        clamped = max(-0.25, min(0.20, delta_pct))
        if self.config.dry_run or not self.is_configured():
            logger.info("[DRY-RUN] Adjust VK Ads plan %s bid by %+.0f%%: %s", campaign_id, clamped * 100, reason)
            return True

        self.verify_account()
        currency = self._account_currency()
        rate = self.config.currency_to_rmb(currency)
        plan = self._api_call(
            "GET",
            f"/api/v2/ad_plans/{campaign_id}.json",
            query={"fields": "id,autobidding_mode,max_price,budget_limit_day"},
        )
        if not isinstance(plan, dict):
            return False

        current_max_price = _safe_float(plan.get("max_price"))
        if current_max_price > 0:
            max_cap = round(self.config.activation_hard_cap_rmb / rate, 2)
            new_max_price = max(0.01, min(max_cap, round(current_max_price * (1.0 + clamped), 2)))
            self._api_call(
                "POST",
                f"/api/v2/ad_plans/{campaign_id}.json",
                json_body={"max_price": f"{new_max_price:.2f}"},
            )
            logger.info("Adjusted VK Ads plan %s max_price %.2f -> %.2f %s", campaign_id, current_max_price, new_max_price, currency)
            return True

        # Automatic lowest-price (max_goals, max_price=0) plans have no manual bid cap.
        # On defensive bid cuts (delta_pct < 0), safely throttle daily budget by the same ratio.
        current_budget = _safe_float(plan.get("budget_limit_day"))
        if clamped < 0 and current_budget > 1.0:
            new_budget = max(1.0, round(current_budget * (1.0 + clamped), 2))
            self._api_call(
                "POST",
                f"/api/v2/ad_plans/{campaign_id}.json",
                json_body={"budget_limit_day": new_budget},
            )
            logger.info(
                "VK Ads plan %s uses autobidding (%s) with no max_price; throttled budget %.2f -> %.2f %s (%s)",
                campaign_id,
                plan.get("autobidding_mode"),
                current_budget,
                new_budget,
                currency,
                reason,
            )
            return True

        logger.warning(
            "VK Ads plan %s uses autobidding (%s) with max_price=0; skipping %+.0f%% bid adjustment.",
            campaign_id,
            plan.get("autobidding_mode"),
            clamped * 100,
        )
        return False


def _vk_today() -> date:
    """VK Ads reporting endpoints validate dates against Moscow time (UTC+3), not Beijing/local host time."""
    return (datetime.now(timezone.utc) + timedelta(hours=3)).date()


def _safe_float(value: object) -> float:
    if value is None or value == "":
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _extract_banner_copy(textblocks: object) -> Tuple[str, str, str]:
    if not isinstance(textblocks, dict):
        return "", "", ""
    headline = ""
    body = ""
    cta = ""
    for key, val in textblocks.items():
        if not isinstance(val, dict):
            continue
        txt = str(val.get("text") or "").strip()
        if not txt:
            continue
        k = key.lower()
        if "title" in k and not headline:
            headline = txt
        elif "cta" in k and not cta:
            cta = txt
        elif "text" in k and not body:
            body = txt
    return headline, body, cta


def _extract_banner_thumbnail(content: object) -> str:
    if not isinstance(content, dict):
        return ""
    preferred_keys = [k for k in content.keys() if not k.lower().startswith("icon")]
    ordered_keys = preferred_keys + [k for k in content.keys() if k not in preferred_keys]
    for key in ordered_keys:
        entry = content.get(key)
        if not isinstance(entry, dict):
            continue
        variants = entry.get("variants")
        if not isinstance(variants, dict):
            continue
        for size_pref in ("480x270", "600x336", "320x180", "256x256", "original"):
            v = variants.get(size_pref)
            if isinstance(v, dict) and v.get("url"):
                return str(v["url"])
        for v in variants.values():
            if isinstance(v, dict) and v.get("url"):
                return str(v["url"])
    return ""


def _classify_creative_verdict(row: Dict[str, object], avg_ctr: float, avg_cpc: float) -> str:
    if row.get("status") != "ENABLED":
        return "paused"
    if str(row.get("moderation_status", "")).lower() not in {"", "allowed"}:
        return "moderation"
    shows = int(row.get("shows", 0))
    clicks = int(row.get("clicks", 0))
    if shows < 200 or clicks < 5:
        return "pending"
    ctr = float(row.get("ctr_pct", 0.0))
    cpc = row.get("cpc_rmb")
    if avg_ctr > 0 and ctr >= avg_ctr * 1.15 and (cpc is None or avg_cpc <= 0 or float(cpc) <= avg_cpc * 1.05):
        return "winner"
    if avg_ctr > 0 and ctr < avg_ctr * 0.75:
        return "fatigue"
    return "steady"
