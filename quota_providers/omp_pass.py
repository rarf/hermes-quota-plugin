"""OMP Pass (Stencil Cloud) quota fetcher — plugin standalone copy.

Endpoint: ``GET https://cloud.stencil.so/v1/usage``.

Authentication and headers:
- ``Authorization: Bearer <STENCIL_API_KEY>``: resolve the key with
  ``resolve_api_key("omp_pass")`` (Hermes declared provider
  ``providers.omp_pass``, key_env ``STENCIL_API_KEY``).
- ``Accept: application/json``.
- ``User-Agent: hermes-quota-plugin/3.1.0`` is REQUIRED.  Python urllib's
  default User-Agent is rejected by Cloudflare with HTTP 403 (error 1010,
  ``browser_signature_banned``), so this fetcher always sends that explicit
  value.

Documented response shape (HTTP 200)::

    {
      "workspaceId": "ws-...",
      "plan": {
        "status": "active", "tier": "t2", "name": "Pro",
        "interval": "month", "periodEnd": 1800985509, "exempt": false
      },
      "windows": {
        "rolling5h": {
          "usedFraction": 0.0019, "resetsAt": 1798325506, "state": "ok"
        },
        "weekly7d": {
          "usedFraction": 0.0007, "resetsAt": 1798912306, "state": "ok"
        }
      },
      "resets": {"available": 0, "redeemable": 0, "credits": []},
      "generatedAt": 1798310631976,
      "pollAfter": 15
    }

``windows.rolling5h`` maps to the ``5h`` window and ``windows.weekly7d`` to
``Weekly``.  ``usedFraction`` is a 0..1 fraction converted to a used percent
without rounding or clamping; ``resetsAt`` is unix seconds converted to
ISO-8601 UTC.  ``plan.name`` is reported only when present and
``plan.periodEnd`` (unix seconds) adds ``Renews: <iso UTC>``.  When ``resets``
is present, ``available`` and ``redeemable`` are surfaced as
``Banked resets: N available[, M redeemable now]`` and the earliest valid
credit ``expiresAt`` (unix seconds) as
``Earliest banked reset expires: <iso UTC>``.  ``workspaceId``, tokens, emails
and ``resets.credits`` ids/``clears`` are never included in display output.
An HTTP 401 is mapped by ``get_json`` to ``auth-failed``.
"""
from __future__ import annotations

from datetime import datetime, timezone
import math

from .api_keys import get_json, resolve_api_key
from .base import QuotaResult, QuotaWindow, build_unavailable
from .registry import register

_URL = "https://cloud.stencil.so/v1/usage"
_USER_AGENT = "hermes-quota-plugin/3.1.0"
_WINDOW_LABELS = (
    ("rolling5h", "5h"),
    ("weekly7d", "Weekly"),
)


def _finite_number(value):
    """Return a finite float for int/float input (never bool), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _nonnegative_int(value):
    """Return a non-negative int (never bool), else None."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _positive_unix_iso(value):
    """Convert a finite positive unix-seconds number to ISO-8601 UTC."""
    seconds = _finite_number(value)
    if seconds is None or seconds <= 0:
        return None
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _parse_window(label, window):
    """Parse one window dict -> (QuotaWindow, optional detail) or None."""
    if not isinstance(window, dict):
        return None
    used_fraction = _finite_number(window.get("usedFraction"))
    if used_fraction is None or used_fraction < 0.0 or used_fraction > 1.0:
        return None
    resets_at = _finite_number(window.get("resetsAt"))
    if resets_at is None:
        return None
    try:
        reset_iso = datetime.fromtimestamp(resets_at, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None
    detail = None
    state = window.get("state")
    if isinstance(state, str):
        stripped = state.strip()
        if stripped and stripped != "ok":
            detail = f"{label} state: {state}"
    return QuotaWindow(
        label=label,
        used_percent=used_fraction * 100.0,
        reset_at=reset_iso,
    ), detail


def _parse_payload(payload) -> QuotaResult:
    if not isinstance(payload, dict):
        return build_unavailable("omp_pass", "parse-pending")
    windows_obj = payload.get("windows")
    if not isinstance(windows_obj, dict):
        return build_unavailable("omp_pass", "parse-pending")
    windows = []
    details = []
    for key, label in _WINDOW_LABELS:
        raw_window = windows_obj.get(key)
        if not isinstance(raw_window, dict):
            return build_unavailable("omp_pass", "parse-pending")
        parsed = _parse_window(label, raw_window)
        if parsed is None:
            return build_unavailable("omp_pass", "parse-pending")
        window, detail = parsed
        windows.append(window)
        if detail:
            details.append(detail)

    plan_name = None
    plan = payload.get("plan")
    if isinstance(plan, dict):
        name = plan.get("name")
        if isinstance(name, str) and name.strip():
            plan_name = name
        status = plan.get("status")
        if isinstance(status, str):
            stripped_status = status.strip()
            if stripped_status and stripped_status != "active":
                details.append(f"Plan status: {status}")
        renewal_iso = _positive_unix_iso(plan.get("periodEnd"))
        if renewal_iso is not None:
            details.append(f"Renews: {renewal_iso}")

    resets = payload.get("resets")
    if isinstance(resets, dict):
        available = _nonnegative_int(resets.get("available"))
        redeemable = _nonnegative_int(resets.get("redeemable"))
        if available is not None:
            detail = f"Banked resets: {available} available"
            if redeemable is not None:
                detail += f", {redeemable} redeemable now"
            details.append(detail)
        credits = resets.get("credits")
        if isinstance(credits, list):
            expiry_seconds = []
            for credit in credits:
                if not isinstance(credit, dict):
                    continue
                seconds = _finite_number(credit.get("expiresAt"))
                if seconds is not None and seconds > 0:
                    expiry_seconds.append(seconds)
            if expiry_seconds:
                earliest = _positive_unix_iso(min(expiry_seconds))
                if earliest is not None:
                    details.append(
                        f"Earliest banked reset expires: {earliest}"
                    )

    return QuotaResult(
        label="omp_pass",
        windows=windows,
        plan=plan_name,
        details=details,
    )


@register("omp_pass")
def fetch_omp_pass_quota() -> QuotaResult:
    try:
        try:
            secret = resolve_api_key("omp_pass")
        except (ImportError, RuntimeError):
            return build_unavailable("omp_pass", "no-credentials")
        except Exception:  # noqa: BLE001 - unexpected resolver failure
            return build_unavailable("omp_pass", "fetch-error")
        if not secret:
            return build_unavailable("omp_pass", "no-credentials")
        payload, error = get_json(_URL, secret, user_agent=_USER_AGENT)
        if error:
            return build_unavailable("omp_pass", error)
        return _parse_payload(payload)
    except Exception:  # noqa: BLE001 - fail-open by contract
        return build_unavailable("omp_pass", "fetch-error")
