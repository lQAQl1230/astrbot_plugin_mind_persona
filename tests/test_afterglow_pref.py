import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from astrbot_plugin_mind_persona.afterglow import AfterglowStore
from astrbot_plugin_mind_persona.autonomous_pref import AutonomousPrefStore


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "mind.sqlite3"
        self.glow = AfterglowStore(self.path)
        self.pref = AutonomousPrefStore(self.path)

    def signal(self, item="tea", day="2026-12-01", **kwargs):
        return self.pref.observe_signal("a", "drink", item, local_date=day,
                                        now_iso=day + "T12:00:00Z", **kwargs)

    def test_record_decay_expiry_summary(self):
        row = self.glow.record("a", "warm", 0.8, local_date="2026-12-01",
                               now_iso="2026-12-01T00:00:00Z")
        self.assertEqual(row["expires_at"], "2026-12-02T00:00:00+00:00")
        self.assertEqual(self.glow.current_afterglow("a", now_iso="2026-12-01T12:00:00Z")[0]["effective_intensity"], 0.4)
        self.assertEqual(self.glow.summary_background("a", now_iso="2026-12-01T12:00:00Z")["dominant"], "warm")
        self.assertEqual(self.glow.current_afterglow("a", now_iso="2026-12-02T00:00:00Z"), [])
        self.assertEqual(self.glow.summary_background("b"), {"dominant": None, "effective_intensity": 0.0, "items": []})

    def test_clamps_validation_and_threshold(self):
        row = self.glow.record("a", "calm", 2, local_date="2026-12-01", decay_hours=500,
                               now_iso="2026-12-01T00:00:00")
        self.assertEqual((row["intensity"], row["decay_hours"]), (1.0, 168.0))
        row = self.glow.record("a", "cozy", -5, local_date="2026-12-01", decay_hours=0,
                               now_iso="2026-12-01T00:00:00+00:00")
        self.assertEqual((row["intensity"], row["decay_hours"]), (0.05, 1.0))
        self.assertEqual(len(self.glow.current_afterglow("a", now_iso="2026-12-01T00:30:00Z")), 1)
        for tag in ("", "x" * 33):
            with self.assertRaises(ValueError):
                self.glow.record("a", tag, 1, local_date="2026-12-01")
        with self.assertRaises(ValueError):
            self.glow.record("a", "calm", float("nan"), local_date="2026-12-01")

    def test_timezones_sort_limit_and_isolation(self):
        for cid, tag, value in (("a", "calm", 0.4), ("a", "warm", 0.9), ("b", "focused", 1)):
            self.glow.record(cid, tag, value, local_date="2026-12-01", now_iso="2026-12-01T08:00:00+08:00")
        self.assertEqual(self.glow.current_afterglow("a", now_iso="2026-12-01T00:00:00Z", limit=1)[0]["mood_tag"], "warm")
        self.assertEqual(self.glow.current_afterglow("a", now_iso="2026-11-30T23:00:00Z"), [])
        self.assertEqual(self.glow.current_afterglow("a", limit=0), [])

    def test_narrow_pool_and_silence_rejected(self):
        for day in ("2026-12-01", "2026-12-02"):
            self.assertEqual(self.signal(day=day, pool_size=2), {"accepted": False, "reason": "narrow_pool_noise"})
        for reason in ("draw_miss", "budget_limit", "cooldown", "no_candidate"):
            self.assertEqual(self.signal(explicit=True, silence_reason=reason), {"accepted": False, "reason": "silence_ignored"})
        self.assertEqual(self.pref.list_prefs("a"), [])

    def test_explicit_and_wide_pool_promotion(self):
        self.assertEqual(self.signal(explicit=True)["status"], "formed")
        self.assertEqual(self.signal("coffee", pool_size=4, positive_resonance=True)["status"], "emerging")
        self.assertEqual(self.signal("coffee", pool_size=4, positive_resonance=True)["status"], "emerging")
        self.assertEqual(self.signal("coffee", day="2026-12-02", pool_size=4)["status"], "formed")

    def test_repetition_without_resonance_does_not_form(self):
        self.signal(pool_size=4)
        self.assertEqual(self.signal(day="2026-12-02", pool_size=4)["status"], "emerging")
        self.assertEqual(self.signal(day="2026-12-03", pool_size=4, beat_higher_score=True)["status"], "formed")
        self.assertEqual(self.signal("water", pool_size=2, beat_higher_score=True)["status"], "emerging")
        self.assertEqual(self.signal("water", day="2026-12-02", pool_size=2, beat_higher_score=True)["status"], "emerging")

    def test_decay_shift_and_idempotent_decay(self):
        self.signal(explicit=True)
        self.assertEqual(self.pref.apply_decay_or_shift("a", current_date="2026-12-14")["faded"], [])
        result = self.pref.apply_decay_or_shift("a", current_date="2026-12-15")
        self.assertEqual(result["faded"], ["tea"])
        confidence = self.pref.list_prefs("a")[0]["confidence"]
        self.pref.apply_decay_or_shift("a", current_date="2026-12-16")
        self.assertEqual(self.pref.list_prefs("a")[0]["confidence"], confidence)
        self.signal("coffee", day="2026-12-16", explicit=True)
        result = self.pref.apply_decay_or_shift("a", current_date="2026-12-16", competing_domain="drink", competing_item="coffee")
        self.assertEqual(result["shifted"], ["tea"])
        prefs = {p["item"]: p for p in self.pref.list_prefs("a")}
        self.assertEqual(prefs["tea"]["status"], "shifted")
        self.assertEqual(prefs["coffee"]["shifted_from"], "tea")
        self.assertEqual(len(prefs["tea"]["evidence"]), 1)

    def test_character_domain_isolation_and_filter(self):
        self.signal(explicit=True)
        self.pref.observe_signal("b", "drink", "tea", local_date="2026-12-01", pool_size=4)
        self.pref.observe_signal("a", "hobby", "tea", local_date="2026-12-01", pool_size=4)
        self.assertEqual(len(self.pref.list_prefs("a", status="formed")), 1)
        self.assertEqual(self.pref.list_prefs("b")[0]["status"], "emerging")
        self.pref.apply_decay_or_shift("a", current_date="2026-12-15")
        self.assertEqual(self.pref.list_prefs("b")[0]["status"], "emerging")
        with self.assertRaises(ValueError):
            self.pref.list_prefs("a", status="unknown")

    def test_concurrent_retry_keeps_one_evidence(self):
        with ThreadPoolExecutor(max_workers=5) as executor:
            results = list(executor.map(lambda _: self.signal(explicit=True, source_ref="event:1"), range(5)))
        self.assertEqual(sum(r["accepted"] for r in results), 1)
        self.assertEqual(len(self.pref.list_prefs("a")[0]["evidence"]), 1)

    def test_existing_tables_are_untouched(self):
        from contextlib import closing
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("CREATE TABLE emotion_axis (value INTEGER)")
            conn.execute("INSERT INTO emotion_axis VALUES (42)")
            conn.commit()
        self.signal(explicit=True)
        self.glow.record("a", "warm", 0.8, local_date="2026-12-01")
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT value FROM emotion_axis").fetchall(), [(42,)])


if __name__ == "__main__":
    unittest.main()
