"""Unit tests for v0.5.0 MomentStore (collection, album metadata, lossless archive)."""
import os
import tempfile
import unittest

from astrbot_plugin_mind_persona.moments import MomentStore


class MomentStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._dir.name, "mind.sqlite3")
        self.store = MomentStore(self.db_path, active_limit=20)

    def tearDown(self) -> None:
        self._dir.cleanup()

    def test_collect_and_verify_source_survives_day_rollover(self) -> None:
        res = self.store.collect(
            "hajimi",
            "雨天躲在转角咖啡工坊喝热可可",
            local_date="2026-12-13",
            source_module="city",
            event_id="city:2026-12-13:ev-01",
            city="上海",
            media_ref="photos/2026-12-13/cocoa.png",
            mood_bg="warm",
            label="转角热可可",
            now_iso="2026-12-13T09:00:00+00:00",
        )
        self.assertFalse(res["duplicate"])
        self.assertIsNone(res["archived_overflow"])
        mid = res["item"]["id"]
        self.assertEqual(res["item"]["status"], "active")
        self.assertEqual(res["item"]["weight"], 1.0)

        # Duplicate event_id is idempotent
        dup = self.store.collect(
            "hajimi",
            "重复收藏测试",
            local_date="2026-12-13",
            source_module="city",
            event_id="city:2026-12-13:ev-01",
        )
        self.assertTrue(dup["duplicate"])
        self.assertEqual(dup["item"]["id"], mid)

        # Source snapshot verification works independently across days
        ver = self.store.verify_source("hajimi", mid)
        self.assertTrue(ver["ok"])
        self.assertEqual(ver["snapshot"]["city"], "上海")
        self.assertEqual(ver["snapshot"]["mood_bg"], "warm")

    def test_21st_moment_archives_oldest_without_deleting_row(self) -> None:
        for i in range(1, 21):
            self.store.collect(
                "hajimi",
                f"生活瞬间 #{i}",
                local_date="2026-12-13",
                source_module="schedule",
                event_id=f"ev-{i:02d}",
                now_iso=f"2026-12-13T10:{i:02d}:00+00:00",
            )
        # Recall #1 so #2 becomes the least-recently-used active item
        first_id = self.store.list_moments("hajimi", status="active")[-1]["id"]
        self.assertTrue(self.store.mark_recalled("hajimi", first_id, now_iso="2026-12-13T12:00:00+00:00"))

        res21 = self.store.collect(
            "hajimi",
            "第21条新瞬间",
            local_date="2026-12-14",
            source_module="manual",
            event_id="ev-21",
            now_iso="2026-12-14T08:00:00+00:00",
        )
        overflow = res21["archived_overflow"]
        self.assertIsNotNone(overflow)
        self.assertEqual(overflow["event_id"], "ev-02")
        self.assertEqual(overflow["status"], "archived")
        self.assertAlmostEqual(overflow["weight"], 0.1)

        counts = self.store.counts("hajimi")
        self.assertEqual(counts["active"], 20)
        self.assertEqual(counts["archived"], 1)
        self.assertEqual(counts["total"], 21)

        # Archived item must never appear in active_for_recall
        recall_ids = {m["id"] for m in self.store.active_for_recall("hajimi", limit=20)}
        self.assertNotIn(overflow["id"], recall_ids)
        self.assertFalse(self.store.mark_recalled("hajimi", overflow["id"]))

        # Restore brings ev-02 back and keeps active pool <= 20
        restored = self.store.restore("hajimi", overflow["id"], now_iso="2026-12-14T09:00:00+00:00")
        self.assertEqual(restored["item"]["status"], "active")
        self.assertIsNotNone(restored["archived_overflow"])
        self.assertEqual(self.store.counts("hajimi")["active"], 20)
        self.assertEqual(self.store.counts("hajimi")["total"], 21)

    def test_manual_archive_and_role_isolation(self) -> None:
        a = self.store.collect("hajimi", "哈基米的瞬间", local_date="2026-12-13")["item"]
        b = self.store.collect("feiyu", "大肥鱼的瞬间", local_date="2026-12-13")["item"]
        self.store.archive("hajimi", a["id"])
        self.assertEqual(self.store.counts("hajimi")["active"], 0)
        self.assertEqual(self.store.counts("hajimi")["archived"], 1)
        self.assertEqual(self.store.counts("feiyu")["active"], 1)
        with self.assertRaises(KeyError):
            self.store.archive("feiyu", a["id"])
        self.assertEqual(len(self.store.list_moments("feiyu", status="active")), 1)
        self.assertEqual(self.store.list_moments("feiyu", status="active")[0]["id"], b["id"])

    def test_validation_rejects_unsafe_paths_and_bad_inputs(self) -> None:
        with self.assertRaises(ValueError):
            self.store.collect("hajimi", "合法摘要", local_date="2026-12-13", media_ref="../secret.txt")
        with self.assertRaises(ValueError):
            self.store.collect("hajimi", "合法摘要", local_date="2026-12-13", media_ref="/etc/passwd")
        with self.assertRaises(ValueError):
            self.store.collect("hajimi", "合法摘要", local_date="2026-12-13", source_module="private_chat")
        with self.assertRaises(ValueError):
            self.store.collect("hajimi", "a" * 81, local_date="2026-12-13")
        with self.assertRaises(ValueError):
            self.store.collect("hajimi", "   ", local_date="2026-12-13")


if __name__ == "__main__":
    unittest.main()
