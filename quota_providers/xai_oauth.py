"""Grok subscription billing via Hermes xai-oauth (no browser or token rotation)."""
from __future__ import annotations

import hashlib
import json
import math
import queue
import re
import threading
import unicodedata
import urllib.error
import urllib.request
from contextvars import copy_context
from datetime import datetime, timezone
from decimal import Decimal, DecimalException
from typing import Optional

from .base import Deadline, QuotaAccount, QuotaResult, QuotaWindow, build_unavailable, urlopen_no_redirect
from .codex import _claims, _read_store

# Deliberately pinned: never send OAuth to a configured inference URL or follow redirects.
_BILLING_URL = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
_BILLING_MAX_BYTES = 256 * 1024
_FETCH_BUDGET_S = 15


def _timestamp(value: object) -> Optional[str]:
    if not isinstance(value, str):
        return None
    # Python 3.9 expects three or six fractional digits and a numeric offset.
    value = re.sub(r"\.(\d+)(?=Z$|[+-]\d{2}:\d{2}$)",
                   lambda m: "." + m[1][:6].ljust(6, "0"), value)
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).isoformat() if dt.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _parse_billing(data: object) -> QuotaResult:
    invalid = build_unavailable("grok", "invalid-billing-response")
    cfg = data.get("config") if isinstance(data, dict) else None
    if not isinstance(cfg, dict):
        return invalid
    period = cfg.get("currentPeriod")
    label = None
    reset = None
    if isinstance(period, dict):
        kind = period.get("type")
        if isinstance(kind, str):
            label = {"USAGE_PERIOD_TYPE_WEEKLY": "Weekly Limit",
                     "USAGE_PERIOD_TYPE_MONTHLY": "Monthly Limit"}.get(kind)
        reset = _timestamp(period.get("end"))
    elif "monthlyLimit" in cfg and "used" in cfg:
        label = "Monthly Limit"
        reset = _timestamp(cfg.get("billingPeriodEnd"))
    if label is None:
        return invalid
    used = cfg.get("creditUsagePercent")
    if "creditUsagePercent" in cfg:
        if isinstance(used, bool) or not isinstance(used, (int, float)) or not 0 <= used <= 100:
            return invalid
        used = float(used)
    elif label == "Monthly Limit" and "monthlyLimit" in cfg and "used" in cfg:
        try:
            numerator = cfg["used"]["val"]
            denominator = cfg["monthlyLimit"]["val"]
            if isinstance(numerator, bool) or isinstance(denominator, bool):
                return invalid
            numerator, denominator = Decimal(str(numerator)), Decimal(str(denominator))
            if not numerator.is_finite() or not denominator.is_finite() or numerator < 0 or denominator <= 0 or numerator > denominator:
                return invalid
            used = float(numerator / denominator * 100)
        except (KeyError, TypeError, DecimalException, ValueError):
            return invalid
    # Absence is not an explicit percentage. Keep the real reset window visible,
    # but never infer 0% from a missing field or from a prepaid balance.
    if used is None and reset is None:
        return invalid
    return QuotaResult(label="grok", windows=[QuotaWindow(label, used, reset)])


def _finite_number(value, default):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return default if isinstance(value, float) and not math.isfinite(value) else value


def _saved_rows():
    """Snapshot canonical local/root stores, never load/select a runtime pool.

    Unlike inference selection, quota inventory includes BOTH pool entries and
    the singleton. Core's singleton resolver hides independent pool accounts;
    core's nominal store readers may create corruption backups. Read JSON only.
    Other profiles and third-party credential stores are deliberately excluded.
    """
    from hermes_constants import get_hermes_home, get_default_hermes_root

    rows = []
    for home in dict.fromkeys((get_hermes_home(), get_default_hermes_root())):
        store = _read_store(home / "auth.json")
        pool = store.get("credential_pool", {})
        entries = pool.get("xai-oauth", []) if isinstance(pool, dict) else []
        if isinstance(entries, list):
            rows.extend(sorted((row for row in entries if isinstance(row, dict)),
                               key=lambda row: _finite_number(row.get("priority"), math.inf)))
        providers = store.get("providers", {})
        state = providers.get("xai-oauth", {}) if isinstance(providers, dict) else {}
        tokens = state.get("tokens") if isinstance(state, dict) else None
        if isinstance(tokens, dict):
            rows.append(tokens)
    return rows


def _email(value):
    """Accept explicit email fields only, never derive an address from an ID/label."""

    if not isinstance(value, str) or len(value) > 254:
        return ""
    value = value.strip()
    if (re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value)
            and not any(unicodedata.category(c).startswith("C") for c in value)):
        return value
    return ""


def _saved_email(row, claims):
    # The ID token must belong to this access-token subject, not another grant.
    identity = _claims(row.get("id_token", ""))
    if not all(isinstance(claims.get(k), str) and claims[k] and identity.get(k) == claims[k]
               for k in ("sub", "iss")):
        identity = {}
    metadata = row.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    return next((email for source in (claims, identity, row, metadata)
                 for key in ("email", "account_email") if (email := _email(source.get(key)))), "")


def _credentials():
    """Private JWT identity hints dedupe aliases; never expose claims or tokens.

    Claims are grouping hints, not authentication proof. Keep distinct billing
    principals/teams separate; opaque tokens collapse only exact duplicates.
    First saved priority owns ordering; freshest access token owns billing GET.
    """
    unique = {}
    emails = {}
    for row in _saved_rows():
        token = row.get("access_token")
        if not isinstance(token, str) or not token.strip():
            continue
        token = token.strip()
        claims = _claims(token)
        subject, issuer = claims.get("sub"), claims.get("iss")
        if isinstance(subject, str) and subject and isinstance(issuer, str) and issuer:
            identity = ("jwt", issuer, subject, claims.get("principal_type"),
                        claims.get("principal_id"), claims.get("team_id"))
        else:
            identity = ("opaque", token)
        # JSON normalization also avoids unhashable malformed local claims.
        key = json.dumps(identity, sort_keys=True)
        email = _saved_email(row, claims)
        if email and key not in emails:
            emails[key] = email
        expiry = _finite_number(claims.get("exp"), float("-inf"))
        if key not in unique or expiry > unique[key][2]:
            unique[key] = ("oauth-" + hashlib.sha256(key.encode()).hexdigest()[:16], token, expiry)
    return [(account_id, token, emails.get(key, ""))
            for key, (account_id, token, _) in unique.items()]


def _fetch_token(token, deadline):
    timeout = deadline.remaining()
    if timeout <= 0:
        return build_unavailable("grok", "timeout")
    req = urllib.request.Request(_BILLING_URL, headers={"Authorization": "Bearer " + token, "Accept": "application/json"}, method="GET")
    try:
        with urlopen_no_redirect(req, timeout=timeout) as resp:
            raw = resp.read(_BILLING_MAX_BYTES + 1)
        if len(raw) > _BILLING_MAX_BYTES:
            return build_unavailable("grok", "invalid-billing-response")
        return _parse_billing(json.loads(raw))
    except urllib.error.HTTPError as exc:
        return build_unavailable("grok", {401: "auth-failed", 403: "access-denied", 429: "rate-limited"}.get(exc.code, f"http-{exc.code}"))
    except (ValueError, RecursionError):
        return build_unavailable("grok", "invalid-billing-response")
    except Exception as exc:
        return build_unavailable("grok", f"fetch-error:{type(exc).__name__}")


def fetch_xai_oauth_quota() -> Optional[QuotaResult]:
    """Independent account rows, one shared 15s budget, zero credential mutation.

    The first saved pool account occupies the existing `grok` row, NOT the
    resolver-selected singleton. Other accounts use the established sibling-row
    contract. Percentages are never combined and failed/unknown accounts remain
    visible. None alone retains the legacy browser opt-in path.
    """
    deadline = Deadline(_FETCH_BUDGET_S)
    try:
        credentials = _credentials()
    except ImportError:
        return None  # standalone/older runtime without canonical home helpers
    except Exception:
        return build_unavailable("grok", "auth-read-error")
    return _fetch_accounts(credentials, deadline) if credentials else None


def _fetch_accounts(credentials, deadline=None):
    if deadline is None:
        deadline = Deadline(_FETCH_BUDGET_S)
    completed = queue.Queue()

    def worker(index, token):
        try:
            result = _fetch_token(token, deadline)
        except Exception:
            result = build_unavailable("grok", "fetch-error")
        completed.put((index, result))

    for index, (_, token, _) in enumerate(credentials):
        if deadline.expired():
            break
        threading.Thread(target=copy_context().run, args=(worker, index, token), daemon=True).start()
    results = {}
    while len(results) < len(credentials):
        try:
            index, result = completed.get(timeout=deadline.remaining())
        except queue.Empty:
            break
        results[index] = result
    primary = results.setdefault(0, build_unavailable("grok", "timeout"))
    for index, (account_id, _, email) in enumerate(credentials):
        result = results.get(index, build_unavailable("grok", "timeout"))
        label = email or f"Account {index + 1}"
        if index == 0:
            primary.account_label = label
            primary.account_id = account_id
        else:
            primary.accounts.append(QuotaAccount(
                id=account_id, label=label, windows=result.windows, plan=result.plan,
                unavailable_reason=result.unavailable_reason, details=result.details,
            ))
    return primary
