"""Read-only monitor with real SQLite and auth-schema fixtures, no provider calls."""
import json
import os
import time
import unittest
from unittest.mock import patch

from monitor_fixtures import Home, load

qm = load("quota_monitor")
accounts = load("quota_monitor.accounts")
usage = load("quota_monitor.usage")
trial = load("quota_monitor.trial")


class ScopedMonitor(unittest.TestCase):
    def setUp(self):
        self.h = Home(profiles=("work", "sibling"))
        self.addCleanup(self.h.close)
        os.environ["HERMES_HOME"] = str(self.h.homes["work"])
        self.settings()

    def settings(self, **extra):
        settings = {"monitorEnabled": True, **extra}
        self.h.write("config.yaml", json.dumps({"plugins": {"entries": {"quota": {"settings": settings}}},
                                               "model": {"provider": "anthropic", "default": "fixture-model"}}), "work")

    def test_allowed_boards_read_real_rows_and_do_not_widen_live(self):
        self.settings(monitorKanbanBoards=["default", "team", "missing", "alias"])
        self.h.card("t_default", "blocked", title="default card", block_kind="needs_input")
        self.h.card("t_team", "running", title="team card", board="team")
        self.h.card("t_private", "running", title="private card", board="private")
        base = self.h.root / "kanban" / "boards"
        (base / "private" / "board.json").write_text("{}")
        (base / "team" / "board.json").write_text("{}")
        try:
            (base / "alias").symlink_to(base / "private", target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable")
        before = (self.h.root / "kanban.db").read_bytes()
        snap = qm.snapshot(record_sample=False)
        boards = {b["board"]: b for b in snap["kanban"]["boards"]}
        self.assertEqual(list(boards), ["default", "team", "missing", "alias"])
        self.assertEqual(boards["default"]["cards"][0]["waiting_for"], "input")
        self.assertEqual(boards["team"]["counts"], {"running": 1})
        self.assertEqual(boards["missing"]["error"], "board-not-found")
        self.assertEqual(boards["alias"]["error"], "board-path-refused")
        self.assertEqual(snap["live"]["running"], [])
        self.assertNotIn("t_private", json.dumps(snap))
        self.assertEqual(before, (self.h.root / "kanban.db").read_bytes())
        self.assertFalse((self.h.homes["work"] / "quota_monitor.db").exists())
        self.settings(monitorKanbanBoards=["default", "../private"])
        self.assertFalse(usage.kanban_glance()["available"])
        self.settings(monitorKanbanBoards=["default"])
        with self.assertRaises(trial.TrialError):
            usage.kanban_glance(self.h.homes["sibling"])

    def test_inventory_exports_typed_metadata_and_native_shared_fallback_only(self):
        self.settings(monitorAccountMetadata=True)
        now = time.time()
        hidden = "fixture-value-do-not-disclose"
        def row(**extra):
            return {"id": hidden, "label": hidden, "source": hidden, "access_token": hidden,
                    "refresh_token": hidden, "last_error_message": hidden, "last_error_reason": hidden,
                    "auth_type": "oauth", "priority": 3, **extra}
        local = self.h.write("auth.json", json.dumps({"credential_pool": {"anthropic": [row(priority=4), row(
            priority=1, last_status="exhausted", last_error_reset_at=now+120)]}}), "work")
        self.h.write("auth.json", json.dumps({"credential_pool": {"anthropic": [row()], "openai-codex": [row()],
                     "gemini": [row(auth_type="external_process")]}}))
        self.h.write("auth.json", json.dumps({"credential_pool": {"nous": [row()]}}), "sibling")
        before = local.read_bytes()
        data = qm.accounts_view()
        self.assertTrue(data["metadata"]["available"])
        self.assertEqual([p["profile"] for p in data["profiles"]], ["work"])
        pools = {p["provider"]: p for p in data["pools"]}
        self.assertEqual(set(pools), {"anthropic", "openai-codex"})
        self.assertEqual(pools["anthropic"]["owner"], "work")
        self.assertEqual(pools["openai-codex"]["owner"], "default")
        self.assertTrue(pools["openai-codex"]["shared"])
        self.assertEqual([r["status"] for r in pools["anthropic"]["rows"]], ["exhausted", "unknown"])
        self.assertTrue(all(not p["writable"] for p in pools.values()))
        self.assertNotIn(hidden, json.dumps([data, qm.snapshot(record_sample=False)]))
        self.assertEqual(local.read_bytes(), before)
        self.assertFalse(qm.set_priority("anthropic", "0", 1).get("ok"))
        local.write_text("{malformed")
        data = qm.accounts_view()
        self.assertEqual(data["metadata"]["reason"], "active-account-store-unavailable")
        self.assertFalse(local.with_suffix(".json.corrupt").exists())
        self.settings(monitorAccountMetadata="true")
        with patch.object(accounts, "_auth_pool", side_effect=AssertionError("unexpected auth read")):
            self.assertEqual(qm.accounts_view()["metadata"]["reason"], "account-metadata-disabled")

    def test_usage_retains_real_tokens_without_inventing_cost(self):
        now = time.time()
        self.h.session("fixture", profile="work", started=now-20, last=now, cost=0)
        self.h.usage_row("fixture", profile="work", last_seen=now, cost=0, tokens=22000)
        data = qm.snapshot(record_sample=False)["usage"]
        self.assertTrue(data["today"]["available"])
        self.assertEqual(data["today"]["totals"]["tokens"], 22000)
        self.assertIsNone(data["today"]["totals"]["cost"])
        self.assertEqual(len(data["week"]["days"]), 7)
        self.assertEqual(data["week"]["totals"]["tokens"], 22000)


if __name__ == "__main__":
    unittest.main()
