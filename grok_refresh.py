"""Refresh only saved Grok OAuth accounts in the profile-local quota cache."""
from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager
from datetime import datetime, timezone

from .quota_providers import xai_oauth
from .quota_providers.base import build_unavailable

_SCHEMA = 1


def _signature(credentials):
    if not credentials:
        return None
    # Include token and label changes in invalidation, never in the metadata.
    return hashlib.sha256(json.dumps(credentials).encode()).hexdigest()


def _inventory():
    try:
        return xai_oauth._credentials()
    except ImportError:
        return []  # Standalone usage without Hermes.
    except Exception:
        return None  # Unreadable inventory is distinct from no credentials.


def snapshot(credentials, started_at):
    return {"schema": _SCHEMA, "signature": _signature(credentials), "fetched_at": started_at}


def _metadata(cache):
    meta = cache.get("grok_refresh")
    return meta if isinstance(meta, dict) else {}


def _is_fresh(cache, max_age, credentials):
    meta = _metadata(cache)
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(meta["fetched_at"])).total_seconds()
    except (KeyError, TypeError, ValueError, OverflowError):
        age = None
    return (credentials is not None and "grok" in cache["providers"]
            and meta.get("schema") == _SCHEMA and meta.get("signature") == _signature(credentials)
            and age is not None and 0 <= age < max_age)


@contextmanager
def cache_lock(path):
    """Serialize the read/merge/write step across CLI and background processes."""
    with open(str(path) + ".grok-lock", "a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_UN)


def _is_grok(key):
    return key == "grok" or key.startswith("grok:")


def _replace_grok(target, source):
    target["providers"] = {key: row for key, row in target["providers"].items() if not _is_grok(key)}
    target["providers"].update({key: row for key, row in source["providers"].items() if _is_grok(key)})
    target["grok_refresh"] = source["grok_refresh"]


def stamp(cache, meta):
    cache["grok_refresh"] = meta
    for key, row in cache["providers"].items():
        if _is_grok(key):
            row["fetched_at"] = meta["fetched_at"]


def preserve_newer(target, current, started_at):
    # Compare collection start times so a slow request can't win by finishing last.
    stamp_at = _metadata(current).get("fetched_at")
    if isinstance(stamp_at, str) and stamp_at > started_at:
        _replace_grok(target, current)
        return True
    return False


def refresh(*, max_age=None):
    """Fetch only OAuth billing and replace Grok rows without ageing other providers."""
    from .quota_cache import _cache_path, _expand_accounts, _result_to_record, _write_quota_cache, read_quota_cache

    path = _cache_path()
    # Concurrent targeted callers can share a fresh reading; full sweeps don't
    # wait on this lock while the billing requests are in flight.
    with cache_lock(path + ".refresh"):
        current = read_quota_cache()
        started_at = datetime.now(timezone.utc).isoformat()
        credentials = _inventory()
        if credentials == []:
            return current  # No OAuth: don't replace the legacy browser result.
        if max_age is not None and _is_fresh(current, max_age, credentials):
            return current
        result = (xai_oauth._fetch_accounts(credentials) if credentials is not None
                  else build_unavailable("grok", "auth-read-error"))
        candidate = {"providers": _expand_accounts("grok", _result_to_record(result))}
        stamp(candidate, snapshot(credentials, started_at))
        with cache_lock(path):
            current = read_quota_cache()
            if preserve_newer(candidate, current, started_at):
                return current
            _replace_grok(current, candidate)
            _write_quota_cache(path, current)
        return current
