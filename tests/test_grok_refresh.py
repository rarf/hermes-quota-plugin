"""Exercise the Grok refresh command and full-sweep cache merge offline."""
import argparse
import importlib
import io
import json
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_grok_accounts import body, jwt

ROOT = Path(__file__).resolve().parents[1]


class GrokRefreshTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        constants = types.ModuleType("hermes_constants")
        constants.get_hermes_home = lambda: home
        constants.get_default_hermes_root = lambda: home
        pkg = types.ModuleType("quota_grok_refresh_tests")
        pkg.__path__ = [str(ROOT)]
        modules = patch.dict(sys.modules, {pkg.__name__: pkg, "hermes_constants": constants})
        modules.start()
        self.addCleanup(modules.stop)
        self.cache = importlib.import_module(pkg.__name__ + ".quota_cache")
        self.refresh = importlib.import_module(pkg.__name__ + ".grok_refresh")
        self.commands = importlib.import_module(pkg.__name__ + ".commands")
        self.parser = argparse.ArgumentParser()
        self.commands.setup_argparse(self.parser)
        self.oauth = self.refresh.xai_oauth
        self.auth = home / "auth.json"
        self.cache_file = home / "quota_cache.json"
        self.set_accounts(jwt("primary"), jwt("secondary"))
        self.initial = {
            "fetched_at": "2026-10-01T10:00:00+00:00",
            "timezone": "UTC",
            "codex_special_reset": {"fixture": True},
            "providers": {
                "grok": {"label": "grok", "unavailable_reason": "opt-in-disabled"},
                "grok:old": {"label": "Old account"},
                "nous": {"label": "nous", "windows": [{"used_percent": 21}]},
            },
        }
        self.cache_file.write_text(json.dumps(self.initial), encoding="utf-8")

    def set_accounts(self, *tokens):
        self.auth.write_text(json.dumps({
            "credential_pool": {"xai-oauth": [{"access_token": token} for token in tokens]},
        }), encoding="utf-8")

    def run_cli(self, *args):
        parsed = self.parser.parse_args(args)
        text = io.StringIO()
        with redirect_stdout(text):
            parsed.func(parsed)
        return text.getvalue()

    def test_cli_targeted_only_replaces_grok_rows_preserving_global_age(self):
        before_auth = self.auth.read_bytes()
        with patch.object(self.commands, "refresh_quota_cache", side_effect=AssertionError("full sweep")), patch.object(
            self.oauth, "urlopen_no_redirect", side_effect=lambda *a, **k: body(12),
        ) as http:
            text = self.run_cli("refresh", "--provider", "grok")
        self.assertEqual(http.call_count, 2)
        self.assertIn("Account 1", text)
        self.assertIn("Account 2", text)
        self.assertEqual(self.auth.read_bytes(), before_auth)
        cache = json.loads(self.cache_file.read_text(encoding="utf-8"))
        providers = cache["providers"]
        self.assertEqual(providers["nous"], self.initial["providers"]["nous"])
        self.assertEqual(cache["fetched_at"], self.initial["fetched_at"])
        self.assertEqual(cache["codex_special_reset"], self.initial["codex_special_reset"])
        self.assertNotIn("grok:old", providers)
        self.assertEqual(len([key for key in providers if key.startswith("grok:oauth-")]), 1)
        self.assertNotIn("fixture.", json.dumps(cache))

    def test_max_age_reuses_recent_reading_but_invalidates_after_token_change(self):
        with patch.object(self.oauth, "urlopen_no_redirect", side_effect=lambda *a, **k: body()) as http:
            self.refresh.refresh(max_age=60)
            self.refresh.refresh(max_age=60)
            self.assertEqual(http.call_count, 2)
            self.set_accounts(jwt("primary", 200))
            refreshed = self.refresh.refresh(max_age=60)
            self.assertEqual(http.call_count, 3)
        self.assertEqual(set(refreshed["providers"]), {"grok", "nous"})

    def test_no_oauth_does_not_replace_a_legacy_row(self):
        self.set_accounts()
        before = self.cache_file.read_bytes()
        with patch.object(self.oauth, "urlopen_no_redirect", side_effect=AssertionError("network forbidden")) as http:
            self.assertEqual(self.refresh.refresh(), self.initial)
        http.assert_not_called()
        self.assertEqual(self.cache_file.read_bytes(), before)

    def test_slow_full_sweep_does_not_overwrite_newer_targeted_reading(self):
        def old_full_reading():
            self.refresh.refresh()
            return self.oauth.QuotaResult("grok", windows=[self.oauth.QuotaWindow("Weekly Limit", 5)])

        fetchers = {"grok": old_full_reading, "nous": lambda: self.oauth.QuotaResult("nous", plan="Updated")}
        with patch.dict(self.cache.PROVIDER_FETCHERS, fetchers, clear=True), patch.object(
            self.oauth, "urlopen_no_redirect", side_effect=lambda *a, **k: body(42),
        ), patch.object(self.cache, "_record_history"):
            self.cache.refresh_quota_cache()
        cache = self.cache.read_quota_cache()
        self.assertEqual(cache["providers"]["grok"]["windows"][0]["used_percent"], 42)
        self.assertEqual(cache["providers"]["nous"]["plan"], "Updated")
        self.assertNotIn("grok:old", cache["providers"])
