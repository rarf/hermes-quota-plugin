"""Kiro (AWS) credit quota fetcher, plugin standalone copy.

Credentials come only from the Hermes credential pool for provider ``kiro``
(what the ``kiro-provider`` plugin writes with ``hermes auth add kiro``), read
through ``hermes_cli.auth.read_credential_pool``: read-only and profile-aware.
This module opens no credential file itself. If that import or call fails, or
the pool has no rows, the result is ``no-credentials``. Rows are taken in
``priority`` order; rows without an ``access_token`` are skipped, and so are
rows with ``last_status`` ``dead`` (any casing, top level or under ``extra``):
Hermes marks those when the refresh token was rejected, and they are never
sent to ``try_refresh_matching``. ``exhausted`` rows are still used. A row may
keep its metadata at the top level or under ``extra``.

The pool token lasts about an hour. When the chosen row is expired or within
300 s of ``expires_at_ms`` the fetcher asks Hermes to renew it
(``agent.credential_pool.load_pool("kiro").try_refresh_matching(credential_id=...)``),
which serializes the refresh itself. This module never calls a Kiro refresh
endpoint, never writes any credential store, never copies the refresh token
out of a row (a refresh rotates it and would log the user out), and never
executes ``kiro-cli``. If Hermes cannot renew (or is not importable) the
result is ``token-expired``.

Region and account kinds. The row's ``region`` (top level or ``extra``) picks
the host: ``us-east-1`` -> ``codewhisperer.us-east-1.amazonaws.com``; any
other supported region -> ``q.<api_region>.amazonaws.com`` where api_region is
``eu-central-1`` for ``eu-*`` regions and ``us-east-1`` for ``us-*``/``ap-*``
regions (the mapping of ``kiro-provider``). A missing or unknown region means
``us-east-1``; it never raises. Google/GitHub (social) rows are always
``us-east-1`` and send their ``profile_arn``. Builder ID rows send no
``profileArn``. IAM Identity Center rows: ``kiro-provider`` discovers the
profile ARN at runtime and keeps it only in memory, so the pool may hold none;
the request is then sent without ``profileArn`` and no discovery call is made.
Only Google/GitHub sign-in is verified against the live service. IAM Identity
Center and Builder ID follow ``kiro-provider``'s behaviour but are untested.

Quota endpoint::

    GET https://codewhisperer.us-east-1.amazonaws.com/getUsageLimits
        ?isEmailRequired=true&origin=AI_EDITOR&resourceType=AGENTIC_REQUEST
        &profileArn=<urlencoded profile_arn>
    Authorization: Bearer <access token>
    User-Agent: aws-sdk-python/1.0 KiroIDE-<version>-hermes
    x-amz-user-agent: aws-sdk-python/1.0 KiroIDE-<version>-hermes
    -> {"subscriptionInfo": {"subscriptionTitle": "KIRO STUDENT", ...},
        "nextDateReset": 1796083200.0,
        "usageBreakdownList": [{"resourceType": "CREDIT",
                                "usageLimitWithPrecision": 1000.0,
                                "currentUsageWithPrecision": 0.04,
                                "nextDateReset": 1796083200.0, ...}]}

The User-Agent pair is required: without it (or with an outdated
``KiroIDE-<version>``) the endpoint answers 403 "The bearer token included in the
request is invalid." even for a valid token. ``<version>`` is, in order, env
``KIRO_IDE_VERSION``; ``currentRelease`` of the public metadata JSON
``https://prod.download.desktop.kiro.dev/stable/metadata-linux-x64-stable.json``
(three dot-separated numbers, cached 24 h); the pinned default. The same request
also sends ``x-amzn-codewhisperer-optout``, ``amz-sdk-invocation-id`` and
``amz-sdk-request``, like the ``kiro-provider`` plugin (which is not imported).

One ``Monthly`` window: used_percent = currentUsage / usageLimit * 100, reset
from the entry's own ``nextDateReset`` (top-level one as fallback), plan from
``subscriptionTitle`` title-cased (omitted when absent, never invented). The
response also carries an email/user block; it is never copied anywhere.

Fail-open contract: no pool rows -> ``no-credentials``; expired and not
renewable -> ``token-expired``; 401/403, or every pool row with a token dead
-> ``auth-failed`` (the dead case adds a detail line telling the user to run
``hermes auth add kiro``); other HTTP -> ``http-<code>``; transport ->
``fetch-error:*``; unparseable -> ``bad-json``; no usable credit entry ->
``no-data``. Never raises, never logs a token.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Optional

from .base import QuotaResult, QuotaWindow, build_unavailable, urlopen_no_redirect

_DEFAULT_REGION = "us-east-1"
_API_REGIONS = frozenset({"us-east-1", "eu-central-1"})
# Login region -> the region of the API that serves it (same mapping as kiro-provider).
_REGION_MAP = {
    "us-west-1": "us-east-1", "us-west-2": "us-east-1", "us-east-2": "us-east-1",
    "ap-southeast-1": "us-east-1", "ap-southeast-2": "us-east-1", "ap-northeast-1": "us-east-1",
    "ap-south-1": "us-east-1",
    "eu-west-1": "eu-central-1", "eu-west-2": "eu-central-1", "eu-west-3": "eu-central-1",
    "eu-north-1": "eu-central-1", "eu-south-1": "eu-central-1", "eu-south-2": "eu-central-1",
    "eu-central-2": "eu-central-1",
}
_MAX_BODY = 1_000_000
_PROVIDER = "kiro"
_SIGN_IN_HINT = "Kiro login expired for good: run `hermes auth add kiro` to sign in again"

_EXPIRY_MARGIN_MS = 300_000  # refresh when the pool token expires within 5 minutes
_IDE_VERSION_DEFAULT = "1.4.178"
_IDE_VERSION_URL = "https://prod.download.desktop.kiro.dev/stable/metadata-linux-x64-stable.json"
_IDE_VERSION_TTL = 86400.0
_ide_version_cache: tuple[float, str] = (0.0, "")


def _as_float(value) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _reset_iso(value) -> Optional[str]:
    """Epoch seconds (milliseconds tolerated) -> ISO UTC string."""
    ts = _as_float(value)
    if ts is None or ts <= 0:
        return None
    if ts > 1e11:
        ts /= 1000.0
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _pick_entry(breakdown) -> Optional[dict]:
    """The CREDIT entry; an entry with no resourceType is accepted only as the first one."""
    if not isinstance(breakdown, list):
        return None
    entries = [e for e in breakdown if isinstance(e, dict)]
    for entry in entries:
        if str(entry.get("resourceType") or "").upper() == "CREDIT":
            return entry
    if entries and not entries[0].get("resourceType"):
        return entries[0]
    return None


def _parse(data) -> QuotaResult:
    if not isinstance(data, dict):
        return build_unavailable(_PROVIDER, "bad-json")
    entry = _pick_entry(data.get("usageBreakdownList"))
    if entry is None:
        return build_unavailable(_PROVIDER, "no-data")
    limit = _as_float(entry.get("usageLimitWithPrecision"))
    if limit is None:
        limit = _as_float(entry.get("usageLimit"))
    used = _as_float(entry.get("currentUsageWithPrecision"))
    if used is None:
        used = _as_float(entry.get("currentUsage"))
    if limit is None or limit <= 0 or used is None or used < 0:
        return build_unavailable(_PROVIDER, "no-data")
    reset = _reset_iso(entry.get("nextDateReset")) or _reset_iso(data.get("nextDateReset"))
    info = data.get("subscriptionInfo")
    title = info.get("subscriptionTitle") if isinstance(info, dict) else None
    plan = title.strip().title() if isinstance(title, str) and title.strip() else None
    window = QuotaWindow(label="Monthly", used_percent=round(used / limit * 100.0, 4), reset_at=reset)
    return QuotaResult(label=_PROVIDER, windows=[window], plan=plan, unavailable_reason=None)


def _ide_version() -> str:
    """Kiro rejects clients older than its current release, so track it.

    Order: ``KIRO_IDE_VERSION`` env, the public release metadata (cached 24 h),
    then the pinned default. Never raises.
    """
    global _ide_version_cache
    env = os.environ.get("KIRO_IDE_VERSION", "").strip()
    if env:
        return env
    now = time.time()
    if _ide_version_cache[1] and now - _ide_version_cache[0] < _IDE_VERSION_TTL:
        return _ide_version_cache[1]
    version = _IDE_VERSION_DEFAULT
    try:
        req = urllib.request.Request(_IDE_VERSION_URL, headers={"Accept": "application/json"}, method="GET")
        with urlopen_no_redirect(req, timeout=5) as resp:
            found = str((json.loads(resp.read(_MAX_BODY)) or {}).get("currentRelease") or "")
        if re.fullmatch(r"\d+\.\d+\.\d+", found):
            version = found
    except Exception:  # noqa: BLE001 - metadata is best effort
        pass
    _ide_version_cache = (now, version)
    return version


def _pool_rows() -> list[dict]:
    try:
        from hermes_cli.auth import read_credential_pool

        return [r for r in (read_credential_pool(_PROVIDER) or []) if isinstance(r, dict)]
    except Exception:  # noqa: BLE001 - core absent or store unreadable
        return []


def _api_region(row: dict) -> str:
    """API region for the row's login region; unknown or missing -> us-east-1. Never raises."""
    region = _field(row, "region")
    region = region.strip().lower() if isinstance(region, str) else ""
    if region in _API_REGIONS:
        return region
    return _REGION_MAP.get(region, _DEFAULT_REGION)


def _host(api_region: str) -> str:
    """us-east-1 keeps its historical host; the other API regions are served by q.<region>."""
    if api_region == _DEFAULT_REGION:
        return "codewhisperer.us-east-1.amazonaws.com"
    return f"q.{api_region}.amazonaws.com"


def _field(row: dict, key: str):
    value = row.get(key)
    if value is None and isinstance(row.get("extra"), dict):
        value = row["extra"].get(key)
    return value


def _priority(row: dict) -> float:
    value = _as_float(row.get("priority"))
    return value if value is not None else float("inf")


def _has_token(row: dict) -> bool:
    token = row.get("access_token")
    return isinstance(token, str) and bool(token)


def _is_dead(row: dict) -> bool:
    """Hermes marked the row ``last_status='dead'``: its refresh token was rejected."""
    status = _field(row, "last_status")
    return isinstance(status, str) and status.strip().lower() == "dead"


def _pool_candidates(pool_rows: list[dict]) -> list[dict]:
    """Live pool rows with an access token, in priority order.

    Rows Hermes marked dead are skipped (refreshing them again only replays a
    rejected refresh token). Only what the quota call needs is kept: the refresh
    token is dropped here.
    """
    rows = sorted(pool_rows, key=_priority)  # stable: file order breaks ties
    out: list[dict] = []
    for row in rows:
        if not _has_token(row) or _is_dead(row):
            continue
        token = row["access_token"]
        arn = _field(row, "profile_arn")
        out.append({
            "id": row.get("id"),
            "access_token": token,
            "expires_at_ms": _as_float(row.get("expires_at_ms")),
            "profile_arn": arn if isinstance(arn, str) and arn else None,
            "api_region": _api_region(row),
        })
    return out


def _needs_refresh(row: dict) -> bool:
    exp = row.get("expires_at_ms")
    return exp is not None and exp <= time.time() * 1000 + _EXPIRY_MARGIN_MS


def _refresh_via_hermes(row: dict) -> Optional[dict]:
    """Ask Hermes to renew the row; the refreshed row, or None. Never raises."""
    try:
        from agent.credential_pool import load_pool

        entry = load_pool(_PROVIDER).try_refresh_matching(credential_id=row.get("id"))
        token = getattr(entry, "access_token", None)
        if not isinstance(token, str) or not token:
            return None
        refreshed = dict(row)
        refreshed["access_token"] = token
        refreshed["expires_at_ms"] = _as_float(getattr(entry, "expires_at_ms", None))
        return refreshed
    except Exception:  # noqa: BLE001 - ImportError, refresh failure, anything
        return None


def _resolve_credential() -> tuple[Optional[dict], Optional[str]]:
    """(credential, None) or (None, reason code)."""
    rows = _pool_rows()
    if not rows:
        return None, "no-credentials"
    candidates = _pool_candidates(rows)
    if not candidates:
        if any(_has_token(r) and _is_dead(r) for r in rows):
            return None, "auth-failed"  # every Kiro login is dead: sign in again
        return None, "no-credentials"
    chosen = candidates[0]
    if not _needs_refresh(chosen):
        return chosen, None
    refreshed = _refresh_via_hermes(chosen)
    if refreshed is None or _needs_refresh(refreshed):
        return None, "token-expired"
    return refreshed, None


def _headers(token: str) -> dict[str, str]:
    ua = f"aws-sdk-python/1.0 KiroIDE-{_ide_version()}-hermes"
    return {
        "Accept": "application/json",
        "Authorization": "Bearer " + token,
        "User-Agent": ua,
        "x-amz-user-agent": ua,
        "x-amzn-codewhisperer-optout": "true",
        "amz-sdk-invocation-id": str(uuid.uuid4()),
        "amz-sdk-request": "attempt=1; max=3",
    }


def fetch_kiro_quota() -> QuotaResult:
    try:
        cred, reason = _resolve_credential()
        if cred is None:
            reason = reason or "no-credentials"
            details = [_SIGN_IN_HINT] if reason == "auth-failed" else None
            return build_unavailable(_PROVIDER, reason, details)

        params = {"isEmailRequired": "true", "origin": "AI_EDITOR", "resourceType": "AGENTIC_REQUEST"}
        if cred.get("profile_arn"):
            params["profileArn"] = cred["profile_arn"]
        url = f"https://{_host(cred.get('api_region') or _DEFAULT_REGION)}/getUsageLimits?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
        req = urllib.request.Request(url, headers=_headers(cred["access_token"]), method="GET")
        try:
            with urlopen_no_redirect(req, timeout=15) as resp:
                raw = resp.read(_MAX_BODY)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                return build_unavailable(_PROVIDER, "auth-failed")
            return build_unavailable(_PROVIDER, f"http-{e.code}")
        except Exception as e:  # noqa: BLE001
            return build_unavailable(_PROVIDER, f"fetch-error:{type(e).__name__}")
        try:
            data = json.loads(raw)
        except Exception:  # noqa: BLE001
            return build_unavailable(_PROVIDER, "bad-json")
        return _parse(data)
    except Exception as e:  # noqa: BLE001 - fail-open by contract
        return build_unavailable(_PROVIDER, f"fetch-error:{type(e).__name__}")


from .registry import register as _register  # noqa: E402

_register("kiro")(fetch_kiro_quota)
