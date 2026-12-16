"""Anthropic card when a provider plugin serves the Claude Code login — offline tests.

Core stops lending the Claude Code login to the built-in Anthropic provider when a
plugin lists ``claude_code`` in ``serves_cli_logins`` (two providers on one refresh
grant would log each other out). ``resolve_anthropic_token()`` then returns nothing and
the card read ``no-credentials`` although a valid login exists. The plugin only reads
usage, so it may peek at the Keychain entry — read-only, never refreshing, never
bypassing ``auth.adopt_external_logins: false`` and never using an expired token.

No network and no real credentials: the core modules are synthetic.
"""

from __future__ import annotations

import sys
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import quota_providers.builtin as builtin  # noqa: E402

_FUTURE_MS = int((time.time() + 3600) * 1000)
_PAST_MS = int((time.time() - 3600) * 1000)


def _core_modules(
    *,
    resolved: str = "",
    adopt: bool = True,
    served_by: str = "Claude Code (subscription)",
    keychain: dict | None = None,
    valid: bool = True,
):
    """Fake ``agent`` package exposing the exact core entry points the fetcher uses."""
    calls = {"keychain": 0, "refresh_or_write": 0}

    creds = types.ModuleType("agent.anthropic_credentials")
    creds.resolve_anthropic_token = lambda: resolved

    def _read_keychain():
        calls["keychain"] += 1
        return keychain

    creds._read_claude_code_credentials_from_keychain = _read_keychain
    creds.is_claude_code_token_valid = lambda record: valid

    sources = types.ModuleType("agent.credential_sources")
    sources.adopt_external_logins_enabled = lambda: adopt
    sources.cli_login_served_by = lambda source: served_by if source == "claude_code" else ""

    pkg = types.ModuleType("agent")
    pkg.anthropic_credentials = creds
    pkg.credential_sources = sources
    modules = {
        "agent": pkg,
        "agent.anthropic_credentials": creds,
        "agent.credential_sources": sources,
    }
    return modules, calls


def _record(token: str = "synthetic-keychain-access-token", expires: int = _FUTURE_MS):
    return {"accessToken": token, "refreshToken": "synthetic-refresh",
            "expiresAt": expires, "source": "macos_keychain"}


class ServedLoginKeychainFallbackTests(unittest.TestCase):
    def _token(self, **kwargs):
        modules, calls = _core_modules(**kwargs)
        with mock.patch.dict(sys.modules, modules):
            return builtin._core_anthropic_token(), calls

    def test_core_token_wins_and_keychain_is_not_read(self):
        token, calls = self._token(resolved="core-token", keychain=_record())
        self.assertEqual(token, "core-token")
        self.assertEqual(calls["keychain"], 0)

    def test_served_login_falls_back_to_valid_keychain_token(self):
        token, calls = self._token(keychain=_record("kc-token"))
        self.assertEqual(token, "kc-token")
        self.assertEqual(calls["keychain"], 1)

    def test_expired_keychain_token_is_not_used(self):
        token, _ = self._token(keychain=_record(expires=_PAST_MS), valid=False)
        self.assertIsNone(token)

    def test_no_keychain_entry_stays_unavailable(self):
        token, _ = self._token(keychain=None)
        self.assertIsNone(token)

    def test_adopt_external_logins_opt_out_is_honoured(self):
        token, calls = self._token(adopt=False, keychain=_record())
        self.assertIsNone(token)
        self.assertEqual(calls["keychain"], 0)

    def test_no_serving_plugin_keeps_core_behaviour(self):
        token, calls = self._token(served_by="", keychain=_record())
        self.assertIsNone(token)
        self.assertEqual(calls["keychain"], 0)

    def test_blank_keychain_token_is_not_used(self):
        token, _ = self._token(keychain=_record("   "))
        self.assertIsNone(token)

    def test_core_modules_missing_fails_open(self):
        # Standalone install: ``agent`` is not importable at all.
        with mock.patch.dict(sys.modules, {"agent": None,
                                           "agent.anthropic_credentials": None,
                                           "agent.credential_sources": None}):
            self.assertIsNone(builtin._core_anthropic_token())
            self.assertIsNone(builtin._served_login_keychain_token())

    def test_keychain_reader_failure_fails_open(self):
        modules, _ = _core_modules(keychain=_record())
        modules["agent.anthropic_credentials"]._read_claude_code_credentials_from_keychain = (
            mock.Mock(side_effect=RuntimeError("keychain locked")))
        with mock.patch.dict(sys.modules, modules):
            self.assertIsNone(builtin._core_anthropic_token())

    def test_card_shows_usage_instead_of_no_credentials(self):
        modules, _ = _core_modules(keychain=_record("kc-token"))
        payload = {"five_hour": {"utilization": 40.0, "resets_at": "2026-12-16T18:00:00+00:00"}}
        with mock.patch.dict(sys.modules, modules), \
             mock.patch.object(builtin, "_claude_accounts_setting", return_value=([], False)), \
             mock.patch.object(builtin, "_core_anthropic_is_oauth", return_value=True), \
             mock.patch.object(builtin, "_request_anthropic_usage",
                               return_value=(payload, None)) as request:
            result = builtin._fetch_anthropic()
        self.assertIsNone(result.unavailable_reason)
        self.assertEqual([w.used_percent for w in result.windows], [40.0])
        self.assertEqual(request.call_args.args[0], "kc-token")


if __name__ == "__main__":
    unittest.main()
