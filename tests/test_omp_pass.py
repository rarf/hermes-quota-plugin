"""Offline OMP Pass (Stencil Cloud) quota contracts, using synthetic data only."""
import importlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest
from unittest import mock
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

URL = 'https://cloud.stencil.so/v1/usage'
UA = 'hermes-quota-plugin/3.1.0'
SECRET = 'SYNTHETIC_STENCIL_KEY'


def canned_payload():
    return {
        'workspaceId': 'ws-SYNTHETIC',
        'plan': {
            'status': 'active', 'tier': 't2', 'name': 'Pro',
            'interval': 'month', 'periodEnd': 1800985509, 'exempt': False,
        },
        'windows': {
            'rolling5h': {'usedFraction': 0.0019, 'resetsAt': 1798325506, 'state': 'ok'},
            'weekly7d': {'usedFraction': 0.0007, 'resetsAt': 1798912306, 'state': 'ok'},
        },
        'resets': {'available': 0, 'redeemable': 0, 'credits': []},
        'generatedAt': 1798310631976,
        'pollAfter': 15,
    }


class OmpPassTests(unittest.TestCase):
    def module(self):
        import quota_providers
        self.assertIn('omp_pass', quota_providers.PROVIDER_FETCHERS)
        return importlib.import_module('quota_providers.omp_pass')

    def fetch(self, payload):
        mod = self.module()
        with mock.patch.object(mod, 'resolve_api_key', return_value=SECRET), mock.patch.object(mod, 'get_json', return_value=(payload, None)) as get:
            result = mod.fetch_omp_pass_quota()
        get.assert_called_once_with(URL, SECRET, user_agent=UA)
        self.assertNotIn(SECRET, repr(result))
        return result

    def test_registered_without_taking_over_another_provider(self):
        self.module()
        from quota_providers import PROVIDER_FETCHERS
        self.assertEqual(PROVIDER_FETCHERS['omp_pass'].__module__, 'quota_providers.omp_pass')
        for provider in ('deepseek', 'ollama'):
            self.assertIn(provider, PROVIDER_FETCHERS)
            self.assertNotEqual(PROVIDER_FETCHERS[provider].__module__, 'quota_providers.omp_pass')

    def test_missing_credentials_never_fetch(self):
        mod = self.module()
        for resolver_kwargs in (
            {'return_value': None},
            {'side_effect': ImportError('missing core')},
            {'side_effect': RuntimeError('locked credential store')},
        ):
            with self.subTest(resolver_kwargs=resolver_kwargs):
                with mock.patch.object(mod, 'resolve_api_key', **resolver_kwargs) as resolver, mock.patch.object(mod, 'get_json') as get:
                    result = mod.fetch_omp_pass_quota()
                self.assertEqual(result.unavailable_reason, 'no-credentials')
                self.assertIsNone(result.plan)
                self.assertEqual(result.windows, [])
                resolver.assert_called_once_with('omp_pass')
                get.assert_not_called()

    def test_happy_path_windows_plan_and_request(self):
        result = self.fetch(canned_payload())
        self.assertEqual(result.label, 'omp_pass')
        self.assertEqual(result.plan, 'Pro')
        self.assertIsNone(result.unavailable_reason)
        self.assertEqual([w.label for w in result.windows], ['5h', 'Weekly'])
        self.assertAlmostEqual(result.windows[0].used_percent, 0.19, places=6)
        self.assertAlmostEqual(result.windows[1].used_percent, 0.07, places=6)
        expected_5h = datetime.fromtimestamp(1798325506, tz=timezone.utc).isoformat()
        expected_weekly = datetime.fromtimestamp(1798912306, tz=timezone.utc).isoformat()
        self.assertEqual(result.windows[0].reset_at, expected_5h)
        self.assertEqual(result.windows[1].reset_at, expected_weekly)
        for window, expected in zip(result.windows, (expected_5h, expected_weekly)):
            parsed = datetime.fromisoformat(window.reset_at)
            self.assertEqual(parsed, datetime.fromisoformat(expected))
            self.assertIsNotNone(parsed.tzinfo)
            self.assertEqual(parsed.utcoffset().total_seconds(), 0)
        self.assertIn('Renews: 2027-01-26T17:45:09+00:00', result.details)
        self.assertIn('Banked resets: 0 available, 0 redeemable now', result.details)

    def test_plan_renewal_detail_omits_missing_or_invalid_period_end(self):
        payload = canned_payload()
        payload['plan'].pop('periodEnd')
        result = self.fetch(payload)
        self.assertIsNone(result.unavailable_reason)
        self.assertEqual([w.label for w in result.windows], ['5h', 'Weekly'])
        self.assertFalse(any(d.startswith('Renews:') for d in result.details))

        for period_end in (0, -1, True, False, '1800985509', float('nan'), float('inf'), float('-inf'), 10 ** 30, 10 ** 400):
            payload = canned_payload()
            payload['plan']['periodEnd'] = period_end
            with self.subTest(periodEnd=period_end):
                result = self.fetch(payload)
                self.assertIsNone(result.unavailable_reason)
                self.assertEqual([w.label for w in result.windows], ['5h', 'Weekly'])
                self.assertFalse(any(d.startswith('Renews:') for d in result.details))

    def test_get_json_user_agent_header_and_default_unchanged(self):
        self.module()
        from quota_providers import api_keys
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(canned_payload()).encode()
        with mock.patch.object(api_keys, 'urlopen', return_value=response) as opener:
            self.assertEqual(api_keys.get_json(URL, SECRET, user_agent=UA), (canned_payload(), None))
        request = opener.call_args.args[0]
        headers = {key.lower(): value for key, value in request.headers.items()}
        self.assertEqual(headers.get('authorization'), 'Bearer ' + SECRET)
        self.assertEqual(headers.get('accept'), 'application/json')
        self.assertEqual(headers.get('user-agent'), UA)
        self.assertLessEqual(opener.call_args.kwargs['timeout'], 15)
        with mock.patch.object(api_keys, 'urlopen', return_value=response) as opener:
            self.assertEqual(api_keys.get_json(URL, SECRET), (canned_payload(), None))
        request = opener.call_args.args[0]
        headers = {key.lower(): value for key, value in request.headers.items()}
        self.assertEqual(headers.get('authorization'), 'Bearer ' + SECRET)
        self.assertEqual(headers.get('accept'), 'application/json')
        self.assertNotIn('user-agent', headers)

    def test_banked_resets_detail(self):
        result = self.fetch(canned_payload())
        self.assertIn('Banked resets: 0 available, 0 redeemable now', result.details)

        payload = canned_payload()
        payload['resets'] = {'available': 2, 'redeemable': 1, 'credits': []}
        result = self.fetch(payload)
        self.assertIsNone(result.unavailable_reason)
        self.assertIn('Banked resets: 2 available, 1 redeemable now', result.details)

        payload = canned_payload()
        payload['resets'] = {'available': 0}
        result = self.fetch(payload)
        self.assertIn('Banked resets: 0 available', result.details)
        self.assertFalse(any('redeemable now' in d for d in result.details))

        payload = canned_payload()
        payload.pop('resets')
        result = self.fetch(payload)
        self.assertIsNone(result.unavailable_reason)
        self.assertFalse(any(d.startswith('Banked resets') for d in result.details))
        self.assertFalse(any(d.startswith('Earliest banked reset') for d in result.details))

        payload = canned_payload()
        payload['resets'] = 'not-a-dict'
        result = self.fetch(payload)
        self.assertFalse(any(d.startswith('Banked resets') for d in result.details))
        self.assertFalse(any(d.startswith('Earliest banked reset') for d in result.details))

        for available in (None, True, False, -1, '3', 2.5):
            payload = canned_payload()
            payload['resets']['available'] = available
            with self.subTest(available=available):
                result = self.fetch(payload)
                self.assertIsNone(result.unavailable_reason)
                self.assertFalse(any('Banked resets' in d for d in result.details))

        for redeemable in (None, True, False, -1, '3', 2.5):
            payload = canned_payload()
            payload['resets']['available'] = 2
            payload['resets']['redeemable'] = redeemable
            with self.subTest(redeemable=redeemable):
                result = self.fetch(payload)
                self.assertIsNone(result.unavailable_reason)
                self.assertIn('Banked resets: 2 available', result.details)
                self.assertFalse(any('redeemable now' in d for d in result.details))
        payload = canned_payload()
        payload['resets']['available'] = 3
        result = self.fetch(payload)
        self.assertIn('Banked resets: 3 available, 0 redeemable now', result.details)

    def test_banked_reset_expiry_uses_earliest_valid_credit(self):
        payload = canned_payload()
        payload['resets'] = {
            'available': 2,
            'redeemable': 1,
            'credits': [
                {'id': 'CREDIT_LATE', 'expiresAt': 1799000000, 'clears': ['CLEAR_LATE']},
                {'id': 'CREDIT_EARLY', 'expiresAt': 1798500000},
                'malformed',
                {'id': 'CREDIT_BAD', 'expiresAt': '1798000000'},
                {'id': 'CREDIT_MISSING'},
            ],
        }
        result = self.fetch(payload)
        self.assertIsNone(result.unavailable_reason)
        expected = datetime.fromtimestamp(1798500000, tz=timezone.utc).isoformat()
        self.assertIn('Banked resets: 2 available, 1 redeemable now', result.details)
        self.assertIn('Earliest banked reset expires: ' + expected, result.details)
        text = repr(result)
        for leak in ('CREDIT_LATE', 'CREDIT_EARLY', 'CREDIT_BAD', 'CREDIT_MISSING', 'CLEAR_LATE'):
            self.assertNotIn(leak, text)

        payload = canned_payload()
        payload['resets'] = {
            'available': 'invalid',
            'credits': [{'id': 'CREDIT_SOLO', 'expiresAt': 1798500000}],
        }
        result = self.fetch(payload)
        self.assertIsNone(result.unavailable_reason)
        self.assertFalse(any(d.startswith('Banked resets') for d in result.details))
        self.assertIn('Earliest banked reset expires: ' + expected, result.details)
        self.assertNotIn('CREDIT_SOLO', repr(result))

        for expires_at in (None, True, False, 0, -1, '1798500000', float('nan'), float('inf'), float('-inf'), 10 ** 30, 10 ** 400):
            payload = canned_payload()
            payload['resets'] = {
                'available': 1,
                'credits': [{'id': 'CREDIT_BAD', 'expiresAt': expires_at}],
            }
            with self.subTest(expiresAt=expires_at):
                result = self.fetch(payload)
                self.assertIsNone(result.unavailable_reason)
                self.assertFalse(any(d.startswith('Earliest banked reset') for d in result.details))
                self.assertNotIn('CREDIT_BAD', repr(result))

    def test_privacy_and_status_details(self):
        payload = canned_payload()
        payload['workspaceId'] = 'ws-SYNTHETIC'
        payload['resets']['credits'] = [{'id': 'CREDIT_SYNTHETIC', 'code': 'CODE_SYNTHETIC'}]
        payload['plan']['status'] = 'past_due'
        payload['windows']['rolling5h']['state'] = 'limited'
        result = self.fetch(payload)
        self.assertIsNone(result.unavailable_reason)
        self.assertIn('Plan status: past_due', result.details)
        self.assertIn('5h state: limited', result.details)
        text = repr(result)
        for leak in (SECRET, 'ws-SYNTHETIC', 'CREDIT_SYNTHETIC', 'CODE_SYNTHETIC'):
            self.assertNotIn(leak, text)
        for state in (None, '', '   ', 5, ['limited']):
            payload = canned_payload()
            payload['windows']['rolling5h']['state'] = state
            with self.subTest(state=state):
                result = self.fetch(payload)
                self.assertIsNone(result.unavailable_reason)
                self.assertFalse(any(d.startswith('5h state:') for d in result.details))

    def test_missing_or_malformed_plan_is_unknown_without_failure(self):
        for plan in (None, 'Pro', []):
            payload = canned_payload()
            if plan is None:
                payload.pop('plan')
            else:
                payload['plan'] = plan
            with self.subTest(plan=plan):
                result = self.fetch(payload)
                self.assertIsNone(result.unavailable_reason)
                self.assertIsNone(result.plan)
                self.assertFalse(any(d.startswith('Plan status:') for d in result.details))
                self.assertFalse(any(d.startswith('Renews:') for d in result.details))
        for name in (None, '', '   ', 5):
            payload = canned_payload()
            payload['plan']['name'] = name
            with self.subTest(name=name):
                result = self.fetch(payload)
                self.assertIsNone(result.unavailable_reason)
                self.assertIsNone(result.plan)

    def test_get_json_error_mapping(self):
        mod = self.module()
        for reason in ('auth-failed', 'http-403', 'http-500', 'bad-json', 'response-too-large', 'timeout', 'fetch-error'):
            with self.subTest(reason=reason), mock.patch.object(mod, 'resolve_api_key', return_value=SECRET), mock.patch.object(mod, 'get_json', return_value=(None, reason)):
                result = mod.fetch_omp_pass_quota()
            self.assertEqual(result.unavailable_reason, reason)
            self.assertEqual(result.windows, [])
            self.assertIsNone(result.plan)
            self.assertNotIn(SECRET, repr(result))

    def test_http_error_mapping_in_get_json(self):
        self.module()
        from quota_providers import api_keys
        for code, reason in ((401, 'auth-failed'), (403, 'http-403'), (500, 'http-500')):
            with self.subTest(code=code), mock.patch.object(api_keys, 'urlopen', side_effect=HTTPError(URL, code, 'SYNTHETIC', {}, None)):
                self.assertEqual(api_keys.get_json(URL, SECRET, user_agent=UA), (None, reason))

    def test_shape_errors_are_parse_pending(self):
        for payload in ([], None, 'x', 7):
            with self.subTest(payload=payload):
                self.assertEqual(self.fetch(payload).unavailable_reason, 'parse-pending')

        bad_cases = []
        payload = canned_payload()
        payload.pop('windows')
        bad_cases.append(('missing windows', payload))
        payload = canned_payload()
        payload['windows'] = []
        bad_cases.append(('windows not dict', payload))
        payload = canned_payload()
        payload['windows'].pop('rolling5h')
        bad_cases.append(('missing rolling5h', payload))
        payload = canned_payload()
        payload['windows'].pop('weekly7d')
        bad_cases.append(('missing weekly7d', payload))
        payload = canned_payload()
        payload['windows']['rolling5h'] = None
        bad_cases.append(('rolling5h not dict', payload))
        payload = canned_payload()
        payload['windows']['weekly7d'] = 'bad'
        bad_cases.append(('weekly7d not dict', payload))
        for name, payload in bad_cases:
            with self.subTest(case=name):
                self.assertEqual(self.fetch(payload).unavailable_reason, 'parse-pending')

        for value in (True, False, '0.5', None, float('nan'), float('inf'), float('-inf'), -0.01, 1.01):
            for window_key in ('rolling5h', 'weekly7d'):
                payload = canned_payload()
                payload['windows'][window_key]['usedFraction'] = value
                with self.subTest(window=window_key, usedFraction=value):
                    self.assertEqual(self.fetch(payload).unavailable_reason, 'parse-pending')

        for value in (None, True, '1798325506', float('nan'), float('inf'), float('-inf')):
            payload = canned_payload()
            payload['windows']['rolling5h']['resetsAt'] = value
            with self.subTest(resetsAt=value):
                self.assertEqual(self.fetch(payload).unavailable_reason, 'parse-pending')
        payload = canned_payload()
        payload['windows']['weekly7d'].pop('resetsAt')
        self.assertEqual(self.fetch(payload).unavailable_reason, 'parse-pending')
        for huge in (10 ** 30, 10 ** 400):
            payload = canned_payload()
            payload['windows']['rolling5h']['resetsAt'] = huge
            with self.subTest(resetsAt=huge):
                self.assertEqual(self.fetch(payload).unavailable_reason, 'parse-pending')

    def test_never_raises_and_sanitizes_unexpected_errors(self):
        mod = self.module()
        with mock.patch.object(mod, 'resolve_api_key', side_effect=Exception('SYNTHETIC_RESOLVER_SECRET')), mock.patch.object(mod, 'get_json') as get:
            result = mod.fetch_omp_pass_quota()
        self.assertEqual(result.unavailable_reason, 'fetch-error')
        self.assertNotIn('SYNTHETIC', repr(result))
        get.assert_not_called()

        with mock.patch.object(mod, 'resolve_api_key', return_value=SECRET), mock.patch.object(mod, 'get_json', side_effect=RuntimeError('SYNTHETIC_FETCH_SECRET')):
            result = mod.fetch_omp_pass_quota()
        self.assertEqual(result.unavailable_reason, 'fetch-error')
        self.assertNotIn('SYNTHETIC', repr(result))
        self.assertNotIn(SECRET, repr(result))

        from quota_providers import PROVIDER_FETCHERS
        with mock.patch.object(mod, 'resolve_api_key', return_value=SECRET), mock.patch.object(mod, 'get_json', side_effect=RuntimeError('SYNTHETIC_FETCH_SECRET')):
            result = PROVIDER_FETCHERS['omp_pass']()
        self.assertEqual(result.unavailable_reason, 'fetch-error')
        self.assertNotIn('SYNTHETIC', repr(result))


class OmpPassWidgetIconTests(unittest.TestCase):
    def widget_source(self):
        return (ROOT / 'desktop' / 'plugin.js').read_text(encoding='utf-8')

    @staticmethod
    def block(source, marker):
        start = source.index(marker)
        end = source.index('\n};', start)
        return source[start:end]

    def test_omp_pass_entry_uses_official_mark_with_unique_gradient(self):
        source = self.widget_source()
        svgs = self.block(source, 'const PROVIDER_SVGS = {')
        self.assertIn('omp_pass: {', svgs)
        entry_start = svgs.index('omp_pass: {')
        entry_end = svgs.index('\n\t},', entry_start)
        entry = svgs[entry_start:entry_end]

        self.assertIn('M10 14h45v9h-9v33h-9V23h-9v22h-9V23h-9z', entry)
        self.assertIn('viewBox: "8 12 49 46"', entry)

        gradient = re.search(r'<linearGradient id="([^"]+)"', entry)
        self.assertIsNotNone(gradient)
        gradient_id = gradient.group(1)
        self.assertNotEqual(gradient_id, 'g')
        self.assertIn('url(#%s)' % gradient_id, entry)

        self.assertNotIn('<rect', entry)
        self.assertNotIn('id="g"', svgs)
        self.assertNotIn('url(#g)', svgs)

        meta = self.block(source, 'const PROVIDER_META = {')
        self.assertIn('omp_pass: { name: "OMP Pass", mono: "OP" }', meta)


if __name__ == '__main__':
    unittest.main()
