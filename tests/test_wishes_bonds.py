"""Unit tests for v0.8.0 Wishes & v0.9.0 Bonds / Proactive Sharing Gate."""
import os
import tempfile
import unittest

from astrbot_plugin_mind_persona.wishes_bonds import WishBondStore


class WishBondStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._dir.name, "mind.sqlite3")
        self.store = WishBondStore(self.db_path, max_active_wishes=5)

    def tearDown(self) -> None:
        self._dir.cleanup()

    def test_wish_lifecycle_and_active_cap(self) -> None:
        w = self.store.add_wish(
            "hajimi",
            "雨夜去街角书店待一下午",
            category="quiet_goal",
            origin_ref="moment:1",
            now_iso="2026-12-13T10:00:00+00:00",
        )
        self.assertEqual(w["status"], "active")
        self.assertEqual(w["progress"], 0)

        done = self.store.update_wish_progress(
            "hajimi", w["id"], 100, now_iso="2026-12-20T14:00:00+00:00"
        )
        self.assertEqual(done["status"], "fulfilled")
        self.assertIsNotNone(done["fulfilled_at"])

        # Add 5 active wishes; 6th must fail
        for i in range(5):
            self.store.add_wish("hajimi", f"愿望 {i+1}", category="experience")
        with self.assertRaises(ValueError):
            self.store.add_wish("hajimi", "超出上限的愿望", category="experience")

        # Another role has independent quota
        other = self.store.add_wish("feiyu", "大肥鱼的愿望", category="craft")
        self.assertEqual(other["cid"], "feiyu")

    def test_bond_share_urge_respects_quiet_cooldown_and_archive(self) -> None:
        self.store.record_bond_interaction(
            "hajimi",
            "owner",
            affinity_note="经常一起听雨聊日常",
            shared_moment=False,
            now_iso="2026-12-13T09:00:00+00:00",
        )
        active_m = [{"id": 1, "summary": "转角喝热可可", "archived_at": None}]
        archived_m = [{"id": 2, "summary": "已归档旧事", "archived_at": "2026-12-10T00:00:00+00:00"}]

        # Archived-only moments never trigger sharing
        res_arch = self.store.evaluate_share_urge(
            "hajimi", "owner", active_moments=archived_m, afterglow_intensity=0.9, now_iso="2026-12-13T10:00:00+00:00"
        )
        self.assertFalse(res_arch["should_share"])
        self.assertEqual(res_arch["reason"], "no_active_moment")

        # Quiet solitude blocks sharing even with high afterglow
        res_quiet = self.store.evaluate_share_urge(
            "hajimi", "owner", active_moments=active_m, afterglow_intensity=0.9, quiet_active=True, now_iso="2026-12-13T10:00:00+00:00"
        )
        self.assertFalse(res_quiet["should_share"])
        self.assertEqual(res_quiet["reason"], "quiet_solitude_active")

        # Ready to share when active moment + warm afterglow + not quiet + no cooldown
        res_ok = self.store.evaluate_share_urge(
            "hajimi", "owner", active_moments=active_m, afterglow_intensity=0.8, now_iso="2026-12-13T10:00:00+00:00"
        )
        self.assertTrue(res_ok["should_share"])
        self.assertEqual(res_ok["suggested_moment"]["id"], 1)

        # After sharing, cooldown blocks immediate re-sharing
        self.store.record_bond_interaction(
            "hajimi", "owner", shared_moment=True, cooldown_hours=6.0, now_iso="2026-12-13T10:05:00+00:00"
        )
        res_cd = self.store.evaluate_share_urge(
            "hajimi", "owner", active_moments=active_m, afterglow_intensity=0.9, now_iso="2026-12-13T11:00:00+00:00"
        )
        self.assertFalse(res_cd["should_share"])
        self.assertEqual(res_cd["reason"], "cooldown_active")


if __name__ == "__main__":
    unittest.main()
