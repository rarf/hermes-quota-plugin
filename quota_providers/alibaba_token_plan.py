"""Alibaba Cloud Model Studio (Token Plan) quota fetcher — plugin standalone copy.

Data source: the official Bailian CLI (``bl``, npm package ``bailian-cli``).
There is no documented public REST endpoint for Token Plan usage, but the CLI
ships a machine-readable mode over the console gateway the user already
authenticated against with ``bl auth login --oauth``::

    $ bl usage token-plan --output json
    {
      "per1MonthPercentage": 0.12676311648907113,
      "per1MonthResetTime": 1798560000000,
      "hasQuotaData": true
    }

The CLI owns the credential: it reads its own config/token store, so this
fetcher never opens, parses or logs that file and never handles a token.
``add-provider.md`` prefers "an authenticated CLI config / session file" over
scraping, and delegating to the vendor CLI is the strongest form of that — the
plugin only reads the CLI's stdout.

**Values are fractions of 1, not percents.** ``per1MonthPercentage`` of
``0.12676`` is rendered by the CLI's own text mode as ``12.7% used``, so the
figure is multiplied by 100 here. Taking it literally would under-report usage
by 100x. ``test_alibaba_token_plan`` pins that observed pair, which guards the
``*100`` conversion against a local regression — it cannot detect the vendor
re-scaling the field, since a re-scaled live value still satisfies a static
fixture. If the card ever disagrees with the console, re-check against the
CLI's text mode rather than trusting the offline suite.

Window identity comes from the field *prefix*, never from position, because the
set of windows is plan-dependent. This account (Essential) exposes only the
monthly window; other plans are reported to return ``per5Hour*`` and
``per1Week*`` pairs as well. Every ``<prefix>Percentage`` key with a matching
``<prefix>ResetTime`` is mapped, so a window added later appears without a code
change:

* ``per5Hour``  → ``Session``   (matches the other providers' 5-hour naming)
* ``per1Week``  → ``Weekly``
* ``per1Month`` → ``Monthly``
* ``per<n><Unit>`` otherwise → ``"<n> <Units>"``, e.g. ``per3Day`` → ``3 Days``

Reset timestamps are epoch milliseconds → ISO-8601 UTC. The published reset is
used verbatim; nothing is derived from a signup date.

Fail-open contract: CLI absent → ``missing-cli``; no console token (CLI exits 3
with ``{"error":{"code":3,...}}`` on stderr) → ``not-authenticated``; any other
CLI error envelope → ``cli-error``; ``hasQuotaData:false`` or no usable window
pair → ``no-data``; unparseable stdout → ``bad-json``; the CLI hanging →
``timeout``. Never an exception, never a fabricated zero, and no plan label is
invented — the payload carries no plan tier, so ``plan`` stays ``None``.
"""

from __future__ import annotations

import glob
import json
import math
import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from .base import QuotaResult, QuotaWindow, build_unavailable
from .registry import register

PROVIDER_ID = "alibaba-token-plan"

_CLI_NAME = "bl"
#: Escape hatch for a CLI installed outside any directory on the daemon's PATH
#: (nvm/volta shims are commonly absent from a service environment).
_CLI_PATH_ENV = "HERMES_QUOTA_BL_PATH"
_CLI_ARGS = ("usage", "token-plan", "--output", "json")

# The cache sweep's budget is 20s (quota_cache.REFRESH_BUDGET_S) and must cover
# every provider, so the CLI gets a slice of it. Unlike a urllib timeout this
# one is enforced: subprocess kills the child before re-raising.
_TIMEOUT_S = 12.0
# A cooperating CLI answers in a few hundred bytes; this only stops a runaway
# process from being parsed as JSON.
_MAX_OUTPUT_BYTES = 256 * 1024

# Epoch values above this are milliseconds (the observed encoding); below, the
# same defensive seconds fallback the other fetchers use.
_MS_THRESHOLD = 100_000_000_000

_WINDOW_RE = re.compile(r"^per(\d+)([A-Za-z]+)$")
_CANONICAL_LABELS = {
    (5, "hour"): "Session",
    (1, "week"): "Weekly",
    (1, "month"): "Monthly",
    (1, "day"): "Daily",
    (1, "hour"): "Hourly",
}
_UNIT_SECONDS = {
    "minute": 60,
    "hour": 3600,
    "day": 86400,
    "week": 604800,
    "month": 2592000,
    "year": 31536000,
}


# -- CLI discovery ------------------------------------------------------------


def _executable(path: str) -> Optional[str]:
    try:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    except OSError:
        return None
    return None


def _candidate_paths() -> List[str]:
    """Common install prefixes, for a PATH that lacks the Node shim dir."""
    home = os.path.expanduser("~")
    fixed = [
        "/usr/local/bin/" + _CLI_NAME,
        "/usr/bin/" + _CLI_NAME,
        "/opt/homebrew/bin/" + _CLI_NAME,
        os.path.join(home, ".local", "bin", _CLI_NAME),
        os.path.join(home, ".volta", "bin", _CLI_NAME),
        os.path.join(home, ".bun", "bin", _CLI_NAME),
    ]
    # nvm keeps one bin dir per installed Node; prefer the highest version and
    # bound the scan so a long version list cannot stall the sweep.
    try:
        nvm = sorted(
            glob.glob(os.path.join(home, ".nvm", "versions", "node", "*", "bin", _CLI_NAME)),
            reverse=True,
        )[:5]
    except OSError:
        nvm = []
    return fixed + nvm


def resolve_cli() -> Optional[str]:
    """Absolute path to the ``bl`` executable, or None when it is not installed."""
    override = os.environ.get(_CLI_PATH_ENV, "").strip().strip("\"'")
    if override:
        # An explicit override that is wrong should report missing-cli rather
        # than silently falling back to a different binary.
        return _executable(override)
    found = shutil.which(_CLI_NAME)
    if found:
        return found
    for candidate in _candidate_paths():
        resolved = _executable(candidate)
        if resolved:
            return resolved
    return None


# -- tolerant parsing ---------------------------------------------------------


def _as_float(value: Any) -> Optional[float]:
    """Tolerant numeric read: anything unusable is None, never an exception.

    ``float()`` raises ``OverflowError`` on an integer too large for a double,
    and JSON puts no bound on integer size — so a *syntactically valid* payload
    can carry a 400-digit number. Guarding the conversion here rather than at
    each call site keeps both consumers (percentages and reset timestamps)
    exception-free.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float, str)):
        try:
            number = float(value.strip() if isinstance(value, str) else value)
        except (ValueError, OverflowError, TypeError):
            return None
    else:
        return None
    if not math.isfinite(number):  # NaN and ±inf are not readings
        return None
    return number


def _parse_reset(value: Any) -> Optional[str]:
    """Normalize a reset timestamp (epoch ms, defensively s) to ISO-8601 UTC."""
    number = _as_float(value)
    if number is None or number <= 0:
        return None
    if number > _MS_THRESHOLD:
        number /= 1000.0
    try:
        return datetime.fromtimestamp(number, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _used_percent(value: Any) -> Optional[float]:
    """Fraction-of-1 → used percent 0..100.

    The CLI's text mode renders ``0.12676`` as ``12.7% used``, so the payload
    reports a fraction and the denominator is the plan allowance the server
    already applied. Out-of-range input is dropped rather than clamped into a
    confident-looking 0% or 100%.
    """
    number = _as_float(value)
    if number is None or number < 0:
        return None
    used = number * 100.0
    if used > 100.0:
        # Over-quota is reported as a fraction above 1; anything beyond that is
        # a convention change, not a reading.
        if used > 1000.0:
            return None
        used = 100.0
    return round(used, 2)


def _window_label(prefix: str) -> Tuple[str, float]:
    """Display label and sort weight (window length in seconds) for a prefix."""
    match = _WINDOW_RE.match(prefix)
    if not match:
        return prefix, float("inf")
    count = int(match.group(1))
    unit = match.group(2).lower().rstrip("s")
    canonical = _CANONICAL_LABELS.get((count, unit))
    seconds = _UNIT_SECONDS.get(unit)
    weight = float(count * seconds) if seconds else float("inf")
    if canonical:
        return canonical, weight
    noun = unit.capitalize() if count == 1 else unit.capitalize() + "s"
    return "%d %s" % (count, noun), weight


def parse_quota_payload(payload: Any) -> QuotaResult:
    """Map the ``bl usage token-plan`` payload onto quota windows.

    Returns a QuotaResult even for unusable payloads (``unavailable_reason``
    set); never raises.
    """
    if not isinstance(payload, dict):
        return build_unavailable(PROVIDER_ID, "no-data")

    reason = error_reason(payload)
    if reason:
        return build_unavailable(PROVIDER_ID, reason)

    # Explicit "this account has no Token Plan data" signal. Only a real False
    # counts: a missing key is handled by the window scan below.
    if payload.get("hasQuotaData") is False:
        return build_unavailable(PROVIDER_ID, "no-data")

    found: List[Tuple[float, str, QuotaWindow]] = []
    for key in payload:
        if not isinstance(key, str) or not key.endswith("Percentage"):
            continue
        prefix = key[: -len("Percentage")]
        if not prefix:
            continue
        used = _used_percent(payload.get(key))
        if used is None:
            continue
        label, weight = _window_label(prefix)
        reset = _parse_reset(payload.get(prefix + "ResetTime"))
        found.append((weight, prefix, QuotaWindow(label=label, used_percent=used, reset_at=reset)))

    if not found:
        return build_unavailable(PROVIDER_ID, "no-data")

    # Shortest window first, so the card reads session → weekly → monthly. The
    # prefix breaks ties so the order is stable across dict iteration.
    found.sort(key=lambda item: (item[0], item[1]))

    return QuotaResult(
        label=PROVIDER_ID,
        windows=[window for _weight, _prefix, window in found],
        plan=None,  # The payload carries no plan tier; never invent one.
        unavailable_reason=None,
        details=[],
    )


def error_reason(payload: Any) -> Optional[str]:
    """Reason code for a CLI error envelope, or None when it is not one.

    Observed unauthenticated shape (exit 3, on stderr)::

        {"error":{"code":3,"message":"No console access token found.",
                  "hint":"Run `bl auth login --oauth`."}}

    The message and hint are never copied into ``details``: the hint repeats
    the config profile name, which is account-adjacent information the cache
    has no reason to store.
    """
    if not isinstance(payload, dict):
        return None
    # Defensive: a future CLI may report the session state as a flag instead.
    if payload.get("authenticated") is False:
        return "not-authenticated"
    error = payload.get("error")
    if not isinstance(error, dict):
        return None
    code = error.get("code")
    if isinstance(code, str) and code.strip().lstrip("-").isdigit():
        code = int(code.strip())
    message = ("%s %s" % (error.get("message") or "", error.get("hint") or "")).lower()
    if code == 3 or any(
        token in message
        for token in ("access token", "auth login", "not logged in", "unauthorized", "no token")
    ):
        return "not-authenticated"
    return "cli-error"


# -- CLI invocation -----------------------------------------------------------


def run_cli(executable: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Run the CLI once. Returns ``(stdout, stderr, reason)``.

    ``reason`` is set only when the process itself could not be run to
    completion; a non-zero exit with a parseable error envelope is left to the
    caller, because that envelope carries the truthful reason.
    """
    try:
        completed = subprocess.run(
            [executable] + list(_CLI_ARGS),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return None, None, "timeout"
    except (OSError, ValueError):
        return None, None, "missing-cli"
    return completed.stdout or "", completed.stderr or "", None


def _load_json(raw: Optional[str]) -> Optional[Dict[str, Any]]:
    if not raw:
        return None
    text = raw.strip()
    if not text or len(text) > _MAX_OUTPUT_BYTES:
        return None
    try:
        parsed = json.loads(text)
    except (ValueError, UnicodeDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _fetch_token_plan_quota() -> QuotaResult:
    executable = resolve_cli()
    if not executable:
        return build_unavailable(PROVIDER_ID, "missing-cli")

    stdout, stderr, reason = run_cli(executable)
    if reason:
        return build_unavailable(PROVIDER_ID, reason)

    # Success puts the payload on stdout; the error envelope goes to stderr.
    payload = _load_json(stdout)
    if payload is not None and not error_reason(payload):
        return parse_quota_payload(payload)

    envelope = payload if payload is not None else _load_json(stderr)
    if envelope is not None:
        envelope_reason = error_reason(envelope)
        if envelope_reason:
            return build_unavailable(PROVIDER_ID, envelope_reason)
        return parse_quota_payload(envelope)

    # Nothing parseable on either stream: distinguish "said something we could
    # not read" from "said nothing at all".
    if (stdout or "").strip() or (stderr or "").strip():
        return build_unavailable(PROVIDER_ID, "bad-json")
    return build_unavailable(PROVIDER_ID, "no-data")


@register(PROVIDER_ID)
def fetch_alibaba_token_plan_quota() -> QuotaResult:
    """Token Plan quota, or a QuotaResult carrying the reason it is missing.

    The body is wrapped here as well as in ``register``: that decorator stores a
    guarded wrapper in ``PROVIDER_FETCHERS`` but returns the *original*
    function, so this module-level name — the one ``add-provider.md`` tells you
    to call directly when verifying a new provider — would otherwise be the one
    unguarded entry point. "Never raises" has to hold for both.
    """
    try:
        return _fetch_token_plan_quota()
    except Exception:  # noqa: BLE001 - fail-open by contract
        return build_unavailable(PROVIDER_ID, "fetch-error")
