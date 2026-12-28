"""Quota items, chart history and shared forecasts from the local cache (no network).

The cache is written by the existing refresh path (``quota_cache.refresh_quota_cache``); every refresh
appends one reading per provider window to ``quota_monitor.db`` (``record_from_cache``), and the snapshot /
history commands catch up from the cache too, so a refresh done by any copy of the plugin is recorded.
"""

from __future__ import annotations

import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import quota_history
from . import store, trial
from .common import hermes_home, iso_ts, num, read_json

CACHE_NAME = "quota_cache.json"


def read_cache() -> Dict[str, Any]:
    trial.require_enrollment()
    data = read_json(hermes_home() / CACHE_NAME)
    if isinstance(data, dict) and isinstance(data.get("providers"), dict):
        return data
    return {"fetched_at": None, "providers": {}}


def _windows(rec: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for w in rec.get("windows") or []:
        if not isinstance(w, dict):
            continue
        row = {"label": w.get("label") or "window", "used": num(w.get("used_percent")),
               "reset": iso_ts(w.get("reset_at"))}
        if isinstance(w.get("key"), str) and w["key"]:
            row["key"] = w["key"]
        if "forecast" in w:
            row["forecast"] = w["forecast"]
        out.append(row)
    return out


def items_from_cache(cache: Optional[Dict[str, Any]] = None, *,
                     at: Optional[float] = None) -> List[Dict[str, Any]]:
    """Normalize quota items. With `at`, attach the shared forecast to this snapshot."""
    trial.require_enrollment()
    cache = read_cache() if cache is None else cache
    if at is not None:
        quota_history.attach_forecasts(cache, datetime.fromtimestamp(at, timezone.utc))
    providers = cache.get("providers") or {}
    fetched = quota_history._parse_ts(cache.get("fetched_at"))
    items = []
    for key, record, aid, inherited in quota_history.quota_records(providers):
        base = record.get("provider") or key.split(":", 1)[0]
        raw_details = record.get("details")
        details: List[Any] = raw_details if isinstance(raw_details, list) else []
        seen_at = quota_history.observed_at(record, quota_history._parse_ts(inherited) if inherited is not None else fetched)
        # A primary account may change without the base cache key changing.
        history_key = f"{key}:{aid}" if aid and key == base else key
        items.append({
            "provider": key, "base": base, "name": record.get("label") or key,
            "account_label": record.get("account_label") or (record.get("label") if key not in providers else None),
            "plan": record.get("plan"), "windows": _windows(record),
            "details": [str(d) for d in details], "unavailable": record.get("unavailable_reason") or None,
            "stale": bool(record.get("stale")) or any("stale" in str(d).lower() for d in details),
            "fetched_at": seen_at.timestamp() if seen_at is not None else None,
            "history_provider": history_key if aid is not None else None,
        })
    return items


def readings(items: List[Dict[str, Any]]) -> List[Tuple[str, str, float, Optional[float]]]:
    out = []
    for it in items:
        key = it["history_provider"]
        if key is None or it.get("unavailable") or it.get("stale"):
            continue
        windows = [(quota_history.canonical_window_label(w), w) for w in it["windows"]]
        counts = Counter(label for label, _ in windows)
        for label, w in windows:
            if w["used"] is not None and counts[label] == 1:
                out.append((key, label, w["used"], w["reset"]))
    return out


def record_from_cache(cache: Optional[Dict[str, Any]] = None, home: Optional[Path] = None) -> int:
    """Append the cache's readings to quota_monitor.db once per cache write (keyed by ``fetched_at``).
    ``home`` is the directory the cache was written to (the history db sits next to it); default: the active
    Hermes home. Returns rows written (0 when this cache was already recorded or holds no readings)."""
    if not trial.monitor_enrolled():
        return 0  # an un-enrolled monitor records nothing, even from the refresh hook
    if home is not None and not trial.home_in_scope(Path(home)):
        raise trial.TrialError("monitor-scope-violation",
                               "Quota history is scoped to the active profile only")
    cache = read_cache() if cache is None else cache
    stamp = cache.get("fetched_at")
    if quota_history._parse_ts(stamp) is None:
        return 0
    db = Path(home) / store.DB_NAME if home is not None else None
    if store.kv_get("last_recorded_fetch", db=db) == stamp:
        return 0
    now = time.time()
    n = 0
    by_stamp = defaultdict(list)
    for item in items_from_cache(cache):
        at = item["fetched_at"]
        if at is not None and 0 <= now - at <= quota_history.MAX_SAMPLE_AGE.total_seconds():
            by_stamp[at].append(item)
    for at, items in by_stamp.items():
        n += store.append_readings(readings(items), now=at, db=db)
    store.kv_set("last_recorded_fetch", stamp, db=db)
    return n


def history(start: float, end: float) -> List[Dict[str, Any]]:
    series: Dict[Tuple[str, str], List[List[float]]] = defaultdict(list)
    for ts, prov, win, used, _reset in store.history_rows(start, end):
        if not quota_history.ambiguous_provider_key(prov):
            series[(prov, quota_history.canonical_window_label(win))].append([ts, used])
    return [{"provider": p, "window": w, "points": sorted(pts)} for (p, w), pts in series.items()]


def burn(now: Optional[float] = None, *, items: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Expose the window forecast in the monitor payload, without a second estimator."""
    trial.require_enrollment()
    if items is None:
        items = items_from_cache(at=time.time() if now is None else now)
    out = []
    for item in items:
        for window in item["windows"]:
            f = window.get("forecast")
            if f is None:
                continue
            at = item["fetched_at"]
            hours = f["hours_to_zero"]
            eta = at + hours * 3600 if hours is not None else None
            out.append({**f, "provider": item["provider"], "window": window["label"],
                        "used": window["used"], "per_hour": f["rate_percent_per_hour"],
                        "reset": window["reset"], "eta_full": eta,
                        "fills_before_reset": f["verdict"] == "exceeds"})
    return sorted(out, key=lambda b: (b["provider"], b["window"]))
