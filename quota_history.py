"""Profile-local quota observations and the shared pace-to-reset forecast."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import tempfile
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

if __package__:
    from .quota_providers.base import GENERATED_ACCOUNT_ID_PREFIX, advisory_file_lock
    from .quota_providers.registry import requires_account_id
else:
    from quota_providers.base import GENERATED_ACCOUNT_ID_PREFIX, advisory_file_lock
    from quota_providers.registry import requires_account_id

logger = logging.getLogger(__name__)

HISTORY_FILENAME = "quota_history.jsonl"
LEGACY_HISTORY_FILENAME = "quota_history.json"
MAX_AGE = timedelta(days=30)
MAX_ENTRIES = 20_000
COMPACT_WATERMARK = 25_000
# Two readings five minutes apart prove only that the clock works; the rate
# they imply is dominated by scheduling noise (a burst of sweeps can look like a
# 10%/hour burn). Half an hour is the shortest span worth calling a trend.
MIN_SPAN = timedelta(minutes=30)
MAX_SAMPLE_AGE = timedelta(minutes=30)
SHORT_LOOKBACK = timedelta(hours=3)
RESET_TOLERANCE = timedelta(minutes=2)
JITTER_TOLERANCE_PP = 2.0
LONG_WINDOW_HOURS = 36
LONG_EPOCH_HOURS = 48
# Gateway, Desktop and cron sweeps share one file; a sweep that cannot get the
# lock in time skips its append rather than overwrite another's.
LOCK_TIMEOUT_S = 2.0

_COUNTER_SUFFIX = re.compile(r"\s*·\s*\d+(?:\.\d+)?\s*/\s*\d+(?:\.\d+)?\s+left$", re.IGNORECASE)
_ACCOUNT_COLLISION_SUFFIX = re.compile(r"#[0-9]+$")
_LOCK = threading.Lock()


def _history_path() -> str:
    from hermes_constants import get_hermes_home

    return os.path.join(str(get_hermes_home()), HISTORY_FILENAME)


def _parse_ts(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


_MEMO: dict[str, tuple[tuple[Any, ...], list[dict[str, Any]]]] = {}


def _legacy_history_path(path: str) -> Optional[str]:
    if os.path.basename(path) == HISTORY_FILENAME:
        return os.path.join(os.path.dirname(path), LEGACY_HISTORY_FILENAME)
    return None


def _parse_history_file(path: str) -> tuple[list[dict[str, Any]], bool]:
    """Read JSONL readings (or legacy JSON {readings: [...]}) fail-open."""
    with open(path, "r", encoding="utf-8") as fh:
        raw = fh.read()
    rows: list[dict[str, Any]] = []
    is_legacy = False
    bad_lines = False
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            bad_lines = True
            continue
        if isinstance(item, dict):
            if isinstance(item.get("readings"), list) and "ts" not in item:
                rows.extend(r for r in item["readings"] if isinstance(r, dict))
                is_legacy = True
            else:
                rows.append(item)
    if not rows and bad_lines:
        try:
            data = json.loads(raw)
        except ValueError:
            return [], False
        if isinstance(data, dict) and isinstance(data.get("readings"), list):
            return [r for r in data["readings"] if isinstance(r, dict)], True
    return rows, is_legacy


def _resolve_readable_history(path: str) -> tuple[Optional[str], Optional[tuple[Any, ...]]]:
    for candidate in (path, _legacy_history_path(path)):
        if not candidate:
            continue
        try:
            st = os.stat(candidate)
            return candidate, (candidate, st.st_mtime_ns, st.st_size)
        except OSError:
            continue
    return None, None


def load_history() -> list[dict[str, Any]]:
    """Read the stored readings; unreadable history is empty, never an error.

    Memoized on (path, mtime_ns, size) so the footer's frequent reads never
    re-parse the file, while a fresh sweep's append is picked up immediately.
    Falls back read-only to legacy quota_history.json until the next write.
    """
    path = _history_path()
    target, key = _resolve_readable_history(path)
    if target is None or key is None:
        return []
    cached = _MEMO.get(path)
    if cached is not None and cached[0] == key:
        return cached[1]
    try:
        result, _is_legacy = _parse_history_file(target)
    except (FileNotFoundError, ValueError, UnicodeError, OSError):
        return []
    _MEMO[path] = (key, result)
    return result


def _ambiguous_account(value):
    if not isinstance(value, str):
        return False
    value = value.strip()
    return value.startswith(GENERATED_ACCOUNT_ID_PREFIX) or bool(_ACCOUNT_COLLISION_SUFFIX.search(value))


def _account_id(record):
    value = record.get("account_id") or record.get("id")
    return value.strip() if isinstance(value, str) and value.strip() and not _ambiguous_account(value) else None


def ambiguous_provider_key(key: str) -> bool:
    return _ambiguous_account(key.split(":", 1)[-1])


def quota_records(providers):
    """Yield (display/monitor key, record, stable identity, inherited cache stamp).

    Never use a nested account's order or display name to key a forecast.
    Ambiguous accounts can still be displayed, but cannot supply history.
    """
    for key, record in (providers or {}).items():
        if not isinstance(record, dict):
            continue
        key = str(key)
        account_id = _account_id(record)
        ambiguous = ambiguous_provider_key(key) or _ambiguous_account(record.get("account_id") or record.get("id"))
        needs_account_id = bool(record.get("require_account_id")) or requires_account_id(key)
        if ambiguous:
            account_id = None
        elif account_id is None and not needs_account_id:
            account_id = ""  # Existing provider/sibling key is the identity.
        stamp = record.get("fetched_at")
        yield key, record, account_id, None
        nested = [r for r in record.get("accounts") or [] if isinstance(r, dict)]
        counts = Counter(map(_account_id, nested))
        for i, account in enumerate(nested):
            aid = _account_id(account)
            if ambiguous or not aid or counts[aid] != 1 or f"{key}:{aid}" in providers:
                aid = None
            yield f"{key}:{aid or f'account{i + 1}'}", account, aid, stamp


def observed_at(record, fallback):
    """Use the observation's own time, not the timestamp of a later sweep."""
    if record.get("unavailable_reason") or record.get("stale"):
        return None
    stamp = record.get("observed_at")
    if stamp is not None:
        return _parse_ts(stamp)
    stamp = record.get("fetched_at")
    return _parse_ts(stamp) if stamp is not None else fallback


def _used(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 100:
        return float(value)
    return None


def _windows(record):
    windows = record.get("windows")
    return [w for w in windows if isinstance(w, dict)] if isinstance(windows, list) else []


def _label(window):
    return str(window.get("label") or "window")


def canonical_window_label(label_or_window):
    """Return the stable series key without changing the displayed label."""
    if isinstance(label_or_window, dict):
        key = label_or_window.get("key")
        if isinstance(key, str) and key:
            return key
        label_or_window = _label(label_or_window)
    return _COUNTER_SUFFIX.sub("", str(label_or_window or "window"))


def _series_key(row):
    provider, account, label = row.get("provider"), row.get("account_id", ""), row.get("label")
    if all(isinstance(part, str) for part in (provider, account, label)):
        return (provider, account, canonical_window_label(row))
    return None


def record_readings(providers: dict[str, Any], fetched_at: Optional[str] = None) -> int:
    """Append fresh observations once, even when several sweeps reuse them."""
    now = datetime.now(timezone.utc)
    stamp = _parse_ts(fetched_at) if fetched_at is not None else now
    pending = []
    for key, record, aid, inherited in quota_records(providers):
        seen_at = observed_at(record, _parse_ts(inherited) if inherited is not None else stamp)
        if aid is None or seen_at is None or not timedelta(0) <= now - seen_at <= MAX_SAMPLE_AGE:
            continue
        windows = _windows(record)
        counts = Counter(map(canonical_window_label, windows))
        for window in windows:
            used = _used(window.get("used_percent"))
            reset = _parse_ts(window.get("reset_at"))
            if (counts[canonical_window_label(window)] != 1 or used is None
                    or (reset is not None and seen_at >= reset)):
                continue
            row = {"ts": _iso(seen_at), "provider": key, "account_id": aid,
                   "label": _label(window), "used_percent": used,
                   "reset_at": _iso(reset) if reset is not None else None}
            if isinstance(window.get("key"), str) and window["key"]:
                row["key"] = window["key"]
            pending.append(row)
    if not pending:
        return 0

    def reading_key(row):
        return (_series_key(row), _parse_ts(row.get("ts")), _parse_ts(row.get("reset_at")),
                _used(row.get("used_percent")))

    path = _history_path()
    legacy_path = _legacy_history_path(path)
    try:
        with _LOCK, advisory_file_lock(path + ".lock", time.monotonic() + LOCK_TIMEOUT_S) as acquired:
            if acquired is False:
                logger.debug("quota_history ▸ lock busy, skipping append")
                return 0
            migrated_from_legacy = False
            is_legacy = False
            raw_rows: list[dict[str, Any]] = []
            if os.path.exists(path):
                try:
                    raw_rows, is_legacy = _parse_history_file(path)
                except (OSError, UnicodeError):
                    raw_rows = []
            elif legacy_path and os.path.exists(legacy_path):
                migrated_from_legacy = True
                try:
                    raw_rows, _ = _parse_history_file(legacy_path)
                except (OSError, UnicodeError):
                    raw_rows = []
            valid_rows = [
                r for r in raw_rows
                if (ts := _parse_ts(r.get("ts"))) and timedelta(0) <= now - ts <= MAX_AGE
            ]
            seen = {reading_key(row) for row in valid_rows}
            added = []
            for row in pending:
                rk = reading_key(row)
                if rk not in seen:
                    seen.add(rk)
                    added.append(row)
            if not added:
                return 0
            if migrated_from_legacy or is_legacy or len(raw_rows) + len(added) > COMPACT_WATERMARK:
                compacted = sorted(
                    valid_rows + added, key=lambda row: _parse_ts(row["ts"]) or now
                )[-MAX_ENTRIES:]
                fd, tmp = tempfile.mkstemp(prefix=".quota-history-", dir=os.path.dirname(path) or ".")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        for row in compacted:
                            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
                    os.replace(tmp, path)
                finally:
                    if os.path.exists(tmp):
                        os.unlink(tmp)
                if migrated_from_legacy and legacy_path:
                    try:
                        os.unlink(legacy_path)
                    except OSError:
                        pass
            else:
                with open(path, "a", encoding="utf-8") as fh:
                    for row in added:
                        fh.write(json.dumps(row, separators=(",", ":")) + "\n")
            _MEMO.pop(path, None)
    except OSError:
        logger.debug("quota_history ▸ write failed", exc_info=True)
        return 0
    return len(added)


def _long_window(window, reset, now, earliest_epoch_ts=None):
    seconds = window.get("window_seconds")
    if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and 0 < seconds < math.inf:
        return seconds > LONG_WINDOW_HOURS * 3600
    label = _COUNTER_SUFFIX.sub("", _label(window)).lower().split(" · ")[-1]
    if re.search(r"\b(week(?:ly)?|month(?:ly)?|cycle)\b", label):
        return True
    if label in {"today", "daily", "session", "current session", "rolling", "2h", "5h"}:
        return False
    return ((earliest_epoch_ts is not None and (reset - earliest_epoch_ts) > timedelta(hours=LONG_EPOCH_HOURS))
            or (reset - now) > timedelta(hours=LONG_WINDOW_HOURS))


def forecast_window(window: dict[str, Any], history: list[dict[str, Any]],
                    provider_id: str, now: datetime, *, account_id: Optional[str] = "",
                    observation: Optional[datetime] = None) -> Optional[dict[str, Any]]:
    """One secant and one projection, both anchored to the last actual reading."""
    used = _used(window.get("used_percent"))
    reset = _parse_ts(window.get("reset_at"))
    if (used is None or reset is None or reset <= now or account_id is None
            or (requires_account_id(provider_id) and not account_id)
            or ambiguous_provider_key(provider_id) or _ambiguous_account(account_id)):
        return None
    key = (provider_id, account_id, canonical_window_label(window))
    # Collapse identical observations, but keep conflicts at the same timestamp.
    by_ts = defaultdict(set)
    for row in history:
        if _series_key(row) == key:
            ts = _parse_ts(row.get("ts"))
            if ts is not None and ts <= now:
                by_ts[ts].add((_parse_ts(row.get("reset_at")), _used(row.get("used_percent"))))
    if not by_ts:
        return None

    def epoch_value(ts):
        entries = by_ts[ts]
        if len(entries) == 1:
            row_reset, value = next(iter(entries))
            # Always compare with the current reset: nearby steps can still drift
            # far enough in total to belong to a different or unstarted window.
            if (row_reset is not None and abs(row_reset - reset) <= RESET_TOLERANCE
                    and ts < min(reset, row_reset)):
                return value
        return None

    latest = max(by_ts)
    if (now - latest > MAX_SAMPLE_AGE or (observation is not None and latest != observation)
            or epoch_value(latest) != used):
        return None
    epoch = []
    for ts in sorted(by_ts, reverse=True):
        value = epoch_value(ts)
        if value is None:
            break
        epoch.append((ts, value))
    daily = _long_window(window, reset, now, epoch[-1][0])
    # Compare older readings to the lowest more recent value, not just its
    # neighbor. This retains small dips but cuts at a genuine post-drop trough.
    oldest, old_used = latest, used
    min_seen = used
    count = 0
    for ts, value in epoch:
        if value - min_seen > JITTER_TOLERANCE_PP or (not daily and latest - ts > SHORT_LOOKBACK):
            break
        min_seen = min(min_seen, value)
        oldest, old_used = ts, value
        count += 1
    span = latest - oldest
    if span < MIN_SPAN:
        return None
    hours = span.total_seconds() / 3600
    rate = max(0.0, (used - old_used) / hours)
    hours_left = (reset - latest).total_seconds() / 3600
    remaining = 100 - used
    projected = remaining - rate * hours_left
    # Avoid classifying a mathematical boundary differently due to float noise.
    for boundary in (0, 10):
        if math.isclose(projected, boundary, abs_tol=1e-10, rel_tol=0):
            projected = boundary
            break
    verdict = "exceeds" if projected <= 0 else "tight" if projected <= 10 else "fits"
    return {
        "projected_remaining": max(0, min(100, projected)),
        "remaining_percent": remaining,
        "rate_percent_per_hour": rate,
        "safe_rate_per_hour": remaining / hours_left,
        "hours_to_zero": remaining / rate if verdict == "exceeds" and rate > 0 else None,
        "verdict": verdict,
        "pace_unit": "day" if daily else "hour",
        "sample_count": count,
        "span_hours": hours,
        "observed_at": _iso(latest),
    }


def attach_forecasts(cache: dict[str, Any], now: Optional[datetime] = None) -> dict[str, Any]:
    """Annotate the current cache snapshot from the same history on every surface."""
    moment = now or datetime.now(timezone.utc)
    stamp = _parse_ts(cache.get("fetched_at"))
    series = defaultdict(list)
    for row in load_history()[-MAX_ENTRIES:]:
        ts = _parse_ts(row.get("ts"))
        if ts is not None and timedelta(0) <= moment - ts <= MAX_AGE:
            series[_series_key(row)].append(row)
    for key, record, aid, inherited in quota_records(cache.get("providers")):
        seen_at = observed_at(record, _parse_ts(inherited) if inherited is not None else stamp)
        windows = _windows(record)
        counts = Counter(map(canonical_window_label, windows))
        for window in windows:
            window.pop("forecast", None)
            window_key = canonical_window_label(window)
            if (aid is None or seen_at is None or not timedelta(0) <= moment - seen_at <= MAX_SAMPLE_AGE
                    or counts[window_key] != 1):
                continue
            forecast = forecast_window(window, series.get((key, aid, window_key), []), key, moment,
                                       account_id=aid, observation=seen_at)
            if forecast is not None:
                window["forecast"] = forecast
    return cache
