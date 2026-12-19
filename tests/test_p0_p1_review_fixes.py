"""Regression & boundary tests for P0/P1 independent review polish fixes."""

import sqlite3
import sys
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

import test_v1_1_panel_and_auto as base  # noqa: E402
from astrbot_plugin_mind_persona.policy import read_ingest_stats  # noqa: E402


class P0P1ReviewFixTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = base.V11PanelAndAutoTests(methodName="runTest")
        try:
            await self.fixture.asyncSetUp()
        except BaseException:
            self.fixture.doCleanups()
            raise
        self.addCleanup(self.fixture.doCleanups)
        self.temp = self.fixture.temp

    async def asyncTearDown(self):
        await self.fixture.asyncTearDown()

    def _make_v11_plugin(self, mode="observe"):
        return self.fixture._make_v11_plugin(mode=mode)

    def _seed_stable_auto_pref(self, plugin, first_day="2026-12-11"):
        return self.fixture._seed_stable_auto_pref(plugin, first_day=first_day)
    async def test_two_option_city_choice_tracks_base_learned_vs_auto_accepted(self):
        plugin = self._make_v11_plugin(mode="observe")
        # 2-option free choice (real city_life contract): Mind learns it, auto_prefs filters narrow pool
        ok_narrow = plugin.record(
            "hajimi", "2026-12-13", "city-2opt-1", "food", ["拉面", "盖饭"], "拉面", "free"
        )
        self.assertTrue(ok_narrow)

        stats_after_narrow = plugin._policy_store.get_ingest_stats("hajimi", day="2026-12-13")
        self.assertTrue(stats_after_narrow["recorded"])
        self.assertEqual(
            stats_after_narrow["totals"],
            dict(candidates=1, non_free=0, narrow_pool=1, duplicate=0, accepted=1, error=0, blocked=0),
        )
        self.assertEqual(
            stats_after_narrow["breakdown"],
            dict(base_learned=1, auto_accepted=0),
        )

        # Wide-pool 4-option free choice on another kind ('use') accepted by both base & auto_prefs
        ok_wide = plugin.record(
            "hajimi", "2026-12-13", "city-4opt-1", "use", ["书架", "游戏机", "茶具", "吉他"], "书架", "free"
        )
        self.assertTrue(ok_wide)

        stats_after_wide = plugin._policy_store.get_ingest_stats("hajimi", day="2026-12-13")
        self.assertEqual(
            stats_after_wide["totals"],
            dict(candidates=2, non_free=0, narrow_pool=1, duplicate=0, accepted=2, error=0, blocked=0),
        )
        self.assertEqual(
            stats_after_wide["breakdown"],
            dict(base_learned=2, auto_accepted=1),
        )

    def test_read_ingest_stats_handles_legacy_table_without_breakdown_columns(self):
        db_path = Path(self.temp.name) / "legacy_stats.sqlite3"
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute(
                """
                CREATE TABLE mind_ingest_stats (
                    cid TEXT NOT NULL,
                    local_date TEXT NOT NULL,
                    candidates INTEGER NOT NULL DEFAULT 0,
                    non_free INTEGER NOT NULL DEFAULT 0,
                    narrow_pool INTEGER NOT NULL DEFAULT 0,
                    duplicate INTEGER NOT NULL DEFAULT 0,
                    accepted INTEGER NOT NULL DEFAULT 0,
                    error INTEGER NOT NULL DEFAULT 0,
                    blocked INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(cid, local_date)
                )
                """
            )
            conn.execute(
                """
                INSERT INTO mind_ingest_stats VALUES (
                    'hajimi', '2026-12-13', 3, 1, 1, 0, 1, 0, 0, '2026-12-13T10:00:00+00:00'
                )
                """
            )
        uri = db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            stats = read_ingest_stats(conn, "hajimi", day="2026-12-13")
        self.assertTrue(stats["recorded"])
        self.assertEqual(stats["totals"]["accepted"], 1)
        self.assertEqual(stats["breakdown"], {"base_learned": 0, "auto_accepted": 1})

        # First-time PolicyStore migration must backfill auto_accepted = accepted (no 1 -> 0 drop)
        from astrbot_plugin_mind_persona.policy import PolicyStore
        migrated_store = PolicyStore(db_path)
        stats_after_migrate = migrated_store.get_ingest_stats("hajimi", day="2026-12-13")
        self.assertEqual(stats_after_migrate["breakdown"], {"base_learned": 0, "auto_accepted": 1})

    async def test_post_barrier_explicit_requires_two_days_and_ignores_future_evidence(self):
        plugin = self._make_v11_plugin(mode="observe")
        plugin._policy_store.set("hajimi", "auto", "observe")
        self._seed_stable_auto_pref(plugin, first_day="2026-12-11")
        # Reject then unreject on 2026-12-13 -> barrier set at 2026-12-13
        self.assertTrue(plugin._mind.reject("hajimi", "2026-12-13", "food", "抹茶拿铁"))
        self.assertTrue(plugin._mind.unreject("hajimi", "food", "抹茶拿铁"))

        # Single-day explicit evidence after barrier (2026-12-14) + future evidence (2026-12-16)
        plugin._auto_prefs.observe_signal(
            "hajimi", "food", "抹茶拿铁", local_date="2026-12-14", pool_size=4, explicit=True, source_ref="rec-1"
        )
        plugin._auto_prefs.observe_signal(
            "hajimi", "food", "抹茶拿铁", local_date="2026-12-16", pool_size=4, explicit=True, source_ref="rec-future"
        )
        # On 2026-12-14: future 12-16 ignored, only 1 post-barrier day -> MUST NOT rank yet
        mode_14, _, _, rank_14 = plugin._policy_store.evaluate_with_ranking(
            "hajimi", "2026-12-14", "observe", readonly=True
        )
        self.assertEqual(mode_14, "observe")
        self.assertEqual(rank_14["active_ranking_prefs"], [])

        # On 2026-12-16: now 2 distinct post-barrier days (12-14, 12-16) <= day -> eligible!
        mode_16, _, _, rank_16 = plugin._policy_store.evaluate_with_ranking(
            "hajimi", "2026-12-16", "observe", readonly=True
        )
        self.assertEqual(mode_16, "rank")
        self.assertEqual([p["value"] for p in rank_16["active_ranking_prefs"]], ["抹茶拿铁"])

    async def test_reject_preserves_history_frees_slot_hides_card_and_unreject_never_resurrects(self):
        plugin = self._make_v11_plugin(mode="rank")
        plugin._policy_store.set("hajimi", "manual", "rank")

        # Seed 3 distinct base preferences (filling all 3 slots) and confirm A
        for item, days in (
            ("A面", ("2026-12-08", "2026-12-09")),
            ("B饭", ("2026-12-10", "2026-12-11")),
            ("C汤", ("2026-12-12", "2026-12-13")),
        ):
            for idx, d in enumerate(days):
                self.assertTrue(
                    plugin.record("hajimi", d, f"ev-{item}-{idx}", "food", [item, "普通餐"], item, "free")
                )
        self.assertTrue(plugin._mind.set_confirmed("hajimi", "2026-12-13", "food", "A面", True))

        with closing(sqlite3.connect(plugin._db_path)) as conn:
            before_counts = [
                conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("events", "evidence", "preferences")
            ]

        # Reject A面 via panel endpoint
        with base._web_patch(base.FakeWebRequest("admin", {"action": "reject", "kind": "food", "value": "A面", "cid": "hajimi"})):
            res_rej = await plugin.panel_pref()
        self.assertTrue(res_rej["ok"])

        # History rows preserved (not deleted)
        with closing(sqlite3.connect(plugin._db_path)) as conn:
            after_counts = [
                conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("events", "evidence", "preferences")
            ]
        self.assertEqual(after_counts, before_counts)

        # Top overview cards & snapshot hide rejected A面; active ranking excludes A面
        with base._web_patch(base.FakeWebRequest("admin")):
            ov = await plugin.overview()
        self.assertNotIn("A面", [p["value"] for p in ov["prefs"]])
        self.assertNotIn("A面", [p["value"] for p in ov["ranking"]["active_ranking_prefs"]])
        self.assertIn("A面", [p["value"] for p in ov["ranking"]["rejections"]])
        self.assertNotIn("A面", [p["value"] for p in plugin._mind.snapshot("hajimi", "2026-12-13")["prefs"]])

        # Because A面 was rejected, 1 of the 3 slots is free -> D粥 activates after 2 days!
        for idx, d in enumerate(("2026-12-14", "2026-12-15")):
            self.assertTrue(
                plugin.record("hajimi", d, f"ev-D-{idx}", "food", ["D粥", "普通餐"], "D粥", "free")
            )
        snap_values = [p["value"] for p in plugin._mind.snapshot("hajimi", "2026-12-15")["prefs"]]
        self.assertEqual(snap_values, ["B饭", "C汤", "D粥"])

        # Unreject A面 on 2026-12-15 -> must NOT resurrect old confirmed state or re-enter prefs/ranking
        class Day15Datetime(datetime):
            @classmethod
            def now(cls, tz=None):
                dt = cls(2026, 12, 15, 12, tzinfo=timezone.utc)
                return dt if tz is None else dt.astimezone(tz)

        with patch.object(self.fixture.main, "datetime", Day15Datetime):
            with base._web_patch(base.FakeWebRequest("admin", {"action": "unreject", "kind": "food", "value": "A面", "cid": "hajimi"})):
                res_unrej = await plugin.panel_pref()
        self.assertTrue(res_unrej["ok"], res_unrej)
        self.assertNotIn("A面", [p["value"] for p in plugin._mind.snapshot("hajimi", "2026-12-15")["prefs"]])
        _, _, _, ranking_after_unrej = plugin._policy_store.evaluate_with_ranking(
            "hajimi", "2026-12-15", "rank", readonly=True
        )
        self.assertEqual(ranking_after_unrej["active_ranking_prefs"], [])

        # Free one slot by clearing B饭, then verify A面 needs 2 NEW post-barrier days (not 1!)
        plugin._mind.clear("hajimi", "2026-12-15", "food", "B饭")
        self.assertTrue(
            plugin.record("hajimi", "2026-12-16", "ev-A-new1", "food", ["A面", "普通餐"], "A面", "free")
        )
        self.assertNotIn("A面", [p["value"] for p in plugin._mind.snapshot("hajimi", "2026-12-16")["prefs"]])

        self.assertTrue(
            plugin.record("hajimi", "2026-12-17", "ev-A-new2", "food", ["A面", "普通餐"], "A面", "free")
        )
        snap_after_two = {p["value"]: p for p in plugin._mind.snapshot("hajimi", "2026-12-17")["prefs"]}
        self.assertIn("A面", snap_after_two)
        self.assertFalse(snap_after_two["A面"]["confirmed"])

    async def test_overview_state_matches_eff_mode_before_prepare_and_stays_readonly(self):
        plugin = self._make_v11_plugin(mode="observe")
        plugin._policy_store.set("hajimi", "auto", "observe")
        self._seed_stable_auto_pref(plugin, first_day="2026-12-11")
        # Deliberately keep plugin._mode == 'observe' (before prepare() runs)
        self.assertEqual(plugin._mode, "observe")

        uri = Path(plugin._db_path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            before_dump = tuple(conn.iterdump())

        with patch.object(plugin._mind, "snapshot", side_effect=AssertionError("overview must be read-only")):
            with base._web_patch(base.FakeWebRequest("admin")):
                ov = await plugin.overview()

        with closing(sqlite3.connect(uri, uri=True)) as conn:
            after_dump = tuple(conn.iterdump())

        self.assertEqual(after_dump, before_dump)
        self.assertEqual(ov["policy"], "auto")
        self.assertEqual(ov["effective_mode"], "rank")
        self.assertEqual(ov["mode"], "rank")
        self.assertEqual(ov["state"], "学习并排序")


if __name__ == "__main__":
    unittest.main()
