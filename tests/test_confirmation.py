import copy
import inspect
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

from astrbot_plugin_mind_persona.mind import Mind, rank


DAY = "2026-12-13"
TARGET = "role/目标角色:42"
OTHER = "role/其他角色:43"
VALUE = "目标食物"
SECOND = "另一种食物"


def shifted(days):
    return (date.fromisoformat(DAY) + timedelta(days=days)).isoformat()


class ConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "mind.sqlite3"
        self.mind = Mind(self.path, mode="rank")

    def seed(self, cid=TARGET, value=VALUE, offsets=(-2, -1, 0)):
        for offset in offsets:
            day = shifted(offset)
            self.mind.record(
                cid, day, f"{cid}/{value}/{day}", "food",
                [value, "普通食物"], value, "free",
            )
        self.assertIn(value, [p["value"] for p in self.prefs(cid, day)])

    def prefs(self, cid=TARGET, day=DAY):
        return self.mind.snapshot(cid, day)["prefs"]

    def pref(self, cid=TARGET, value=VALUE):
        return next(p for p in self.prefs(cid) if p["value"] == value)

    def database_state(self):
        with closing(sqlite3.connect(self.path)) as connection:
            return tuple(connection.iterdump())

    def ranked(self, prefs, options=None):
        # Bind semantic arguments by name so positional order is immaterial.
        options = list(options or ["普通食物", VALUE, SECOND])
        values = {
            "options": options,
            "candidates": options,
            "prefs": copy.deepcopy(prefs),
            "preferences": copy.deepcopy(prefs),
            "snapshot": {"prefs": copy.deepcopy(prefs)},
            "kind": "food",
        }
        args = []
        kwargs = {}
        for name, parameter in inspect.signature(rank).parameters.items():
            if name not in values:
                if parameter.default is not inspect.Parameter.empty:
                    continue
                self.fail(f"rank has an unsupported required parameter: {name}")
            if parameter.kind is inspect.Parameter.POSITIONAL_ONLY:
                args.append(values[name])
            else:
                kwargs[name] = values[name]
        return rank(*args, **kwargs)

    def test_old_database_migration_is_idempotent_and_unconfirmed(self):
        old_path = Path(self.temp.name) / "old.sqlite3"
        with closing(sqlite3.connect(old_path)) as connection:
            connection.executescript(
                """
                CREATE TABLE preferences (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    cid TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    value TEXT NOT NULL,
                    last_day TEXT NOT NULL,
                    UNIQUE(cid, kind, value)
                );
                """
            )
            connection.execute(
                """
                INSERT INTO preferences(cid, kind, value, last_day)
                VALUES (?, ?, ?, ?)
                """,
                (TARGET, "food", VALUE, DAY),
            )
            connection.commit()

        for _ in range(2):
            migrated = Mind(old_path, mode="rank")
            with closing(sqlite3.connect(old_path)) as connection:
                columns = connection.execute(
                    "PRAGMA table_info(preferences)"
                ).fetchall()
                confirmed = [row for row in columns if row[1] == "confirmed"]
                self.assertEqual(len(confirmed), 1)
                self.assertEqual(confirmed[0][2].upper(), "INTEGER")
                self.assertEqual(confirmed[0][3], 1)
                self.assertEqual(str(confirmed[0][4]), "0")
                self.assertEqual(
                    connection.execute(
                        "SELECT confirmed FROM preferences WHERE cid = ?",
                        (TARGET,),
                    ).fetchone(),
                    (0,),
                )
            snapshot = migrated.snapshot(TARGET, DAY)
            self.assertTrue(
                all(p["confirmed"] is False for p in snapshot["prefs"])
            )

    def test_confirmation_and_cancellation_preserve_common_use(self):
        self.seed()
        baseline = self.ranked([])
        self.assertIs(self.pref()["confirmed"], False)
        self.assertEqual(self.ranked(self.prefs()), baseline)

        self.assertIs(
            self.mind.set_confirmed(TARGET, DAY, "food", VALUE, True),
            True,
        )
        self.assertIs(self.pref()["confirmed"], True)
        self.assertNotEqual(self.ranked(self.prefs()), baseline)

        self.assertIs(
            self.mind.set_confirmed(TARGET, DAY, "food", VALUE, False),
            True,
        )
        self.assertIs(self.pref()["confirmed"], False)
        self.assertEqual(self.ranked(self.prefs()), baseline)

    def test_role_isolation_and_missing_preference(self):
        self.seed()
        self.seed(OTHER)
        self.assertIs(
            self.mind.set_confirmed(TARGET, DAY, "food", VALUE, True),
            True,
        )
        self.assertIs(self.pref(TARGET)["confirmed"], True)
        self.assertIs(self.pref(OTHER)["confirmed"], False)

        before = self.database_state()
        self.assertIs(
            self.mind.set_confirmed(OTHER, DAY, "food", "不存在", True),
            False,
        )
        self.assertEqual(self.database_state(), before)

    def test_two_matching_confirmations_do_not_depend_on_entry_order(self):
        self.seed(value=VALUE, offsets=(-5, -4, -3))
        self.seed(value=SECOND)
        prefs = self.prefs()
        baseline = self.ranked([])

        self.assertEqual(self.ranked(prefs), baseline)
        self.assertEqual(self.ranked(list(reversed(prefs))), baseline)

        for value in (VALUE, SECOND):
            self.assertIs(
                self.mind.set_confirmed(TARGET, DAY, "food", value, True),
                True,
            )
        prefs = self.prefs()
        self.assertEqual(self.ranked(prefs), baseline)
        self.assertEqual(self.ranked(list(reversed(prefs))), baseline)

    def test_only_literal_true_participates_in_ranking(self):
        self.seed()
        baseline = self.ranked([])
        for invalid in (False, 0, 1, "true", None):
            with self.subTest(confirmed=invalid):
                prefs = copy.deepcopy(self.prefs())
                prefs[0]["confirmed"] = invalid
                self.assertEqual(self.ranked(prefs), baseline)

    def test_expired_preference_cannot_be_confirmed(self):
        self.seed()
        self.mind.set_confirmed(TARGET, DAY, "food", VALUE, True)
        future = shifted(366)
        self.assertFalse(self.mind.snapshot(TARGET, future)["prefs"])
        self.assertIs(
            self.mind.set_confirmed(TARGET, future, "food", VALUE, True),
            False,
        )
        self.assertFalse(self.mind.snapshot(TARGET, future)["prefs"])

    def test_revoke_and_clear_remove_confirmation_with_preference(self):
        self.seed()
        self.seed(OTHER)
        self.mind.set_confirmed(TARGET, DAY, "food", VALUE, True)
        self.mind.set_confirmed(OTHER, DAY, "food", VALUE, True)

        self.mind.clear(cid=TARGET, day=DAY, kind="food", value=VALUE)
        self.assertFalse(self.prefs(TARGET))
        self.assertIs(
            self.mind.set_confirmed(TARGET, DAY, "food", VALUE, True),
            False,
        )
        self.assertIs(self.pref(OTHER)["confirmed"], True)

        self.mind.clear(OTHER, DAY)
        self.assertFalse(self.prefs(OTHER))
        self.assertIs(
            self.mind.set_confirmed(OTHER, DAY, "food", VALUE, True),
            False,
        )

    def test_paused_and_off_do_not_modify_confirmation(self):
        self.seed()
        for mode in ("paused", "off"):
            with self.subTest(mode=mode):
                disabled = Mind(self.path, mode=mode)
                before = self.database_state()
                try:
                    result = disabled.set_confirmed(
                        TARGET, DAY, "food", VALUE, True
                    )
                except (ValueError, TypeError):
                    pass
                else:
                    self.assertIs(result, False)
                self.assertEqual(self.database_state(), before)

    def test_invalid_values_do_not_modify_database(self):
        self.seed()
        valid = [TARGET, DAY, "food", VALUE, True]
        invalid_cases = (
            (0, ""),
            (1, "2026-02-30"),
            (2, "unknown"),
            (3, ""),
            (3, "   "),
            (4, 1),
            (4, "true"),
            (4, None),
        )
        for position, invalid in invalid_cases:
            with self.subTest(position=position, invalid=invalid):
                arguments = valid.copy()
                arguments[position] = invalid
                before = self.database_state()
                try:
                    result = self.mind.set_confirmed(*arguments)
                except (ValueError, TypeError):
                    pass
                else:
                    self.assertIs(result, False)
                self.assertEqual(self.database_state(), before)


if __name__ == "__main__":
    unittest.main()
