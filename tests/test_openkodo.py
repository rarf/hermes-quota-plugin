import io
from email.message import Message
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from quota_providers import openkodo as o


class TestOpenKodo(unittest.TestCase):
    def test_windows(self):
        data = dict(plan='Pro', window_5h_used_pct=20.5, window_7d_used_pct=0,
                    plan_used_pct=100, period_end='2027-01-01T00:00:00Z',
                    credits_remaining_micros=2, credits_included_micros=1000000,
                    requests_5h=4, requests_limit_5h=2000, email='private')
        with patch.object(o, '_key', return_value='fixture'), patch.object(
                o, 'urlopen_no_redirect', return_value=io.BytesIO(json.dumps(data).encode())) as send:
            r = o.fetch_openkodo_quota()
        self.assertEqual(send.call_args.args[0].full_url, 'https://api.openkodo.ai/api/plugin/usage')
        self.assertEqual([w.used_percent for w in r.windows], [20.5, 0, 100])
        self.assertEqual(r.windows[-1].reset_at, data['period_end'])
        self.assertIn('$0.000002', r.details[0])
        self.assertIn('4 / 2,000', r.details[1])
        self.assertNotIn('private', repr(r))
        self.assertNotIn('fixture', repr(r))

    def test_missing(self):
        with patch.object(o, '_key', return_value=None), patch.object(o, 'urlopen_no_redirect') as send:
            self.assertEqual(o.fetch_openkodo_quota().unavailable_reason, 'no-credentials')
            send.assert_not_called()

    def test_free_and_invalid(self):
        self.assertEqual(o.parse_usage({'plan': 'Free'}).plan, 'Free')
        for v in (None, True, -1, 102, float('nan')):
            self.assertEqual(o.parse_usage({'window_5h_used_pct': v}).unavailable_reason, 'no-data')

    def test_errors(self):
        with patch.object(o, '_key', return_value='fixture'):
            with patch.object(o, 'urlopen_no_redirect', return_value=io.BytesIO(b'?')):
                self.assertEqual(o.fetch_openkodo_quota().unavailable_reason, 'bad-json')
            for status, expected in [(401, 'auth-failed'), (429, 'http-429')]:
                with patch.object(o, 'urlopen_no_redirect', side_effect=HTTPError('', status, '', Message(), None)):
                    self.assertEqual(o.fetch_openkodo_quota().unavailable_reason, expected)
