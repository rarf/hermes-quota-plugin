"""OpenKodo GET /api/plugin/usage v1: percentage windows, UTC resets and micro-USD."""
import json
import os
import re
from datetime import datetime
from urllib.error import HTTPError
from urllib.request import Request

from .base import QuotaResult, QuotaWindow, build_unavailable, urlopen_no_redirect
from .registry import register


def _key():
    for name in ('OPENKODO_API_KEY', 'OPENKODO_KEY'):
        key = os.getenv(name, '').strip()
        if not key:
            try:
                from hermes_cli.config import get_env_value
                key = (get_env_value(name) or '').strip()
            except Exception:
                continue
        if key:
            return key
    return None


def _reset(value):
    if isinstance(value, str):
        try:
            if datetime.fromisoformat(value.replace('Z', '+00:00')).tzinfo:
                return value
        except ValueError:
            pass
    return None


def parse_usage(data):
    if not isinstance(data, dict) or data.get('api_version', 1) != 1:
        return build_unavailable('openkodo', 'parse-pending')
    plan = data.get('plan')
    if not isinstance(plan, str) or not re.fullmatch(r'[A-Za-z0-9 +()-]{1,32}', plan):
        plan = None
    result = QuotaResult(label='openkodo', plan=plan)
    for label, pct, reset in [('5-hour', 'window_5h_used_pct', 'resets_5h_at'),
                              ('Weekly', 'window_7d_used_pct', 'resets_7d_at'),
                              ('Monthly', 'plan_used_pct', 'period_end')]:
        used = data.get(pct)
        if type(used) in (int, float) and 0 <= used <= 100:
            result.windows.append(QuotaWindow(label, used, _reset(data.get(reset))))
    left, total = data.get('credits_remaining_micros'), data.get('credits_included_micros')
    if type(left) is int and type(total) is int and 0 <= left <= total and total > 0:
        def money(n):
            return f'${n / 1e6:,.6f}' if 0 < n < 5000 else f'${n / 1e6:,.2f}'
        result.details.append(f'Plan credits: {money(left)} of {money(total)} left')
    count, cap = data.get('requests_5h'), data.get('requests_limit_5h')
    if type(count) is int and type(cap) is int and count >= 0 and cap > 0:
        result.details.append(f'5h requests: {count:,} / {cap:,}')
    if not result.has_data() and plan == 'Free':
        result.details.append('No usage limits reported')
    return result if result.has_data() else build_unavailable('openkodo', 'no-data')


@register('openkodo')
def fetch_openkodo_quota():
    try:
        key = _key()
        if not key:
            return build_unavailable('openkodo', 'no-credentials')
        req = Request('https://api.openkodo.ai/api/plugin/usage',
                      headers={'Authorization': 'Bearer ' + key, 'Accept': 'application/json'})
        with urlopen_no_redirect(req, timeout=8) as response:
            return parse_usage(json.loads(response.read(262144)))
    except HTTPError as exc:
        reason = 'auth-failed' if exc.code in (401, 403) else f'http-{exc.code}'
    except (ValueError, UnicodeError):
        reason = 'bad-json'
    except TimeoutError:
        reason = 'timeout'
    except Exception:
        reason = 'request-failed'
    return build_unavailable('openkodo', reason)
