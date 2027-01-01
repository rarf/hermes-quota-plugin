"""Anthropic limits when a provider plugin serves the Claude Code login.

Hermes core hands the Claude Code login exclusively to a provider plugin that
lists ``claude_code`` in ``serves_cli_logins`` (``adopt_claude_code_login_enabled``),
so ``resolve_anthropic_token`` returns ``None`` for it. The quota plugin then
asks that provider's ``fetch_account_usage`` (Claude Code's ``get_usage``)
instead of reporting ``no-credentials``, and never reads the token itself.

No network, no real credentials: ``providers`` and ``agent.account_usage`` are
synthetic modules.
"""

from __future__ import annotations

import sys
import types
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

from quota_providers import builtin as b, get_fetcher

PROVIDER = "claude-subscription-directsdk-experimental"
RESET = datetime(2026, 12, 19, 11, 0, tzinfo=timezone.utc)


def _snapshot(windows=None, details=("Extra usage: 10.00 / 50.00 EUR",)):
    if windows is None:
        windows = [
            SimpleNamespace(label="Current session", used_percent=19.0, reset_at=RESET),
            SimpleNamespace(label="Current week", used_percent=53.0, reset_at=RESET),
            SimpleNamespace(label="Fable week", used_percent=38.0, reset_at=RESET),
        ]
    return SimpleNamespace(provider=PROVIDER, windows=windows, plan=None,
                           unavailable_reason=None, details=list(details))


def _profile(name=PROVIDER, serves=("claude_code",)):
    return SimpleNamespace(name=name, display_name="Claude subscription",
                           serves_cli_logins=serves)


def _core_modules(profiles, fetch, source="user"):
    """Synthetic ``providers`` registry and ``agent.account_usage``."""
    providers = types.ModuleType("providers")
    providers.list_providers = lambda: list(profiles)
    providers.provider_source = lambda _name: source
    account_usage = types.ModuleType("agent.account_usage")
    account_usage.fetch_account_usage = fetch
    agent = types.ModuleType("agent")
    agent.account_usage = account_usage
    return {"providers": providers, "agent": agent, "agent.account_usage": account_usage}


class ServedClaudeCodeLoginTests(unittest.TestCase):
    def setUp(self):
        for patch in (
            mock.patch.object(b, "_claude_accounts_setting", return_value=([], False)),
            mock.patch.object(b, "_core_anthropic_token", return_value=None),
            mock.patch.object(b, "_request_anthropic_usage",
                              side_effect=AssertionError("no direct usage request without a token")),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.fetch = get_fetcher("anthropic")
        self.calls = []

    def _with_core(self, profiles=(_profile(),), snapshot=None, source="user", raises=None):
        def fetch(provider_id):
            self.calls.append(provider_id)
            if raises is not None:
                raise raises
            return snapshot

        patch = mock.patch.dict(sys.modules, _core_modules(profiles, fetch, source))
        patch.start()
        self.addCleanup(patch.stop)

    def test_served_login_shows_the_provider_windows_as_anthropic(self):
        self._with_core(snapshot=_snapshot())
        result = self.fetch()
        self.assertEqual(self.calls, [PROVIDER])
        self.assertEqual(result.label, "anthropic")
        self.assertIsNone(result.unavailable_reason)
        self.assertEqual([w.label for w in result.windows],
                         ["Current session", "Current week", "Fable week"])
        self.assertEqual(result.windows[1].used_percent, 53.0)
        self.assertEqual(result.windows[0].reset_at, RESET.isoformat())
        self.assertEqual(result.details, ["Extra usage: 10.00 / 50.00 EUR"])

    def test_no_serving_provider_stays_no_credentials(self):
        self._with_core(profiles=(_profile(serves=("codex",)),), snapshot=_snapshot())
        result = self.fetch()
        self.assertEqual(result.unavailable_reason, "no-credentials")
        self.assertEqual(self.calls, [])

    def test_provider_from_another_source_is_ignored(self):
        self._with_core(snapshot=_snapshot(), source="bundled")
        self.assertEqual(self.fetch().unavailable_reason, "no-credentials")
        self.assertEqual(self.calls, [])

    def test_empty_snapshot_stays_no_credentials(self):
        self._with_core(snapshot=_snapshot(windows=[], details=()))
        self.assertEqual(self.fetch().unavailable_reason, "no-credentials")

    def test_missing_snapshot_stays_no_credentials(self):
        self._with_core(snapshot=None)
        self.assertEqual(self.fetch().unavailable_reason, "no-credentials")

    def test_provider_failure_stays_no_credentials(self):
        self._with_core(raises=RuntimeError("claude code timed out"))
        self.assertEqual(self.fetch().unavailable_reason, "no-credentials")

    def test_no_provider_registry_stays_no_credentials(self):
        patch = mock.patch.dict(sys.modules, {"providers": None})
        patch.start()
        self.addCleanup(patch.stop)
        self.assertEqual(self.fetch().unavailable_reason, "no-credentials")

    def test_a_core_token_keeps_the_direct_path(self):
        self._with_core(snapshot=_snapshot())
        with mock.patch.object(b, "_core_anthropic_token", return_value="sk-ant-oat-synthetic"), \
             mock.patch.object(b, "_core_anthropic_is_oauth", return_value=True), \
             mock.patch.object(b, "_request_anthropic_usage",
                               return_value=({"five_hour": {"utilization": 91}}, None)):
            result = self.fetch()
        self.assertEqual(self.calls, [])
        self.assertEqual(result.windows[0].used_percent, 91.0)

    def _with_core_api_key(self):
        """Core resolves a Console API key, which has no account limits to read."""
        for patch in (
            mock.patch.object(b, "_core_anthropic_token", return_value="synthetic-api-key"),
            mock.patch.object(b, "_core_anthropic_is_oauth", return_value=False),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def test_a_core_api_key_does_not_hide_the_served_login(self):
        self._with_core_api_key()
        self._with_core(snapshot=_snapshot())
        result = self.fetch()
        self.assertEqual(self.calls, [PROVIDER])
        self.assertIsNone(result.unavailable_reason)
        self.assertEqual(len(result.windows), 3)

    def test_a_core_api_key_without_served_login_keeps_its_reason(self):
        self._with_core_api_key()
        self._with_core(profiles=())
        self.assertEqual(self.fetch().unavailable_reason, b._ANTHROPIC_OAUTH_REQUIRED_REASON)

    def test_multi_account_core_api_key_uses_the_served_login(self):
        self._with_core_api_key()
        self._with_core(snapshot=_snapshot())
        with mock.patch.object(b, "_claude_account_results", return_value=[]):
            result = b._fetch_anthropic_multi([{"id": "work", "label": "Work", "config_dir": "/x"}])
        self.assertEqual(self.calls, [PROVIDER])
        self.assertIsNone(result.unavailable_reason)
        self.assertEqual(len(result.windows), 3)

    def test_multi_account_core_api_key_without_served_login_keeps_its_reason(self):
        self._with_core_api_key()
        self._with_core(profiles=())
        with mock.patch.object(b, "_claude_account_results", return_value=[]):
            result = b._fetch_anthropic_multi([{"id": "work", "label": "Work", "config_dir": "/x"}])
        self.assertEqual(result.unavailable_reason, b._ANTHROPIC_OAUTH_REQUIRED_REASON)

    def test_multi_account_primary_uses_the_served_login(self):
        self._with_core(snapshot=_snapshot())
        with mock.patch.object(b, "_claude_account_results", return_value=[]) as extra:
            result = b._fetch_anthropic_multi([{"id": "work", "label": "Work", "config_dir": "/x"}])
        self.assertEqual(self.calls, [PROVIDER])
        self.assertIsNone(result.unavailable_reason)
        self.assertEqual(len(result.windows), 3)
        self.assertIsNone(extra.call_args.kwargs["primary_token"])

    def test_multi_account_without_served_login_stays_no_credentials(self):
        self._with_core(profiles=())
        with mock.patch.object(b, "_claude_account_results", return_value=[]):
            result = b._fetch_anthropic_multi([{"id": "work", "label": "Work", "config_dir": "/x"}])
        self.assertEqual(result.unavailable_reason, "no-credentials")


if __name__ == "__main__":
    unittest.main()
