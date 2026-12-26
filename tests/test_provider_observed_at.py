"""Source observation times survive cache refreshes and offline rendering."""

import importlib
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from test_claude_multi_account import _cache_module, _load_cli_package


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


class ProviderObservationTests(unittest.TestCase):
    def setUp(self):
        self.cache, self.base = _cache_module()
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.path = Path(home.name) / "quota_cache.json"

    def refresh(self, fetcher, provider="probe"):
        with mock.patch.object(self.cache, "_cache_path", return_value=str(self.path)), \
             mock.patch.object(self.cache, "_record_history"), \
             mock.patch.dict(self.cache.PROVIDER_FETCHERS, {provider: fetcher}, clear=True):
            return self.cache.refresh_quota_cache()["providers"]

    def test_live_result_is_stamped_after_fetch(self):
        before = datetime.now(timezone.utc)

        def fetch():
            nonlocal before
            before = datetime.now(timezone.utc)
            return self.base.QuotaResult(label="probe")

        record = self.refresh(fetch)["probe"]
        self.assertGreaterEqual(datetime.fromisoformat(record["observed_at"]), before)
        self.assertNotIn("observed_age_s", json.loads(self.path.read_text())["providers"]["probe"])

    def test_failed_fetch_retains_last_good_observation_across_sweeps(self):
        result = self.base.QuotaResult(label="probe", observed_at=100)
        live = self.refresh(lambda: result)["probe"]
        self.assertEqual(live["observed_at"], iso(100))
        failed = mock.Mock(side_effect=OSError("offline"))
        for _ in range(2):
            record = self.refresh(failed)["probe"]
            self.assertEqual(record["unavailable_reason"], "fetch-error")
            self.assertEqual(record["observed_at"], live["observed_at"])

    def test_first_failure_has_no_observation(self):
        failed = self.base.build_unavailable("probe", "offline")
        self.assertNotIn("observed_at", self.refresh(lambda: failed)["probe"])

    def test_unmatched_codex_account_has_no_previous_observation(self):
        live = self.base.QuotaResult(label="openai-codex", observed_at=100)
        self.refresh(lambda: live, provider="openai-codex")
        failed = self.base.build_unavailable("openai-codex", "reauth-required")
        rows = self.refresh(lambda: failed, provider="openai-codex")
        self.assertNotIn("observed_at", rows["openai-codex"])

    def test_accounts_inherit_or_supply_an_observation(self):
        result = self.base.QuotaResult(label="probe", observed_at=100, accounts=[
            self.base.QuotaAccount(id="home"),
            self.base.QuotaAccount(id="work", observed_at=200),
            self.base.QuotaAccount(id="failed", unavailable_reason="timeout"),
        ])
        rows = self.refresh(lambda: result)
        self.assertEqual(rows["probe:home"]["observed_at"], iso(100))
        self.assertEqual(rows["probe:work"]["observed_at"], iso(200))
        self.assertNotIn("observed_at", rows["probe:failed"])

    def test_nested_codex_failure_keeps_its_observation_after_reorder(self):
        result = self.base.QuotaResult(label="openai-codex", accounts=[
            self.base.QuotaResult(label="Home", observed_at=100, _observation_key="home-key"),
            self.base.QuotaResult(label="Work", observed_at=200, _observation_key="work-key"),
        ])
        self.refresh(lambda: result, provider="openai-codex")
        result.accounts = [
            self.base.QuotaResult(label="Renamed", unavailable_reason="timeout",
                                  _observation_key="work-key"),
            self.base.QuotaResult(label="Home", observed_at=300, _observation_key="home-key"),
        ]
        for _ in range(2):
            rows = self.refresh(lambda: result, provider="openai-codex")
            failed, live = rows["openai-codex"]["accounts"]
            self.assertEqual(failed["observed_at"], iso(200))
            self.assertEqual(live["observed_at"], iso(300))
            self.assertNotIn("_observation_key", failed)

    def test_json_reports_nested_ages_and_preserves_sweep_age(self):
        package = _load_cli_package()
        commands = importlib.import_module(f"{package.__name__}.commands")
        cache = {
            "fetched_at": iso(990),
            "providers": {
                "openai-codex": {
                    "observed_at": iso(900),
                    "accounts": [{"observed_at": iso(400), "label": "Work"}],
                },
                "legacy": {"windows": []},
            },
        }
        with mock.patch.object(commands, "read_quota_cache", return_value=cache), \
             mock.patch.object(commands, "quota_cache_age_seconds", return_value=10), \
             mock.patch.object(commands.time, "time", return_value=1000):
            payload = json.loads(commands._render_quota_json())
            rendered = commands._render_quota("work")
        codex = payload["providers"]["openai-codex"]
        self.assertEqual((payload["fetched_at"], payload["age_s"]), (iso(990), 10))
        self.assertEqual(codex["observed_age_s"], 100)
        self.assertEqual(codex["accounts"][0]["observed_age_s"], 600)
        self.assertEqual(payload["providers"]["legacy"], {"windows": []})
        self.assertNotIn("observed_age_s", cache["providers"]["openai-codex"])
        self.assertIn("as of 10m ago", rendered)
