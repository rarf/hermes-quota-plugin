"""Alibaba Token Plan fetcher: offline unit tests (no network, no CLI).

Every case patches the module's own seams (``resolve_cli`` / ``run_cli``), so
the suite passes on a machine that has never installed the Bailian CLI.

The happy-path fixture is the real payload observed on a live Essential plan
(2026-12-06), together with the figure the CLI's own text mode rendered for it
("12.7% used") — that pair is what pins the fraction-of-1 convention.
"""

from __future__ import annotations

import importlib
import subprocess
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from quota_providers import PROVIDER_FETCHERS  # noqa: E402
from quota_providers import alibaba_token_plan as mod  # noqa: E402
from quota_providers.base import QuotaResult  # noqa: E402

PROVIDER_ID = "alibaba-token-plan"

_LOADED = {}


def _commands_module():
    """Load ``commands`` as a package member; it uses relative imports."""
    if "commands" not in _LOADED:
        name = "quota_alibaba_tests"
        pkg = types.ModuleType(name)
        pkg.__path__ = [str(ROOT)]
        constants = types.ModuleType("hermes_constants")
        constants.get_hermes_home = lambda: ROOT
        with mock.patch.dict(sys.modules, {name: pkg, "hermes_constants": constants}):
            _LOADED["commands"] = importlib.import_module(name + ".commands")
    return _LOADED["commands"]


def _call() -> QuotaResult:
    """The provider as the cache sweep calls it (through the fail-open guard)."""
    return PROVIDER_FETCHERS[PROVIDER_ID]()  # type: ignore[return-value]

# Verbatim from `bl usage token-plan --output json` on a live Essential plan.
REAL_MONTHLY = (
    '{\n  "per1MonthPercentage": 0.12676311648907113,\n'
    '  "per1MonthResetTime": 1798560000000,\n  "hasQuotaData": true\n}\n'
)
# The shape other plans are reported to return (issue ai-usagebar#147).
MULTI_WINDOW = (
    '{"per5HourPercentage": 0.5, "per5HourResetTime": 1798000000000,'
    ' "per1WeekPercentage": 0.25, "per1WeekResetTime": 1798300000000,'
    ' "per1MonthPercentage": 0.125, "per1MonthResetTime": 1798560000000,'
    ' "hasQuotaData": true}'
)
# Observed unauthenticated output: exit 3, envelope on stderr, stdout empty.
AUTH_ERROR = (
    '{"error":{"code":3,"message":"No console access token found.",'
    '"hint":"Run `bl auth login --oauth`."}}'
)


def _fetch(stdout="", stderr="", reason=None, executable="/opt/bin/bl") -> QuotaResult:
    """Run the registered fetcher with the CLI seams patched."""
    with mock.patch.object(mod, "resolve_cli", return_value=executable), \
            mock.patch.object(mod, "run_cli", return_value=(stdout, stderr, reason)):
        return _call()


class RegistrationTests(unittest.TestCase):
    def test_provider_is_registered(self):
        self.assertIn(PROVIDER_ID, PROVIDER_FETCHERS)

    def test_registered_fetcher_is_fail_open_wrapped(self):
        self.assertIsNotNone(getattr(PROVIDER_FETCHERS[PROVIDER_ID], "__wrapped__", None))


class HappyPathTests(unittest.TestCase):
    """The real payload, asserted exactly."""

    def test_real_monthly_payload(self):
        result = _fetch(stdout=REAL_MONTHLY)
        self.assertIsNone(result.unavailable_reason)
        self.assertEqual(result.label, PROVIDER_ID)
        self.assertEqual(len(result.windows), 1)
        window = result.windows[0]
        self.assertEqual(window.label, "Monthly")
        self.assertEqual(window.used_percent, 12.68)
        self.assertEqual(window.reset_at, "2026-12-29T16:00:00+00:00")

    def test_the_percentage_is_a_fraction_of_one_not_a_percent(self):
        """The CLI's text mode renders this payload as "12.7% used".

        Reading 0.12676 as a percent would show 0.13% and under-report usage
        by 100x. This assertion is the whole reason the conversion exists.
        """
        result = _fetch(stdout=REAL_MONTHLY)
        used = result.windows[0].used_percent
        self.assertIsNotNone(used)
        self.assertAlmostEqual(float(used or 0.0), 12.68, places=2)
        self.assertEqual(result.windows[0].remaining_pct(), 87)

    def test_no_plan_is_invented(self):
        self.assertIsNone(_fetch(stdout=REAL_MONTHLY).plan)

    def test_no_details_are_emitted(self):
        """Nothing from the CLI's own text reaches the cache."""
        self.assertEqual(_fetch(stdout=REAL_MONTHLY).details, [])

    def test_whitespace_and_trailing_newlines_are_tolerated(self):
        result = _fetch(stdout="\n\n" + REAL_MONTHLY + "\n")
        self.assertIsNone(result.unavailable_reason)
        self.assertEqual(result.windows[0].used_percent, 12.68)


class MultiWindowTests(unittest.TestCase):
    """Window set is plan-dependent, so it is discovered, not hardcoded."""

    def test_five_hour_weekly_and_monthly_are_all_mapped(self):
        result = _fetch(stdout=MULTI_WINDOW)
        self.assertIsNone(result.unavailable_reason)
        self.assertEqual(
            [(w.label, w.used_percent) for w in result.windows],
            [("Session", 50.0), ("Weekly", 25.0), ("Monthly", 12.5)],
        )

    def test_windows_are_ordered_shortest_first(self):
        """Dict order must not decide the card order."""
        reordered = (
            '{"per1MonthPercentage": 0.125, "per1MonthResetTime": 1798560000000,'
            ' "per5HourPercentage": 0.5, "per5HourResetTime": 1798000000000,'
            ' "per1WeekPercentage": 0.25, "per1WeekResetTime": 1798300000000}'
        )
        self.assertEqual(
            [w.label for w in _fetch(stdout=reordered).windows],
            ["Session", "Weekly", "Monthly"],
        )

    def test_every_window_keeps_its_own_published_reset(self):
        resets = [w.reset_at for w in _fetch(stdout=MULTI_WINDOW).windows]
        self.assertEqual(len(set(resets)), 3)
        self.assertTrue(all(r and r.endswith("+00:00") for r in resets), resets)

    def test_an_unknown_window_prefix_still_renders_honestly(self):
        payload = '{"per3DayPercentage": 0.4, "per3DayResetTime": 1798560000000}'
        result = _fetch(stdout=payload)
        self.assertEqual([w.label for w in result.windows], ["3 Days"])
        self.assertEqual(result.windows[0].used_percent, 40.0)

    def test_a_window_without_a_reset_is_still_shown(self):
        """A missing reset is not a reason to hide a real percentage."""
        result = _fetch(stdout='{"per1MonthPercentage": 0.3, "hasQuotaData": true}')
        self.assertIsNone(result.unavailable_reason)
        self.assertEqual(result.windows[0].used_percent, 30.0)
        self.assertIsNone(result.windows[0].reset_at)


class NoDataTests(unittest.TestCase):
    def test_has_quota_data_false_is_no_data(self):
        result = _fetch(stdout='{"hasQuotaData": false}')
        self.assertEqual(result.unavailable_reason, "no-data")
        self.assertEqual(result.windows, [])

    def test_has_quota_data_false_wins_over_a_stale_percentage(self):
        result = _fetch(stdout='{"hasQuotaData": false, "per1MonthPercentage": 0.4}')
        self.assertEqual(result.unavailable_reason, "no-data")

    def test_a_payload_with_no_window_keys_is_no_data(self):
        self.assertEqual(_fetch(stdout="{}").unavailable_reason, "no-data")

    def test_a_json_array_is_bad_json_not_a_crash(self):
        self.assertEqual(_fetch(stdout="[1, 2, 3]").unavailable_reason, "bad-json")

    def test_empty_output_on_both_streams_is_no_data(self):
        self.assertEqual(_fetch(stdout="", stderr="").unavailable_reason, "no-data")

    def test_a_non_numeric_percentage_is_dropped_not_zeroed(self):
        result = _fetch(stdout='{"per1MonthPercentage": "n/a", "hasQuotaData": true}')
        self.assertEqual(result.unavailable_reason, "no-data")

    def test_a_null_percentage_is_dropped(self):
        result = _fetch(stdout='{"per1MonthPercentage": null, "hasQuotaData": true}')
        self.assertEqual(result.unavailable_reason, "no-data")


class ErrorMappingTests(unittest.TestCase):
    def test_missing_cli_is_reported_as_missing_cli(self):
        with mock.patch.object(mod, "resolve_cli", return_value=None):
            result = _call()
        self.assertEqual(result.unavailable_reason, "missing-cli")

    def test_unauthenticated_envelope_on_stderr(self):
        result = _fetch(stdout="", stderr=AUTH_ERROR)
        self.assertEqual(result.unavailable_reason, "not-authenticated")

    def test_unauthenticated_envelope_on_stdout_is_not_parsed_as_quota(self):
        result = _fetch(stdout=AUTH_ERROR)
        self.assertEqual(result.unavailable_reason, "not-authenticated")

    def test_an_authenticated_false_flag_also_reports_not_authenticated(self):
        result = _fetch(stdout='{"authenticated": false}')
        self.assertEqual(result.unavailable_reason, "not-authenticated")

    def test_a_token_message_without_a_code_is_still_not_authenticated(self):
        envelope = '{"error":{"message":"Not logged in","code":99}}'
        self.assertEqual(_fetch(stderr=envelope).unavailable_reason, "not-authenticated")

    def test_an_unrelated_cli_error_is_cli_error(self):
        envelope = '{"error":{"code":2,"message":"Unknown command: bl usage nope"}}'
        self.assertEqual(_fetch(stderr=envelope).unavailable_reason, "cli-error")

    def test_unparseable_output_is_bad_json(self):
        self.assertEqual(_fetch(stdout="not json at all").unavailable_reason, "bad-json")

    def test_a_timeout_is_reported_as_timeout(self):
        self.assertEqual(_fetch(reason="timeout").unavailable_reason, "timeout")

    def test_no_cli_message_or_hint_leaks_into_the_result(self):
        """The hint repeats the config profile name; it must not be stored."""
        result = _fetch(stderr=AUTH_ERROR)
        self.assertEqual(result.details, [])
        blob = repr(result)
        for secret_ish in ("auth login", "access token", "config", "hint"):
            self.assertNotIn(secret_ish, blob.lower())


class FailOpenTests(unittest.TestCase):
    """The fetcher never raises, whatever the subprocess layer does."""

    def test_a_raising_resolver_does_not_escape(self):
        with mock.patch.object(mod, "resolve_cli", side_effect=RuntimeError("boom")):
            result = _call()
        self.assertEqual(result.unavailable_reason, "fetch-error")

    def test_a_raising_run_cli_does_not_escape(self):
        with mock.patch.object(mod, "resolve_cli", return_value="/opt/bin/bl"), \
                mock.patch.object(mod, "run_cli", side_effect=OSError("exec format error")):
            result = _call()
        self.assertEqual(result.unavailable_reason, "fetch-error")

    def test_run_cli_maps_a_timeout_without_raising(self):
        with mock.patch.object(mod.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("bl", 12)):
            self.assertEqual(mod.run_cli("/opt/bin/bl"), (None, None, "timeout"))

    def test_run_cli_maps_a_missing_binary_without_raising(self):
        with mock.patch.object(mod.subprocess, "run",
                               side_effect=OSError("No such file or directory")):
            self.assertEqual(mod.run_cli("/opt/bin/bl"), (None, None, "missing-cli"))

    def test_run_cli_bounds_the_wait(self):
        """An unbounded subprocess would hold the whole cache sweep."""
        with mock.patch.object(mod.subprocess, "run") as run:
            run.return_value = mock.Mock(stdout="{}", stderr="", returncode=0)
            mod.run_cli("/opt/bin/bl")
        self.assertLessEqual(run.call_args.kwargs["timeout"], 20.0)
        self.assertGreater(run.call_args.kwargs["timeout"], 0)

    def test_run_cli_never_uses_a_shell(self):
        with mock.patch.object(mod.subprocess, "run") as run:
            run.return_value = mock.Mock(stdout="{}", stderr="", returncode=0)
            mod.run_cli("/opt/bin/bl")
        self.assertNotIn("shell", run.call_args.kwargs)
        self.assertIsInstance(run.call_args.args[0], list)
        self.assertEqual(run.call_args.args[0][0], "/opt/bin/bl")

    def test_run_cli_asks_for_json_and_reads_only(self):
        with mock.patch.object(mod.subprocess, "run") as run:
            run.return_value = mock.Mock(stdout="{}", stderr="", returncode=0)
            mod.run_cli("/opt/bin/bl")
        argv = run.call_args.args[0]
        self.assertEqual(argv[1:], ["usage", "token-plan", "--output", "json"])

    def test_oversized_output_is_not_parsed(self):
        huge = '{"per1MonthPercentage": 0.5, "pad": "' + "x" * (300 * 1024) + '"}'
        self.assertEqual(_fetch(stdout=huge).unavailable_reason, "bad-json")


def _fetch_direct(payload="", stderr="", executable="/opt/bin/bl") -> QuotaResult:
    """Call the module-level fetcher directly, bypassing the registry wrapper."""
    with mock.patch.object(mod, "resolve_cli", return_value=executable), \
            mock.patch.object(mod, "run_cli", return_value=(payload, stderr, None)):
        # `register` types the decorated symbol as Callable[[], object].
        return mod.fetch_alibaba_token_plan_quota()  # type: ignore[return-value]


class DirectCallZeroRaiseTests(unittest.TestCase):
    """"Never raises" must also hold for the directly imported fetcher.

    ``register`` stores a guarded wrapper in ``PROVIDER_FETCHERS`` but returns
    the *original* function, so the module-level name is a separate entry point
    — and it is the one ``docs/add-provider.md`` tells you to call when
    verifying a new provider. Routing every case through the registry would
    leave that path untested.
    """

    def test_the_imported_name_is_not_the_registry_wrapper(self):
        """Guards the premise of this whole class."""
        self.assertIsNot(
            mod.fetch_alibaba_token_plan_quota, PROVIDER_FETCHERS[PROVIDER_ID]
        )

    def test_direct_call_handles_the_normal_payload(self):
        result = _fetch_direct(REAL_MONTHLY)
        self.assertIsNone(result.unavailable_reason)
        self.assertEqual(result.windows[0].used_percent, 12.68)

    def test_direct_call_survives_an_absurd_integer_percentage(self):
        """A 400-digit integer is valid JSON but overflows `float()`.

        Before the guard this raised OverflowError out of the fetcher.
        """
        payload = '{"per1MonthPercentage": %s, "hasQuotaData": true}' % ("9" * 400)
        result = _fetch_direct(payload)
        self.assertEqual(result.unavailable_reason, "no-data")
        self.assertEqual(result.windows, [])

    def test_direct_call_survives_an_absurd_integer_reset(self):
        """Same overflow on the timestamp path; the percentage is still good."""
        payload = '{"per1MonthPercentage": 0.5, "per1MonthResetTime": %s}' % ("9" * 400)
        result = _fetch_direct(payload)
        self.assertIsNone(result.unavailable_reason)
        self.assertEqual(result.windows[0].used_percent, 50.0)
        self.assertIsNone(result.windows[0].reset_at)

    def test_direct_call_survives_nan_and_infinity_strings(self):
        for raw in ('"NaN"', '"Infinity"', '"-Infinity"', '"nan"', '"inf"'):
            with self.subTest(raw=raw):
                result = _fetch_direct(
                    '{"per1MonthPercentage": %s, "hasQuotaData": true}' % raw
                )
                self.assertEqual(result.unavailable_reason, "no-data")

    def test_direct_call_survives_an_empty_string_percentage(self):
        result = _fetch_direct('{"per1MonthPercentage": "", "hasQuotaData": true}')
        self.assertEqual(result.unavailable_reason, "no-data")

    def test_direct_call_maps_an_unexpected_exception_to_fetch_error(self):
        with mock.patch.object(mod, "resolve_cli", side_effect=RuntimeError("boom")):
            result: QuotaResult = mod.fetch_alibaba_token_plan_quota()  # type: ignore[assignment]
        self.assertEqual(result.unavailable_reason, "fetch-error")

    def test_direct_call_never_raises_on_hostile_payloads(self):
        big = "9" * 400
        hostile = [
            '{"per1MonthPercentage": %s, "hasQuotaData": true}' % big,
            '{"per1MonthPercentage": -%s}' % big,
            '{"per1MonthPercentage": %s.%s}' % (big, big),
            '{"per1MonthPercentage": 1e400}',
            '{"per1MonthPercentage": {"nested": 1}}',
            '{"per1MonthPercentage": [0.5]}',
            '{"per1MonthResetTime": %s, "per1MonthPercentage": 0.1}' % big,
            '{"per%sMonthPercentage": 0.1}' % big,
            "{}",
            "[]",
            "null",
            "",
            "not json",
            '{"hasQuotaData": true}',
        ]
        for payload in hostile:
            with self.subTest(payload=payload[:40]):
                try:
                    result = _fetch_direct(payload)
                except Exception as exc:  # noqa: BLE001 - that is the bug
                    self.fail("direct call raised %s: %s" % (type(exc).__name__, exc))
                self.assertIsInstance(result, QuotaResult)
                self.assertEqual(result.label, PROVIDER_ID)


class AsFloatTests(unittest.TestCase):
    """The shared numeric reader is where both overflow paths met."""

    def test_an_integer_too_large_for_a_double_is_none(self):
        self.assertIsNone(mod._as_float(int("9" * 400)))

    def test_a_huge_float_literal_string_is_none(self):
        self.assertIsNone(mod._as_float("1e400"))

    def test_nan_and_infinities_are_none(self):
        for value in (float("nan"), float("inf"), float("-inf"), "NaN", "inf", "-Infinity"):
            with self.subTest(value=value):
                self.assertIsNone(mod._as_float(value))

    def test_blank_and_junk_strings_are_none(self):
        for value in ("", "   ", "n/a", "12%", None, [], {}, True, False):
            with self.subTest(value=value):
                self.assertIsNone(mod._as_float(value))

    def test_real_numbers_pass_through(self):
        self.assertEqual(mod._as_float(0.5), 0.5)
        self.assertEqual(mod._as_float(0), 0.0)
        self.assertEqual(mod._as_float("0.25"), 0.25)
        self.assertEqual(mod._as_float(" 1798560000000 "), 1798560000000.0)


class PercentConversionTests(unittest.TestCase):
    def test_zero_is_a_real_zero_not_a_missing_value(self):
        result = _fetch(stdout='{"per1MonthPercentage": 0, "hasQuotaData": true}')
        self.assertIsNone(result.unavailable_reason)
        self.assertEqual(result.windows[0].used_percent, 0.0)

    def test_a_full_window_is_one_hundred_percent(self):
        result = _fetch(stdout='{"per1MonthPercentage": 1, "hasQuotaData": true}')
        self.assertEqual(result.windows[0].used_percent, 100.0)

    def test_over_quota_clamps_to_one_hundred(self):
        result = _fetch(stdout='{"per1MonthPercentage": 1.04, "hasQuotaData": true}')
        self.assertEqual(result.windows[0].used_percent, 100.0)

    def test_a_negative_percentage_is_dropped(self):
        result = _fetch(stdout='{"per1MonthPercentage": -0.5, "hasQuotaData": true}')
        self.assertEqual(result.unavailable_reason, "no-data")

    def test_an_absurd_value_is_dropped_rather_than_clamped(self):
        result = _fetch(stdout='{"per1MonthPercentage": 9999, "hasQuotaData": true}')
        self.assertEqual(result.unavailable_reason, "no-data")

    def test_a_boolean_is_not_a_percentage(self):
        result = _fetch(stdout='{"per1MonthPercentage": true, "hasQuotaData": true}')
        self.assertEqual(result.unavailable_reason, "no-data")


class ResetParsingTests(unittest.TestCase):
    def test_milliseconds_are_converted(self):
        self.assertEqual(mod._parse_reset(1798560000000), "2026-12-29T16:00:00+00:00")

    def test_seconds_are_tolerated(self):
        self.assertEqual(mod._parse_reset(1798560000), "2026-12-29T16:00:00+00:00")

    def test_junk_resets_are_dropped(self):
        for value in (None, 0, -1, "soon", [], {}, float("inf")):
            with self.subTest(value=value):
                self.assertIsNone(mod._parse_reset(value))

    def test_an_out_of_range_reset_does_not_raise(self):
        self.assertIsNone(mod._parse_reset(1e30))


class CliDiscoveryTests(unittest.TestCase):
    def test_the_env_override_wins(self):
        with mock.patch.dict(mod.os.environ, {mod._CLI_PATH_ENV: "/custom/bl"}), \
                mock.patch.object(mod, "_executable", return_value="/custom/bl") as ex, \
                mock.patch.object(mod.shutil, "which") as which:
            self.assertEqual(mod.resolve_cli(), "/custom/bl")
        ex.assert_called_once_with("/custom/bl")
        which.assert_not_called()

    def test_a_wrong_override_reports_missing_rather_than_falling_back(self):
        """Silently using a different binary than the one configured is worse."""
        with mock.patch.dict(mod.os.environ, {mod._CLI_PATH_ENV: "/custom/bl"}), \
                mock.patch.object(mod, "_executable", return_value=None), \
                mock.patch.object(mod.shutil, "which", return_value="/usr/bin/bl"):
            self.assertIsNone(mod.resolve_cli())

    def test_path_lookup_is_used_when_no_override(self):
        with mock.patch.dict(mod.os.environ, {}, clear=True), \
                mock.patch.object(mod.shutil, "which", return_value="/usr/bin/bl"):
            self.assertEqual(mod.resolve_cli(), "/usr/bin/bl")

    def test_a_known_prefix_is_tried_when_path_lookup_fails(self):
        with mock.patch.dict(mod.os.environ, {}, clear=True), \
                mock.patch.object(mod.shutil, "which", return_value=None), \
                mock.patch.object(mod, "_candidate_paths", return_value=["/opt/x/bl"]), \
                mock.patch.object(mod, "_executable", side_effect=lambda p: p):
            self.assertEqual(mod.resolve_cli(), "/opt/x/bl")

    def test_nothing_installed_resolves_to_none(self):
        with mock.patch.dict(mod.os.environ, {}, clear=True), \
                mock.patch.object(mod.shutil, "which", return_value=None), \
                mock.patch.object(mod, "_candidate_paths", return_value=[]):
            self.assertIsNone(mod.resolve_cli())

    def test_candidate_paths_are_bounded(self):
        self.assertLessEqual(len(mod._candidate_paths()), 11)


class DisplaySurfaceTests(unittest.TestCase):
    """A provider missing from a display table renders as a raw id."""

    def test_widget_has_a_name_and_an_icon(self):
        source = (ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8")
        self.assertIn('"alibaba-token-plan": { name: "Alibaba Token Plan", mono: "AL" }', source)
        self.assertIn('\t"alibaba-token-plan": {\n', source)

    def test_the_tui_panel_has_the_same_name(self):
        source = (ROOT / "tui" / "quota-panel.mjs").read_text(encoding="utf-8")
        self.assertIn("'alibaba-token-plan': 'Alibaba Token Plan'", source)

    def test_the_slash_command_has_the_same_name(self):
        names = _commands_module()._PROVIDER_NAMES

        self.assertEqual(names[PROVIDER_ID], "Alibaba Token Plan")

    def test_typing_alibaba_resolves_to_the_provider(self):
        aliases = _commands_module()._PROVIDER_ALIASES

        for typed in ("alibaba", "aliyun", "bailian"):
            with self.subTest(typed=typed):
                self.assertEqual(aliases[typed], PROVIDER_ID)

    def test_the_provider_is_reachable_as_a_slash_command_filter(self):
        self.assertIn(PROVIDER_ID, _commands_module()._PROVIDER_IDS)


if __name__ == "__main__":
    unittest.main(verbosity=2)
