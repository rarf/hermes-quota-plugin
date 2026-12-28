"""Secant, reset projection, and profile-local observation identity (no network)."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from unittest import mock

import quota_history as qh

NOW = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)


def time_at(hours):
    return NOW + timedelta(hours=hours)


def win(label, used, reset: Optional[float] = 24, **extra):
    return {"label": label, "used_percent": used,
            "reset_at": time_at(reset).isoformat() if reset is not None else None, **extra}


def reading(hours, used, label="Today", reset: Optional[float] = 24, provider="test-provider", **extra):
    return {**win(label, used, reset), "ts": time_at(hours).isoformat(), "provider": provider, **extra}


def run(rows, used, label="Today", reset: Optional[float] = 24, **extra):
    return qh.forecast_window(win(label, used, reset, **extra), rows, "test-provider", NOW)


def forecast(*args, **kwargs):
    value = run(*args, **kwargs)
    assert value is not None, "expected a forecast"
    return value


class ForecastMath(unittest.TestCase):
    def test_short_uses_one_secant_with_no_minute_override_or_confidence(self):
        rows = [reading(-24, 0), reading(-3, 10), reading(-1, 10),
                reading(-30/3600, 25), reading(0, 25)]
        f = forecast(rows, 25)
        self.assertEqual(f["rate_percent_per_hour"], 5)
        self.assertEqual(f["span_hours"], 3)
        self.assertEqual(f["sample_count"], 4)
        self.assertEqual(f["projected_remaining"], 0)
        self.assertEqual(f["hours_to_zero"], 15)
        self.assertEqual(f["safe_rate_per_hour"], 75 / 24)
        self.assertEqual(f["pace_unit"], "hour")
        self.assertNotIn("local_rate_percent_per_hour", f)
        self.assertNotIn("confidence", f)
        # Duplicating observations or changing the order must not alter the forecast.
        self.assertEqual(run(list(reversed(rows + rows)), 25), f)

    def test_long_uses_epoch_endpoints_even_on_its_last_day(self):
        for label in ("This week", "This month", "5.3 Codex Spark · Weekly"):
            with self.subTest(label=label):
                rows = [reading(t, u, label) for t, u in [(-48, 10), (-2, 20), (0, 34)]]
                f = forecast(rows, 34, label)
                self.assertEqual(f["span_hours"], 48)
                self.assertEqual(f["rate_percent_per_hour"], 0.5)
                self.assertEqual(f["projected_remaining"], 54)
                self.assertEqual(f["pace_unit"], "day")

    def test_window_duration_and_remaining_boundary(self):
        for reset, duration, unit, expected in (
                (32, 172800, "day", 2),  # provider duration: 48h
                (36, None, "hour", 4),
                (37, None, "day", 2)):
            with self.subTest(reset=reset, duration=duration):
                rows = [reading(t, u, "Other", reset) for t, u in [(-6, 10), (-2, 14), (0, 22)]]
                f = forecast(rows, 22, "Other", reset, window_seconds=duration)
                self.assertEqual(f["pace_unit"], unit)
                self.assertEqual(f["rate_percent_per_hour"], expected)
        for reset, unit in ((35, "hour"), (36, "hour"), (36.01, "day")):
            rows = [reading(-1, 10, "Other", reset), reading(0, 11, "Other", reset)]
            self.assertEqual(forecast(rows, 11, "Other", reset)["pace_unit"], unit)

    def test_billing_cycle_does_not_turn_hourly_near_reset(self):
        for label in ("Chat", "Completions", "Included", "API", "On-demand", "Included credits"):
            with self.subTest(label=label):
                rows = [reading(t, u, label, reset=12) for t, u in [(-240, 2), (-2, 60), (0, 62)]]
                f = forecast(rows, 62, label, reset=12)
                self.assertEqual(f["pace_unit"], "day")
                self.assertEqual(f["span_hours"], 240)
                self.assertEqual(f["rate_percent_per_hour"], 0.25)
        rows = [reading(-6, 10, "Cycle", 1), reading(0, 16, "Cycle", 1)]
        self.assertEqual(forecast(rows, 16, "Cycle", reset=1)["pace_unit"], "day")
        for label in ("Rolling", "Models · 2h"):
            # Explicit short labels outrank heuristic duration evidence.
            rows = [reading(t, u, label, 12) for t, u in [(-40, 4), (-2, 5), (0, 6)]]
            f = forecast(rows, 6, label, reset=12)
            self.assertEqual((f["pace_unit"], f["span_hours"]), ("hour", 2))

    def test_actual_reset_not_capped_to_one_day(self):
        rows = [reading(-1, 10, "This week", 168), reading(0, 11, "This week", 168)]
        f = forecast(rows, 11, "This week", 168)
        self.assertEqual(f["rate_percent_per_hour"], 1)
        self.assertEqual(f["projected_remaining"], 0)
        self.assertEqual(f["verdict"], "exceeds")
        self.assertEqual(f["hours_to_zero"], 89)
        self.assertEqual(f["safe_rate_per_hour"], 89 / 168)

    def test_thresholds_use_unrounded_remaining(self):
        # One hour to reset, 20% left now. Vary only the rate.
        for previous, projected, verdict in (
                (71, 11, "fits"), (70.01, 10.01, "fits"), (70, 10, "tight"),
                (61, 1, "tight"), (60.25, 0.25, "tight"), (60, 0, "exceeds"),
                (59, 0, "exceeds")):
            with self.subTest(previous=previous):
                f = forecast([reading(-1, previous, reset=1), reading(0, 80, reset=1)], 80, reset=1)
                self.assertAlmostEqual(f["projected_remaining"], projected)
                self.assertEqual(f["verdict"], verdict)
                self.assertEqual(f["hours_to_zero"], 20 / (80 - previous) if verdict == "exceeds" else None)
        for used, verdict in ((0, "fits"), (100, "exceeds")):
            f = forecast([reading(-0.5, used), reading(0, used)], used)
            self.assertEqual(f["projected_remaining"], 100 - used)
            self.assertEqual(f["verdict"], verdict)
            self.assertIsNone(f["hours_to_zero"])

    def test_actual_selected_span_and_no_sparse_short_window_fallback(self):
        def expect_none(rows):
            self.assertIsNone(run(rows, rows[-1]["used_percent"]))
        expect_none([reading(-24, 0), reading(-0.001, 30), reading(0, 31)])
        expect_none([reading(-8, 0), reading(0, 20)])
        expect_none([reading(i / 60, 10 + (i == 0)) for i in range(-10, 1, 2)])
        expect_none([reading(0, 20)] * 30)
        self.assertEqual(forecast([reading(-0.5, 10), reading(0, 20)], 20)["span_hours"], 0.5)

    def test_stale_future_and_mismatched_anchor(self):
        clean = [reading(-1.5, 10), reading(-0.5, 20)]
        f = forecast(clean, 20)
        self.assertEqual(f["observed_at"], time_at(-0.5).isoformat())
        self.assertEqual(f["hours_to_zero"], 8)
        self.assertEqual(f["safe_rate_per_hour"], 80 / 24.5)
        self.assertEqual(run(clean + [reading(1/120, 80)], 20), f)
        self.assertIsNone(run([reading(-49, 10), reading(-48, 20)], 20))
        self.assertIsNone(run(clean, 21))
        self.assertIsNone(run([clean[0], reading(1/120, 20)], 20))
        self.assertIsNone(run(clean + [reading(-0.5, 19)], 20))

    def test_small_counter_jitter_during_burn_and_idle(self):
        offsets = [0, 0.6, 0.1, 0.8, 0.0, 0.55, -0.2, 0.3, -0.5]
        for label, unit in (("Model · 5h", "hour"), ("Model · week", "day")):
            for step in (0.25, 0):
                with self.subTest(label=label, step=step):
                    samples = [10 + i * step + offset for i, offset in enumerate(offsets)]
                    rows = [reading((i - 8) / 4, u, label, provider="test-provider")
                            for i, u in enumerate(samples)]
                    f = qh.forecast_window(win(label, samples[-1]), rows, "test-provider", NOW)
                    assert f is not None
                    self.assertEqual((f["span_hours"], f["sample_count"], f["pace_unit"]), (2, 9, unit))
                    self.assertEqual(f["rate_percent_per_hour"], 0.75 if step else 0)
                    if not step:
                        self.assertEqual(f["remaining_percent"], f["projected_remaining"])
                        self.assertIsNone(f["hours_to_zero"])

    def test_anthropic_integer_drop_and_exact_jitter_boundary(self):
        label = "Current session"
        for oldest, middle in ((9, 11), (12, 11)):
            rows = [reading(t, u, label, provider="anthropic") for t, u in [(-2, oldest), (-1, middle), (0, 10)]]
            f = qh.forecast_window(win(label, 10), rows, "anthropic", NOW)
            assert f is not None
            self.assertEqual(f["sample_count"], 3)
            self.assertEqual(f["rate_percent_per_hour"], 0.5 if oldest == 9 else 0)

    def test_counter_drop_starts_new_segment_at_trough(self):
        self.assertIsNone(run([reading(-1, 80), reading(0, 20)], 20))
        for old, trough, latest in ((80, 20, 21), (50, 30, 35), (32.01, 30, 35)):
            rows = [reading(-2, old), reading(-1, trough), reading(0, latest)]
            f = forecast(rows, latest)
            self.assertEqual(f["rate_percent_per_hour"], latest - trough)
            self.assertEqual(f["span_hours"], 1)
        alternating = [reading(-i, 0 if i % 2 else 99) for i in range(6, -1, -1)]
        self.assertEqual(forecast(alternating, 99)["span_hours"], 1)

    def test_ttl_jitter_matches_current_reset_including_latest(self):
        rows = [reading(t, u, "Weekly", reset=24 + s / 3600)
                for t, u, s in [(-22, 10, -90), (-6, 18, 1), (-1, 20, -1), (0, 21, 90)]]
        f = forecast(rows, 21, "Weekly")
        self.assertEqual((f["sample_count"], f["span_hours"], f["rate_percent_per_hour"]), (4, 22, 0.5))
        self.assertEqual(f["projected_remaining"], 67)  # uses cache reset, not the jittered anchor
        self.assertIsNone(qh.forecast_window(win("Weekly", 21), rows, "test-provider", NOW, observation=time_at(-1)))
        self.assertIsNone(run(rows + [reading(0, 21, "Weekly")], 21, "Weekly"))  # conflicting anchor
        edge = [reading(-1, 10, reset=24 + 120 / 3600), reading(0, 11, reset=24 - 120 / 3600)]
        self.assertEqual(forecast(edge, 11)["sample_count"], 2)
        self.assertIsNone(run([reading(-1, 10), reading(0, 11, reset=24 + 121 / 3600)], 11))

    def test_rollover_and_sliding_idle_reset_break_epoch(self):
        for offset in (-5/60, 5/60):
            prior = reading(-2, 10, reset=24 + offset)
            self.assertIsNone(run([prior, reading(0, 20)], 20))
            f = forecast([prior, reading(-1, 15), reading(0, 20)], 20)
            self.assertEqual((f["span_hours"], f["sample_count"], f["rate_percent_per_hour"]), (1, 2, 5))
        sliding = [reading(-i / 60, 0, reset=24 - i / 60) for i in range(35, -1, -1)]
        self.assertIsNone(run(sliding, 0))
        # A reading at/after its own reset cannot seed a forecast, even if it
        # occurred before the cache's reset and is within the reset tolerance.
        self.assertIsNone(run([reading(-1, 10, reset=0), reading(0, 20, reset=0)], 20, reset=1/60))

    def test_series_identity_and_unusable_readings(self):
        rows = [reading(-2, 10), reading(0, 20)]
        self.assertEqual(forecast(rows, 20)["rate_percent_per_hour"], 5)
        for different in (reading(-2, 10, "Weekly"), reading(-2, 10, provider="test-provider:backup")):
            self.assertIsNone(run([different, rows[1]], 20))
        for blocker in (reading(-1, 15, reset=None), reading(-1, None)):
            self.assertIsNone(run([rows[0], blocker, rows[1]], 20))
        self.assertIsNone(run([rows[0], reading(-1, 15), reading(-1, 16), rows[1]], 20))
        # Timestamp spelling changes, not actual epoch identity.
        self.assertEqual(run([{**rows[0], "reset_at": rows[0]["reset_at"].replace("+00:00", "Z")}, rows[1]], 20), run(rows, 20))
        for reset in (None, 0, -1):
            self.assertIsNone(run(rows, 20, reset=reset))
        for bad in (True, float("nan"), float("inf"), -1, 101):
            self.assertIsNone(run(rows, bad))


class HistoryIntegration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / qh.HISTORY_FILENAME
        path = mock.patch.object(qh, "_history_path", return_value=str(self.path))
        path.start()
        self.addCleanup(path.stop)
        clock = mock.patch.object(qh, "datetime", mock.Mock(wraps=datetime, now=lambda *_: NOW))
        clock.start()
        self.addCleanup(clock.stop)
        self.addCleanup(qh._MEMO.clear)

    def record(self, providers, at):
        return qh.record_readings(providers, time_at(at).isoformat())

    def annotate(self, providers, at=0, now=NOW):
        return qh.attach_forecasts({"providers": providers, "fetched_at": time_at(at).isoformat()}, now)["providers"]

    def test_cached_reads_are_not_freshened_and_old_entries_prune(self):
        self.path.write_text(json.dumps({"readings": [reading(-41 * 24, 1)]}), encoding="utf-8")
        stamp = time_at(-0.25).isoformat()
        saved = {"fetched_at": stamp, "windows": [win("Today", 20)]}
        record = {"other-provider": saved, "bad": {"stale": True, "windows": [win("Today", 70)]},
                  "missing": {"windows": [win("Today", True)]},
                  "future": {"fetched_at": time_at(1).isoformat(), "windows": [win("Today", 30)]}}
        self.assertEqual(self.record(record, 0), 1)
        self.assertEqual(self.record(record, 0), 0)
        self.assertEqual([(r["provider"], r["ts"]) for r in qh.load_history()], [("other-provider", stamp)])

    def test_busy_lock_skips_append_instead_of_overwriting(self):
        providers = {"p": {"windows": [win("Today", 20)]}}
        with mock.patch.object(qh, "LOCK_TIMEOUT_S", 0.05), \
                qh.advisory_file_lock(str(self.path) + ".lock", float("inf")) as held:
            self.assertTrue(held)
            self.assertEqual(self.record(providers, 0), 0)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.record(providers, 0), 1)

    def test_concurrent_processes_keep_every_append(self):
        import multiprocessing
        ctx = multiprocessing.get_context("fork")
        procs = [ctx.Process(target=self.record, args=({f"p{i}": {"windows": [win("Today", i)]}}, 0))
                 for i in range(8)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(10)
        qh._MEMO.clear()
        self.assertEqual(sorted(r["provider"] for r in qh.load_history()), [f"p{i}" for i in range(8)])

    def test_actual_claude_observation_stamp_and_stale_flag(self):
        def record(at, used, stale=False):
            stamp = time_at(at).isoformat()
            row = {"observed_at": stamp, "windows": [win("Today", used)]}
            if stale:
                row["stale"] = True
            return {"anthropic": row}
        older = record(-0.5, 10)
        current = record(0, 12)
        self.assertEqual(self.record(older, -0.25), 1)
        self.assertEqual(self.record(older, 0), 0)
        self.assertEqual(self.record(current, 0), 1)
        r = self.annotate(current)["anthropic"]
        self.assertEqual(r["windows"][0]["forecast"]["rate_percent_per_hour"], 4)
        r["stale"] = True
        self.assertEqual(self.record(current, 0), 0)
        self.assertNotIn("forecast", self.annotate(current)["anthropic"]["windows"][0])
        # Human-readable details text is never parsed for observation timestamps.
        details_only = {"details": [f"Observed {time_at(-0.5).isoformat()} · 5s old · shared cache"]}
        self.assertEqual(qh.observed_at(details_only, NOW), NOW)

    def test_nested_accounts_and_singleton_switch_do_not_share_samples(self):
        def account(id, used):
            return {"id": id, "windows": [win("Session", used)]}
        first = {"openai-codex": {"accounts": [account("a", 10), account("b", 50), account(None, 0)]}}
        latest = {"openai-codex": {"accounts": [account("b", 50), account("a", 20), account(None, 20)]}}
        self.assertEqual(self.record(first, -0.5), 2)
        self.assertEqual(self.record(latest, 0), 2)
        accounts = self.annotate(latest)["openai-codex"]["accounts"]
        self.assertEqual(accounts[0]["windows"][0]["forecast"]["rate_percent_per_hour"], 0)
        self.assertEqual(accounts[1]["windows"][0]["forecast"]["rate_percent_per_hour"], 20)
        self.assertNotIn("forecast", accounts[2]["windows"][0])
        for key in ("openai-codex", "other-provider"):
            prior = {key: account("c", 20)}
            current = {key: account("d", 30)}
            self.assertEqual(self.record(prior, -0.5), 1)
            self.assertEqual(self.record(current, 0), 1)
            self.assertNotIn("forecast", self.annotate(current)[key]["windows"][0])

    def test_dynamic_counter_labels_match_existing_history_without_changing_display(self):
        old = reading(-0.5, 0, "Daily · 50 / 50 left", provider="counter-provider")
        self.path.write_text(json.dumps({"readings": [old]}), encoding="utf-8")
        label = "Daily · 49.0/50 LEFT"
        latest = win(label, 2)
        record = {"counter-provider": {"windows": [latest]}}
        self.assertEqual(self.record(record, 0), 1)
        self.assertEqual(self.record({"counter-provider": {"windows": [win("Daily · 49/50 left", 2)]}}, 0), 0)
        self.annotate(record)
        self.assertEqual(latest["label"], label)
        self.assertEqual(latest["forecast"]["rate_percent_per_hour"], 4)
        self.assertEqual(qh.canonical_window_label("Daily 1 · 49 / 50 left"), "Daily 1")
        self.assertEqual(qh.canonical_window_label("Daily · 49 / 50 left now"), "Daily · 49 / 50 left now")
        duplicate = win("Daily · 48 / 50 left", 4)
        record["counter-provider"]["windows"].append(duplicate)
        self.assertEqual(self.record(record, 0), 0)
        self.annotate(record)
        self.assertNotIn("forecast", latest)
        self.assertNotIn("forecast", duplicate)

    def test_explicit_window_key_survives_label_change(self):
        for at, label, used in ((-0.5, "Old name", 10), (0, "New name", 12)):
            current = win(label, used, key="daily-quota")
            providers = {"p": {"windows": [current]}}
            self.assertEqual(self.record(providers, at), 1)
        self.annotate(providers)
        self.assertEqual(current["forecast"]["rate_percent_per_hour"], 4)
        self.assertEqual(current["label"], "New name")

    def test_generated_and_collision_accounts_are_display_only(self):
        def record(**fields):
            return {"windows": [win("Today", 20)], **fields}
        providers = {
            "p:__invalid-1": record(),
            "p:a#2": record(account_id="a"),
            "p:a#3": record(),
            "p:b": record(account_id="b#2"),
            "p": record(id="__invalid-limit"),
            "openai-codex": {"accounts": [record(id="__invalid-1"), record(id="a#2")]},
        }
        records = list(qh.quota_records(providers))
        self.assertEqual(len(records), 8)
        self.assertTrue(all(aid is None for _, _, aid, _ in records))
        # Even old history written before ambiguity was rejected cannot seed estimates.
        rows = [reading(t, 20, provider=p, account_id=aid)
                for p, aid in [("p:__invalid-1", ""), ("p:a#2", "a"), ("p:a#3", ""),
                               ("p:b", "b#2"), ("p", "__invalid-limit"), ("openai-codex:a#2", "a#2")]
                for t in (-0.5, 0)]
        self.path.write_text(json.dumps({"readings": rows}), encoding="utf-8")
        self.assertEqual(self.record(providers, 0), 0)
        self.annotate(providers)
        for _, r, _, _ in records:
            for w in r.get("windows", []):
                self.assertNotIn("forecast", w)
        self.assertIsNone(qh.forecast_window(win("Today", 20), rows, "p:b", NOW, account_id="b#2"))

    def test_legacy_codex_rows_cannot_seed_any_current_account(self):
        self.path.write_text(json.dumps({"readings": [reading(-0.5, 10, "Session", provider="openai-codex")]}), encoding="utf-8")
        row = {"windows": [win("Session", 20)]}
        self.assertEqual(self.record({"openai-codex": row}, 0), 0)
        row = {**row, "account_id": "current"}
        self.assertEqual(self.record({"openai-codex": row}, 0), 1)
        self.assertNotIn("forecast", self.annotate({"openai-codex": row})["openai-codex"]["windows"][0])

    def test_identical_reset_and_label_split_across_flat_accounts(self):
        for at, used in ((-0.5, 10), (0, 20)):
            providers = {"p:a": {"windows": [win("Today", used)]},
                         "p:b": {"windows": [win("Today", 50)]}}
            self.assertEqual(self.record(providers, at), 2)
        out = self.annotate(providers)
        self.assertEqual(out["p:a"]["windows"][0]["forecast"]["rate_percent_per_hour"], 20)
        self.assertEqual(out["p:b"]["windows"][0]["forecast"]["rate_percent_per_hour"], 0)
        # Reusing a formerly annotated payload cannot retain a stale arrow.
        self.assertNotIn("forecast", self.annotate(providers, now=time_at(1))["p:a"]["windows"][0])

    def test_append_only_jsonl_compacts_only_above_watermark(self):
        import tempfile as tf

        with mock.patch.object(qh, "MAX_ENTRIES", 3), mock.patch.object(qh, "COMPACT_WATERMARK", 5):
            self.assertEqual(self.record({"p0": {"windows": [win("Today", 10)]}}, -0.4), 1)
            inode_before = self.path.stat().st_ino
            with mock.patch.object(tf, "mkstemp", side_effect=AssertionError("unexpected rewrite")):
                for i in range(1, 5):
                    self.assertEqual(self.record({f"p{i}": {"windows": [win("Today", 10 + i)]}}, -0.4 + i * 0.05), 1)
            self.assertEqual(self.path.stat().st_ino, inode_before)
            self.assertEqual(len(self.path.read_text(encoding="utf-8").splitlines()), 5)
            # Crossing the watermark triggers atomic compaction down to MAX_ENTRIES.
            self.assertEqual(self.record({"p5": {"windows": [win("Today", 15)]}}, 0), 1)
            lines = [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual([r["provider"] for r in lines], ["p3", "p4", "p5"])

    def test_legacy_json_fallback_and_migration(self):
        legacy = self.path.with_name(qh.LEGACY_HISTORY_FILENAME)
        legacy.write_text(json.dumps({"readings": [reading(-0.5, 10, provider="p")]}), encoding="utf-8")
        # Read-only load_history reads legacy JSON without writing JSONL.
        rows = qh.load_history()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["provider"], "p")
        self.assertFalse(self.path.exists())
        self.assertTrue(legacy.exists())
        # Next record_readings migrates to JSONL and removes legacy file.
        self.assertEqual(self.record({"p": {"windows": [win("Today", 20)]}}, 0), 1)
        self.assertTrue(self.path.exists())
        self.assertFalse(legacy.exists())
        out = self.annotate({"p": {"windows": [win("Today", 20)]}})
        self.assertEqual(out["p"]["windows"][0]["forecast"]["rate_percent_per_hour"], 20)

    def test_malformed_jsonl_line_is_skipped_fail_open(self):
        valid = json.dumps(reading(-0.5, 10, provider="p"))
        self.path.write_text(valid + "\n{truncated json\n", encoding="utf-8")
        self.assertEqual(len(qh.load_history()), 1)
        self.assertEqual(self.record({"p": {"windows": [win("Today", 20)]}}, 0), 1)
        out = self.annotate({"p": {"windows": [win("Today", 20)]}})
        self.assertEqual(out["p"]["windows"][0]["forecast"]["rate_percent_per_hour"], 20)

    def test_require_account_id_contract_for_custom_provider(self):
        row = {"require_account_id": True, "windows": [win("Session", 20)]}
        self.assertEqual(self.record({"custom-multi": row}, 0), 0)
        identified = {**row, "account_id": "acct-1"}
        self.assertEqual(self.record({"custom-multi": identified}, 0), 1)

    def test_anthropic_provenance_and_provider_window_seconds(self):
        import importlib
        import sys
        import types

        root = Path(__file__).resolve().parent.parent
        pkg = types.ModuleType("quota_forecast_pkg")
        pkg.__path__ = [str(root)]
        with mock.patch.dict(sys.modules, {"quota_forecast_pkg": pkg}):
            qc = importlib.import_module("quota_forecast_pkg.quota_cache")
            base = importlib.import_module("quota_forecast_pkg.quota_providers.base")
            builtin = importlib.import_module("quota_forecast_pkg.quota_providers.builtin")
            antigravity = importlib.import_module("quota_forecast_pkg.quota_providers.antigravity")
            commandcode = importlib.import_module("quota_forecast_pkg.quota_providers.commandcode")
            copilot = importlib.import_module("quota_forecast_pkg.quota_providers.copilot")
            cursor = importlib.import_module("quota_forecast_pkg.quota_providers.cursor")
            kimi = importlib.import_module("quota_forecast_pkg.quota_providers.kimi")
            minimax = importlib.import_module("quota_forecast_pkg.quota_providers.minimax")
            ollama = importlib.import_module("quota_forecast_pkg.quota_providers.ollama")
            opencode_go = importlib.import_module("quota_forecast_pkg.quota_providers.opencode_go")
            zai = importlib.import_module("quota_forecast_pkg.quota_providers.zai")

        observed_ts = datetime(2026, 12, 10, 11, 30, tzinfo=timezone.utc)
        payload = builtin._ObservedAnthropicPayload(
            {"five_hour": {"utilization": 25, "resets_at": "2026-12-10T16:00:00Z"},
             "seven_day": {"utilization": 50, "resets_at": "2026-12-17T00:00:00Z"}},
            observed_ts.timestamp(),
            True,
        )
        with mock.patch.object(builtin, "_anthropic_usage_payload", return_value=(payload, None)):
            res = builtin._fetch_anthropic_single()
        self.assertEqual(res.observed_at, observed_ts.isoformat())
        self.assertTrue(res.stale)
        self.assertEqual([(w.label, w.window_seconds) for w in res.windows],
                         [("Current session", 18_000), ("Current week", 604_800)])
        rec = qc._result_to_record(res)
        self.assertEqual(rec["observed_at"], observed_ts.isoformat())
        self.assertIs(rec["stale"], True)
        # Nested QuotaAccount preserves observed_at & stale through expansion.
        expanded = qc._expand_accounts("anthropic", qc._result_to_record(base.QuotaResult(
            label="anthropic",
            accounts=[base.QuotaAccount(
                id="work", label="Work",
                windows=[base.QuotaWindow("Current session", 10, window_seconds=18_000)],
                observed_at=observed_ts.isoformat(), stale=True,
            )],
        )))
        self.assertEqual(expanded["anthropic:work"]["observed_at"], observed_ts.isoformat())
        self.assertIs(expanded["anthropic:work"]["stale"], True)

        # Spot-check structured window_seconds across providers.
        codex_res = builtin._parse_codex_payload({
            "rate_limit": {
                "primary_window": {"used_percent": 10, "limit_window_seconds": 18_000},
                "secondary_window": {"used_percent": 20, "limit_window_seconds": 604_800},
            }
        })
        self.assertEqual([w.window_seconds for w in codex_res.windows], [18_000, 604_800])
        cop_wins, _, _ = copilot.parse_usage_payload({
            "quota_snapshots": {"chat": {"percent_remaining": 80}},
        })
        self.assertEqual([w.window_seconds for w in cop_wins], [30 * 86_400])
        cur_wins, _ = cursor.parse_usage({
            "billingCycleStart": 1_700_000_000_000,
            "billingCycleEnd": 1_702_592_000_000,
            "planUsage": {"totalPercentUsed": 12},
        })
        self.assertEqual([w.window_seconds for w in cur_wins], [2_592_000])
        ag_w = antigravity._window({"remainingFraction": 0.5}, "Gemini · 5h", window_seconds=18_000)
        self.assertIsNotNone(ag_w)
        self.assertEqual(ag_w.window_seconds, 18_000)
        cc_w = commandcode._rolling_window({"used": 1, "cap": 10}, "5h", 18_000)
        self.assertIsNotNone(cc_w)
        self.assertEqual(cc_w.window_seconds, 18_000)
        self.assertEqual(kimi._parse_block({"window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"}, "limit": 100, "used": 10}).window_seconds, 18_000)
        kimi_m = kimi._parse_usage_entry("limit_month_total", {"used_ratio": 0.2})
        self.assertIsNotNone(kimi_m)
        self.assertEqual(kimi_m.window_seconds, 30 * 86_400)
        mm_s = minimax._window_for(minimax._FIELD_SESSION_PREFIX, {"current_interval_remaining_percent": 90}, "Session")
        mm_w = minimax._window_for(minimax._FIELD_WEEKLY_PREFIX, {"current_weekly_remaining_percent": 80}, "Weekly")
        self.assertIsNotNone(mm_s)
        self.assertIsNotNone(mm_w)
        self.assertEqual((mm_s.window_seconds, mm_w.window_seconds), (18_000, 604_800))
        self.assertEqual(ollama._windows({"balance_usd": 2, "allowance_usd": 10, "period": {"from": "2026-09-22T00:00:00Z", "until": "2026-10-22T00:00:00Z"}})[0].window_seconds, 30 * 86_400)
        self.assertEqual([w.window_seconds for w in opencode_go.parse_usage_payload({"rollingUsage": {"percent": 10}, "weeklyUsage": {"percent": 20}, "monthlyUsage": {"percent": 30}})], [18_000, 604_800, 30 * 86_400])
        zai_res = zai.parse_quota_payload({"success": True, "data": {"limits": [
            {"type": "TOKENS_LIMIT", "unit": 3, "number": 5, "percentage": 15},
            {"type": "TOKENS_LIMIT", "unit": 6, "number": 1, "percentage": 40},
            {"type": "TIME_LIMIT", "unit": 5, "usage": 100, "currentValue": 10, "percentage": 10},
        ]}})
        self.assertEqual([w.window_seconds for w in zai_res.windows], [18_000, 604_800, 30 * 86_400])
