"""Desktop snapshot projection for the Hermes cli.exec output limit.

Only the CLI snapshot uses this projection; the Python API keeps the full
collector payload. cli.exec slices joined stdout/stderr at 48,000 characters; leave
room for diagnostics and include the printed newline in a UTF-8 byte budget.
"""

import json
from typing import Any, Dict

from .common import MONITOR_VERSION

SNAPSHOT_MAX_BYTES = 42_000


def _pick(row, keys):
    return {k: row[k] for k in keys.split() if row.get(k) is not None}


def _rows(rows, project):
    return [project(row) for row in rows or [] if isinstance(row, dict)]


def _target(row):
    # The widget navigates using the enclosing row's session/profile, or
    # copies command. In particular open.title duplicates every card title.
    return _pick(row, "kind command")


def _with_open(row, keys):
    result = _pick(row, keys)
    if row.get("open"):
        result["open"] = _target(row["open"])
    return result


def _live(data):
    out = _pick(data, "now counts cost_60m last_1m last_60m burn")
    out["running"] = _rows(data.get("running"), lambda r: _with_open(r,
        "id profile kind source_name account model title status state last subagent parent "
        "activity long_tool_call context_percent context_tokens context_max context_estimated tokens cost"))
    out["attention"] = _rows(data.get("attention"), lambda r: _pick(r,
        "kind session_id id profile source title detail last since"))
    out["activity"] = _rows(data.get("activity"), lambda r: {
        k: r[k] for k in ("assistant", "tool", "user") if r.get(k)
    })
    out["tokens"] = _rows(data.get("tokens"), lambda r: {"t": r["t"], "by": {
        k: n for k, v in (r.get("by") or {}).items() if (n := (v.get("tokens") if isinstance(v, dict) else v))
    }})
    return out


def _health(data):
    def account(row):
        out = _pick(row, "provider unavailable unavailable_code")
        if row.get("credentials"):
            out["credentials"] = _rows(row["credentials"], lambda r: _pick(r,
               "label account_key status locked exhausted_until"))
        return out

    def model(row):
        out = _pick(row, "model provider status calls_24h errors_24h error_rate cooldown_until recovered")
        if row.get("last_error") and row["last_error"].get("summary"):
            out["last_error"] = _pick(row["last_error"], "summary")
        return out

    models = _rows(data.get("models"), model)
    model_counts: Dict[str, int] = {}
    for row in models:
        status = row.get("status", "idle")
        model_counts[status] = model_counts.get(status, 0) + 1
    return {**_pick(data, "now account_metadata chains speed"),
            "accounts": _rows(data.get("accounts"), account),
            "models": models, "model_counts": model_counts}


def _kanban(data):
    def board(row):
        out = _pick(row, "board error counts blocked_by_kind truncated")
        if not out.get("error"):
            out["cards"] = _rows(row.get("cards"), lambda r: _with_open(r,
                "id title assignee status block_kind consecutive_failures last_failure_error"))
        return out

    return {**_pick(data, "available reason"), "boards": _rows(data.get("boards"), board)}


def _usage(data):
    out = {}
    for key in ("today", "month", "week"):
        value = data.get(key)
        if not isinstance(value, dict):
            continue
        out[key] = _pick(value, "available reason totals")
        if key == "month":
            out[key]["by_model"] = _rows(value.get("by_model"), lambda r: _pick(r, "model tokens cost"))
            out[key]["by_profile"] = _rows(value.get("by_profile"), lambda r: _pick(r, "profile sessions cost"))
        if key != "month" or "week" not in data:
            out[key]["daily"] = _rows(value.get("daily"), lambda r: {
                "day": r["day"], "by": {p: {"cost": v.get("cost")} for p, v in (r.get("by") or {}).items()}
            })
    return out


def _encode(data):
    return json.dumps(data, default=str, separators=(",", ":"), allow_nan=False)


def _fits(text):
    return len(text.encode("utf-8")) + 1 <= SNAPSHOT_MAX_BYTES


def snapshot_json(payload: Dict[str, Any]) -> str:
    """Never return a partial JSON document. Prefer complete UI rows and summaries."""
    out = _pick(payload, "monitor_version generated_at enrolled collection error error_code errors timings_ms")
    try:
        for name, project in (("live", _live), ("health", _health), ("kanban", _kanban), ("usage", _usage)):
            out[name] = project(payload[name]) if isinstance(payload.get(name), dict) else None
        out["top_sessions"] = _rows(payload.get("top_sessions"), lambda r: _pick(r,
            "id source profile title model tokens cost"))
        if isinstance(payload.get("clis"), dict):
            out["clis"] = _pick(payload["clis"], "available reason")
        text = _encode(out)
        if _fits(text):
            return text

        removed: Dict[str, int] = {}
        out["truncated"] = removed
        live, health, kanban, usage = (out[k] or {} for k in ("live", "health", "kanban", "usage"))
        boards = kanban.get("boards", [])

        def trim(parent, key, limit, section, *, tail=False):
            items = parent.get(key)
            if isinstance(items, list) and len(items) > limit:
                count = len(items) - limit
                parent[key] = (items[-limit:] if tail else items[:limit]) if limit else []
                removed[section] = removed.get(section, 0) + count
                if key == "cards":
                    parent["truncated"] = parent.get("truncated", 0) + count

        # First trim secondary lists. Keep active session counts and board
        # totals intact, and do not cut away Kanban's entire list in one go.
        if live.get("running"):
            live["running"].sort(key=lambda row: row.get("status") not in (None, "running"))
        for cap in (32, 16, 8, 4, 2, 1):
            for board in boards:
                trim(board, "cards", cap, "kanban")
            trim(out, "top_sessions", cap, "usage")
            trim(live, "running", cap, "live")
            text = _encode(out)
            if _fits(text):
                return text

        # Exceptionally busy/large profiles may still need smaller breakdowns.
        # Do not silently drop cost days: their sums are rendered as facts.
        month = usage.get("month", {})
        for cap in (48, 24, 12, 6, 3, 1):
            for key in ("attention", "activity", "tokens", "burn"):
                trim(live, key, cap, "live", tail=key in ("activity", "tokens"))
            for key in ("models", "speed", "chains", "accounts"):
                trim(health, key, cap, "health")
            for row in health.get("accounts", []):
                trim(row, "credentials", cap, "health")
            for key in ("by_model", "by_profile"):
                trim(month, key, cap, "usage")
            trim(kanban, "boards", cap, "kanban")
            text = _encode(out)
            if _fits(text):
                return text
    except (ValueError, KeyError, TypeError):
        return _encode({"monitor_version": MONITOR_VERSION, "error": "Monitor returned invalid snapshot data",
                        "error_code": "monitor-invalid-snapshot"})

    return _encode({"monitor_version": MONITOR_VERSION, "error": "Monitor snapshot exceeds the CLI output budget",
                    "error_code": "monitor-output-too-large", "truncated": True})
