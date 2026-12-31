"""Offline Phoenix Grove (/v1/usage) quota fetcher contracts. No network."""
from __future__ import annotations

import importlib
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

USAGE_URL = "https://api.pgsgrove.com/v1/usage"


def live_payload():
    """Live shape from GET /v1/usage on 2026-12-30 (synthetic values)."""
    return {
        "object": "usage",
        "weekly_used_percent": 0,
        "daily_used_percent": None,
        "api_share_of_weekly_percent": 0.4,
        "weekly_resets_at": "2027-01-02T20:44:15+00:00",
        "daily_resets_at": None,
        "meter": {
            "percent_left": 716,
            "state": "full",
            "cooldown_seconds": 0,
            "grants_banked": None,
            "next_grant_seconds": None,
            "grant_percent_of_day": None,
            "bank_percent": 100,
            "month_percent_left": 88,
            "month_renews_at": "2027-01-18T20:44:15+00:00",
            "model": "weekly",
            "window": {
                "percent_left": 100,
                "open": True,
                "resets_at": "2026-12-31T05:57:33.002893+00:00",
                "hours": 5,
                "bank_covering": False,
            },
            "week": {
                "percent_left": 100,
                "resets_at": "2027-01-02T20:44:15+00:00",
                "bank_covering": False,
            },
            "bank": {
                "days": 10,
                "cap_days": 10,
                "windows": 3.1,
                "cap_windows": 3.1,
                "model": "rollover",
                "kept_days": 0,
                "on_track_days": 0,
            },
            "month": {
                "percent_left": 88,
                "renews_at": "2027-01-18T20:44:15+00:00",
                "bank_covering": False,
            },
            "flash": {
                "percent_left": 100,
                "pacing": False,
                "next_at": None,
                "full_at": None,
            },
            "available_now_percent_of_window": 100,
            "limited_by": "window",
            "walled": False,
            "resume_at": None,
            "payment_pending": False,
            "summary": "Full speed. 100% of a 5-hour window is available now.",
        },
    }


class PhoenixGroveTests(unittest.TestCase):
    def module(self):
        import quota_providers

        self.assertIn("phoenix-grove", quota_providers.PROVIDER_FETCHERS)
        return importlib.import_module("quota_providers.phoenix_grove")

    def fetch(self, payload, secret="SYNTHETIC_SECRET"):
        mod = self.module()
        with mock.patch.object(mod, "resolve_api_key", return_value=secret), mock.patch.object(
            mod, "get_json", return_value=(payload, None)
        ) as get_json:
            result = mod.fetch_phoenix_grove_quota()
        self.assertEqual(get_json.call_args.args, (USAGE_URL, secret))
        self.assertEqual(get_json.call_args.kwargs, {"user_agent": "hermes-quota-plugin"})
        if secret:
            self.assertNotIn(secret, repr(result))
        return result

    def test_registered_without_taking_over_another_provider(self):
        self.module()
        from quota_providers import PROVIDER_FETCHERS

        self.assertEqual(PROVIDER_FETCHERS["phoenix-grove"].__module__, "quota_providers.phoenix_grove")
        self.assertNotEqual(PROVIDER_FETCHERS["deepseek"].__module__, "quota_providers.phoenix_grove")

    def test_five_rings_in_order_with_documented_resets(self):
        result = self.fetch(live_payload())
        self.assertIsNone(result.unavailable_reason)
        self.assertIsNone(result.plan)
        self.assertEqual([w.label for w in result.windows], ["5-hour", "Weekly", "Monthly", "Bank", "Flash"])
        by_label = {w.label: w for w in result.windows}
        self.assertEqual(by_label["5-hour"].used_percent, 0.0)
        self.assertEqual(by_label["5-hour"].reset_at, "2026-12-31T05:57:33.002893+00:00")
        self.assertEqual(by_label["Weekly"].used_percent, 0.0)
        self.assertEqual(by_label["Weekly"].reset_at, "2027-01-02T20:44:15+00:00")
        self.assertEqual(by_label["Monthly"].used_percent, 12.0)
        self.assertEqual(by_label["Monthly"].reset_at, "2027-01-18T20:44:15+00:00")
        self.assertEqual(by_label["Bank"].used_percent, 0.0)
        self.assertIsNone(by_label["Bank"].reset_at, "bank has no reset clock; it is a reserve")
        self.assertEqual(by_label["Flash"].used_percent, 0.0)
        self.assertIsNone(by_label["Flash"].reset_at)
        self.assertIn("Rollover bank: 10 of 10 days (0 days on track to roll over)", result.details)
        self.assertIn("Full speed. 100% of a 5-hour window is available now.", result.details)

    def test_bank_is_measured_against_cap_days(self):
        payload = live_payload()
        payload["meter"]["bank"] = {
            "days": 7.5,
            "cap_days": 10,
            "kept_days": 2,
            "on_track_days": 1.5,
        }
        result = self.fetch(payload)
        bank = {w.label: w for w in result.windows}["Bank"]
        self.assertEqual(bank.used_percent, 25.0)
        self.assertIsNone(bank.reset_at)
        self.assertIn(
            "Rollover bank: 7.5 of 10 days (2 days kept from a higher plan; 1.5 days on track to roll over)",
            result.details,
        )

    def test_flash_uses_its_full_at_reset(self):
        payload = live_payload()
        payload["meter"]["flash"] = {
            "percent_left": 40,
            "pacing": True,
            "next_at": "2026-12-30T20:00:00+00:00",
            "full_at": "2027-01-01T00:00:00+00:00",
        }
        flash = {w.label: w for w in self.fetch(payload).windows}["Flash"]
        self.assertEqual(flash.used_percent, 60.0)
        self.assertEqual(flash.reset_at, "2027-01-01T00:00:00+00:00")

    def test_walled_and_payment_pending_surface_only_when_true(self):
        payload = live_payload()
        payload["meter"]["walled"] = True
        payload["meter"]["payment_pending"] = True
        payload["meter"]["limited_by"] = "bank"
        payload["meter"]["resume_at"] = "2027-01-01T00:00:00+00:00"
        details = self.fetch(payload).details
        self.assertIn("Payment pending — account may be on hold", details)
        self.assertIn("Allowance exhausted (walled) — limited by bank; resumes 2027-01-01T00:00:00+00:00", details)
        clean = self.fetch(live_payload()).details
        self.assertFalse(any("walled" in d.lower() or "payment pending" in d.lower() for d in clean))

    def test_top_level_weekly_is_only_a_fallback(self):
        payload = {
            "weekly_used_percent": 35,
            "weekly_resets_at": "2027-01-02T20:44:15Z",
        }
        result = self.fetch(payload)
        self.assertEqual([w.label for w in result.windows], ["Weekly"])
        self.assertEqual(result.windows[0].used_percent, 35.0)
        self.assertEqual(result.windows[0].reset_at, "2027-01-02T20:44:15+00:00")

    def test_missing_credentials_never_fetch(self):
        mod = self.module()
        with mock.patch.object(mod, "resolve_api_key", return_value=None), mock.patch.object(mod, "get_json") as get_json:
            self.assertEqual(mod.fetch_phoenix_grove_quota().unavailable_reason, "no-credentials")
            get_json.assert_not_called()

    def test_http_and_transport_errors_propagate_as_reasons(self):
        mod = self.module()
        for reason in ("auth-failed", "http-429", "timeout", "bad-json"):
            with self.subTest(reason=reason):
                with mock.patch.object(mod, "resolve_api_key", return_value="SYNTHETIC_SECRET"), mock.patch.object(
                    mod, "get_json", return_value=(None, reason)
                ):
                    self.assertEqual(mod.fetch_phoenix_grove_quota().unavailable_reason, reason)

    def test_malformed_payloads_fail_open(self):
        for payload in (None, [], {}, {"meter": {}}, {"meter": "garbage"}):
            with self.subTest(payload=payload):
                self.assertEqual(self.fetch(payload).unavailable_reason, "parse-pending")

    def test_out_of_range_percentages_are_dropped_not_invented(self):
        payload = live_payload()
        payload["meter"]["week"]["percent_left"] = 150
        payload["meter"]["month"] = "not-an-object"
        result = self.fetch(payload)
        self.assertEqual([w.label for w in result.windows], ["5-hour", "Bank", "Flash"])

    def test_get_json_sends_the_user_agent_header(self):
        from quota_providers import api_keys

        captured = {}

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, limit):
                return b'{"meter": {}}'

        def fake_urlopen(req, timeout=None):
            captured["req"] = req
            captured["timeout"] = timeout
            return Response()

        with mock.patch.object(api_keys, "urlopen", side_effect=fake_urlopen):
            payload, error = api_keys.get_json(
                "https://example.test/usage", "SECRET", 7, user_agent="hermes-quota-plugin"
            )
        self.assertEqual((payload, error), ({"meter": {}}, None))
        self.assertEqual(captured["timeout"], 7)
        self.assertEqual(captured["req"].get_header("User-agent"), "hermes-quota-plugin")
        self.assertEqual(captured["req"].get_header("Authorization"), "Bearer SECRET")

    def test_bank_without_cap_cannot_emit_a_percentage(self):
        payload = live_payload()
        payload["meter"]["bank"] = {"days": 5, "cap_days": 0}
        result = self.fetch(payload)
        self.assertNotIn("Bank", [w.label for w in result.windows])
        self.assertFalse(any(d.startswith("Rollover bank:") for d in result.details))


if __name__ == "__main__":
    unittest.main()
