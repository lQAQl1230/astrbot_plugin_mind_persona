import sqlite3
import unittest
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

import test_shell as base

from astrbot_plugin_mind_persona.mind import Mind, rank


TARGET = "role/目标角色:42"
OTHER = "role/其他角色:43"
VALUE = "目标角色食物证据"


class AdminEvent:
    def __init__(self, sender="admin", private=True):
        self.unified_msg_origin = "test:private:admin"
        self.sender = sender
        self.private = private

    def is_private_chat(self):
        return self.private

    def get_sender_id(self):
        return self.sender

    def plain_result(self, text):
        return text


class AdminConfirmationTests(unittest.IsolatedAsyncioTestCase):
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
        self.path = Path(self.fixture.temp.name) / "admin.sqlite3"
        self.plugin._mind = Mind(self.path, mode="rank")
        self.plugin._db_path = self.path
        self.event = AdminEvent()

        for cid in (TARGET, OTHER):
            for offset in (-2, -1, 0):
                day = (
                    date.fromisoformat(base.DAY) + timedelta(days=offset)
                ).isoformat()
                self.plugin._mind.record(
                    cid, day, f"{cid}/{day}", "food",
                    [VALUE, "普通食物"], VALUE, "free",
                )
            prefs = self.plugin._mind.snapshot(cid, base.DAY)["prefs"]
            self.assertEqual(len(prefs), 1)
            self.assertIs(prefs[0]["confirmed"], False)

    async def asyncTearDown(self):
        await self.fixture.asyncTearDown()

    async def command(self, action, cid=TARGET, index=1, event=None):
        return "\n".join([
            str(result)
            async for result in self.plugin.mind_command(
                event or self.event, action, cid, index
            )
        ])

    def database_state(self):
        with closing(sqlite3.connect(self.path)) as connection:
            return tuple(connection.iterdump())

    def confirmed(self, cid=TARGET):
        prefs = self.plugin._mind.snapshot(cid, base.DAY)["prefs"]
        self.assertEqual(len(prefs), 1)
        return prefs[0]["confirmed"]

    async def test_display_and_two_step_confirmation_then_cancellation(self):
        before = self.database_state()
        text = await self.command("偏好")
        self.assertIn("常用，未确认偏爱", text)
        self.assertEqual(self.database_state(), before)

        text = await self.command("设为偏爱")
        self.assertIn("确认设为偏爱", text)
        self.assertIn("120", text)
        self.assertIn("不代表AI内心确认", text)
        self.assertEqual(self.database_state(), before)

        await self.command("确认设为偏爱")
        self.assertIs(self.confirmed(), True)
        self.assertIs(self.confirmed(OTHER), False)
        self.assertIn("管理员已确认偏爱", await self.command("偏好"))

        before = self.database_state()
        text = await self.command("取消偏爱")
        self.assertIn("确认取消偏爱", text)
        self.assertEqual(self.database_state(), before)
        await self.command("确认取消偏爱")
        self.assertIs(self.confirmed(), False)
        self.assertIs(self.confirmed(OTHER), False)

    async def test_confirmation_requires_pending_request(self):
        before = self.database_state()
        await self.command("确认设为偏爱")
        self.assertEqual(self.database_state(), before)
        self.assertIs(self.confirmed(), False)

    async def test_expired_request_does_not_modify_database(self):
        await self.command("设为偏爱")
        self.assertTrue(self.plugin._pending)
        for pending in self.plugin._pending.values():
            pending["expires"] = 0
        before = self.database_state()
        await self.command("确认设为偏爱")
        self.assertEqual(self.database_state(), before)
        self.assertIs(self.confirmed(), False)

    async def test_other_role_and_other_sender_cannot_confirm(self):
        await self.command("设为偏爱")
        before = self.database_state()
        await self.command("确认设为偏爱", cid=OTHER)
        self.assertEqual(self.database_state(), before)
        await self.command(
            "确认设为偏爱", event=AdminEvent(sender="another-admin")
        )
        self.assertEqual(self.database_state(), before)
        self.assertIs(self.confirmed(), False)
        self.assertIs(self.confirmed(OTHER), False)

    async def test_wrong_index_or_action_does_not_confirm(self):
        for action, index in (
            ("确认设为偏爱", 2),
            ("确认取消偏爱", 1),
        ):
            with self.subTest(action=action, index=index):
                await self.command("设为偏爱")
                before = self.database_state()
                await self.command(action, index=index)
                self.assertEqual(self.database_state(), before)
                self.assertIs(self.confirmed(), False)

    async def test_changed_snapshot_invalidates_confirmation(self):
        await self.command("设为偏爱")
        self.assertIs(
            self.plugin._mind.set_confirmed(
                TARGET, base.DAY, "food", VALUE, True
            ),
            True,
        )
        before = self.database_state()
        await self.command("确认设为偏爱")
        self.assertEqual(self.database_state(), before)
        self.assertIs(self.confirmed(), True)

    async def test_missing_role_and_invalid_indices_do_not_modify(self):
        for cid, index in (
            ("", 1),
            (TARGET, 0),
            (TARGET, -1),
            (TARGET, 2),
            (TARGET, True),
        ):
            with self.subTest(cid=cid, index=index):
                before = self.database_state()
                await self.command("设为偏爱", cid=cid, index=index)
                self.assertEqual(self.database_state(), before)
                self.assertFalse(self.plugin._pending)

    async def test_group_chat_cannot_start_confirmation(self):
        before = self.database_state()
        text = await self.command(
            "设为偏爱", event=AdminEvent(private=False)
        )
        self.assertIn("私聊", text)
        self.assertEqual(self.database_state(), before)
        self.assertFalse(self.plugin._pending)

    async def test_paused_and_off_reject_pending_confirmation(self):
        for mode in ("paused", "off"):
            with self.subTest(mode=mode):
                self.plugin._mode = "rank"
                self.plugin._mind.mode = "rank"
                await self.command("设为偏爱")

                self.plugin._mode = mode
                self.plugin._mind.mode = mode
                before = self.database_state()
                await self.command("确认设为偏爱")
                self.assertEqual(self.database_state(), before)

                self.plugin._pending.clear()
                await self.command("设为偏爱")
                self.assertEqual(self.database_state(), before)
                self.assertFalse(self.plugin._pending)


if __name__ == "__main__":
    unittest.main()
