"""The Desktop widget's cli.exec deadlines must fit the work they wait for.

Every widget call spawns a full ``hermes`` CLI through the gateway, so the
deadline has to cover Hermes start-up (14-20 s measured on Windows 11 with
Defender real-time scanning) and, for ``quota refresh``, the
backend sweep budget on top. A deadline below that turns a healthy but slow
backend into "Quota backend unavailable".
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "desktop" / "plugin.js"
QUOTA_CACHE = ROOT / "quota_cache.py"

# Headroom for spawning `hermes` itself before the command starts running.
CLI_STARTUP_ALLOWANCE_MS = 30_000
# tui_gateway's cli.exec default: past this the gateway gives up on its own.
GATEWAY_CLI_EXEC_TIMEOUT_MS = 240_000


def js_constant(name: str) -> int:
    source = PLUGIN.read_text(encoding="utf-8")
    match = re.search(rf"^const {name} = ([0-9_]+);", source, re.MULTILINE)
    if match is None:
        raise AssertionError(f"{name} not found in desktop/plugin.js")
    return int(match.group(1).replace("_", ""))


def refresh_budget_ms() -> int:
    # Read from source: quota_cache uses package-relative imports.
    source = QUOTA_CACHE.read_text(encoding="utf-8")
    match = re.search(r"^REFRESH_BUDGET_S = ([0-9.]+)$", source, re.MULTILINE)
    if match is None:
        raise AssertionError("REFRESH_BUDGET_S not found in quota_cache.py")
    return int(float(match.group(1)) * 1000)


class WidgetCliDeadlineTests(unittest.TestCase):
    def test_refresh_deadline_covers_the_sweep_budget_and_cli_startup(self) -> None:
        self.assertGreaterEqual(
            js_constant("CLI_TIMEOUT_MS"),
            refresh_budget_ms() + CLI_STARTUP_ALLOWANCE_MS,
        )

    def test_monitor_deadline_is_at_least_the_cli_deadline(self) -> None:
        self.assertGreaterEqual(
            js_constant("MONITOR_TIMEOUT_MS"), js_constant("CLI_TIMEOUT_MS")
        )

    def test_deadlines_stay_below_the_gateway_timeout(self) -> None:
        for name in ("CLI_TIMEOUT_MS", "MONITOR_TIMEOUT_MS"):
            with self.subTest(name=name):
                self.assertLess(js_constant(name), GATEWAY_CLI_EXEC_TIMEOUT_MS)


if __name__ == "__main__":
    unittest.main()
