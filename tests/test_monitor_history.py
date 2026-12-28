"""Quota history, burn rate and the refresh hook (synthetic data, no network).

Run from the repo root:  python -m unittest tests.test_monitor_history
"""

from __future__ import annotations

import sqlite3
import time
import unittest
from copy import deepcopy
from datetime import datetime, timezone
from unittest import mock

from monitor_fixtures import Home, anthropic_record, iso, load

quotas = load("quota_monitor.quotas")
store = load("quota_monitor.store")
qm = load("quota_monitor")


def to_date(ts):
    return datetime.fromtimestamp(ts, timezone.utc)


class HistoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Home()
        self.home.enroll()  # monitor history is written only for an enrolled monitor

    def tearDown(self) -> None:
        self.home.close()

    def _rows(self):
        c = sqlite3.connect(str(self.home.root / "quota_monitor.db"))
        try:
            return c.execute("SELECT ts, provider, window, used, reset FROM quota_history ORDER BY ts, provider, window").fetchall()
        finally:
            c.close()

    def test_unenrolled_monitor_records_nothing(self):
        now = time.time()
        self.home.write("config.yaml", "")  # enrollment removed
        self.home.quota_cache({"anthropic": anthropic_record(20, 30, now + 3600, now + 86400)}, iso(now - 5))
        self.assertEqual(quotas.record_from_cache(), 0)
        self.assertFalse((self.home.root / "quota_monitor.db").exists())

    def test_direct_cache_readers_refuse_before_file_access_when_unenrolled(self):
        self.home.write("config.yaml", "")
        with mock.patch.object(quotas, "read_json", side_effect=AssertionError("cache read")) as read:
            for fn, args in ((quotas.read_cache, ()), (quotas.items_from_cache, ()),
                             (quotas.items_from_cache, ({"providers": {}},))):
                with self.subTest(fn=fn.__name__, args=args):
                    with self.assertRaises(quotas.trial.TrialError) as caught:
                        fn(*args)
                    self.assertEqual(caught.exception.code, "monitor-enrollment-off")
        read.assert_not_called()

    def test_record_from_cache_refuses_sibling_and_outside_home_before_cache_read(self):
        sibling = self.home.root / "profiles" / "sibling"
        sibling.mkdir(parents=True)
        outside = self.home.root.parent / "outside-home"
        with mock.patch.object(quotas, "read_cache", side_effect=AssertionError("cache read")) as read:
            for home in (sibling, outside):
                with self.subTest(home=home):
                    with self.assertRaises(quotas.trial.TrialError) as caught:
                        quotas.record_from_cache(home=home)
                    self.assertEqual(caught.exception.code, "monitor-scope-violation")
        read.assert_not_called()

    def test_cache_is_recorded_once_per_fetch(self):
        now = time.time()
        self.home.quota_cache({"anthropic": anthropic_record(20, 30, now + 3600, now + 86400)}, iso(now - 5))
        self.assertEqual(quotas.record_from_cache(), 2)
        self.assertEqual(quotas.record_from_cache(), 0, "the same cache write is not recorded twice")
        rows = self._rows()
        self.assertEqual([(r[1], r[2], r[3]) for r in rows],
                         [("anthropic", "Current session", 20.0), ("anthropic", "Current week", 30.0)])
        self.assertAlmostEqual(rows[0][4], now + 3600, places=0)

    def test_identical_readings_dedupe_but_keep_a_heartbeat(self):
        now = time.time()
        r = [("anthropic", "Current week", 30.0, now + 86400)]
        self.assertEqual(store.append_readings(r, now=now - 2000), 1)
        self.assertEqual(store.append_readings(r, now=now - 1990), 0, "unchanged within the heartbeat")
        self.assertEqual(store.append_readings(r, now=now), 1, "unchanged but older than the heartbeat")
        self.assertEqual(store.append_readings([("anthropic", "Current week", 31.0, now + 86400)], now=now + 1), 1)

    def test_old_rows_are_pruned(self):
        now = time.time()
        store.append_readings([("anthropic", "Current week", 10.0, None)], now=now - 40 * 86400)
        store.append_readings([("anthropic", "Current week", 11.0, None)], now=now)
        self.assertEqual([r[3] for r in self._rows()], [11.0])

    def test_unavailable_and_missing_windows_are_skipped_and_nested_accounts_keyed(self):
        now = time.time()
        providers = {
            "grok": {"label": "grok", "unavailable_reason": "no-credentials", "windows": []},
            "anthropic:work": dict(anthropic_record(5, 6, now + 60, now + 600), provider="anthropic",
                                   account_label="Work"),
            "openai-codex": {"label": "openai-codex", "unavailable_reason": None, "windows": [],
                             "accounts": [{"id": "home", "label": "Home", "windows": [
                                 {"label": "Session", "used_percent": 40, "reset_at": iso(now + 60)},
                                 {"label": "Weekly", "used_percent": None, "reset_at": None}]}]},
        }
        self.home.quota_cache(providers, iso(now))
        items = {i["provider"]: i for i in quotas.items_from_cache()}
        self.assertEqual(items["anthropic:work"]["base"], "anthropic")
        self.assertIn("openai-codex:home", items)
        quotas.record_from_cache()
        got = {(r[1], r[2]) for r in self._rows()}
        self.assertEqual(got, {("anthropic:work", "Current session"), ("anthropic:work", "Current week"),
                               ("openai-codex:home", "Session")})

    def _forecast_readings(self, now, samples, reset):
        qh = load("quota_history")
        def to_iso(ts):
            return datetime.fromtimestamp(ts, timezone.utc).isoformat()
        for ts, used in samples:
            record = {"anthropic": anthropic_record(used, 30, reset, now + 86400)}
            self.home.quota_cache(record, to_iso(ts))
            with mock.patch.object(qh, "datetime", mock.Mock(wraps=datetime, now=lambda *_: to_date(ts))):
                qh.record_readings(record, to_iso(ts))
        return qh

    def test_main_monitor_and_advice_share_the_latest_observation_and_actual_reset(self):
        now = time.time()
        reset = now + 3600
        qh = self._forecast_readings(now, [(now - 3900, 40), (now - 300, 80)], reset)
        # The old SQLite predictor could use this future sample. The canonical
        # monitor estimate must use exactly the same history as the main card.
        store.append_readings([("anthropic", "Current session", 99.0, reset)], now=now + 30)
        cache = quotas.read_cache()
        primary = qh.attach_forecasts(deepcopy(cache), to_date(now))["providers"]["anthropic"]["windows"][0]["forecast"]
        items = quotas.items_from_cache(cache, at=now)
        burn = quotas.burn(items=items)[0]
        self.assertEqual(primary, {k: burn[k] for k in primary})
        self.assertEqual(burn["per_hour"], 40)
        self.assertTrue(burn["fills_before_reset"])
        self.assertAlmostEqual(burn["eta_full"], now + 1500, places=5)
        advice = load("quota_monitor.advice")
        entry = advice.quota_rows(items, [burn], {})[0]["windows"][0]
        self.assertEqual(entry["burn_pct_per_hour"], primary["rate_percent_per_hour"])
        self.assertEqual(entry["projected_remaining"], 0)
        self.assertEqual(entry["verdict"], "exceeds")
        self.assertTrue(entry["fills_before_reset"])
        for field in ("used", "reset"):
            different = deepcopy(items)
            different[0]["windows"][0][field] += 1
            self.assertIsNone(advice.quota_rows(different, [burn], {})[0]["windows"][0]["full"])
        self.assertEqual(quotas.burn(now + 31 * 60), [])

    def test_monitor_ignores_sqlite_only_estimates_and_new_reset(self):
        now = time.time()
        for ts, used in [(now - 3600, 10), (now, 20)]:
            store.append_readings([("anthropic", "Current session", used, now + 7200)], now=ts)
        self._forecast_readings(now, [(now - 3600, 10)], now + 6900)
        self._forecast_readings(now, [(now, 20)], now + 7200)
        self.assertNotIn("Current session", [b["window"] for b in quotas.burn(now)])

    def test_counter_labels_merge_legacy_and_current_history_without_changing_advice_label(self):
        qh = load("quota_history")
        now = int(time.time()) - 1
        then = now - 3600
        reset = now + 3600
        def providers(left):
            return {"counter-provider": {"windows": [
                {"label": f"Daily · {left} / 50 left", "used_percent": 2 * (50 - left), "reset_at": iso(reset)},
            ]}}
        store.append_readings([("counter-provider", "Daily · 50 / 50 left", 0, reset)], now=then)
        for ts, left in ((then, 50), (now, 49)):
            with mock.patch.object(qh, "datetime", mock.Mock(wraps=datetime, now=lambda *_: to_date(ts))):
                qh.record_readings(providers(left), iso(ts))
        self.home.quota_cache(providers(49), iso(now))
        self.assertEqual(quotas.record_from_cache(), 1)
        self.assertEqual([r[2] for r in self._rows()], ["Daily · 50 / 50 left", "Daily"])
        self.assertEqual(quotas.history(then - 1, now + 1), [
            {"provider": "counter-provider", "window": "Daily", "points": [[then, 0], [now, 2]]},
        ])
        items = quotas.items_from_cache(at=now)
        [burn] = quotas.burn(items=items)
        [entry] = load("quota_monitor.advice").quota_rows(items, [burn], {})[0]["windows"]
        self.assertEqual(burn["window"], "Daily · 49 / 50 left")
        self.assertEqual(entry["window"], burn["window"])
        self.assertEqual(entry["burn_pct_per_hour"], 2)
        self.assertEqual(entry["projected_remaining"], 96)

    def test_monitor_hides_ambiguous_account_history(self):
        now = time.time() - 1
        keys = ("test:stable#2", "test:__invalid-1", "test:stable")
        for key in keys:
            store.append_readings([(key, "Today", 10, None)], now=now - 30)
        self.home.quota_cache({key: {"windows": [{"label": "Today", "used_percent": 20}]} for key in keys}, iso(now))
        self.assertEqual(quotas.record_from_cache(), 1)
        self.assertEqual([h["provider"] for h in quotas.history(now - 60, now + 1)], ["test:stable"])

    def test_history_payload_shape_and_day_clamp(self):
        now = time.time()
        store.append_readings([("anthropic", "Current week", 10.0, None)], now=now - 2 * 86400)
        store.append_readings([("anthropic", "Current week", 12.0, None)], now=now - 60)
        p = qm.history_payload(1)
        self.assertEqual(p["monitor_version"], 1)
        self.assertEqual(p["history"], [{"provider": "anthropic", "window": "Current week", "points": [[p["history"][0]["points"][0][0], 12.0]]}])
        self.assertEqual(qm.history_payload(999)["days"], 31)
        self.assertEqual(len(qm.history_payload(3)["history"][0]["points"]), 2)
        self.assertIn("burn", p)
        self.assertEqual(p["errors"], {})


class RefreshHookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Home()
        self.home.enroll()

    def tearDown(self) -> None:
        self.home.close()

    def test_refresh_appends_history(self):
        qc = load("quota_cache")
        providers_base = load("quota_providers.base")
        fake = {"anthropic": lambda: providers_base.QuotaResult(
            label="anthropic", windows=[providers_base.QuotaWindow(label="Current week", used_percent=42.0)])}
        saved = dict(qc.PROVIDER_FETCHERS)
        qc.PROVIDER_FETCHERS.clear()
        qc.PROVIDER_FETCHERS.update(fake)
        try:
            qc.refresh_quota_cache(budget=5)
        finally:
            qc.PROVIDER_FETCHERS.clear()
            qc.PROVIDER_FETCHERS.update(saved)
        hist = quotas.history(time.time() - 60, time.time() + 60)
        self.assertEqual([(h["provider"], h["window"], h["points"][0][1]) for h in hist],
                         [("anthropic", "Current week", 42.0)])

    def test_refresh_survives_a_broken_history_store(self):
        qc = load("quota_cache")
        (self.home.root / "quota_monitor.db").mkdir()  # sqlite cannot open a directory
        saved = dict(qc.PROVIDER_FETCHERS)
        qc.PROVIDER_FETCHERS.clear()
        try:
            cache = qc.refresh_quota_cache(budget=1)
        finally:
            qc.PROVIDER_FETCHERS.update(saved)
        self.assertIn("fetched_at", cache)


if __name__ == "__main__":
    unittest.main()
