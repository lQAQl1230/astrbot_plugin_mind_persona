import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from astrbot_plugin_mind_persona.mind import Mind, rank


class MindTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "mind.sqlite"
        self.mind = Mind(self.path)

    def record(
        self, day, event_id, value="tea", cid="role",
        kind="food", source="free", options=None, selected=None,
    ):
        return self.mind.record(
            cid, day, event_id, kind,
            options if options is not None else [value, "alternative"],
            selected if selected is not None else value,
            source,
        )

    def prefs(self, day, cid="role"):
        return self.mind.snapshot(cid, day)["prefs"]

    def activate(self, value="tea", kind="food"):
        self.record("2026-12-01", value + "-1", value, kind=kind)
        self.record("2026-12-02", value + "-2", value, kind=kind)

    def test_isolation_restart_and_replay(self):
        self.activate()
        self.assertEqual(len(self.prefs("2026-12-02")), 1)
        self.assertEqual(self.prefs("2026-12-02", "other"), [])
        self.mind = Mind(self.path)
        self.assertFalse(self.record("2026-12-02", "tea-2"))
        self.assertEqual(
            self.prefs("2026-12-02")[0]["days"],
            ["2026-12-01", "2026-12-02"],
        )
        self.assertTrue(self.record("2026-12-02", "tea-2", cid="other"))
        self.assertEqual(self.prefs("2026-12-02", "other"), [])

    def test_learning_eligibility(self):
        self.record("2026-12-01", "guided", source="guided")
        self.record("2026-12-02", "forced", source="forced")
        self.record("2026-12-03", "single", options=["tea"])
        self.record(
            "2026-12-04", "second", options=["alternative", "tea"]
        )
        self.assertFalse(
            self.record("2026-12-05", "unfinished", selected="missing")
        )
        self.assertEqual(self.prefs("2026-12-05"), [])
        self.record("2026-12-05", "first")
        self.record("2026-12-05", "same-day")
        self.assertEqual(self.prefs("2026-12-05"), [])
        self.record("2026-12-06", "next-day")
        self.assertEqual(len(self.prefs("2026-12-06")), 1)

    def test_modes(self):
        self.activate()
        prefs = self.prefs("2026-12-02")
        self.assertIs(prefs[0]["confirmed"], False)
        self.assertEqual(rank(prefs, "food", ["water", "tea"]), ["water", "tea"])
        self.assertTrue(
            self.mind.set_confirmed("role", "2026-12-02", "food", "tea", True)
        )
        self.mind = Mind(self.path, "paused")
        self.assertFalse(
            self.mind.set_confirmed("role", "2026-12-03", "food", "tea", False)
        )
        self.record("2026-12-03", "paused", value="coffee")
        prefs = self.prefs("2026-12-03")
        self.assertIs(prefs[0]["confirmed"], True)
        self.assertEqual(rank(prefs, "food", ["water", "tea"]), ["tea", "water"])
        self.mind = Mind(self.path, "rank")
        self.record("2026-12-04", "coffee-1", value="coffee")
        self.assertEqual(len(self.prefs("2026-12-04")), 1)
        self.record("2026-12-05", "coffee-2", value="coffee")
        self.assertEqual(len(self.prefs("2026-12-05")), 2)
        absent = Path(self.directory.name) / "absent" / "off.sqlite"
        disabled = Mind(absent, "off")
        self.assertFalse(disabled.record("", "", "", "", [], "", ""))
        self.assertFalse(
            disabled.set_confirmed("role", "2026-12-05", "food", "tea", True)
        )
        disabled.clear("", "")
        self.assertEqual(disabled.snapshot("", ""), {"prefs": [], "recent": []})
        self.assertFalse(absent.exists())

    def test_concurrent_dedup_and_daily_vote(self):
        def duplicate(index):
            return self.record("2026-12-01", "same")

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(duplicate, range(24)))
        self.assertEqual(sum(results), 1)

        def independent(index):
            return self.record("2026-12-02", f"event-{index}")

        with ThreadPoolExecutor(max_workers=8) as executor:
            self.assertTrue(all(executor.map(independent, range(24))))
        self.assertEqual(
            self.prefs("2026-12-02")[0]["days"],
            ["2026-12-01", "2026-12-02"],
        )
        recent = self.mind.snapshot("role", "2026-12-02")["recent"]
        self.assertEqual(len(recent), 10)
        self.assertTrue(
            all(
                set(item) == {"day", "kind", "selected", "source", "learned"}
                for item in recent
            )
        )

    def test_clear_blocks_history_and_current_day(self):
        self.activate()
        self.mind.clear("role", "2026-12-02", "food", "tea")
        self.mind = Mind(self.path)
        self.assertFalse(self.record("2026-12-02", "tea-2"))
        self.record("2026-12-02", "new-current")
        self.assertEqual(self.prefs("2026-12-02"), [])
        self.record("2026-12-03", "new-1")
        self.assertEqual(self.prefs("2026-12-03"), [])
        self.record("2026-12-04", "new-2")
        self.assertEqual(len(self.prefs("2026-12-04")), 1)
        self.mind.clear("role", "2026-12-04")
        self.assertEqual(self.prefs("2026-12-04"), [])

    def test_kind_clear_preserves_other_kind(self):
        for day, suffix in (("2026-12-01", "1"), ("2026-12-02", "2")):
            self.assertTrue(self.record(day, "tea-" + suffix))
            self.assertTrue(
                self.record(day, "book-" + suffix, value="book", kind="use")
            )
        self.mind.clear("role", "2026-12-02", "food")
        self.assertEqual(
            [(p["kind"], p["value"]) for p in self.prefs("2026-12-02")],
            [("use", "book")],
        )

    def test_window_and_expiry(self):
        self.record("2026-12-01", "old")
        self.record("2026-12-08", "outside-window")
        self.assertEqual(self.prefs("2026-12-08"), [])
        self.record("2026-12-09", "within-window")
        self.assertEqual(len(self.prefs("2026-12-09")), 1)
        self.assertEqual(len(self.prefs("2026-12-22")), 1)
        self.assertEqual(self.prefs("2026-12-23"), [])
        self.record("2026-12-23", "fresh")
        self.assertEqual(self.prefs("2026-12-23"), [])

    def test_three_preferences_keep_original_order(self):
        for number, value in enumerate(["a", "b", "c", "d"]):
            first = 1 + number * 2
            self.record(f"2026-12-{first:02d}", value + "-1", value=value)
            self.record(f"2026-12-{first + 1:02d}", value + "-2", value=value)
        self.assertEqual(
            [preference["value"] for preference in self.prefs("2026-12-08")],
            ["a", "b", "c"],
        )

    def test_validation_and_rollback(self):
        self.assertFalse(self.record("2026-12-01", "empty", cid=""))
        self.assertFalse(self.record("2026-12-01", "bad-kind", kind="chat"))
        self.assertFalse(self.record("2026-12-01", "duplicate", options=["tea", "tea"]))
        self.assertFalse(self.record("2026-02-30", "bad-date"))
        self.assertFalse(self.record("2026-12-01", "bad-source", source="unknown"))
        self.record("2026-12-03", "current")
        self.assertFalse(self.record("2026-12-02", "backwards"))
        with self.assertRaises(ValueError):
            self.mind.snapshot("role", "2026-12-02")
        with self.assertRaises(ValueError):
            self.mind.clear("role", "2026-12-02")
        with self.assertRaises(ValueError):
            self.mind.clear("role", "2026-12-03", value="tea")
        self.assertEqual(self.prefs("2026-12-03"), [])

    def test_recent_has_selected_and_keeps_latest_ten_in_order(self):
        for number in range(12):
            self.assertTrue(
                self.record(
                    f"2026-12-{number + 1:02d}",
                    f"recent-{number}",
                    value=f"choice-{number}",
                    source="guided",
                )
            )
        recent = self.mind.snapshot("role", "2026-12-12")["recent"]
        self.assertEqual(
            recent,
            [
                {
                    "day": f"2026-12-{number + 1:02d}",
                    "kind": "food",
                    "selected": f"choice-{number}",
                    "source": "guided",
                    "learned": 0,
                }
                for number in range(2, 12)
            ],
        )

    def test_event_history_expires_but_dedup_survives_restart(self):
        self.assertTrue(self.record("2026-12-01", "expired-event"))
        self.assertTrue(self.record("2026-12-02", "boundary-event"))
        self.assertTrue(self.record("2026-12-03", "retained-event"))
        self.assertTrue(
            self.record("2026-12-01", "other-role-event", cid="other")
        )
        before = self.mind.snapshot("role", "2026-12-15")
        self.assertTrue(before["prefs"])
        self.assertTrue(
            any("2026-12-03" in pref["days"] for pref in before["prefs"])
        )
        boundary = self.mind.snapshot("role", "2026-12-16")
        recent = boundary["recent"]
        self.assertEqual([item["day"] for item in recent], ["2026-12-03"])
        self.assertTrue(boundary["prefs"])
        self.assertTrue(
            any("2026-12-03" in pref["days"] for pref in boundary["prefs"])
        )
        self.assertTrue(
            all(
                evidence_day > "2026-12-02"
                for pref in boundary["prefs"]
                for evidence_day in pref["days"]
            )
        )
        with self.mind._connect() as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT event_id FROM events WHERE cid = ? ORDER BY seq",
                    ("role",),
                ).fetchall()[0]["event_id"],
                "retained-event",
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM events WHERE cid = ? AND day <= ?",
                    ("role", "2026-12-02"),
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM events WHERE cid = ?", ("other",)
                ).fetchone()[0],
                1,
            )
        self.mind = Mind(self.path)
        self.assertFalse(self.record("2026-12-16", "expired-event"))
        self.assertFalse(self.record("2026-12-16", "boundary-event"))
        self.assertTrue(self.mind.snapshot("role", "2026-12-16")["prefs"])
        self.assertTrue(self.record("2026-12-16", "fresh-event"))
        reinforced = self.mind.snapshot("role", "2026-12-16")
        self.assertTrue(reinforced["prefs"])
        self.assertTrue(
            any(
                "2026-12-03" in pref["days"]
                and "2026-12-16" in pref["days"]
                for pref in reinforced["prefs"]
            )
        )
        before_expiry = self.mind.snapshot("role", "2026-12-29")
        self.assertTrue(before_expiry["prefs"])
        self.assertTrue(
            any(
                "2026-12-16" in pref["days"]
                for pref in before_expiry["prefs"]
            )
        )
        self.assertTrue(
            all(
                "2026-12-03" not in pref["days"]
                for pref in before_expiry["prefs"]
            )
        )
        expired = self.mind.snapshot("role", "2026-12-30")
        self.assertEqual(expired["prefs"], [])
        self.assertEqual(expired["recent"], [])
        self.mind = Mind(self.path)
        self.assertFalse(self.record("2026-12-30", "fresh-event"))
        self.assertEqual(self.prefs("2026-12-30"), [])

    def test_clear_redacts_only_matching_selected_and_preserves_dedup(self):
        self.assertTrue(self.record("2026-12-01", "tea-event"))
        self.assertTrue(
            self.record("2026-12-01", "coffee-event", value="coffee")
        )
        self.assertTrue(
            self.record("2026-12-01", "book-event", value="book", kind="use")
        )
        self.assertTrue(
            self.record("2026-12-01", "other-event", cid="other")
        )
        self.mind.clear("role", "2026-12-01", "food", "tea")
        recent = self.mind.snapshot("role", "2026-12-01")["recent"]
        self.assertEqual(
            [item["selected"] for item in recent], ["", "coffee", "book"]
        )
        self.mind = Mind(self.path)
        self.assertFalse(self.record("2026-12-01", "tea-event"))
        self.mind.clear("role", "2026-12-01", "food")
        recent = self.mind.snapshot("role", "2026-12-01")["recent"]
        self.assertEqual([item["selected"] for item in recent], ["", "", "book"])
        self.mind.clear("role", "2026-12-01")
        recent = self.mind.snapshot("role", "2026-12-01")["recent"]
        self.assertEqual([item["selected"] for item in recent], ["", "", ""])
        self.assertFalse(self.record("2026-12-02", "coffee-event", value="coffee"))
        self.assertFalse(
            self.record("2026-12-02", "book-event", value="book", kind="use")
        )
        other = self.mind.snapshot("other", "2026-12-01")["recent"]
        self.assertEqual([item["selected"] for item in other], ["tea"])

    def test_existing_event_ids_migrate_before_history_cleanup(self):
        self.assertTrue(self.record("2026-12-01", "legacy-event"))
        with self.mind._connect() as connection:
            connection.execute("DROP TABLE event_keys")
        self.mind = Mind(self.path)
        self.assertEqual(
            self.mind.snapshot("role", "2026-12-15")["recent"], []
        )
        self.mind = Mind(self.path)
        self.assertFalse(self.record("2026-12-15", "legacy-event"))

    def test_connection_commits_rolls_back_and_closes(self):
        with self.mind._connect() as committed:
            committed.execute(
                "INSERT INTO roles(cid, last_day) VALUES (?, ?)",
                ("committed", "2026-12-01"),
            )
        with self.assertRaisesRegex(Exception, "closed database"):
            committed.execute("SELECT 1")
        with self.assertRaisesRegex(RuntimeError, "abort transaction"):
            with self.mind._connect() as rolled_back:
                rolled_back.execute(
                    "INSERT INTO roles(cid, last_day) VALUES (?, ?)",
                    ("rolled-back", "2026-12-01"),
                )
                raise RuntimeError("abort transaction")
        with self.assertRaisesRegex(Exception, "closed database"):
            rolled_back.execute("SELECT 1")
        with self.mind._connect() as connection:
            self.assertIsNotNone(
                connection.execute(
                    "SELECT 1 FROM roles WHERE cid = ?", ("committed",)
                ).fetchone()
            )
            self.assertIsNone(
                connection.execute(
                    "SELECT 1 FROM roles WHERE cid = ?", ("rolled-back",)
                ).fetchone()
            )
            self.assertEqual(
                connection.execute("PRAGMA busy_timeout").fetchone()[0], 1000
            )

    def test_rank_is_pure_and_moves_once(self):
        prefs = [
            {"kind": "food", "value": "c", "days": [], "confirmed": False},
            {"kind": "food", "value": "b", "days": [], "confirmed": False},
        ]
        options = ["a", "b", "c", "d"]
        self.assertEqual(rank(prefs, "food", options), options)
        self.assertEqual(rank(list(reversed(prefs)), "food", options), options)
        for marker in (None, 0, 1, "true", "false"):
            with self.subTest(confirmed=marker):
                self.assertEqual(
                    rank(
                        [{"kind": "food", "value": "c", "confirmed": marker}],
                        "food", options,
                    ),
                    options,
                )
        self.assertEqual(
            rank([{"kind": "food", "value": "c"}], "food", options), options
        )

        prefs[0]["confirmed"] = True
        self.assertEqual(rank(prefs, "food", options), ["a", "c", "b", "d"])
        self.assertEqual(
            rank(list(reversed(prefs)), "food", options), ["a", "c", "b", "d"]
        )
        self.assertEqual(options, ["a", "b", "c", "d"])
        self.assertEqual(prefs[0]["value"], "c")
        self.assertEqual(prefs[0]["days"], [])
        self.assertIs(prefs[0]["confirmed"], True)
        self.assertIs(prefs[1]["confirmed"], False)
        self.assertEqual(rank(prefs, "use", options), options)
        self.assertIsNot(rank([], "food", options), options)
        self.assertEqual(
            rank(
                [{"kind": "food", "value": "a", "confirmed": True}],
                "food", options,
            ),
            options,
        )
        self.assertEqual(
            rank(
                prefs + [{"kind": "food", "value": "missing", "confirmed": True}],
                "food", options,
            ),
            ["a", "c", "b", "d"],
        )

        prefs[1]["confirmed"] = True
        self.assertEqual(rank(prefs, "food", options), options)
        self.assertEqual(rank(list(reversed(prefs)), "food", options), options)


if __name__ == "__main__":
    unittest.main()
