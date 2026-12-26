"""Anthropic usage 429 backoff: a rate-limited account must stop being polled.

Mocks only; no network. Covers: a 429 opens a per-account cooldown, the next
read inside the cooldown makes no HTTP call, the cooldown is per token, an
expired cooldown allows a fresh read, the state never holds the raw token,
non-429 errors never open a cooldown, and corrupt or hostile state fails open.
"""
import json
import logging
import logging.handlers
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from quota_providers import builtin  # noqa: E402

_OK_BODY = b'{"limits": []}'


# The cross-profile payload share is covered by test_anthropic_shared_payload.py.
# Here it is switched off so one test's successful read cannot satisfy the next
# test's request (every test in this module reuses the same synthetic token).
_SHARE_PATCHES = []


def setUpModule():  # noqa: N802 - unittest hook
    from quota_providers import builtin as _b

    for patch in (
        mock.patch.object(_b, "_load_shared_payload", return_value=None),
        mock.patch.object(_b, "_store_shared_payload", return_value=None),
    ):
        patch.start()
        _SHARE_PATCHES.append(patch)


def tearDownModule():  # noqa: N802 - unittest hook
    while _SHARE_PATCHES:
        _SHARE_PATCHES.pop().stop()


def _http_error(code):
    return urllib.error.HTTPError(builtin._ANTHROPIC_USAGE_URL, code, "x", None, None)


def _ok_response():
    resp = mock.MagicMock()
    resp.__enter__.return_value.read.return_value = _OK_BODY
    return resp


class AnthropicBackoffTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.state = Path(self._tmp.name) / "quota_anthropic_backoff.json"
        self.patch_path = mock.patch.object(
            builtin, "_backoff_state_path", return_value=str(self.state)
        )
        self.patch_path.start()

    def tearDown(self):
        self.patch_path.stop()
        self._tmp.cleanup()

    def test_429_opens_cooldown_and_next_read_skips_network(self):
        opener = mock.Mock(side_effect=_http_error(429))
        with mock.patch.object(builtin, "urlopen_no_redirect", opener):
            payload, reason = builtin._request_anthropic_usage("tok-a")
            self.assertIsNone(payload)
            self.assertEqual(reason, "http-429")
            self.assertEqual(opener.call_count, 1)
            payload2, reason2 = builtin._request_anthropic_usage("tok-a")
        self.assertIsNone(payload2)
        self.assertEqual(reason2, "rate-limited")
        self.assertEqual(opener.call_count, 1, "no HTTP call while cooling down")

    def test_cooldown_is_per_token(self):
        with mock.patch.object(builtin, "urlopen_no_redirect", mock.Mock(side_effect=_http_error(429))):
            builtin._request_anthropic_usage("tok-a")
        with mock.patch.object(builtin, "urlopen_no_redirect", return_value=_ok_response()) as second:
            _payload, reason = builtin._request_anthropic_usage("tok-b")
        self.assertIsNone(reason)
        self.assertEqual(second.call_count, 1)

    def test_expired_cooldown_allows_a_fresh_read(self):
        with mock.patch.object(builtin, "urlopen_no_redirect", mock.Mock(side_effect=_http_error(429))):
            builtin._request_anthropic_usage("tok-a")
        data = json.loads(self.state.read_text())
        self.assertTrue(data, "429 must have written a cooldown entry")
        self.assertTrue(builtin._anthropic_cooling_down("tok-a"), "cooldown active before expiry")
        expired = {k: time.time() - 1 for k in data}
        self.state.write_text(json.dumps(expired))
        with mock.patch.object(builtin, "urlopen_no_redirect", return_value=_ok_response()) as again:
            _payload, reason = builtin._request_anthropic_usage("tok-a")
        self.assertIsNone(reason)
        self.assertEqual(again.call_count, 1)

    def test_state_file_holds_digest_not_raw_token(self):
        with mock.patch.object(builtin, "urlopen_no_redirect", mock.Mock(side_effect=_http_error(429))):
            builtin._request_anthropic_usage("SECRET-TOKEN-123")
        text = self.state.read_text()
        self.assertNotIn("SECRET-TOKEN-123", text)
        self.assertIn(builtin._backoff_key("SECRET-TOKEN-123"), text)

    def test_no_secret_in_logs_or_reasons_on_429_and_cooldown(self):
        # assertNoLogs is 3.10+ only; CI also runs 3.9, so capture by hand.
        root = logging.getLogger()
        handler = logging.handlers.MemoryHandler(capacity=1000)
        root.addHandler(handler)
        old_level = root.level
        root.setLevel(logging.DEBUG)
        try:
            with mock.patch.object(builtin, "urlopen_no_redirect", mock.Mock(side_effect=_http_error(429))):
                _p, first = builtin._request_anthropic_usage("SECRET-TOKEN-123")
                _p, second = builtin._request_anthropic_usage("SECRET-TOKEN-123")
        finally:
            root.removeHandler(handler)
            root.setLevel(old_level)
        self.assertEqual(handler.buffer, [], "no log records may be emitted")
        self.assertNotIn("SECRET-TOKEN-123", first)
        self.assertNotIn("SECRET-TOKEN-123", second)
        self.assertEqual(second, "rate-limited")

    def test_auth_and_server_errors_do_not_open_cooldown(self):
        for code, reason in ((401, "auth-failed"), (403, "auth-failed"), (500, "http-500")):
            with self.subTest(code=code):
                if self.state.exists():
                    self.state.unlink()
                with mock.patch.object(builtin, "urlopen_no_redirect", mock.Mock(side_effect=_http_error(code))) as op:
                    _payload, got = builtin._request_anthropic_usage("tok-a")
                    self.assertEqual(got, reason)
                    builtin._request_anthropic_usage("tok-a")
                self.assertEqual(op.call_count, 2, "non-429 must not be cooled down")
                self.assertFalse(self.state.exists(), "non-429 must not write state")

    def test_infinite_and_far_future_state_fails_open(self):
        key = builtin._backoff_key("tok-a")
        hostile_values = (
            "Infinity",
            "1e999",
            "NaN",
            repr(time.time() + 10 ** 9),
            "true",
        )
        for raw in hostile_values:
            with self.subTest(value=raw):
                self.state.write_text('{"%s": %s}' % (key, raw))
                self.assertFalse(
                    builtin._anthropic_cooling_down("tok-a"),
                    f"hostile value {raw} must not lock the account",
                )
                # Discriminating check: rejected values are dropped from the
                # loaded state, so this fails if validation ever accepts them
                # (NaN and true pass the cooling_down check on their own).
                self.assertEqual(builtin._load_backoff(), {}, f"{raw} must be rejected")
                with mock.patch.object(builtin, "urlopen_no_redirect", return_value=_ok_response()) as op:
                    _payload, reason = builtin._request_anthropic_usage("tok-a")
                self.assertIsNone(reason)
                self.assertEqual(op.call_count, 1)

    def test_corrupt_or_non_dict_state_fails_open(self):
        for body in ("not json{", "[1, 2, 3]", '"string"'):
            with self.subTest(body=body):
                self.state.write_text(body)
                with mock.patch.object(builtin, "urlopen_no_redirect", return_value=_ok_response()) as op:
                    _payload, reason = builtin._request_anthropic_usage("tok-a")
                self.assertIsNone(reason)
                self.assertEqual(op.call_count, 1)

    def test_unwritable_state_still_returns_http_429(self):
        with mock.patch.object(builtin, "_backoff_state_path", return_value="/nonexistent-dir/x/state.json"):
            with mock.patch.object(builtin, "urlopen_no_redirect", mock.Mock(side_effect=_http_error(429))):
                payload, reason = builtin._request_anthropic_usage("tok-a")
        self.assertIsNone(payload)
        self.assertEqual(reason, "http-429")

    # -- Retry-After ---------------------------------------------------------

    def _cooldown_after_429(self, retry_after):
        with mock.patch.object(builtin, "urlopen_no_redirect",
                               mock.Mock(side_effect=_http_error_with(429, retry_after=retry_after))):
            before = time.time()
            builtin._request_anthropic_usage("tok-a")
        until = json.loads(self.state.read_text())[builtin._backoff_key("tok-a")]
        return until - before

    def test_429_honours_retry_after_longer_than_the_floor(self):
        wait = self._cooldown_after_429("3320")
        self.assertAlmostEqual(wait, 3320, delta=5)
        self.assertTrue(builtin._anthropic_cooling_down("tok-a"))

    def test_429_retry_after_http_date_form(self):
        from email.utils import formatdate

        wait = self._cooldown_after_429(formatdate(time.time() + 7200, usegmt=True))
        self.assertAlmostEqual(wait, 7200, delta=5)

    def test_429_without_useful_retry_after_uses_the_floor(self):
        for value in (None, "0", "-5", "soon", "nan", "inf"):
            with self.subTest(value=value):
                if self.state.exists():
                    self.state.unlink()
                wait = self._cooldown_after_429(value)
                self.assertAlmostEqual(wait, builtin._ANTHROPIC_RATE_LIMIT_COOLDOWN_S, delta=5)

    def test_429_retry_after_is_capped(self):
        wait = self._cooldown_after_429(str(10 ** 7))
        self.assertAlmostEqual(wait, builtin._ANTHROPIC_RATE_LIMIT_MAX_COOLDOWN_S, delta=5)
        # The capped value must survive the loader's clock-jump ceiling.
        self.assertTrue(builtin._anthropic_cooling_down("tok-a"))

    def test_cap_matches_the_monitor_reader(self):
        from quota_monitor import accounts

        self.assertEqual(builtin._ANTHROPIC_RATE_LIMIT_MAX_COOLDOWN_S,
                         accounts.ANTHROPIC_COOLDOWN_CAP_S)


_SCOPE_BODY = json.dumps({"error": {
    "details": {"error_code": "oauth_scope_insufficient", "error_visibility": "user_facing",
                "match": "any", "required_scopes": ["user:profile", "user:office"]},
    "message": "OAuth token does not meet scope requirement any_of(user:profile, user:office)",
    "type": "permission_error"}}).encode()


def _http_error_with(code, *, retry_after=None, body=b""):
    import email.message
    import io

    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError(builtin._ANTHROPIC_USAGE_URL, code, "x", headers, io.BytesIO(body))


class AnthropicScopeTests(unittest.TestCase):
    """A setup-token (``user:inference`` only) gets a 403 scope refusal."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.state = Path(self._tmp.name) / "quota_anthropic_backoff.json"
        self.scope = Path(self._tmp.name) / builtin._ANTHROPIC_SCOPE_FILENAME
        self.patch_path = mock.patch.object(
            builtin, "_backoff_state_path", return_value=str(self.state)
        )
        self.patch_path.start()

    def tearDown(self):
        self.patch_path.stop()
        self._tmp.cleanup()

    def _refuse(self):
        return mock.Mock(side_effect=lambda *a, **k: (_ for _ in ()).throw(
            _http_error_with(403, body=_SCOPE_BODY)))

    def test_scope_refusal_is_reported_and_remembered(self):
        opener = self._refuse()
        with mock.patch.object(builtin, "urlopen_no_redirect", opener):
            payload, reason = builtin._request_anthropic_usage("SECRET-SETUP-TOKEN")
            self.assertIsNone(payload)
            self.assertEqual(reason, "scope-insufficient")
            _p, again = builtin._request_anthropic_usage("SECRET-SETUP-TOKEN")
        self.assertEqual(again, "scope-insufficient")
        self.assertEqual(opener.call_count, 1, "a refused token must not be re-asked")
        text = self.scope.read_text()
        self.assertNotIn("SECRET-SETUP-TOKEN", text)
        self.assertIn(builtin._backoff_key("SECRET-SETUP-TOKEN"), text)
        self.assertFalse(self.state.exists(), "a scope refusal is not a rate-limit cooldown")

    def test_scope_refusal_is_per_token(self):
        with mock.patch.object(builtin, "urlopen_no_redirect", self._refuse()):
            builtin._request_anthropic_usage("tok-setup")
        with mock.patch.object(builtin, "urlopen_no_redirect", return_value=_ok_response()) as op:
            _payload, reason = builtin._request_anthropic_usage("tok-full-login")
        self.assertIsNone(reason)
        self.assertEqual(op.call_count, 1)

    def test_scope_refusal_is_rechecked_after_the_window(self):
        with mock.patch.object(builtin, "urlopen_no_redirect", self._refuse()):
            builtin._request_anthropic_usage("tok-a")
        key = builtin._backoff_key("tok-a")
        old = time.time() - builtin._ANTHROPIC_SCOPE_RECHECK_S - 10
        self.scope.write_text(json.dumps({key: old}))
        with mock.patch.object(builtin, "urlopen_no_redirect", return_value=_ok_response()) as op:
            _payload, reason = builtin._request_anthropic_usage("tok-a")
        self.assertIsNone(reason)
        self.assertEqual(op.call_count, 1)

    def test_corrupt_scope_state_fails_open(self):
        for body in ("not json{", "[1]", '{"%s": "x"}' % builtin._backoff_key("tok-a"),
                     '{"%s": Infinity}' % builtin._backoff_key("tok-a")):
            with self.subTest(body=body):
                self.scope.write_text(body)
                with mock.patch.object(builtin, "urlopen_no_redirect", return_value=_ok_response()) as op:
                    _payload, reason = builtin._request_anthropic_usage("tok-a")
                self.assertIsNone(reason)
                self.assertEqual(op.call_count, 1)

    def test_other_403_bodies_stay_auth_failed(self):
        for body in (b"", b"not json", json.dumps({"error": {"type": "permission_error",
                                                             "message": "forbidden"}}).encode()):
            with self.subTest(body=body):
                with mock.patch.object(builtin, "urlopen_no_redirect",
                                       mock.Mock(side_effect=_http_error_with(403, body=body))):
                    _payload, reason = builtin._request_anthropic_usage("tok-a")
                self.assertEqual(reason, "auth-failed")
                self.assertFalse(self.scope.exists())

    def test_single_account_card_explains_the_refusal(self):
        with mock.patch.object(builtin, "_core_anthropic_token", return_value="tok-a"), \
                mock.patch.object(builtin, "_core_anthropic_is_oauth", return_value=True), \
                mock.patch.object(builtin, "_claude_accounts_setting", return_value=([], False)), \
                mock.patch.object(builtin, "urlopen_no_redirect", self._refuse()):
            result = builtin._fetch_anthropic()
        self.assertEqual(result.unavailable_reason, "scope-insufficient")
        self.assertEqual(result.details, [builtin._ANTHROPIC_SCOPE_DETAIL])
        self.assertIn("user:profile", result.details[0])

    def test_monitor_classifies_scope_refusal_as_reauth(self):
        from quota_monitor import accounts

        self.assertIn("scope-insufficient", accounts.REAUTH_REASONS)


if __name__ == "__main__":
    unittest.main()
