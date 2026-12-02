"""Offline tests for the Kiro quota fetcher (stdlib only, no network, synthetic data).

Nothing here may reach the network, the real ``~/.hermes/auth.json`` or any
real credential store: ``setUp`` replaces the pool reader and the HTTP opener,
and every test builds its own synthetic rows.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import types
import unittest
import urllib.error
import urllib.parse
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quota_providers import PROVIDER_FETCHERS, kiro  # noqa: E402

_ACCESS = "SYNTHETIC-ACCESS-TOKEN"
_REFRESH = "SYNTHETIC-REFRESH-TOKEN"
_ARN = "arn:aws:codewhisperer:us-east-1:123456789012:profile/ABCDEFGHIJKL"
_RESET = 1796083200.0  # 2026-12-01T00:00:00Z
_META_URL = "https://prod.download.desktop.kiro.dev/stable/metadata-linux-x64-stable.json"

_USAGE = {
    "nextDateReset": _RESET,
    "subscriptionInfo": {"subscriptionTitle": "KIRO STUDENT", "type": "Q_DEVELOPER_STANDALONE"},
    "usageBreakdownList": [
        {
            "resourceType": "CREDIT",
            "usageLimitWithPrecision": 1000.0,
            "currentUsageWithPrecision": 0.04,
            "nextDateReset": _RESET,
        }
    ],
}


class _Resp(BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _now_ms():
    return int(time.time() * 1000)


def _row(token=_ACCESS, expires_in_s=3600, rid="r1", priority=0, arn=_ARN, **extra):
    """A pool row shaped like auth.json's credential_pool.kiro[] (social login)."""
    row = {
        "id": rid,
        "access_token": token,
        "refresh_token": _REFRESH,
        "expires_at_ms": _now_ms() + int(expires_in_s * 1000),
        "priority": priority,
        "region": "us-east-1",
        "kiro_login": "social",
        "last_status": "ok",
    }
    if arn:
        row["profile_arn"] = arn
    row.update(extra)
    return row


def _builder_row(token="BUILDER-TOKEN", rid="b1", priority=0):
    """Builder ID / IdC rows keep metadata in ``extra`` and have no profile_arn."""
    return {
        "id": rid,
        "access_token": token,
        "refresh_token": _REFRESH,
        "expires_at_ms": _now_ms() + 3_600_000,
        "priority": priority,
        "extra": {"client_id": "c", "client_secret": "s", "region": "us-east-1", "start_url": "https://view.awsapps.com/start"},
    }



def _fake_pool_modules(load_pool):
    """sys.modules entries that make ``from agent.credential_pool import load_pool`` use ours."""
    agent = types.ModuleType("agent")
    mod = types.ModuleType("agent.credential_pool")
    mod.load_pool = load_pool
    agent.credential_pool = mod
    return {"agent": agent, "agent.credential_pool": mod}


def _entry(token, expires_at_ms, rid="r1"):
    return types.SimpleNamespace(id=rid, access_token=token, refresh_token=_REFRESH, expires_at_ms=expires_at_ms)


class KiroBase(unittest.TestCase):
    def setUp(self):
        self.pool = []  # rows the (mocked) pool reader returns
        self.net = []  # (url, headers) of every request made through the mocked opener
        self.metadata = {"currentRelease": "1.4.215"}
        self.metadata_error = None
        self.usage_response = _USAGE
        self.usage_error = None
        env = {k: v for k, v in os.environ.items() if k != "KIRO_IDE_VERSION"}
        for patcher in (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(kiro, "_pool_rows", lambda: list(self.pool)),
            mock.patch.object(kiro, "urlopen_no_redirect", self._urlopen),
            mock.patch.object(kiro, "_ide_version_cache", (0.0, "")),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _urlopen(self, req, timeout=None):  # noqa: ANN001
        self.net.append((req.full_url, {k.lower(): v for k, v in req.header_items()}, timeout))
        if req.full_url == _META_URL:
            if self.metadata_error is not None:
                raise self.metadata_error
            return _Resp(json.dumps(self.metadata).encode())
        if self.usage_error is not None:
            raise self.usage_error
        body = self.usage_response
        return _Resp(body if isinstance(body, bytes) else json.dumps(body).encode())

    def usage_calls(self):
        return [c for c in self.net if c[0] != _META_URL]

    def meta_calls(self):
        return [c for c in self.net if c[0] == _META_URL]

    def fetch(self, pool=None, **kw):
        if pool is not None:
            self.pool = pool
        for key, value in kw.items():
            setattr(self, key, value)
        return kiro.fetch_kiro_quota()


class KiroPoolTests(KiroBase):
    def test_registered(self):
        self.assertIn("kiro", PROVIDER_FETCHERS)
        self.assertEqual(PROVIDER_FETCHERS["kiro"].__module__, "quota_providers.kiro")

    def test_happy_path_exact_window_plan_and_reset(self):
        res = self.fetch([_row()])
        self.assertIsNone(res.unavailable_reason)
        self.assertEqual(res.label, "kiro")
        self.assertEqual(res.plan, "Kiro Student")
        self.assertEqual(len(res.windows), 1)
        win = res.windows[0]
        self.assertEqual(win.label, "Monthly")
        self.assertAlmostEqual(win.used_percent, 0.004, places=6)
        self.assertEqual(datetime.fromisoformat(win.reset_at), datetime(2026, 12, 1, tzinfo=timezone.utc))
        for secret in (_ACCESS, _REFRESH, _ARN):
            self.assertNotIn(secret, repr(res))

    def test_request_shape(self):
        self.fetch([_row()])
        (url, headers, timeout), = self.usage_calls()
        self.assertLessEqual(timeout, 15)
        parsed = urllib.parse.urlsplit(url)
        self.assertEqual(parsed.netloc, "codewhisperer.us-east-1.amazonaws.com")
        self.assertEqual(parsed.path, "/getUsageLimits")
        self.assertIn("profileArn=arn%3Aaws%3Acodewhisperer%3Aus-east-1%3A123456789012%3Aprofile%2FABCDEFGHIJKL",
                      parsed.query)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        self.assertEqual(query["isEmailRequired"], "true")
        self.assertEqual(query["origin"], "AI_EDITOR")
        self.assertEqual(query["resourceType"], "AGENTIC_REQUEST")
        self.assertEqual(query["profileArn"], _ARN)
        self.assertEqual(headers["authorization"], "Bearer " + _ACCESS)
        self.assertEqual(headers["accept"], "application/json")

    def test_request_carries_the_kiro_user_agent_pair(self):
        self.fetch([_row()])
        (_url, headers, _t), = self.usage_calls()
        pattern = r"aws-sdk-python/1\.0 KiroIDE-\d+\.\d+\.\d+-hermes"
        self.assertRegex(headers["user-agent"], "^" + pattern + "$")
        self.assertRegex(headers["x-amz-user-agent"], "^" + pattern + "$")
        self.assertEqual(headers["user-agent"], headers["x-amz-user-agent"])
        self.assertEqual(headers["user-agent"], "aws-sdk-python/1.0 KiroIDE-1.4.215-hermes")
        self.assertIn("authorization", headers)
        self.assertEqual(headers["x-amzn-codewhisperer-optout"], "true")
        self.assertEqual(headers["amz-sdk-request"], "attempt=1; max=3")
        self.assertRegex(headers["amz-sdk-invocation-id"], r"^[0-9a-f-]{36}$")

    def test_invocation_id_is_fresh_per_request(self):
        self.fetch([_row()])
        self.fetch([_row()])
        ids = [h["amz-sdk-invocation-id"] for _u, h, _t in self.usage_calls()]
        self.assertEqual(len(ids), 2)
        self.assertNotEqual(ids[0], ids[1])

    def test_env_override_wins_and_skips_the_metadata_fetch(self):
        with mock.patch.dict(os.environ, {"KIRO_IDE_VERSION": "9.8.7"}):
            self.fetch([_row()])
        (_url, headers, _t), = self.usage_calls()
        self.assertEqual(headers["user-agent"], "aws-sdk-python/1.0 KiroIDE-9.8.7-hermes")
        self.assertEqual(self.meta_calls(), [])

    def test_metadata_current_release_is_used_and_cached(self):
        self.metadata = {"currentRelease": "2.0.1"}
        self.fetch([_row()])
        self.fetch([_row()])
        self.assertEqual(len(self.meta_calls()), 1)  # cached for 24 h
        for _u, headers, _t in self.usage_calls():
            self.assertEqual(headers["user-agent"], "aws-sdk-python/1.0 KiroIDE-2.0.1-hermes")

    def test_metadata_failure_falls_back_to_the_pinned_default(self):
        self.metadata_error = OSError("offline")
        self.fetch([_row()])
        (_url, headers, _t), = self.usage_calls()
        self.assertEqual(kiro._IDE_VERSION_DEFAULT, "1.4.178")
        self.assertEqual(headers["user-agent"], "aws-sdk-python/1.0 KiroIDE-1.4.178-hermes")

    def test_metadata_with_a_malformed_version_falls_back(self):
        for bad in ({"currentRelease": "latest"}, {"currentRelease": "1.2"}, {"currentRelease": 5}, {}, ["x"]):
            with self.subTest(meta=bad):
                kiro._ide_version_cache = (0.0, "")
                self.net.clear()
                self.metadata = bad
                self.fetch([_row()])
                (_url, headers, _t), = self.usage_calls()
                self.assertEqual(headers["user-agent"], "aws-sdk-python/1.0 KiroIDE-1.4.178-hermes")

    def test_stale_version_cache_is_refetched_after_24h(self):
        kiro._ide_version_cache = (time.time() - 90000, "1.0.0")
        self.fetch([_row()])
        self.assertEqual(len(self.meta_calls()), 1)
        (_url, headers, _t), = self.usage_calls()
        self.assertIn("KiroIDE-1.4.215-hermes", headers["user-agent"])

    def test_priority_order_picks_the_lowest_priority_number(self):
        rows = [_row("LOW-PRIO-TOKEN", rid="b", priority=5), _row("TOP-TOKEN", rid="a", priority=0),
                _row("MID-TOKEN", rid="c", priority=2)]
        self.fetch(rows)
        (_url, headers, _t), = self.usage_calls()
        self.assertEqual(headers["authorization"], "Bearer TOP-TOKEN")

    def test_rows_without_access_token_are_skipped(self):
        rows = [_row("", rid="a", priority=0), {"id": "x", "priority": 1}, _row("USABLE", rid="c", priority=2)]
        self.fetch(rows)
        (_url, headers, _t), = self.usage_calls()
        self.assertEqual(headers["authorization"], "Bearer USABLE")

    def test_only_rows_without_token_is_no_credentials(self):
        res = self.fetch([_row("", rid="a")])
        self.assertEqual(res.unavailable_reason, "no-credentials")
        self.assertEqual(self.net, [])

    def test_builder_id_row_omits_profile_arn_entirely(self):
        self.fetch([_builder_row()])
        (url, headers, _t), = self.usage_calls()
        self.assertNotIn("profileArn", url)
        self.assertNotIn("profile", urllib.parse.urlsplit(url).query.lower())
        self.assertEqual(headers["authorization"], "Bearer BUILDER-TOKEN")
        self.assertIn("user-agent", headers)

    def test_profile_arn_in_extra_is_honoured(self):
        row = _builder_row()
        row["extra"]["profile_arn"] = _ARN
        self.fetch([row])
        (url, _h, _t), = self.usage_calls()
        self.assertEqual(dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["profileArn"], _ARN)

    def test_row_without_expiry_is_used_as_is(self):
        row = _row()
        del row["expires_at_ms"]
        with mock.patch.object(kiro, "_refresh_via_hermes", side_effect=AssertionError("must not refresh")):
            res = self.fetch([row])
        self.assertIsNone(res.unavailable_reason)

    def test_fresh_token_never_triggers_a_refresh(self):
        with mock.patch.object(kiro, "_refresh_via_hermes", side_effect=AssertionError("must not refresh")):
            res = self.fetch([_row(expires_in_s=3600)])
        self.assertIsNone(res.unavailable_reason)

    def test_uses_the_no_redirect_opener(self):
        from quota_providers.base import urlopen_no_redirect
        with mock.patch.object(kiro, "urlopen_no_redirect", urlopen_no_redirect):
            self.assertIs(kiro.urlopen_no_redirect, urlopen_no_redirect)

    # --- expiry and the Hermes-side refresh ---------------------------------------------

    def _loader(self, entry=None, error=None):
        calls = {"load": [], "refresh": []}

        class _Pool:
            def try_refresh_matching(_self, api_key_hint=None, credential_id=None):  # noqa: N805
                calls["refresh"].append(credential_id)
                if error is not None:
                    raise error
                return entry

        def load_pool(provider):
            calls["load"].append(provider)
            return _Pool()

        return load_pool, calls

    def test_expired_pool_token_is_refreshed_through_hermes_and_the_new_token_is_used(self):
        load_pool, calls = self._loader(_entry("REFRESHED-TOKEN", _now_ms() + 3_600_000, rid="r1"))
        with mock.patch.dict(sys.modules, _fake_pool_modules(load_pool)):
            res = self.fetch([_row("OLD-TOKEN", expires_in_s=-60, rid="r1")])
        self.assertIsNone(res.unavailable_reason)
        self.assertEqual(calls["load"], ["kiro"])
        self.assertEqual(calls["refresh"], ["r1"])
        (_url, headers, _t), = self.usage_calls()
        self.assertEqual(headers["authorization"], "Bearer REFRESHED-TOKEN")
        self.assertNotIn("OLD-TOKEN", json.dumps(headers))

    def test_token_within_300s_of_expiry_is_refreshed(self):
        load_pool, calls = self._loader(_entry("REFRESHED-TOKEN", _now_ms() + 3_600_000))
        with mock.patch.dict(sys.modules, _fake_pool_modules(load_pool)):
            self.fetch([_row("OLD-TOKEN", expires_in_s=200)])
        self.assertEqual(calls["refresh"], ["r1"])
        (_url, headers, _t), = self.usage_calls()
        self.assertEqual(headers["authorization"], "Bearer REFRESHED-TOKEN")

    def test_token_just_outside_the_300s_margin_is_not_refreshed(self):
        load_pool, calls = self._loader(_entry("REFRESHED-TOKEN", _now_ms() + 3_600_000))
        with mock.patch.dict(sys.modules, _fake_pool_modules(load_pool)):
            self.fetch([_row("OLD-TOKEN", expires_in_s=400)])
        self.assertEqual(calls["load"], [])
        (_url, headers, _t), = self.usage_calls()
        self.assertEqual(headers["authorization"], "Bearer OLD-TOKEN")

    def test_refresh_returning_none_is_token_expired_without_a_request(self):
        load_pool, calls = self._loader(None)
        with mock.patch.dict(sys.modules, _fake_pool_modules(load_pool)):
            res = self.fetch([_row(expires_in_s=-60)])
        self.assertEqual(res.unavailable_reason, "token-expired")
        self.assertEqual(self.usage_calls(), [])
        self.assertEqual(calls["refresh"], ["r1"])

    def test_refresh_raising_is_token_expired_not_a_crash(self):
        for exc in (RuntimeError("boom"), OSError("net"), ValueError("x")):
            with self.subTest(exc=type(exc).__name__):
                load_pool, _calls = self._loader(error=exc)
                with mock.patch.dict(sys.modules, _fake_pool_modules(load_pool)):
                    res = self.fetch([_row(expires_in_s=-60)])
                self.assertEqual(res.unavailable_reason, "token-expired")
                self.assertEqual(self.usage_calls(), [])

    def test_load_pool_itself_raising_is_token_expired(self):
        def load_pool(_provider):
            raise RuntimeError("no store")

        with mock.patch.dict(sys.modules, _fake_pool_modules(load_pool)):
            res = self.fetch([_row(expires_in_s=-60)])
        self.assertEqual(res.unavailable_reason, "token-expired")

    def test_hermes_core_not_importable_is_token_expired(self):
        with mock.patch.dict(sys.modules, {"agent": None, "agent.credential_pool": None}):
            res = self.fetch([_row(expires_in_s=-60)])
        self.assertEqual(res.unavailable_reason, "token-expired")
        self.assertEqual(self.usage_calls(), [])

    def test_refresh_that_still_returns_an_expired_token_is_token_expired(self):
        load_pool, _calls = self._loader(_entry("STILL-OLD", _now_ms() - 1000))
        with mock.patch.dict(sys.modules, _fake_pool_modules(load_pool)):
            res = self.fetch([_row(expires_in_s=-60)])
        self.assertEqual(res.unavailable_reason, "token-expired")
        self.assertEqual(self.usage_calls(), [])

    def test_refresh_result_without_a_token_is_token_expired(self):
        load_pool, _calls = self._loader(_entry("", _now_ms() + 3_600_000))
        with mock.patch.dict(sys.modules, _fake_pool_modules(load_pool)):
            res = self.fetch([_row(expires_in_s=-60)])
        self.assertEqual(res.unavailable_reason, "token-expired")

    def test_refresh_keeps_the_profile_arn_of_the_selected_row(self):
        load_pool, _calls = self._loader(_entry("REFRESHED-TOKEN", _now_ms() + 3_600_000))
        with mock.patch.dict(sys.modules, _fake_pool_modules(load_pool)):
            self.fetch([_row(expires_in_s=-60)])
        (url, _h, _t), = self.usage_calls()
        self.assertEqual(dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["profileArn"], _ARN)

    # --- dead rows (Hermes rejected the refresh token) -------------------------------------

    def _no_refresh_pool(self):
        """A load_pool that fails the test if the fetcher asks Hermes to refresh anything."""
        def load_pool(_provider):
            raise AssertionError("must not refresh a dead row")

        return _fake_pool_modules(load_pool)

    def test_dead_only_pool_is_auth_failed_without_refresh_or_request(self):
        with mock.patch.dict(sys.modules, self._no_refresh_pool()), \
                mock.patch.object(kiro, "_refresh_via_hermes", side_effect=AssertionError("must not refresh")):
            res = self.fetch([_row(expires_in_s=-60, last_status="dead")])
        self.assertEqual(res.unavailable_reason, "auth-failed")
        self.assertTrue(any("hermes auth add kiro" in d for d in res.details))
        self.assertEqual(self.net, [])
        self.assertNotIn(_REFRESH, repr(res))

    def test_dead_status_casing_and_whitespace_are_ignored(self):
        for status in ("DEAD", "Dead", " dead "):
            with self.subTest(status=status), \
                    mock.patch.object(kiro, "_refresh_via_hermes", side_effect=AssertionError("must not refresh")):
                res = self.fetch([_row(expires_in_s=-60, last_status=status)])
                self.assertEqual(res.unavailable_reason, "auth-failed")

    def test_dead_status_under_extra_is_honoured(self):
        row = _builder_row()
        row["expires_at_ms"] = _now_ms() - 60_000
        row["extra"]["last_status"] = "dead"
        with mock.patch.object(kiro, "_refresh_via_hermes", side_effect=AssertionError("must not refresh")):
            res = self.fetch([row])
        self.assertEqual(res.unavailable_reason, "auth-failed")
        self.assertEqual(self.net, [])

    def test_every_dead_row_is_skipped_not_just_the_first(self):
        rows = [_row(rid="a", priority=0, last_status="dead"), _builder_row(rid="b", priority=1)]
        rows[1]["extra"]["last_status"] = "DEAD"
        with mock.patch.object(kiro, "_refresh_via_hermes", side_effect=AssertionError("must not refresh")):
            res = self.fetch(rows)
        self.assertEqual(res.unavailable_reason, "auth-failed")

    def test_dead_row_with_a_live_lower_priority_row_uses_the_live_one(self):
        rows = [
            _row("DEAD-TOKEN", expires_in_s=-60, rid="dead", priority=0, last_status="dead"),
            _row("LIVE-TOKEN", rid="live", priority=1),
        ]
        with mock.patch.object(kiro, "_refresh_via_hermes", side_effect=AssertionError("must not refresh")):
            res = self.fetch(rows)
        self.assertIsNone(res.unavailable_reason)
        (_url, headers, _t), = self.usage_calls()
        self.assertEqual(headers["authorization"], "Bearer LIVE-TOKEN")
        self.assertNotIn("DEAD-TOKEN", json.dumps(headers))

    def test_refresh_is_only_asked_for_the_live_row(self):
        rows = [
            _row("DEAD-TOKEN", expires_in_s=-60, rid="dead", priority=0, last_status="dead"),
            _row("OLD-LIVE", expires_in_s=-60, rid="live", priority=1),
        ]
        load_pool, calls = self._loader(_entry("REFRESHED-TOKEN", _now_ms() + 3_600_000, rid="live"))
        with mock.patch.dict(sys.modules, _fake_pool_modules(load_pool)):
            res = self.fetch(rows)
        self.assertIsNone(res.unavailable_reason)
        self.assertEqual(calls["refresh"], ["live"])

    def test_exhausted_row_is_still_used_and_refreshed(self):
        load_pool, calls = self._loader(_entry("REFRESHED-TOKEN", _now_ms() + 3_600_000))
        with mock.patch.dict(sys.modules, _fake_pool_modules(load_pool)):
            res = self.fetch([_row(expires_in_s=-60, last_status="exhausted")])
        self.assertIsNone(res.unavailable_reason)
        self.assertEqual(calls["refresh"], ["r1"])

    def test_dead_row_without_access_token_is_no_credentials(self):
        row = _row(last_status="dead")
        row["access_token"] = ""
        self.assertEqual(self.fetch([row]).unavailable_reason, "no-credentials")

    def test_dead_candidates_never_carry_the_refresh_token(self):
        cands = kiro._pool_candidates([_row(last_status="dead"), _builder_row()])
        self.assertEqual([c["id"] for c in cands], ["b1"])

    # --- the refresh token never travels ---------------------------------------------------

    def test_candidates_never_carry_the_refresh_token(self):
        rows = [_row(), _builder_row()]
        cands = kiro._pool_candidates(rows)
        self.assertEqual(len(cands), 2)
        for cand in cands:
            self.assertNotIn("refresh_token", cand)
        self.assertNotIn(_REFRESH, repr(cands))

    def test_refresh_token_is_not_in_the_request_or_the_result(self):
        res = self.fetch([_row()])
        self.assertNotIn(_REFRESH, repr(res))
        for url, headers, _t in self.net:
            self.assertNotIn(_REFRESH, url)
            self.assertNotIn(_REFRESH, json.dumps(headers))

    def test_refreshed_row_does_not_carry_the_refresh_token(self):
        entry = _entry("NEW", _now_ms() + 3_600_000)
        load_pool, _calls = self._loader(entry)
        with mock.patch.dict(sys.modules, _fake_pool_modules(load_pool)):
            refreshed = kiro._refresh_via_hermes(kiro._pool_candidates([_row(expires_in_s=-60)])[0])
        self.assertEqual(refreshed["access_token"], "NEW")
        self.assertNotIn("refresh_token", refreshed)
        self.assertNotIn(_REFRESH, repr(refreshed))

    # --- region and account kinds ---------------------------------------------------------

    def _host_of(self, row):
        self.net.clear()
        res = self.fetch([row])
        self.assertIsNone(res.unavailable_reason)
        (url, _h, _t), = self.usage_calls()
        self.assertEqual(urllib.parse.urlsplit(url).path, "/getUsageLimits")
        return urllib.parse.urlsplit(url).netloc

    def test_us_east_1_uses_the_codewhisperer_host(self):
        self.assertEqual(self._host_of(_row(region="us-east-1")), "codewhisperer.us-east-1.amazonaws.com")

    def test_eu_central_1_uses_the_q_host(self):
        self.assertEqual(self._host_of(_row(region="eu-central-1")), "q.eu-central-1.amazonaws.com")

    def test_mapped_regions_use_their_api_region(self):
        cases = {
            "eu-west-1": "q.eu-central-1.amazonaws.com",
            "eu-north-1": "q.eu-central-1.amazonaws.com",
            "eu-central-2": "q.eu-central-1.amazonaws.com",
            "us-west-2": "codewhisperer.us-east-1.amazonaws.com",
            "ap-southeast-2": "codewhisperer.us-east-1.amazonaws.com",
            "ap-south-1": "codewhisperer.us-east-1.amazonaws.com",
        }
        for region, host in cases.items():
            with self.subTest(region=region):
                self.assertEqual(self._host_of(_row(region=region)), host)

    def test_unknown_or_missing_region_defaults_to_us_east_1(self):
        default = "codewhisperer.us-east-1.amazonaws.com"
        for region in ("mars-north-1", "", "  ", 7, None, "evil.example.com/x"):
            with self.subTest(region=region):
                self.assertEqual(self._host_of(_row(region=region)), default)
        row = _row()
        del row["region"]
        self.assertEqual(self._host_of(row), default)

    def test_region_is_read_from_extra_and_case_is_ignored(self):
        row = _builder_row()
        row["extra"]["region"] = "EU-West-1"
        self.assertEqual(self._host_of(row), "q.eu-central-1.amazonaws.com")

    def test_social_row_without_region_is_us_east_1(self):
        row = _row()
        del row["region"]
        row["kiro_login"] = "social"
        self.assertEqual(self._host_of(row), "codewhisperer.us-east-1.amazonaws.com")
        (url, _h, _t), = self.usage_calls()
        self.assertIn("profileArn=", url)

    def test_idc_style_row_without_arn_sends_no_profile_arn_and_no_discovery_call(self):
        row = _builder_row()
        row["extra"]["region"] = "eu-central-1"
        row["extra"]["start_url"] = "https://example.awsapps.com/start"
        self.fetch([row])
        (url, _h, _t), = self.usage_calls()
        self.assertEqual(urllib.parse.urlsplit(url).netloc, "q.eu-central-1.amazonaws.com")
        self.assertNotIn("profileArn", url)
        self.assertEqual(len(self.usage_calls()), 1)  # no extra management/discovery request

    def test_region_survives_a_hermes_refresh(self):
        load_pool, _calls = self._loader(_entry("REFRESHED-TOKEN", _now_ms() + 3_600_000))
        with mock.patch.dict(sys.modules, _fake_pool_modules(load_pool)):
            self.fetch([_row(expires_in_s=-60, region="eu-west-2")])
        (url, _h, _t), = self.usage_calls()
        self.assertEqual(urllib.parse.urlsplit(url).netloc, "q.eu-central-1.amazonaws.com")

    # --- HTTP and body handling ---------------------------------------------------------

    def test_redirect_is_reported_not_followed(self):
        err = urllib.error.HTTPError("https://x", 302, "Found", {}, BytesIO(b""))
        self.assertEqual(self.fetch([_row()], usage_error=err).unavailable_reason, "http-302")

    def test_auth_failure_codes(self):
        for code in (401, 403):
            with self.subTest(code=code):
                err = urllib.error.HTTPError("https://x", code, "no", {}, BytesIO(b""))
                self.assertEqual(self.fetch([_row()], usage_error=err).unavailable_reason, "auth-failed")

    def test_other_http_status(self):
        err = urllib.error.HTTPError("https://x", 429, "slow", {}, BytesIO(b""))
        self.assertEqual(self.fetch([_row()], usage_error=err).unavailable_reason, "http-429")

    def test_transport_error_is_fail_open(self):
        res = self.fetch([_row()], usage_error=OSError("dns"))
        self.assertEqual(res.unavailable_reason, "fetch-error:OSError")
        self.assertNotIn(_ACCESS, repr(res))

    def test_garbage_response_is_bad_json(self):
        self.assertEqual(self.fetch([_row()], usage_response=b"<html>nope</html>").unavailable_reason, "bad-json")

    def test_non_object_response_is_bad_json(self):
        self.assertEqual(self.fetch([_row()], usage_response=[1, 2, 3]).unavailable_reason, "bad-json")

    def test_empty_breakdown_is_no_data(self):
        self.assertEqual(self.fetch([_row()], usage_response={"usageBreakdownList": []}).unavailable_reason, "no-data")

    def test_non_credit_resource_is_not_relabelled_monthly(self):
        payload = {"usageBreakdownList": [{"resourceType": "OTHER", "usageLimitWithPrecision": 10.0,
                                           "currentUsageWithPrecision": 5.0}]}
        self.assertEqual(self.fetch([_row()], usage_response=payload).unavailable_reason, "no-data")

    def test_zero_limit_gives_no_percent(self):
        payload = {"usageBreakdownList": [{"resourceType": "CREDIT", "usageLimitWithPrecision": 0,
                                           "currentUsageWithPrecision": 0}]}
        self.assertEqual(self.fetch([_row()], usage_response=payload).unavailable_reason, "no-data")

    def test_missing_plan_is_none_and_reset_falls_back_to_top_level(self):
        payload = {"nextDateReset": _RESET,
                   "usageBreakdownList": [{"resourceType": "CREDIT", "usageLimitWithPrecision": 50.0,
                                           "currentUsageWithPrecision": 25.0}]}
        res = self.fetch([_row()], usage_response=payload)
        self.assertIsNone(res.plan)
        self.assertEqual(res.windows[0].used_percent, 50.0)
        self.assertIsNotNone(res.windows[0].reset_at)

    def test_live_shaped_payload_gives_about_23_percent(self):
        payload = {"subscriptionInfo": {"subscriptionTitle": "KIRO STUDENT"}, "nextDateReset": _RESET,
                   "userInfo": {"email": "someone@example.com", "userId": "u-1"},
                   "usageBreakdownList": [{"resourceType": "CREDIT", "usageLimitWithPrecision": 1000.0,
                                           "currentUsageWithPrecision": 231.0}]}
        res = self.fetch([_row()], usage_response=payload)
        self.assertAlmostEqual(res.windows[0].used_percent, 23.1, places=4)
        self.assertNotIn("someone@example.com", repr(res))

    def test_never_raises_on_unexpected_error(self):
        with mock.patch.object(kiro, "_resolve_credential", side_effect=RuntimeError("boom")):
            res = kiro.fetch_kiro_quota()
            self.assertEqual(res.unavailable_reason, "fetch-error:RuntimeError")
            self.assertIsNotNone(PROVIDER_FETCHERS["kiro"]().unavailable_reason)

    def test_version_lookup_never_raises(self):
        with mock.patch.object(kiro, "urlopen_no_redirect", side_effect=RuntimeError("boom")):
            self.assertEqual(kiro._ide_version(), "1.4.178")


class KiroNoSubprocessTests(KiroBase):
    """The plugin must never execute kiro-cli (or anything else)."""

    def _forbid(self):
        boom = AssertionError("a process was started")
        stack = [
            mock.patch.object(subprocess, "run", side_effect=boom),
            mock.patch.object(subprocess, "Popen", side_effect=boom),
            mock.patch.object(subprocess, "check_output", side_effect=boom),
            mock.patch.object(subprocess, "call", side_effect=boom),
            mock.patch.object(os, "system", side_effect=boom),
            mock.patch.object(os, "execv", side_effect=boom),
        ]
        spies = [p.start() for p in stack]
        for p in stack:
            self.addCleanup(p.stop)
        return spies

    def _run_all_paths(self):
        results = [self.fetch([_row()])]  # pool, fresh
        load_pool = lambda provider: mock.Mock(try_refresh_matching=mock.Mock(return_value=None))  # noqa: E731
        with mock.patch.dict(sys.modules, _fake_pool_modules(load_pool)):
            results.append(self.fetch([_row(expires_in_s=-60)]))  # pool, expired, refresh fails
        results.append(self.fetch([]))  # empty pool
        return results

    def test_no_process_is_started_on_any_path(self):
        spies = self._forbid()
        results = self._run_all_paths()
        self.assertEqual([r.unavailable_reason for r in results], [None, "token-expired", "no-credentials"])
        for spy in spies:
            spy.assert_not_called()

    def test_module_has_no_spawn_machinery(self):
        src = open(kiro.__file__, encoding="utf-8").read()
        for needle in ("import subprocess", "subprocess.", "whoami", "_spawn", "fcntl", "flock",
                       "_lock_path", "threading", "os.system", "Popen"):
            self.assertNotIn(needle, src, needle)
        for name in ("subprocess", "threading", "fcntl", "shutil", "_spawn_whoami", "_lock_path",
                     "_renew_via_kiro_cli", "_kiro_cli_path", "_WHOAMI_MIN_GAP",
                     "sqlite3", "_read_token_rows", "_db_candidates", "_auth_store_rows"):
            self.assertFalse(hasattr(kiro, name), name)


class KiroSourcePinTests(unittest.TestCase):
    """The module reads credentials through Hermes only: no files, no database, no processes."""

    @classmethod
    def setUpClass(cls):
        cls.src = Path(str(kiro.__file__)).read_text(encoding="utf-8")

    def test_no_sqlite_subprocess_or_open_calls(self):
        self.assertNotIn("sqlite3", self.src)
        self.assertNotIn("subprocess", self.src)
        self.assertIsNone(re.search(r"\bopen\(", self.src))

    def test_no_credential_file_names_are_read(self):
        for needle in ("data.sqlite3", "auth_kv", "kirocli:", "get_hermes_home", "hermes_constants", "json.load(",
                       "json.dump("):
            self.assertNotIn(needle, self.src, needle)

    def test_only_the_hermes_reader_and_refresh_are_imported(self):
        imports = re.findall(r"^[ \t]+from ([\w.]+) import ([\w, ]+)$", self.src, re.MULTILINE)
        self.assertEqual(sorted(imports), [("agent.credential_pool", "load_pool"),
                                           ("hermes_cli.auth", "read_credential_pool")])

    def test_refresh_token_is_never_read(self):
        self.assertNotIn("refresh_token", re.sub(r'""".*?"""', "", self.src, flags=re.DOTALL))


class KiroPoolSourceTests(unittest.TestCase):
    """_pool_rows against fakes (never the real auth.json)."""

    def _fake_auth(self, reader):
        auth = types.ModuleType("hermes_cli.auth")
        auth.read_credential_pool = reader
        pkg = types.ModuleType("hermes_cli")
        pkg.auth = auth
        return {"hermes_cli": pkg, "hermes_cli.auth": auth}

    def test_pool_rows_use_the_profile_aware_core_reader(self):
        seen = []
        reader = lambda provider=None: seen.append(provider) or [_row(), "junk", None]  # noqa: E731
        with mock.patch.dict(sys.modules, self._fake_auth(reader)):
            rows = kiro._pool_rows()
        self.assertEqual(seen, ["kiro"])
        self.assertEqual([r["id"] for r in rows], ["r1"])

    def test_missing_reader_import_is_no_credentials(self):
        with mock.patch.dict(sys.modules, {"hermes_cli": None, "hermes_cli.auth": None}), \
                mock.patch.object(kiro, "urlopen_no_redirect", side_effect=AssertionError("network")):
            self.assertEqual(kiro._pool_rows(), [])
            res = kiro.fetch_kiro_quota()
        self.assertEqual(res.unavailable_reason, "no-credentials")
        self.assertEqual(res.label, "kiro")

    def test_reader_without_the_function_is_no_credentials(self):
        auth = types.ModuleType("hermes_cli.auth")  # no read_credential_pool attribute
        pkg = types.ModuleType("hermes_cli")
        pkg.auth = auth
        with mock.patch.dict(sys.modules, {"hermes_cli": pkg, "hermes_cli.auth": auth}):
            self.assertEqual(kiro._pool_rows(), [])

    def test_reader_raising_is_no_credentials(self):
        def reader(_provider=None):
            raise RuntimeError("store unreadable")

        with mock.patch.dict(sys.modules, self._fake_auth(reader)):
            self.assertEqual(kiro._pool_rows(), [])

    def test_reader_returning_nothing_is_no_credentials(self):
        for value in (None, [], ["junk", 3]):
            with self.subTest(value=value), mock.patch.dict(sys.modules, self._fake_auth(lambda p=None, v=value: v)), \
                    mock.patch.object(kiro, "urlopen_no_redirect", side_effect=AssertionError("network")):
                self.assertEqual(kiro.fetch_kiro_quota().unavailable_reason, "no-credentials")

    def test_internal_rows_never_hold_the_refresh_token(self):
        reader = lambda provider=None: [_row(), _builder_row()]  # noqa: E731
        with mock.patch.dict(sys.modules, self._fake_auth(reader)):
            cands = kiro._pool_candidates(kiro._pool_rows())
        self.assertEqual(len(cands), 2)
        for cand in cands:
            self.assertEqual(sorted(cand), ["access_token", "api_region", "expires_at_ms", "id", "profile_arn"])
        self.assertNotIn(_REFRESH, repr(cands))


if __name__ == "__main__":
    unittest.main()
