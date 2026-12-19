"""Unit tests for v1.0.0 runtime glue (afterglow/auto_pref sync on record & active-only moment recall)."""
import os
import unittest
from types import SimpleNamespace

import test_shell as base


class V1RuntimeGlueTest(base.ShellTests):
    def _make_plugin(self):
        db_path = os.path.join(self.temp.name, "glue_mind.sqlite3")
        plugin = self.main.MindPlugin.__new__(self.main.MindPlugin)
        plugin._config = {"mode": "observe", "only_cid": "hajimi", "enable_recall": True, "enable_quiet": False}
        plugin._mode = "observe"
        plugin._stopping = False
        plugin._fault = ""
        plugin._db_path = db_path
        plugin._mind = self.core.Mind(db_path, mode="observe")
        plugin._moments = self.main.MomentStore(db_path, active_limit=20)
        plugin._afterglow = self.main.AfterglowStore(db_path)
        plugin._auto_prefs = self.main.AutonomousPrefStore(db_path)
        plugin._wishes_bonds = self.main.WishBondStore(db_path)
        engine = SimpleNamespace(social_cid="hajimi", mind_bridge=plugin)
        plugin._bound_engine = engine
        return plugin

    def test_record_syncs_afterglow_and_rejects_narrow_pool_auto_pref(self) -> None:
        plugin = self._make_plugin()
        ok = plugin.record(
            "hajimi",
            "2026-12-13",
            "ev-narrow-1",
            "food",
            ["拉面", "盖饭"],
            "拉面",
            "free",
        )
        self.assertTrue(ok)
        bg = plugin._afterglow.summary_background("hajimi")
        self.assertEqual(bg["dominant"], "warm")
        self.assertEqual(plugin._auto_prefs.list_prefs("hajimi"), [])

    def test_record_wide_pool_with_afterglow_promotes_across_days(self) -> None:
        plugin = self._make_plugin()
        plugin._afterglow.record("hajimi", "warm", 0.8, local_date="2026-12-13", source_ref="ev-boost")
        opts = ["热可可", "拿铁", "抹茶", "美式"]
        self.assertTrue(plugin.record("hajimi", "2026-12-13", "ev-w1", "food", opts, "热可可", "free"))
        self.assertEqual(plugin._auto_prefs.list_prefs("hajimi")[0]["status"], "emerging")
        self.assertTrue(plugin.record("hajimi", "2026-12-14", "ev-w2", "food", opts, "热可可", "free"))
        prefs = plugin._auto_prefs.list_prefs("hajimi", status="formed")
        self.assertEqual(len(prefs), 1)
        self.assertEqual(prefs[0]["item"], "热可可")

    def test_non_free_source_does_not_create_afterglow_or_auto_pref(self) -> None:
        plugin = self._make_plugin()
        opts = ["热可可", "拿铁", "抹茶", "美式"]
        self.assertTrue(plugin.record("hajimi", "2026-12-13", "ev-g1", "food", opts, "热可可", "guided"))
        self.assertEqual(plugin._afterglow.summary_background("hajimi")["items"], [])
        self.assertEqual(plugin._auto_prefs.list_prefs("hajimi"), [])


if __name__ == "__main__":
    unittest.main()
