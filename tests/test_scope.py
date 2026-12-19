"""Run alongside test_shell.py with unittest discovery.

Import the shared fixture module without importing its TestCase into this
module's namespace or inheriting its test methods.
"""

import inspect
import json
import sqlite3
import types
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import test_shell as base


TARGET = "role/目标角色:42"
OTHER = "role/其他角色:43"
TARGET_VALUE = "目标角色食物证据"
OTHER_VALUE = "其他角色私有食物证据"


class UsernameProxy:
    """Expose only the SDK authentication attribute."""

    def __init__(self, username):
        self.username = username

    def __getattr__(self, name):
        raise AssertionError("Unexpected request attribute: " + name)


class ScopeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = base.ShellTests(methodName="runTest")
        try:
            await self.fixture.asyncSetUp()
        except BaseException:
            self.fixture.doCleanups()
            raise
        self.addCleanup(self.fixture.doCleanups)

        self.plugin = self.fixture.plugin(mode="rank")
        self.plugin._config["only_cid"] = TARGET
        self.plugin._mind.close()
        self.db_path = Path(self.fixture.temp.name) / "scope.sqlite3"
        self.plugin._mind = self.fixture.core.Mind(
            self.db_path, mode="rank"
        )
        self.plugin._db_path = self.db_path

        self.seed_role(TARGET, TARGET_VALUE)
        self.seed_role(OTHER, OTHER_VALUE)

        self.web = types.ModuleType("astrbot.api.web")
        self.web.request = UsernameProxy("panel-admin")
        self.web.json_response = lambda payload: payload
        self.web_patch = patch.dict(
            base.sys.modules, {"astrbot.api.web": self.web}
        )
        self.web_patch.start()
        self.addCleanup(self.web_patch.stop)

    async def asyncTearDown(self):
        await self.fixture.asyncTearDown()

    def seed_role(self, cid, value):
        for day in ("2026-12-10", "2026-12-11", "2026-12-12"):
            self.plugin._mind.record(
                cid,
                day,
                cid + "/" + day,
                "food",
                [value, "普通食物"],
                value,
                "free",
            )
        snapshot = self.plugin._mind.snapshot(cid, base.DAY)
        self.assertTrue(
            any(pref["value"] == value for pref in snapshot["prefs"]),
            "The real store must contain the seeded preference.",
        )
        self.assertTrue(snapshot["recent"])

    def database_state(self):
        uri = self.db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.execute("PRAGMA query_only = ON")
            return tuple(connection.iterdump())

    async def resolve(self, result):
        if inspect.isawaitable(result):
            return await result
        return result

    def assert_no_role_data(self, payload):
        self.assertIsInstance(payload, dict)
        self.assertIs(payload["connected"], False)
        self.assertEqual(payload["cid"], "")
        self.assertEqual(payload["day"], "")
        self.assertEqual(payload["prefs"], [])
        self.assertEqual(payload["recent"], [])
        encoded = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn(TARGET_VALUE, encoded)
        self.assertNotIn(OTHER_VALUE, encoded)

    async def test_exact_scope_accepts_only_one_role(self):
        self.assertTrue(self.plugin._allowed_cid(TARGET))
        for cid in (
            OTHER,
            TARGET + "/child",
            TARGET + " ",
            " " + TARGET,
            TARGET.upper(),
            "",
            None,
            42,
        ):
            with self.subTest(cid=cid):
                self.assertFalse(self.plugin._allowed_cid(cid))

        self.plugin._config["only_cid"] = [TARGET]
        self.assertFalse(self.plugin._allowed_cid(TARGET))

    async def test_other_prepare_and_record_have_no_effect(self):
        before = self.database_state()
        prepared = await self.resolve(
            self.plugin.prepare(OTHER, base.DAY)
        )
        self.assertIsNone(prepared)
        recorded = await self.resolve(
            self.plugin.record(
                OTHER,
                base.DAY,
                "rejected-other-event",
                "food",
                ["普通食物", OTHER_VALUE],
                OTHER_VALUE,
                "free",
            )
        )
        self.assertFalse(recorded)
        self.assertEqual(self.database_state(), before)

        allowed = await self.resolve(
            self.plugin.prepare(TARGET, base.DAY)
        )
        self.assertIsNotNone(allowed)

    async def test_other_management_commands_are_denied_before_store_access(self):
        before = self.database_state()
        with (
            patch.object(
                self.plugin._mind,
                "snapshot",
                side_effect=AssertionError("Out-of-scope snapshot"),
            ),
            patch.object(
                self.plugin._mind,
                "clear",
                side_effect=AssertionError("Out-of-scope clear"),
            ),
        ):
            for action in ("偏好", "近况", "清除", "撤销"):
                with self.subTest(action=action):
                    result = await self.fixture.command(
                        self.plugin, action, OTHER, 1
                    )
                    self.assertRegex(
                        result,
                        r"无权|范围|不允许|未授权|仅允许|限制|不在|只允许",
                    )
                    self.assertNotIn(TARGET_VALUE, result)
                    self.assertNotIn(OTHER_VALUE, result)
        self.assertEqual(self.database_state(), before)

    async def test_logged_in_overview_is_read_only_and_target_only(self):
        # A shared engine's current social role must not override only_cid.
        self.fixture.engine.social_cid = OTHER
        before = self.database_state()
        with patch.object(
            self.plugin._mind,
            "snapshot",
            side_effect=AssertionError("Overview must use read-only SQL"),
        ):
            payload = await self.plugin.overview()

        self.assertEqual(self.database_state(), before)
        self.assertIs(payload["connected"], True)
        self.assertEqual(payload["cid"], TARGET)
        self.assertEqual(payload["day"], base.DAY)
        self.assertLessEqual(len(payload["prefs"]), 3)
        self.assertLessEqual(len(payload["recent"]), 10)
        self.assertTrue(payload["prefs"])
        self.assertTrue(payload["recent"])
        encoded = json.dumps(payload, ensure_ascii=False)
        self.assertIn(TARGET_VALUE, encoded)
        self.assertNotIn(OTHER_VALUE, encoded)
        for pref in payload["prefs"]:
            self.assertIn(pref["kind"], {"food", "use"})
            self.assertIsInstance(pref["value"], str)
            self.assertIsInstance(pref["days"], list)

    async def test_unsigned_overview_has_no_data_or_database_access(self):
        before = self.database_state()
        for username in (None, "", " ", 1, True, {}):
            with self.subTest(username=username):
                self.web.request = UsernameProxy(username)
                with patch(
                    "sqlite3.connect",
                    side_effect=AssertionError("Unsigned database access"),
                ):
                    payload = await self.plugin.overview()
                self.assert_no_role_data(payload)
        self.assertEqual(self.database_state(), before)

    async def test_legacy_authentication_attributes_do_not_authorize(self):
        self.web.request = types.SimpleNamespace(
            username=None,
            is_authenticated=True,
            user=types.SimpleNamespace(is_authenticated=True),
            scope={"user": types.SimpleNamespace(is_authenticated=True)},
            headers={"Authorization": "forged"},
            args={"username": "panel-admin", "cid": TARGET},
        )
        with patch(
            "sqlite3.connect",
            side_effect=AssertionError("Unsigned database access"),
        ):
            payload = await self.plugin.overview()
        self.assert_no_role_data(payload)

    async def test_username_lookup_failure_denies_access(self):
        class BrokenProxy:
            @property
            def username(self):
                raise RuntimeError("No bound request")

        self.assertFalse(self.plugin._web_authenticated(BrokenProxy()))

    async def test_overview_storage_error_reports_disconnected(self):
        self.web.request = UsernameProxy("panel-admin")
        before = self.database_state()
        with patch(
            "sqlite3.connect",
            side_effect=sqlite3.OperationalError("Unavailable"),
        ):
            payload = await self.plugin.overview()
        self.assertIs(payload["connected"], False)
        self.assertEqual(payload["prefs"], [])
        self.assertEqual(payload["recent"], [])
        self.assertEqual(self.database_state(), before)


if __name__ == "__main__":
    unittest.main()
