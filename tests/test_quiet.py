"""Run with: python -m unittest discover -s astrbot_plugin_mind_persona/tests -p test_quiet.py"""

import copy
import inspect
import json
import socket
import sys
import types
import unittest
from datetime import timezone
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

import test_shell as base


DAY = "2026-12-13"
CID = "role/default"
SLOT = DAY + ":660"
UMO = "test:GroupMessage:123"
REASONS = (
    "sleep",
    "busy",
    "weather",
    "prob_skip",
    "unanswered",
    "offline",
    "no_activity",
    "cooldown",
    "invalid",
    "shared",
)


class QuietTests(unittest.IsolatedAsyncioTestCase):
    plugin = base.ShellTests.plugin

    async def asyncSetUp(self):
        await base.ShellTests.asyncSetUp(self)

        self.network_patches = [
            patch.object(
                socket.socket,
                "connect",
                side_effect=AssertionError("Network access is forbidden"),
            ),
            patch.object(
                socket,
                "create_connection",
                side_effect=AssertionError("Network access is forbidden"),
            ),
        ]
        for guard in self.network_patches:
            guard.start()
            self.addCleanup(guard.stop)

        self.engine.social_cid = CID
        self.mind_config = {
            "mode": "rank",
            "only_cid": self.engine.social_cid,
            "enable_quiet": True,
        }
        self.mind = self.main.MindPlugin(self.context, self.mind_config)
        self.plugins.append(self.mind)
        await self.mind.initialize()

        # The date boundary must follow dynamic life's Shanghai timezone.
        self.shanghai_patch = patch.object(
            self.main, "ZoneInfo", ZoneInfo
        )
        self.shanghai_patch.start()
        self.addCleanup(self.shanghai_patch.stop)

    async def asyncTearDown(self):
        await base.ShellTests.asyncTearDown(self)

    def assert_not_held(self, slot=SLOT):
        self.assertIs(self.mind.quiet_held(CID, slot), False)

    async def test_scope_and_same_slot_hold(self):
        self.assertEqual(self.mind.quiet_scope(), CID)
        self.assert_not_held()

        self.assertIs(self.mind.quiet_note(CID, SLOT, "quiet"), True)
        self.assertIs(self.mind.quiet_held(CID, SLOT), True)
        self.assertIs(
            self.mind.quiet_held(CID, DAY + ":780"), False
        )

    async def test_non_quiet_reasons_do_not_hold(self):
        for reason in REASONS:
            with self.subTest(reason=reason):
                self.mind.quiet_note(CID, SLOT, reason)
                self.assert_not_held()

                self.mind.quiet_note(CID, "", reason)
                self.assert_not_held()

    async def test_invalid_reason_does_not_consume_slot(self):
        for reason in ("", "QUIET", "Quiet", " quiet", "quiet ", "unknown"):
            with self.subTest(reason=reason):
                self.assertIs(
                    self.mind.quiet_note(CID, SLOT, reason), False
                )
                self.assert_not_held()

        self.assertIs(self.mind.quiet_note(CID, SLOT, "quiet"), True)

    async def test_invalid_and_old_slots(self):
        invalid_slots = (
            "",
            "2026-12-12:660",
            "2026-12-14:660",
            DAY,
            DAY + ":",
            DAY + ":-1",
            DAY + ":1440",
            DAY + ":11:00",
            DAY + ":660.0",
            "2026-02-30:660",
        )
        for slot in invalid_slots:
            with self.subTest(slot=slot):
                self.assertIs(self.mind.quiet_held(CID, slot), False)
                self.assertIs(
                    self.mind.quiet_note(CID, slot, "quiet"), False
                )
                self.assert_not_held()

    async def test_wrong_character_is_rejected(self):
        other = CID + "/other"
        self.assertIs(self.mind.quiet_held(other, SLOT), False)
        self.assertIs(self.mind.quiet_note(other, SLOT, "quiet"), False)
        self.assert_not_held()

        self.engine.social_cid = other
        self.assertEqual(self.mind.quiet_scope(), "")
        self.assertIs(self.mind.quiet_note(CID, SLOT, "quiet"), False)
        self.assert_not_held()

    async def test_disabled_off_and_paused(self):
        configurations = (
            {"mode": "rank", "enable_quiet": False},
            {"mode": "off", "enable_quiet": True},
            {"mode": "paused", "enable_quiet": True},
        )
        for configuration in configurations:
            with self.subTest(configuration=configuration):
                config = dict(self.mind_config)
                config.update(configuration)
                plugin = self.main.MindPlugin(self.context, config)
                self.plugins.append(plugin)
                self.mind._detach()
                await plugin.initialize()

                self.assertEqual(plugin.quiet_scope(), "")
                self.assertIs(plugin.quiet_held(CID, SLOT), False)
                self.assertIs(plugin.quiet_note(CID, SLOT, "quiet"), False)

    async def test_shanghai_date_instead_of_utc_date(self):
        class ShanghaiTomorrow(base.FixedDatetime):
            @classmethod
            def now(cls, tz=None):
                result = cls(2026, 12, 13, 17, tzinfo=timezone.utc)
                return result if tz is None else result.astimezone(tz)

        with patch.object(self.main, "datetime", ShanghaiTomorrow):
            self.assertIs(
                self.mind.quiet_note(CID, SLOT, "quiet"), False
            )
            self.assertIs(
                self.mind.quiet_note(
                    CID, "2026-12-14:660", "quiet"
                ),
                True,
            )


class DynamicQuietTests(unittest.IsolatedAsyncioTestCase):
    assert_not_held = QuietTests.assert_not_held
    asyncTearDown = QuietTests.asyncTearDown
    async def asyncSetUp(self):
        await QuietTests.asyncSetUp(self)

        components = types.ModuleType("astrbot.api.message_components")

        class Plain:
            def __init__(self, text):
                self.text = text

        class MessageChain(list):
            pass

        components.Plain = Plain
        core_package = base.package("astrbot.core")
        utils_package = base.package("astrbot.core.utils")
        path_module = types.ModuleType(
            "astrbot.core.utils.astrbot_path"
        )
        from pathlib import Path

        self.private_data_dir = Path(self.temp.name) / "dynamic"
        path_module.get_astrbot_data_path = Mock(
            return_value=str(self.private_data_dir)
        )
        core_package.utils = utils_package
        utils_package.astrbot_path = path_module

        event_module = sys.modules["astrbot.api.event"]
        self.chain_patch = patch.object(
            event_module, "MessageChain", MessageChain, create=True
        )
        self.chain_patch.start()
        self.addCleanup(self.chain_patch.stop)

        self.dynamic_modules_patch = patch.dict(
            sys.modules,
            {
                "astrbot.api.message_components": components,
                "astrbot.core": core_package,
                "astrbot.core.utils": utils_package,
                "astrbot.core.utils.astrbot_path": path_module,
            },
        )
        self.dynamic_modules_patch.start()
        self.addCleanup(self.dynamic_modules_patch.stop)

        dynamic_dir = base.ROOT / "astrbot_plugin_dynamic_life_state"
        dynamic_package = self.alias + ".dynamic"
        dynamic_core = dynamic_package + ".core"
        sys.modules[dynamic_package] = base.package(
            dynamic_package, dynamic_dir
        )
        sys.modules[dynamic_core] = base.package(
            dynamic_core, dynamic_dir / "core"
        )
        self.state_module = base.load_module(
            dynamic_core + ".state", dynamic_dir / "core" / "state.py"
        )
        self.proactive_module = base.load_module(
            dynamic_core + ".proactive",
            dynamic_dir / "core" / "proactive.py",
        )

        self.now = base.FixedDatetime(2026,12,13,12,tzinfo=ZoneInfo("Asia/Shanghai"))
        self.state = self.make_state()

        manager_classes = [
            value
            for value in vars(self.proactive_module).values()
            if inspect.isclass(value)
            and value.__module__ == self.proactive_module.__name__
            and callable(getattr(value, "trigger_once", None))
            and callable(getattr(value, "generate_opener", None))
        ]
        self.assertEqual(
            len(manager_classes), 1,
            "Expected one real proactive manager implementation",
        )
        self.manager = manager_classes[0].__new__(manager_classes[0])

        self.provider = types.SimpleNamespace(
            text_chat=AsyncMock(
                return_value=types.SimpleNamespace(
                    completion_text='{"action":"quiet"}'
                )
            )
        )
        self.dynamic_context = types.SimpleNamespace(
            get_registered_star=Mock(
                return_value=types.SimpleNamespace(
                    activated=True, star_cls=self.mind
                )
            ),
            send_message=AsyncMock(return_value=True),
        )
        self.generator = types.SimpleNamespace(
            is_generating=False,
            generate=AsyncMock(
                side_effect=AssertionError(
                    "Unexpected generation of a daily schedule"
                )
            ),
            _get_persona=AsyncMock(return_value="测试人格"),
            _extract_completion_text=lambda response: response.completion_text,
        )
        self.manager.context = self.dynamic_context
        self.manager.config = {
            "persona_id": CID,
            "enable_quiet": True,
        }
        self.manager.generator = self.generator
        self.manager.data_mgr = types.SimpleNamespace(
            get_current=Mock(return_value=self.state)
        )
        self.manager.should_trigger = Mock(
            return_value=(True, "weekday")
        )
        self.manager._get_proactive_provider = AsyncMock(
            return_value=self.provider
        )

        self.local_state = {}
        self.manager._load_local_state = Mock(
            side_effect=lambda: copy.deepcopy(self.local_state)
        )
        self.manager._save_local_state = Mock(
            side_effect=self.save_local_state
        )
        self.manager._recent_group_context = Mock(
            return_value=([], [], [], True)
        )
        self.manager._collect_fresh_highlights = Mock(
            return_value=([], [])
        )
        self.manager._record_shared_group_post = Mock()

    def save_local_state(self, value):
        self.local_state = copy.deepcopy(value)

    def make_state(self):
        entry_classes = []
        for value in vars(self.state_module).values():
            if not inspect.isclass(value):
                continue
            try:
                parameters = inspect.signature(value).parameters
            except (TypeError, ValueError):
                continue
            if "time" in parameters and "schedule" in parameters:
                entry_classes.append(value)
        self.assertEqual(
            len(entry_classes), 1,
            "Expected one real timeline entry type with time and schedule",
        )

        def construct(cls, supplied):
            parameters = inspect.signature(cls).parameters
            arguments = {}
            for name, parameter in parameters.items():
                if name in supplied:
                    arguments[name] = supplied[name]
                elif parameter.default is inspect.Parameter.empty:
                    if parameter.kind not in (
                        inspect.Parameter.VAR_POSITIONAL,
                        inspect.Parameter.VAR_KEYWORD,
                    ):
                        self.fail(
                            "Missing explicit fixture value for "
                            + cls.__name__ + "." + name
                        )
            return cls(**arguments)

        entry = construct(
            entry_classes[0],
            {
                "time": "11:00-13:00",
                "schedule": "阅读",
                "outfit": "",
                "extra_fields": {},
            },
        )
        return construct(
            self.state_module.LifeState,
            {
                "date": DAY,
                "day": DAY,
                "date_str": DAY,
                "status": "ok",
                "schedule_summary": "中午阅读",
                "timeline": [entry],
                "extra_fields": {},
            },
        )

    def set_response(self, value):
        self.provider.text_chat.return_value = types.SimpleNamespace(
            completion_text=value
        )

    def assert_no_share_consumption(self):
        self.dynamic_context.send_message.assert_not_awaited()
        self.manager._save_local_state.assert_not_called()
        self.manager._record_shared_group_post.assert_not_called()
        self.assertEqual(self.local_state, {})

    async def test_explicit_quiet_and_same_slot_no_second_generation(self):
        self.set_response(json.dumps({"action": "quiet"}))

        await self.manager.trigger_once(self.now, UMO)

        self.provider.text_chat.assert_awaited_once()
        self.assertIs(self.mind.quiet_held(CID, SLOT), True)
        self.assert_no_share_consumption()

        await self.manager.trigger_once(self.now, UMO)

        self.provider.text_chat.assert_awaited_once()
        self.assert_no_share_consumption()

    async def test_normal_share(self):
        self.set_response(
            json.dumps(
                {"action": "share", "text": "正文"},
                ensure_ascii=False,
            )
        )

        result = await self.manager.trigger_once(self.now, UMO)

        self.assertIs(result[0], True)
        self.dynamic_context.send_message.assert_awaited_once()
        sent_umo, chain = (
            self.dynamic_context.send_message.await_args.args
        )
        self.assertEqual(sent_umo, UMO)
        self.assertEqual([part.text for part in chain], ["正文"])
        self.assert_not_held()
        self.assertEqual(self.local_state["today_count"], 1)
        self.assertEqual(self.local_state["last_opener"], "正文")
        self.manager._record_shared_group_post.assert_called_once()

    async def test_malformed_non_json_has_no_effect(self):
        for response in (
            "随便聊一句",
            '{"action":',
            "null",
            "[]",
            '{"action":"unknown"}',
            '{"action":"share"}',
            '{"action":"share","text":""}',
        ):
            with self.subTest(response=response):
                self.set_response(response)

                result = await self.manager.trigger_once(self.now, UMO)

                self.assertIs(result[0], False)
                self.assert_not_held()
                self.assert_no_share_consumption()

    async def test_unavailable_provider_does_not_mean_quiet(self):
        self.manager._get_proactive_provider.return_value = None

        result = await self.manager.trigger_once(self.now, UMO)

        self.assertIs(result[0], False)
        self.provider.text_chat.assert_not_awaited()
        self.assert_not_held()
        self.assert_no_share_consumption()

    async def test_rejected_opportunities_do_not_generate_or_hold(self):
        for reason in (
            "unanswered",
            "no_activity",
            "offline",
            "prob_skip",
        ):
            with self.subTest(reason=reason):
                self.manager.should_trigger.return_value = (False, reason)

                result = await self.manager.trigger_once(self.now, UMO)

                self.assertIs(result[0], False)
                self.provider.text_chat.assert_not_awaited()
                self.assert_not_held()
                self.assert_no_share_consumption()

    async def test_failed_send_does_not_consume_share_or_quiet(self):
        self.set_response(
            json.dumps(
                {"action": "share", "text": "正文"},
                ensure_ascii=False,
            )
        )
        self.dynamic_context.send_message.return_value = False

        result = await self.manager.trigger_once(self.now, UMO)

        self.assertIs(result[0], False)
        self.dynamic_context.send_message.assert_awaited_once()
        self.manager._save_local_state.assert_not_called()
        self.manager._record_shared_group_post.assert_not_called()
        self.assert_not_held()
        self.assertEqual(self.local_state, {})



    def latest(self):
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.mind._db_path)) as conn:
            return conn.execute("SELECT last_reason FROM mind_quiet_state_v1 WHERE cid=?", (CID,)).fetchone()[0]

    async def test_real_schedule_exclusions(self):
        entry = self.state.timeline[0]
        for activity, reason in [("睡觉", "sleep"), ("工作开会", "busy"), ("暴雨预警", "weather"), (" ", "no_activity")]:
            entry.schedule = activity
            await self.manager.trigger_once(self.now, UMO)
            self.assertEqual(self.latest(), reason)
        entry.time = "08:00-09:00"
        await self.manager.trigger_once(self.now, UMO)
        self.assertEqual(self.latest(), "no_activity")
        self.provider.text_chat.assert_not_awaited()
        self.assert_no_share_consumption()
        self.assert_not_held()

    async def test_history_missing_and_unanswered(self):
        self.local_state["last_sent_ts"] = self.now.timestamp() - 86400
        for history, reason in [(([], 3600, 3600, False), "unanswered"), (([],1e9,1e9,True),"offline")]:
            self.manager._recent_group_context.return_value = history
            await self.manager.trigger_once(self.now, UMO)
            self.assertEqual(self.latest(), reason)
        self.dynamic_context.send_message.assert_not_awaited()
        self.manager._save_local_state.assert_not_called()
        self.provider.text_chat.assert_not_awaited()
        self.assert_not_held()

    async def test_control_output_is_not_a_message(self):
        for text in ['{"action":"quiet","text":"x"}','{"action":"share","action":"quiet"}','{"action":"share","text":"我不打扰你了"}','{"action":"share","text":"[QUIET]"}']:
            self.set_response(text)
            await self.manager.trigger_once(self.now, UMO)
            self.assertEqual(self.latest(), "invalid")
            self.assert_not_held()
        self.assert_no_share_consumption()

    async def test_concurrent_attempts_and_owner_query(self):
        import asyncio
        await asyncio.gather(*(self.manager.trigger_once(self.now, UMO) for _ in range(5)))
        self.provider.text_chat.assert_awaited_once()
        self.assertEqual(self.latest(), "quiet")
        self.assert_no_share_consumption()
        event = types.SimpleNamespace(is_admin=lambda:True,is_private_chat=lambda:True,plain_result=lambda text:text)
        result = [x async for x in self.mind.mind_command(event, "安静")]
        self.assertIn("11:00", result[0])
        self.assertTrue(self.mind.quiet_held(CID, SLOT))
        self.assertTrue(self.mind.quiet_note(CID, "", "cooldown"))
        self.assertTrue(self.mind.quiet_held(CID, SLOT))

    async def test_provider_error(self):
        self.provider.text_chat.side_effect = ConnectionError("simulated")
        await self.manager.trigger_once(self.now, UMO)
        self.assertEqual(self.latest(), "offline")
        self.assert_not_held()
        self.assert_no_share_consumption()

    async def test_disabled_uses_original_format(self):
        self.mind_config["enable_quiet"] = False
        self.set_response("原有分享")
        ok, _ = await self.manager.trigger_once(self.now, UMO)
        self.assertTrue(ok)
        self.assertEqual(self.local_state["last_opener"], "原有分享")
        self.assertNotIn("quiet", self.provider.text_chat.await_args.args[0])

    async def test_rebound_during_generation(self):
        async def switch(*args, **kwargs):
            self.engine.social_cid = "different"
            return types.SimpleNamespace(completion_text='{"action":"share","text":"正文"}')
        self.provider.text_chat.side_effect = switch
        await self.manager.trigger_once(self.now, UMO)
        self.assert_no_share_consumption()
        self.engine.social_cid = CID
        self.assert_not_held()


    async def test_scope_lost_before_tick(self):
        self.engine.social_cid = "other"
        self.set_response("原版普通开场")
        await self.manager.trigger_once(self.now, UMO)
        self.provider.text_chat.assert_not_awaited()
        self.assert_no_share_consumption()

    async def test_older_mind_retains_original_path(self):
        self.dynamic_context.get_registered_star.return_value.star_cls = types.SimpleNamespace()
        self.set_response("旧版普通开场")
        ok, _ = await self.manager.trigger_once(self.now, UMO)
        self.assertTrue(ok)
        self.assertEqual(self.local_state["last_opener"], "旧版普通开场")

    async def test_forced_opener_unchanged(self):
        self.set_response("手动触发")
        ok, _ = await self.manager.trigger_once(self.now, UMO, force=True)
        self.assertTrue(ok)
        self.assertEqual(self.local_state["last_opener"], "手动触发")
        self.assert_not_held()

    async def test_quiet_does_not_block_owner_recall(self):
        import test_recall
        self.mind_config["enable_recall"] = True
        self.engine.daily_enabled = True
        self.engine.storage = types.SimpleNamespace(get_setting=Mock(return_value=test_recall.state_with(test_recall.fact(cid=CID))))
        before = self.mind._mind.snapshot(CID, DAY)
        await self.manager.trigger_once(self.now, UMO)
        self.assertTrue(self.mind.quiet_held(CID, SLOT))
        event = types.SimpleNamespace(is_admin=lambda: True, is_private_chat=lambda: True, get_message_str=lambda: "今天玩了什么")
        request = types.SimpleNamespace(system_prompt="主人正在聊天")
        await self.mind.inject_recall(event, request)
        self.assertIn("游戏机", request.system_prompt)
        self.assertEqual(before, self.mind._mind.snapshot(CID, DAY))
        self.assert_no_share_consumption()

if __name__ == "__main__":
    unittest.main()
