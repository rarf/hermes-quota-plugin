"""Phoenix Grove (coding plan) quota fetcher — plugin standalone copy.

GET https://api.pgsgrove.com/v1/usage with the account's plan key (Bearer).
Documented at api.pgsgrove.com/docs/usage-rates as the same numbers the
dashboard shows, as JSON. Live response (2026-12-30):

    {"object": "usage",
     "weekly_used_percent": 0, "daily_used_percent": null,
     "api_share_of_weekly_percent": 0.4,
     "weekly_resets_at": "2027-01-02T20:44:15+00:00", "daily_resets_at": null,
     "meter": {
       "percent_left": 716, "state": "full", "cooldown_seconds": 0,
       "window": {"percent_left": 100, "open": true, "hours": 5,
                  "resets_at": "2026-12-31T05:57:33+00:00", "bank_covering": false},
       "week": {"percent_left": 100, "resets_at": "...", "bank_covering": false},
       "month": {"percent_left": 88, "renews_at": "...", "bank_covering": false},
       "bank": {"days": 10, "cap_days": 10, "windows": 3.1, "cap_windows": 3.1,
                "model": "rollover", "kept_days": 0, "on_track_days": 0},
       "flash": {"percent_left": 100, "pacing": false, "next_at": null, "full_at": null},
       "walled": false, "payment_pending": false, "resume_at": null, ...,
       "summary": "Full speed. 100% of a 5-hour window is available now. ..."}}

Ring order follows the allowance hierarchy: 5-hour, Weekly, Monthly, Bank,
Flash. Each ``percent_left`` is converted to a used percentage. The Bank is a
reserve measured in days against the plan's ``cap_days`` and is drawn on only
when the 5-hour, weekly or monthly window is used up; it has no reset clock, so
its window carries no ``reset_at``. The Flash allotment refills daily
(``full_at``). ``plan`` stays unset: the endpoint reports no plan name. The
top-level ``weekly_used_percent`` is only a fallback when ``meter`` is absent.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Optional

from .api_keys import get_json, resolve_api_key
from .base import QuotaResult, QuotaWindow, build_unavailable
from .registry import register

_PROVIDER = "phoenix-grove"
_USAGE_URL = "https://api.pgsgrove.com/v1/usage"
# Cloudflare in front of api.pgsgrove.com rejects urllib's default
# ``Python-urllib`` User-Agent with 403 error 1010; identify the plugin instead.
_USER_AGENT = "hermes-quota-plugin"


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _reset(value: Any) -> Optional[str]:
    """Normalize an ISO-8601 reset timestamp to UTC."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00").replace("z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _window(label: str, entry: Any, reset_key: str) -> Optional[QuotaWindow]:
    if not isinstance(entry, dict):
        return None
    left = _number(entry.get("percent_left"))
    if left is None or not 0.0 <= left <= 100.0:
        return None
    return QuotaWindow(
        label=label,
        used_percent=round(100.0 - left, 2),
        reset_at=_reset(entry.get(reset_key)),
    )


def _bank_used(entry: dict) -> Optional[float]:
    days = _number(entry.get("days"))
    cap = _number(entry.get("cap_days"))
    if days is None or cap is None or cap <= 0 or days < 0:
        return None
    return round(max(0.0, min(100.0, 100.0 * (1.0 - days / cap))), 2)


def _format_days(value: float) -> str:
    return f"{value:g}"


def _bank_detail(bank: dict) -> Optional[str]:
    days = _number(bank.get("days"))
    cap = _number(bank.get("cap_days"))
    if days is None or cap is None or cap <= 0:
        return None
    line = f"Rollover bank: {_format_days(days)} of {_format_days(cap)} days"
    extras: list[str] = []
    kept = _number(bank.get("kept_days"))
    if kept is not None and kept > 0:
        extras.append(f"{_format_days(kept)} days kept from a higher plan")
    on_track = _number(bank.get("on_track_days"))
    if on_track is not None:
        extras.append(f"{_format_days(on_track)} days on track to roll over")
    if extras:
        line += " (" + "; ".join(extras) + ")"
    return line


def _meter_details(meter: dict) -> list[str]:
    details: list[str] = []
    if meter.get("payment_pending") is True:
        details.append("Payment pending — account may be on hold")
    if meter.get("walled") is True:
        note = "Allowance exhausted (walled)"
        limited_by = str(meter.get("limited_by") or "").strip()
        if limited_by:
            note += f" — limited by {limited_by}"
        resume_at = _reset(meter.get("resume_at"))
        if resume_at:
            note += f"; resumes {resume_at}"
        details.append(note)
    bank = meter.get("bank")
    if isinstance(bank, dict):
        line = _bank_detail(bank)
        if line:
            details.append(line)
    summary = meter.get("summary")
    if isinstance(summary, str) and summary.strip():
        details.append(" ".join(summary.split())[:300])
    return details


def parse_usage_payload(payload: Any) -> QuotaResult:
    """Map the /v1/usage response onto the five rings. Never raises."""
    if not isinstance(payload, dict):
        return build_unavailable(_PROVIDER, "parse-pending")
    meter = payload.get("meter")
    windows: list[QuotaWindow] = []
    details: list[str] = []
    if isinstance(meter, dict):
        for label, key, reset_key in (
            ("5-hour", "window", "resets_at"),
            ("Weekly", "week", "resets_at"),
            ("Monthly", "month", "renews_at"),
        ):
            window = _window(label, meter.get(key), reset_key)
            if window is not None:
                windows.append(window)
        bank = meter.get("bank")
        if isinstance(bank, dict):
            used = _bank_used(bank)
            if used is not None:
                windows.append(QuotaWindow(label="Bank", used_percent=used))
        flash = _window("Flash", meter.get("flash"), "full_at")
        if flash is not None:
            windows.append(flash)
        details = _meter_details(meter)
    else:
        weekly_used = _number(payload.get("weekly_used_percent"))
        if weekly_used is not None and 0.0 <= weekly_used <= 100.0:
            windows.append(
                QuotaWindow(
                    label="Weekly",
                    used_percent=round(weekly_used, 2),
                    reset_at=_reset(payload.get("weekly_resets_at")),
                )
            )
    if not windows:
        return build_unavailable(_PROVIDER, "parse-pending")
    return QuotaResult(label=_PROVIDER, windows=windows, details=details)


@register(_PROVIDER)
def fetch_phoenix_grove_quota() -> QuotaResult:
    try:
        secret = resolve_api_key(_PROVIDER)
    except (ImportError, RuntimeError):
        return build_unavailable(_PROVIDER, "no-credentials")
    except Exception:  # noqa: BLE001 - unexpected resolver failure
        return build_unavailable(_PROVIDER, "fetch-error")
    if not secret:
        return build_unavailable(_PROVIDER, "no-credentials")
    try:
        payload, error = get_json(_USAGE_URL, secret, user_agent=_USER_AGENT)
        if error:
            return build_unavailable(_PROVIDER, error)
        return parse_usage_payload(payload)
    except Exception:  # noqa: BLE001 - fail-open contract
        return build_unavailable(_PROVIDER, "fetch-error")
