from __future__ import annotations

import os
import tempfile
import unittest

from app.ad_ltv_estimator import estimate_future_ad_ltv
from app.ads.vk_ads_adapter import VkAdsAdapter
from app.audit_store import AuditStore
from app.bigquery_client import aggregate_channel_quality, build_country_quality_sql
from app.config import AppConfig
from app.creative_pipeline import check_creative_compliance, export_verified_brazil_pack, parse_ai_creative_json
from app.dashboard import build_status_payload, diagnose_funnel, parse_config_form, render_dashboard_html, verify_basic_auth
from app.main import collect_live_campaigns, execute_actions
from app.models import CampaignPerformance, HostUsageMetrics, OptimizationAction
from app.rules_engine import evaluate_account_guardrails
from app.telegram_bot import format_daily_report


def _campaign(**overrides) -> CampaignPerformance:
    usage = overrides.pop(
        "host_usage",
        HostUsageMetrics(
            country="BR",
            dau=50,
            avg_host_sessions_per_day=3.5,
            avg_host_page_views_per_day=7.0,
            avg_host_dwell_sec_per_day=95.0,
            avg_clone_launches_per_day=3.0,
            d1_retention=0.28,
            d7_retention=0.12,
        ),
    )
    base = dict(
        platform="google_ads",
        campaign_id="c1",
        campaign_name="ga_br_pt_v1",
        country="BR",
        status="ENABLED",
        daily_budget_rmb=100.0,
        spend_rmb=60.0,
        installs=40,
        clone_attempts=36,
        clone_successes=30,
        first_clone_launched=28,
        d1_retention=0.28,
        d7_retention=0.12,
        host_usage=usage,
        hours_running=96.0,
        days_stable=4,
    )
    base.update(overrides)
    return CampaignPerformance(**base)


class GrowthAutomationTest(unittest.TestCase):
    def setUp(self):
        self.cfg = AppConfig(dry_run=True, target_countries=("BR",))

    def test_ad_ltv_estimator_scales_with_host_pages_and_dwell(self):
        low = estimate_future_ad_ltv(
            HostUsageMetrics(
                country="BR",
                avg_host_sessions_per_day=1.2,
                avg_host_page_views_per_day=2.5,
                avg_host_dwell_sec_per_day=20.0,
                d1_retention=0.15,
            )
        )
        high = estimate_future_ad_ltv(
            HostUsageMetrics(
                country="BR",
                avg_host_sessions_per_day=4.5,
                avg_host_page_views_per_day=9.0,
                avg_host_dwell_sec_per_day=140.0,
                avg_clone_launches_per_day=4.0,
                d1_retention=0.32,
                d7_retention=0.15,
            )
        )
        self.assertGreater(high.total_safe_daily_imps, low.total_safe_daily_imps)
        self.assertGreater(high.estimated_ltv_d30_rmb, low.estimated_ltv_d30_rmb)
        self.assertGreater(high.estimated_ltv_d90_rmb, high.estimated_ltv_d30_rmb)
        self.assertEqual(len(high.format_plans), 4)

    def test_daily_hard_stop_pauses_all_enabled_campaigns(self):
        campaigns = [
            _campaign(campaign_id="c1", spend_rmb=110.0),
            _campaign(campaign_id="c2", spend_rmb=86.0),
        ]
        actions, _ = evaluate_account_guardrails(campaigns, self.cfg)
        self.assertEqual(len(actions), 2)
        self.assertTrue(all(a.action_type == "PAUSE_CAMPAIGN" and a.severity == "P0" for a in actions))

    def test_activation_cost_above_3_rmb_triggers_hard_pause(self):
        # Spend ¥64 / 20 activations = ¥3.20 > ¥3.00 absolute cap
        c = _campaign(spend_rmb=64.0, installs=35, first_clone_launched=20)
        actions, _ = evaluate_account_guardrails([c], self.cfg)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].action_type, "PAUSE_CAMPAIGN")
        self.assertEqual(actions[0].severity, "P0")

    def test_clone_success_rate_below_70_percent_triggers_quality_guard(self):
        # 18 / 30 = 60% -> bid cut; 15 / 30 = 50% -> immediate pause
        mild = _campaign(campaign_id="c_mild", clone_attempts=30, clone_successes=19, first_clone_launched=25)
        severe = _campaign(campaign_id="c_sev", clone_attempts=30, clone_successes=15, first_clone_launched=25)
        actions, _ = evaluate_account_guardrails([mild, severe], self.cfg)
        by_id = {a.campaign_id: a for a in actions}
        self.assertEqual(by_id["c_mild"].action_type, "ADJUST_BID")
        self.assertEqual(by_id["c_sev"].action_type, "PAUSE_CAMPAIGN")

    def test_soft_cpi_above_2_rmb_allows_elasticity_for_high_ad_ltv_and_safe_activation(self):
        # CPI = 66 / 30 = ¥2.20 (> ¥2 soft), Activation = 66 / 24 = ¥2.75 (<= ¥3 hard), success=83%, strong host dwell
        strong = _campaign(
            spend_rmb=66.0,
            installs=30,
            clone_attempts=30,
            clone_successes=25,
            first_clone_launched=24,
            host_usage=HostUsageMetrics(
                country="BR",
                avg_host_sessions_per_day=5.0,
                avg_host_page_views_per_day=10.0,
                avg_host_dwell_sec_per_day=150.0,
                avg_clone_launches_per_day=4.0,
                d1_retention=0.35,
                d7_retention=0.16,
            ),
        )
        actions, _ = evaluate_account_guardrails([strong], self.cfg)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].action_type, "ADJUST_BID")
        self.assertEqual(actions[0].bid_delta_pct, -0.10)

    def test_winning_campaign_scales_budget_within_200_rmb_cap(self):
        winner = _campaign(
            daily_budget_rmb=120.0,
            spend_rmb=60.0,
            installs=40,           # CPI ¥1.50
            clone_attempts=38,
            clone_successes=32,    # 84.2%
            first_clone_launched=30,  # CPA ¥2.00
            days_stable=4,
            host_usage=HostUsageMetrics(
                country="BR",
                avg_host_sessions_per_day=4.5,
                avg_host_page_views_per_day=9.0,
                avg_host_dwell_sec_per_day=130.0,
                avg_clone_launches_per_day=4.0,
                d1_retention=0.32,
                d7_retention=0.14,
            ),
        )
        actions, ltv_map = evaluate_account_guardrails([winner], self.cfg)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].action_type, "ADJUST_BUDGET")
        self.assertEqual(actions[0].new_budget_rmb, 138.0)
        report = format_daily_report([winner], ltv_map, actions, self.cfg)
        self.assertIn("广告预估", report)
        self.assertIn("宿主", report)
        self.assertIn("<pre>", report)

    def test_creative_compliance_blocks_trademarks_and_exports_clean_brazil_pack(self):
        ok_bad, reasons = check_creative_compliance("Use 2 WhatsApp accounts and bypass ban easily!")
        self.assertFalse(ok_bad)
        self.assertIn("trademark:whatsapp", reasons)
        self.assertIn("policy:bypass ban", reasons)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(creative_output_dir=tmp)
            out_file = export_verified_brazil_pack(cfg)
            self.assertTrue(os.path.exists(out_file))

        raw_ai = """```json
        [
          {"hook_type":"bad_brand","headline":"2 WhatsApp no Celular","description":"Use dois WhatsApp facil.","video_script":"..."},
          {"hook_type":"too_long","headline":"Um titulo muito longo que passa de trinta caracteres","description":"Ok","video_script":"..."},
          {"hook_type":"clean","headline":"2 Contas Sem Trocar","description":"Separe trabalho e vida pessoal no mesmo aparelho com seguranca.","video_script":"Roteiro curto."}
        ]
        ```"""
        parsed = parse_ai_creative_json(raw_ai)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].hook_type, "clean")

    def test_audit_store_kill_switch_and_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AuditStore(os.path.join(tmp, "state.db"))
            self.assertFalse(store.is_killed())
            store.set_killed(True)
            self.assertTrue(store.is_killed())
            c = _campaign(spend_rmb=64.0, installs=35, first_clone_launched=20)
            actions, _ = evaluate_account_guardrails([c], self.cfg)
            store.record_action(actions[0], executed=True, dry_run=True)
            self.assertIn("c1", store.campaigns_in_cooldown(48))

    def test_bigquery_sql_targets_host_usage_and_brazil(self):
        sql = build_country_quality_sql("your-gcp-project-id", "analytics_123456", ["BR"])
        self.assertIn("host_daily_usage", sql)
        self.assertIn("first_clone_launched", sql)
        self.assertIn("clone_create_result", sql)
        self.assertIn("b.outcome IN ('success', 'failed')", sql)
        self.assertIn("LOWER(b.first_channel) = 'play'", sql)
        self.assertIn("'BR'", sql)

    def test_dashboard_auth_and_html_rendering(self):
        import base64
        token = base64.b64encode(b"admin:secret123").decode()
        self.assertTrue(verify_basic_auth(f"Basic {token}", "secret123"))
        self.assertFalse(verify_basic_auth(f"Basic {token}", "wrong"))
        self.assertFalse(verify_basic_auth(None, "secret123"))

        with tempfile.TemporaryDirectory() as tmp:
            store = AuditStore(os.path.join(tmp, "state.db"))
            cfg = AppConfig(state_db_path=os.path.join(tmp, "state.db"), creative_output_dir=tmp)
            export_verified_brazil_pack(cfg)
            payload = build_status_payload(cfg, store)
            page = render_dashboard_html(payload)
            self.assertIn("Twin Space 自动化投流监控台", page)
            self.assertIn("Kill Switch", page)
            self.assertIn("2 Contas no Mesmo Celular", page)
            self.assertIn("VK Ads API", page)

    def test_bigquery_sql_supports_russia_rustore_without_brazil_leak(self):
        sql = build_country_quality_sql("your-gcp-project-id", "analytics_123456", ["RU"], channel_filter="rustore")
        self.assertIn("'RU'", sql)
        self.assertIn("'RUSSIA'", sql)
        self.assertIn("LOWER(b.first_channel) = 'rustore'", sql)
        self.assertNotIn("'BRAZIL'", sql)

    def test_vk_ads_adapter_token_persistence_spend_parsing_and_guardrails(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AuditStore(os.path.join(tmp, "state.db"))
            cfg = AppConfig(
                dry_run=False,
                ad_platforms=("vk_ads",),
                vk_ads_client_id="cid_test",
                vk_ads_client_secret="sec_test",
                vk_ads_account_id="1000000001",
                vk_ads_currency="USD",
                usd_to_rmb=7.20,
            )
            calls = []

            class FakeVkAdapter(VkAdsAdapter):
                def _http_request(self, method, path, *, query=None, form_data=None, json_body=None, bearer_token=None, timeout=20):
                    calls.append((method, path, query, form_data, json_body))
                    if path == "/api/v2/oauth2/token.json":
                        return 200, {
                            "access_token": "tok_abc",
                            "refresh_token": "ref_xyz",
                            "expires_in": 86400,
                        }
                    if path == "/api/v2/user.json":
                        return 200, {"id": 1000000001, "currency": "USD", "status": "active", "username": "vk_user"}
                    if path == "/api/v2/ad_plans.json":
                        return 200, {
                            "items": [
                                {
                                    "id": 500001,
                                    "name": "demo_ru_rustore_campaign_v1",
                                    "status": "active",
                                    "budget_limit_day": 4.0,
                                    "autobidding_mode": "max_goals",
                                    "max_price": "0.00",
                                    "objective": "appinstalls",
                                    "ad_groups": [{"id": 600001}],
                                },
                                {
                                    "id": 99999,
                                    "name": "DeletedPlan",
                                    "status": "deleted",
                                    "budget_limit_day": 10.0,
                                },
                            ]
                        }
                    if path == "/api/v2/statistics/ad_plans/day.json":
                        return 200, {
                            "items": [
                                {
                                    "id": 500001,
                                    "total": {"base": {"shows": 1200, "clicks": 60, "goals": 12, "spent": "2.50"}},
                                }
                            ]
                        }
                    if path == "/api/v2/ad_plans/500001.json" and method == "GET":
                        return 200, {
                            "id": 500001,
                            "autobidding_mode": "max_goals",
                            "max_price": "0.00",
                            "budget_limit_day": 4.0,
                        }
                    if path == "/api/v2/ad_plans/500001.json" and method == "POST":
                        return 200, {"id": 500001, "ok": True}
                    raise AssertionError(f"Unexpected HTTP call: {method} {path}")

            vk1 = FakeVkAdapter(cfg, store=store)
            self.assertTrue(vk1.is_configured())
            rows = vk1.fetch_campaign_spend(days=1)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["campaign_id"], "500001")
            self.assertEqual(rows[0]["status"], "ENABLED")
            self.assertAlmostEqual(rows[0]["daily_budget_rmb"], 28.80, places=2)
            self.assertAlmostEqual(rows[0]["spend_rmb"], 18.00, places=2)

            # A second adapter instance sharing AuditStore must reuse the cached token (no second token call)
            vk2 = FakeVkAdapter(cfg, store=store)
            vk2.fetch_campaign_spend(days=1)
            token_calls = [c for c in calls if c[1] == "/api/v2/oauth2/token.json"]
            self.assertEqual(len(token_calls), 1)

            # Defensive bid cut on max_goals (max_price=0) falls back to throttling daily budget
            self.assertTrue(vk2.adjust_target_bid("500001", -0.25, "clone rate guard"))
            post_bodies = [c[4] for c in calls if c[0] == "POST" and c[1] == "/api/v2/ad_plans/500001.json"]
            self.assertEqual(post_bodies[-1], {"budget_limit_day": 3.0})

            # Pause sends status=blocked
            self.assertTrue(vk2.pause_campaign("500001", "hard stop"))
            post_bodies = [c[4] for c in calls if c[0] == "POST" and c[1] == "/api/v2/ad_plans/500001.json"]
            self.assertEqual(post_bodies[-1], {"status": "blocked"})

            # Account mismatch must raise before any write
            bad_cfg = AppConfig(
                dry_run=False,
                vk_ads_client_id="cid_test",
                vk_ads_client_secret="sec_test",
                vk_ads_account_id="9999999999",
            )
            vk_bad = FakeVkAdapter(bad_cfg, store=store)
            with self.assertRaises(RuntimeError):
                vk_bad.verify_account()

    def test_vk_channel_aggregate_prevents_false_zero_activation_pause(self):
        cfg = AppConfig(
            dry_run=True,
            ad_platforms=("vk_ads",),
            vk_ads_country="RU",
            vk_ads_bq_channel_filter="rustore",
            vk_ads_attribution_mode="channel_aggregate",
        )

        class StubVk:
            platform_name = "vk_ads"
            paused = []

            def fetch_campaign_spend(self, days=1):
                return [
                    {
                        "platform": "vk_ads",
                        "campaign_id": "500001",
                        "campaign_name": "demo_ru_rustore_campaign_v1",
                        "status": "ENABLED",
                        "daily_budget_rmb": 28.8,
                        "spend_rmb": 18.0,
                        "conversions": 0.0,
                    }
                ]

            def pause_campaign(self, campaign_id, reason):
                self.paused.append((campaign_id, reason))
                return True

        class StubBq:
            def fetch_campaign_quality(self, lookback_days=7, countries=None, channel_filter=None):
                assert countries == ["RU"]
                assert channel_filter == "rustore"
                return {
                    "(direct)": {
                        "installs": 14,
                        "clone_attempts": 12,
                        "clone_successes": 10,
                        "first_clone_launched": 10,
                        "d1_retention": 0.30,
                        "d7_retention": 0.12,
                        "host_usage": HostUsageMetrics(
                            country="RU",
                            dau=14,
                            avg_host_sessions_per_day=3.0,
                            avg_host_page_views_per_day=6.5,
                            avg_host_dwell_sec_per_day=90.0,
                            avg_clone_launches_per_day=2.8,
                            d1_retention=0.30,
                            d7_retention=0.12,
                        ),
                    }
                }

        vk_stub = StubVk()
        campaigns = collect_live_campaigns(cfg, {"vk_ads": vk_stub}, StubBq())
        self.assertEqual(len(campaigns), 1)
        self.assertEqual(campaigns[0].platform, "vk_ads")
        self.assertEqual(campaigns[0].country, "RU")
        self.assertEqual(campaigns[0].first_clone_launched, 10)
        # Spend ¥18 / 10 activations = ¥1.80 <= ¥3.00 -> must NOT trigger P0 zero-activation pause!
        actions, ltv_map = evaluate_account_guardrails(campaigns, cfg)
        self.assertEqual(actions, [])
        self.assertGreater(ltv_map["500001"].estimated_ltv_d90_rmb, 0.0)

        # Verify execute_actions routes vk_ads actions to vk_stub
        with tempfile.TemporaryDirectory() as tmp:
            store = AuditStore(os.path.join(tmp, "state.db"))
            act = OptimizationAction(
                platform="vk_ads",
                campaign_id="500001",
                campaign_name="demo_ru_rustore_campaign_v1",
                action_type="PAUSE_CAMPAIGN",
                severity="P0",
                reason="test route",
            )
            executed = execute_actions([act], {"vk_ads": vk_stub}, store, cfg)
            self.assertEqual(len(executed), 1)
            self.assertEqual(vk_stub.paused[0][0], "500001")

    def test_vk_creative_comparison_verdicts_and_web_config_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AuditStore(os.path.join(tmp, "state.db"))
            cfg = AppConfig(
                dry_run=True,
                ad_platforms=("vk_ads",),
                vk_ads_client_id="cid_test",
                vk_ads_client_secret="sec_test",
                vk_ads_account_id="1000000001",
                vk_ads_currency="USD",
                usd_to_rmb=7.20,
                state_db_path=os.path.join(tmp, "state.db"),
                creative_output_dir=tmp,
            )

            class FakeCreativeVk(VkAdsAdapter):
                def _http_request(self, method, path, *, query=None, form_data=None, json_body=None, bearer_token=None, timeout=20):
                    if path == "/api/v2/oauth2/token.json":
                        return 200, {"access_token": "tok", "refresh_token": "ref", "expires_in": 86400}
                    if path == "/api/v2/user.json":
                        return 200, {"id": 1000000001, "currency": "USD", "status": "active"}
                    if path == "/api/v2/banners.json":
                        return 200, {
                            "items": [
                                {
                                    "id": 700001,
                                    "name": "Ad1_Messengers_NoAds",
                                    "ad_group_id": 600001,
                                    "status": "active",
                                    "moderation_status": "allowed",
                                    "delivery": "delivering",
                                    "textblocks": {
                                        "title_40_vkads": {"text": "2 аккаунта без рекламы"},
                                        "text_50": {"text": "Клоны бесплатно"},
                                    },
                                    "content": {
                                        "image_1080x607": {"variants": {"480x270": {"url": "https://img.example/ad1.png"}}},
                                    },
                                },
                                {
                                    "id": 700002,
                                    "name": "Ad2_AntiAds_ZeroRub",
                                    "ad_group_id": 600001,
                                    "status": "active",
                                    "moderation_status": "allowed",
                                    "delivery": "delivering",
                                    "textblocks": {
                                        "title_40_vkads": {"text": "Клоны без рекламы · 0 ₽"},
                                        "text_50": {"text": "Twin Space бесплатен"},
                                    },
                                    "content": {
                                        "image_1080x607": {"variants": {"480x270": {"url": "https://img.example/ad2.png"}}},
                                    },
                                },
                            ]
                        }
                    if path == "/api/v2/statistics/banners/day.json":
                        return 200, {
                            "items": [
                                {"id": 700001, "total": {"base": {"shows": 2000, "clicks": 80, "goals": 16, "spent": "2.00"}}},
                                {"id": 700002, "total": {"base": {"shows": 2000, "clicks": 20, "goals": 2, "spent": "2.00"}}},
                            ]
                        }
                    raise AssertionError(f"Unexpected call: {method} {path}")

            vk = FakeCreativeVk(cfg, store=store)
            creatives = vk.fetch_creative_performance(days=7)
            self.assertEqual(len(creatives), 2)
            by_id = {c["banner_id"]: c for c in creatives}
            self.assertEqual(by_id["700001"]["verdict"], "winner")
            self.assertEqual(by_id["700002"]["verdict"], "fatigue")
            self.assertEqual(by_id["700001"]["thumbnail_url"], "https://img.example/ad1.png")
            self.assertAlmostEqual(by_id["700001"]["spend_share_pct"], 50.0)

            overrides = parse_config_form(
                {
                    "dry_run": ["false"],
                    "ad_platforms": ["vk_ads", "google_ads"],
                    "vk_ads_attribution_mode": ["channel_aggregate"],
                    "daily_budget_cap_rmb": ["150"],
                    "daily_hard_stop_rmb": ["180"],
                    "min_clone_success_rate_pct": ["75"],
                }
            )
            store.save_config_overrides(overrides)
            merged = cfg.with_overrides(store.load_config_overrides())
            self.assertFalse(merged.dry_run)
            self.assertEqual(merged.ad_platforms, ("vk_ads", "google_ads"))
            self.assertEqual(merged.daily_budget_cap_rmb, 150.0)
            self.assertEqual(merged.daily_hard_stop_rmb, 150.0)
            self.assertAlmostEqual(merged.min_clone_success_rate, 0.75)

            store.save_snapshot(
                {
                    "updated_at": "2026-12-25 23:55:00",
                    "total_spend_rmb": 28.8,
                    "campaigns": [],
                    "live_creatives": creatives,
                    "daily_trend": [{"date": "2026-12-25", "spend_rmb": 28.8, "shows": 4000, "clicks": 100, "goals": 18}],
                }
            )
            payload = build_status_payload(cfg, store)
            html_page = render_dashboard_html(payload)
            self.assertIn("Ad1_Messengers_NoAds", html_page)
            self.assertIn("🏆 潜力胜出", html_page)
            self.assertIn("第一性原理瓶颈诊断", html_page)
            self.assertIn("/api/config", html_page)
            self.assertIn("https://img.example/ad1.png", html_page)

    def test_vk_balance_resume_and_dual_market_cards(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AuditStore(os.path.join(tmp, "state.db"))
            cfg = AppConfig(
                dry_run=False,
                ad_platforms=("vk_ads", "google_ads"),
                vk_ads_client_id="cid_test",
                vk_ads_client_secret="sec_test",
                vk_ads_account_id="1000000001",
                vk_ads_currency="USD",
                usd_to_rmb=7.20,
                state_db_path=os.path.join(tmp, "state.db"),
                creative_output_dir=tmp,
            )
            posts = []

            class FakeBalVk(VkAdsAdapter):
                def _http_request(self, method, path, *, query=None, form_data=None, json_body=None, bearer_token=None, timeout=20):
                    if path == "/api/v2/oauth2/token.json":
                        return 200, {"access_token": "tok", "refresh_token": "ref", "expires_in": 86400}
                    if path == "/api/v2/user.json":
                        return 200, {
                            "id": 1000000001,
                            "currency": "USD",
                            "status": "active",
                            "account": {"id": 800001, "balance": "75.00", "currency_balance_hold": "5.00", "type": "physical", "currency": "USD", "is_nonresident": True},
                        }
                    if method == "POST" and path == "/api/v2/ad_plans/500001.json":
                        posts.append(json_body)
                        return 200, {"id": 500001}
                    raise AssertionError(f"Unexpected call: {method} {path}")

            vk = FakeBalVk(cfg, store=store)
            bal = vk.fetch_account_balance()
            self.assertEqual(bal["account_type"], "自然人")
            self.assertAlmostEqual(bal["available_account"], 70.0)
            self.assertAlmostEqual(bal["balance_rmb"], 504.0)
            self.assertTrue(vk.resume_campaign("500001", "manual start"))
            self.assertEqual(posts[-1], {"status": "active"})

            store.save_snapshot(
                {
                    "updated_at": "2026-12-26 01:10:00",
                    "total_spend_rmb": 0.0,
                    "campaigns": [
                        {
                            "platform": "vk_ads",
                            "campaign_id": "500001",
                            "campaign_name": "demo_ru_rustore_campaign_v1",
                            "country": "RU",
                            "status": "ENABLED",
                            "daily_budget_rmb": 28.8,
                            "spend_rmb": 0.0,
                            "installs": 35,
                            "first_clone_launched": 15,
                            "clone_success_rate": 1.0,
                            "host_pv": 4.2,
                            "host_dwell_sec": 60.0,
                            "est_ltv_d30_rmb": 0.5,
                            "est_ltv_d90_rmb": 0.9,
                        }
                    ],
                    "market_summaries": [
                        {
                            "country": "RU",
                            "label": "俄罗斯 · RuStore",
                            "flag": "🇷🇺",
                            "platform": "vk_ads",
                            "platform_label": "VK Ads",
                            "channel": "rustore",
                            "account_id": "1000000001",
                            "account_type": "自然人",
                            "currency": "USD",
                            "balance_account": 70.0,
                            "balance_rmb": 504.0,
                            "runway_days": 17.5,
                            "total_campaigns": 1,
                            "enabled_campaigns": 1,
                            "live_creatives_count": 5,
                            "daily_budget_rmb": 28.8,
                            "spend_today_rmb": 0.0,
                            "installs_7d": 35,
                            "activations_7d": 15,
                            "activation_rate_pct": 42.9,
                            "clone_success_rate_pct": 100.0,
                            "d1_retention_pct": 5.7,
                            "host_pv": 4.2,
                            "host_dwell_sec": 60.0,
                            "est_ltv_d90_rmb": 0.9,
                        },
                        {
                            "country": "BR",
                            "label": "巴西 · Google Play",
                            "flag": "🇧🇷",
                            "platform": "google_ads",
                            "platform_label": "Google Ads",
                            "channel": "play",
                            "account_id": "1234567890",
                            "account_type": "企业预付费",
                            "currency": "CNY",
                            "balance_account": 0.0,
                            "balance_rmb": 0.0,
                            "runway_days": None,
                            "total_campaigns": 0,
                            "enabled_campaigns": 0,
                            "live_creatives_count": 0,
                            "daily_budget_rmb": 0.0,
                            "spend_today_rmb": 0.0,
                            "installs_7d": 12,
                            "activations_7d": 6,
                            "activation_rate_pct": 50.0,
                            "clone_success_rate_pct": 92.0,
                            "d1_retention_pct": 25.0,
                            "host_pv": 5.5,
                            "host_dwell_sec": 85.0,
                            "est_ltv_d90_rmb": 2.4,
                        },
                    ],
                }
            )
            page = render_dashboard_html(build_status_payload(cfg, store))
            self.assertIn("俄罗斯 · RuStore", page)
            self.assertIn("巴西 · Google Play", page)
            self.assertIn("USD 70.00", page)
            self.assertIn("预计可烧 17.5 天", page)
            self.assertIn("余额为 0 · 待充值", page)
            self.assertIn("/api/campaign/toggle", page)
            self.assertIn("⏸ 关闭", page)


if __name__ == "__main__":
    unittest.main()
