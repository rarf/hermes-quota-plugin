"""Read-only Grok OAuth regression tests. No real credentials or network."""
import json
import sys
import unittest
import urllib.error
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from quota_providers import grok
from quota_providers import xai_oauth
from quota_providers.registry import get_fetcher

END = "2026-11-10T00:26:07.218580+00:00"

def payload(percent=12.5):
    return {"config": {"currentPeriod": {"type": "USAGE_PERIOD_TYPE_WEEKLY", "end": END},
                       "creditUsagePercent": percent}}

class GrokOAuthRegression(unittest.TestCase):
    def setUp(self):
        self.rows = patch.object(xai_oauth, "_saved_rows", return_value=[{"access_token": "fixture-token"}])
        self.saved_rows = self.rows.start()
        self.addCleanup(self.rows.stop)

    def fetch(self, data):
        from quota_providers import xai_oauth
        response = BytesIO(json.dumps(data).encode())
        with patch.object(xai_oauth, "urlopen_no_redirect", return_value=response) as http:
            result = xai_oauth.fetch_xai_oauth_quota()
        req = http.call_args.args[0]
        self.assertEqual(req.full_url, "https://cli-chat-proxy.grok.com/v1/billing?format=credits")
        self.assertEqual(req.get_method(), "GET")
        self.assertEqual(req.get_header("Authorization"), "Bearer fixture-token")
        self.assertIsNone(req.data)
        self.saved_rows.assert_called_with()
        return result

    def test_registered_grok_uses_oauth_without_enabling_browser_cookie_access(self):
        # The original bug: valid Hermes OAuth exists, but grok returned opt-in-disabled.
        from quota_providers.base import QuotaResult, QuotaWindow
        from quota_providers import xai_oauth
        expected = QuotaResult("grok", windows=[QuotaWindow("Weekly Limit", 12.5, END)])
        with patch.object(xai_oauth, "fetch_xai_oauth_quota", return_value=expected), patch.object(grok, "_grok_enabled", return_value=False), patch.object(grok, "_load_cookies", side_effect=AssertionError("must not read browser")):
            result = get_fetcher("grok")()
        self.assertEqual(result, expected)

    def test_explicit_server_percent_and_reset(self):
        result = self.fetch(payload())
        self.assertIsNone(result.unavailable_reason)
        self.assertEqual(result.windows[0].used_percent, 12.5)
        self.assertEqual(result.windows[0].reset_at, END)
        self.assertIsNone(result.plan)

    def test_omitted_percent_is_unknown_not_invented_zero(self):
        data = payload()
        del data["config"]["creditUsagePercent"]
        result = self.fetch(data)
        self.assertIsNone(result.unavailable_reason)
        self.assertIsNone(result.windows[0].used_percent)
        self.assertEqual(result.windows[0].reset_at, END)

    def test_rfc3339_timestamps_with_nanoseconds(self):
        data = payload()
        data["config"]["currentPeriod"]["end"] = "2026-11-10T00:26:07.218580999Z"
        self.assertEqual(self.fetch(data).windows[0].reset_at, END)

    def test_monthly_counters_do_not_fill_in_a_weekly_meter(self):
        data = payload()
        del data["config"]["creditUsagePercent"]
        data["config"].update(used={"val": "25"}, monthlyLimit={"val": "200"})
        self.assertIsNone(self.fetch(data).windows[0].used_percent)

    def test_oversized_response_is_unavailable(self):
        with patch.object(xai_oauth, "urlopen_no_redirect", return_value=BytesIO(b" " * (300 * 1024))):
            self.assertEqual(xai_oauth.fetch_xai_oauth_quota().unavailable_reason, "invalid-billing-response")

    def test_zero_is_a_real_value(self):
        self.assertEqual(self.fetch(payload(0)).windows[0].used_percent, 0)

    def test_monthly_counter_denominator(self):
        result = self.fetch({"config": {"used": {"val": "25"}, "monthlyLimit": {"val": "200"}, "billingPeriodEnd": END}})
        self.assertEqual(result.windows[0].label, "Monthly Limit")
        self.assertEqual(result.windows[0].used_percent, 12.5)

    def test_invalid_payloads_are_unavailable(self):
        for data in ([], {}, {"config": {}}, {"config": {"prepaidBalance": {"val": 100}}}, payload(True), payload(-1), payload(101), payload(float("nan")), payload("12.5")):
            with self.subTest(data=data):
                self.assertEqual(self.fetch(data).unavailable_reason, "invalid-billing-response")

    def test_http_errors_are_truthful_and_never_fall_back_to_browser(self):
        from quota_providers import xai_oauth
        for code, reason in ((401, "auth-failed"), (403, "access-denied"), (429, "rate-limited"), (503, "http-503"), (302, "http-302")):
            with self.subTest(code=code), patch.object(xai_oauth, "urlopen_no_redirect", side_effect=urllib.error.HTTPError("https://fixture.invalid", code, "fixture", {}, None)), patch.object(grok, "_load_cookies", side_effect=AssertionError("must not read browser")):
                self.assertEqual(get_fetcher("grok")().unavailable_reason, reason)

    def test_network_and_json_errors_are_sanitized(self):
        from quota_providers import xai_oauth
        with patch.object(xai_oauth, "urlopen_no_redirect", side_effect=OSError("fixture-token")):
            self.assertEqual(xai_oauth.fetch_xai_oauth_quota().unavailable_reason, "fetch-error:OSError")
        with patch.object(xai_oauth, "urlopen_no_redirect", return_value=BytesIO(b"not-json")):
            self.assertEqual(xai_oauth.fetch_xai_oauth_quota().unavailable_reason, "invalid-billing-response")

    def test_no_oauth_keeps_existing_browser_optin_gate(self):
        self.saved_rows.return_value = []
        with patch.object(grok, "_grok_enabled", return_value=False), patch.object(grok, "_load_cookies", side_effect=AssertionError("must not read browser")):
            self.assertEqual(get_fetcher("grok")().unavailable_reason, "opt-in-disabled")

    def test_existing_browser_path_remains_optin(self):
        self.saved_rows.return_value = []
        with patch.object(grok, "_grok_enabled", return_value=True), patch.object(grok, "_fetch_browser_quota", return_value="browser-result"):
            self.assertEqual(grok.fetch_grok_quota(), "browser-result")

    def test_auth_read_failure_is_not_swallowed_into_cookie_access(self):
        self.saved_rows.side_effect = OSError("secret must not appear")
        from quota_providers import xai_oauth
        self.assertEqual(xai_oauth.fetch_xai_oauth_quota().unavailable_reason, "auth-read-error")

if __name__ == "__main__":
    unittest.main()
