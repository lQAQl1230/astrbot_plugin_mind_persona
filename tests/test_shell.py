"""Run from the common parent with: python -m unittest discover -s astrbot_plugin_mind_persona/tests -p test_shell.py"""

import copy
import importlib.util
import sys
import tempfile
import types
import unittest
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[2]
DAY = "2026-12-13"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(str(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def package(name, path=None):
    module = types.ModuleType(name)
    module.__path__ = [] if path is None else [str(path)]
    return module


class FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        result = cls(2026, 12, 13, 12, tzinfo=timezone.utc)
        return result if tz is None else result.astimezone(tz)


class FakeEvent:
    def __init__(self, private=True, sender="admin-a", origin="private-a"):
        self.private = private
        self.sender = sender
        self.unified_msg_origin = origin

    def is_private_chat(self):
        return self.private

    def get_sender_id(self):
        return self.sender

    def plain_result(self, text):
        return text


class MemoryMind:
    """A deterministic store double for command and lifecycle boundaries."""

    def __init__(self):
        self.snapshots = {}
        self.records = []
        self.clears = []
        self.closed = False

    def snapshot(self, cid, day):
        return copy.deepcopy(
            self.snapshots.get(cid, {"prefs": [], "recent": []})
        )

    def record(self, *args):
        self.records.append(copy.deepcopy(args))
        return True

    def clear(self, cid, day, kind=None, value=None):
        self.clears.append((cid, day, kind, value))
        if kind is None:
            self.snapshots[cid] = {"prefs": [], "recent": []}
        else:
            snapshot = self.snapshots.setdefault(
                cid, {"prefs": [], "recent": []}
            )
            snapshot["prefs"] = [
                pref for pref in snapshot["prefs"]
                if (pref["kind"], pref["value"]) != (kind, value)
            ]

    def close(self):
        self.closed = True


class ShellTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.plugins = []

        # All fake APIs and privately named imports are scoped to this test.
        self.modules_patch = patch.dict(sys.modules)
        self.modules_patch.start()
        self.addCleanup(self.modules_patch.stop)

        astrbot = package("astrbot")
        api = package("astrbot.api")
        event = package("astrbot.api.event")
        filters = types.ModuleType("astrbot.api.event.filter")
        star = types.ModuleType("astrbot.api.star")

        class PermissionType:
            ADMIN = object()

        class Filters:
            @staticmethod
            def on_llm_request(*args, **kwargs):
                def decorate(function):
                    return function
                return decorate

            @staticmethod
            def command(name):
                def decorate(function):
                    function._test_command = name
                    return function
                return decorate

            @staticmethod
            def permission_type(permission):
                def decorate(function):
                    function._test_permission = permission
                    return function
                return decorate

        class Star:
            def __init__(self, context, config):
                pass

        def register(*args, **kwargs):
            return lambda cls: cls

        api.AstrBotConfig = dict
        api.logger = Mock()
        event.AstrMessageEvent = FakeEvent
        event.filter = Filters
        filters.PermissionType = PermissionType
        star.Context = object
        star.Star = Star
        star.StarTools = types.SimpleNamespace(
            get_data_dir=lambda name: Path(self.temp.name) / name
        )
        star.register = register
        astrbot.api = api
        api.event = event
        api.star = star
        event.filter_module = filters
        sys.modules.update({
            "astrbot": astrbot,
            "astrbot.api": api,
            "astrbot.api.event": event,
            "astrbot.api.event.filter": filters,
            "astrbot.api.star": star,
        })
        self.admin_permission = PermissionType.ADMIN

        self.alias = "_mind_shell_test_" + uuid.uuid4().hex
        plugin_dir = ROOT / "astrbot_plugin_mind_persona"
        city_dir = ROOT / "astrbot_plugin_city_life" / "core"
        sys.modules[self.alias] = package(self.alias)
        mind_package = self.alias + ".persona"
        city_package = self.alias + ".city"
        sys.modules[mind_package] = package(mind_package, plugin_dir)
        sys.modules[city_package] = package(city_package, city_dir)

        self.core = load_module(mind_package + ".mind", plugin_dir / "mind.py")
        self.main = load_module(mind_package + ".main", plugin_dir / "main.py")
        self.link = load_module(
            city_package + ".mind_link", city_dir / "mind_link.py"
        )
        self.daily = load_module(
            city_package + ".daily_choices", city_dir / "daily_choices.py"
        )

        self.clock_patches = [
            patch.object(self.main, "datetime", FixedDatetime),
            patch.object(self.main, "ZoneInfo", lambda name: timezone.utc),
        ]
        for clock_patch in self.clock_patches:
            clock_patch.start()
            self.addCleanup(clock_patch.stop)

        self.engine = types.SimpleNamespace(
            mind_api_version=1,
            mind_bridge=None,
            social_cid="role/default",
            tz_name="UTC",
        )
        self.metadata = types.SimpleNamespace(
            activated=True,
            star_cls=types.SimpleNamespace(engine=self.engine),
        )
        self.context = types.SimpleNamespace(
            get_registered_star=Mock(side_effect=lambda name: self.metadata)
        )

    async def asyncTearDown(self):
        for plugin in reversed(self.plugins):
            await plugin.terminate()

    def plugin(self, mode="rank"):
        instance = self.main.MindPlugin(self.context, {"mode": mode})
        self.plugins.append(instance)
        instance._mode = mode
        instance._mind = MemoryMind()
        instance._reconcile()
        return instance

    async def command(self, plugin, action, cid="", index=0, event=None):
        event = FakeEvent() if event is None else event
        results = [
            result async for result in plugin.mind_command(
                event, action, cid, index
            )
        ]
        self.assertEqual(len(results), 1)
        self.assertIsInstance(results[0], str)
        return results[0]

    def seed(self, plugin, cid="role/default"):
        plugin._mind.snapshots[cid] = {
            "prefs": [{
                "kind": "food",
                "value": "私有食物标记",
                "days": ["2026-12-10", "2026-12-11", "2026-12-12"],
            }],
            "recent": [{
                "day": DAY,
                "event_id": "private-event",
                "kind": "food",
                "selected": "私有食物标记",
                "source": "free",
            }],
        }

    async def test_initialize_real_store_is_temporary_and_idempotent(self):
        plugin = self.main.MindPlugin(self.context, {"mode": "observe"})
        self.plugins.append(plugin)
        await plugin.initialize()
        self.assertIsInstance(plugin._mind, self.core.Mind)
        self.assertTrue(
            (Path(self.temp.name) / self.main.PLUGIN_NAME / "mind.sqlite3").is_file()
        )
        self.assertIs(self.engine.mind_bridge, plugin)
        task = plugin._task
        await plugin.initialize()
        self.assertIs(plugin._task, task)
        self.assertIsNotNone(plugin.prepare("arbitrary/角色:42", DAY))
        await plugin.terminate()
        self.assertIsNone(self.engine.mind_bridge)
        self.assertIsNone(plugin._task)
        self.assertTrue(task.done())

    async def test_binding_reconciles_city_hot_reload_and_deactivation(self):
        plugin = self.plugin()
        old_engine = self.engine
        replacement = types.SimpleNamespace(
            mind_api_version=1, mind_bridge=None
        )
        self.metadata.star_cls.engine = replacement
        plugin._reconcile()
        self.assertIsNone(old_engine.mind_bridge)
        self.assertIs(plugin._bound_engine, replacement)
        self.assertIs(replacement.mind_bridge, plugin)

        self.metadata.activated = False
        plugin._reconcile()
        self.assertIsNone(replacement.mind_bridge)
        self.assertIsNone(plugin._bound_engine)
        self.assertIn("未启用", plugin._state)

        self.metadata.activated = True
        plugin._reconcile()
        self.assertIs(replacement.mind_bridge, plugin)

    async def test_plugin_reload_and_foreign_bridge_ownership(self):
        first = self.plugin()
        second = self.plugin()
        self.assertIs(self.engine.mind_bridge, first)
        self.assertIsNone(second._bound_engine)
        self.assertIn("其他心智桥接", second._state)

        await first.terminate()
        second._reconcile()
        self.assertIs(self.engine.mind_bridge, second)

        foreign = object()
        self.engine.mind_bridge = foreign
        second._reconcile()
        self.assertIs(self.engine.mind_bridge, foreign)
        self.assertIsNone(second._bound_engine)
        await second.terminate()
        self.assertIs(self.engine.mind_bridge, foreign)

    async def test_terminate_detaches_closes_and_rejects_late_calls(self):
        plugin = self.plugin()
        store = plugin._mind
        plugin._pending["pending"] = {"expires": 999999999999}
        await plugin.terminate()
        self.assertTrue(store.closed)
        self.assertFalse(plugin._pending)
        self.assertIsNone(self.engine.mind_bridge)
        self.assertIsNone(plugin.prepare("cid", DAY))
        self.assertFalse(
            plugin.record("cid", DAY, "event", "food", ["a", "b"], "a", "free")
        )
        await plugin.terminate()

    async def test_off_does_not_bind_prepare_or_record(self):
        plugin = self.plugin("off")
        store = plugin._mind
        self.assertIsNone(self.engine.mind_bridge)
        self.assertIsNone(plugin.prepare("cid", DAY))
        self.assertFalse(
            plugin.record("cid", DAY, "event", "food", ["a", "b"], "a", "free")
        )
        self.assertEqual(store.records, [])

        plugin._mode = "rank"
        plugin._reconcile()
        self.assertIs(self.engine.mind_bridge, plugin)
        plugin._mode = "off"
        plugin._reconcile()
        self.assertIsNone(self.engine.mind_bridge)

    async def test_remote_missing_and_incompatible_city_are_safe(self):
        plugin = self.plugin()
        for metadata, expected in [
            (None, "未发现城市插件"),
            (
                types.SimpleNamespace(
                    activated=True, star_cls=types.SimpleNamespace()
                ),
                "远程城市暂不支持",
            ),
        ]:
            with self.subTest(expected=expected):
                self.metadata = metadata
                plugin._reconcile()
                self.assertIsNone(self.engine.mind_bridge)
                self.assertIsNone(plugin._bound_engine)
                self.assertIn(expected, plugin._state)
                self.assertIsNone(plugin.prepare("cid", DAY))

        for version in (None, 0, 2, "1", True):
            with self.subTest(version=version):
                candidate = types.SimpleNamespace(mind_bridge=None)
                if version is not None:
                    candidate.mind_api_version = version
                self.metadata = types.SimpleNamespace(
                    activated=True,
                    star_cls=types.SimpleNamespace(engine=candidate),
                )
                plugin._reconcile()
                self.assertIsNone(candidate.mind_bridge)
                self.assertIn("mind_api_version=1", plugin._state)

    async def test_modes_and_prepare_copy_boundary(self):
        plugin = self.plugin()
        self.seed(plugin)
        prepared = plugin.prepare("role/default", DAY)
        self.assertTrue(prepared[1])
        prepared[0][0]["days"].append("2099-01-01")
        self.assertNotIn(
            "2099-01-01",
            plugin._mind.snapshot("role/default", DAY)["prefs"][0]["days"],
        )
        for mode, active, can_record in [
            ("observe", False, True),
            ("rank", True, True),
            ("paused", True, False),
        ]:
            with self.subTest(mode=mode):
                plugin._mode = mode
                self.assertIs(plugin.prepare("cid", DAY)[1], active)
                before = len(plugin._mind.records)
                result = plugin.record(
                    "cid", DAY, "event", "food", ["a", "b"], "a", "free"
                )
                self.assertIs(result, can_record)
                self.assertEqual(
                    len(plugin._mind.records), before + int(can_record)
                )

        for cid, day in [
            ("", DAY), (" ", DAY), (None, DAY),
            ("cid", "2026-2-01"), ("cid", "2026-02-30"),
        ]:
            with self.subTest(cid=cid, day=day):
                self.assertIsNone(plugin.prepare(cid, day))

    async def test_admin_decorator_and_private_preference_view(self):
        # Framework authorization is represented by decorator registration;
        # directly calling a handler cannot exercise AstrBot's dispatcher.
        handler = self.main.MindPlugin.mind_command
        self.assertEqual(handler._test_command, "心智")
        self.assertIs(handler._test_permission, self.admin_permission)

        plugin = self.plugin()
        self.seed(plugin)
        text = await self.command(plugin, "偏好")
        self.assertIn("role/default", text)
        self.assertIn(DAY, text)
        self.assertIn("私有食物标记", text)
        self.assertIn("2026-12-10", text)

    async def test_clear_requires_confirmation_and_preserves_other_role(self):
        plugin = self.plugin()
        self.seed(plugin)
        self.seed(plugin, "other-role")
        store = plugin._mind
        text = await self.command(plugin, "清除")
        self.assertIn("确认清除", text)
        self.assertEqual(store.clears, [])
        self.assertTrue(store.snapshot("role/default", DAY)["prefs"])

        text = await self.command(plugin, "确认清除")
        self.assertIn("已提交", text)
        self.assertEqual(store.clears, [("role/default", DAY, None, None)])
        self.assertEqual(store.snapshot("role/default", DAY)["prefs"], [])
        self.assertTrue(store.snapshot("other-role", DAY)["prefs"])

        text = await self.command(plugin, "确认清除")
        self.assertIn("失效", text)
        self.assertEqual(len(store.clears), 1)

    async def test_confirmation_is_scoped_to_sender_origin_and_role(self):
        plugin = self.plugin()
        self.seed(plugin)
        self.seed(plugin, "other-role")
        await self.command(plugin, "清除")
        for event, cid in [
            (FakeEvent(sender="admin-b"), ""),
            (FakeEvent(origin="private-b"), ""),
            (FakeEvent(), "other-role"),
        ]:
            with self.subTest(sender=event.sender, origin=event.unified_msg_origin, cid=cid):
                text = await self.command(
                    plugin, "确认清除", cid=cid, event=event
                )
                self.assertIn("失效", text)
                self.assertEqual(plugin._mind.clears, [])

        text = await self.command(plugin, "确认清除")
        self.assertIn("已提交", text)

    async def test_expired_changed_or_wrong_action_confirmation_is_rejected(self):
        plugin = self.plugin()
        self.seed(plugin)
        await self.command(plugin, "清除")
        next(iter(plugin._pending.values()))["expires"] = -1
        self.assertIn("失效", await self.command(plugin, "确认清除"))

        await self.command(plugin, "清除")
        plugin._mind.snapshots["role/default"]["recent"].append(
            {"event_id": "changed-after-request"}
        )
        self.assertIn("失效", await self.command(plugin, "确认清除"))

        await self.command(plugin, "清除")
        self.assertIn(
            "失效", await self.command(plugin, "确认撤销", index=1)
        )
        self.assertEqual(plugin._mind.clears, [])

    async def test_revoke_checks_index_and_clears_only_selected_preference(self):
        plugin = self.plugin()
        self.seed(plugin)
        self.assertIn(
            "序号无效", await self.command(plugin, "撤销", index=True)
        )
        self.assertEqual(plugin._pending, {})
        await self.command(plugin, "撤销", index=1)
        self.assertIn(
            "失效", await self.command(plugin, "确认撤销", index=2)
        )
        self.assertEqual(plugin._mind.clears, [])
        await self.command(plugin, "撤销", index=1)
        self.assertIn(
            "已提交", await self.command(plugin, "确认撤销", index=1)
        )
        self.assertEqual(plugin._mind.clears, [
            ("role/default", DAY, "food", "私有食物标记")
        ])

    async def test_group_commands_neither_read_nor_leak_nor_confirm(self):
        plugin = self.plugin()
        self.seed(plugin)
        await self.command(plugin, "清除")
        pending = copy.deepcopy(plugin._pending)
        with patch.object(
            plugin, "_resolve_role", side_effect=AssertionError("group read")
        ), patch.object(
            plugin._mind, "snapshot", side_effect=AssertionError("group read")
        ):
            for action in (
                "状态", "偏好", "近况", "清除", "确认清除", "撤销", "确认撤销"
            ):
                with self.subTest(action=action):
                    text = await self.command(
                        plugin, action, event=FakeEvent(private=False), index=1
                    )
                    self.assertEqual(text, "心智管理仅支持管理员私聊。")
                    self.assertNotIn("私有食物标记", text)
                    self.assertNotIn("private-event", text)
        self.assertEqual(plugin._pending, pending)
        self.assertEqual(plugin._mind.clears, [])

    async def test_missing_default_role_and_bad_timezone_fail_closed(self):
        plugin = self.plugin()
        self.engine.social_cid = None
        self.assertIn("无法确认角色", await self.command(plugin, "偏好"))
        self.assertIn("全为空白", await self.command(plugin, "偏好", cid=" "))
        self.engine.tz_name = ""
        self.assertIn(
            "tz_name", await self.command(plugin, "偏好", cid="explicit-role")
        )
        self.assertEqual(plugin._mind.clears, [])

    def food_context(self, day=DAY):
        return {
            "seed": "arbitrary/角色:42",
            "day": day,
            "hour": 12,
            "mood": "neutral",
            "_mind_emotion_ok": True,
            "home": False,
            "busy": False,
            "rain": False,
            "sick": False,
            "care": False,
            "temp_swing": 0,
        }

    def food_state(self):
        return {"favorites": [], "recent_foods": []}

    async def test_real_food_same_price_ranking_is_reachable_and_attaches(self):
        names = [food[0] for food in self.daily.FOODS]
        self.assertGreater(len(names), 1)
        start = date(2026, 1, 1)
        found = None

        for offset in range(366):
            day = (start + timedelta(days=offset)).isoformat()
            base_ctx = self.food_context(day)
            baseline = self.daily._food(
                self.food_state(), base_ctx, "lunch", 100
            )
            for preferred in names:
                bridge = Mock()
                bridge.prepare.return_value = (
                    [{
                        "kind": "food",
                        "value": preferred,
                        "confirmed": True,
                        "days": [
                            (start - timedelta(days=n)).isoformat()
                            for n in range(1, 8)
                        ],
                    }],
                    True,
                    self.core.rank,
                )
                unconfirmed = copy.deepcopy(bridge.prepare.return_value[0])
                for pref in unconfirmed:
                    pref["confirmed"] = False
                self.assertEqual(
                    self.core.rank(unconfirmed, "food", names), names
                )
                engine = types.SimpleNamespace(mind_bridge=bridge)
                ctx = self.food_context(day)
                session = self.link.prepare(
                    engine, "arbitrary/角色:42", day
                )
                self.assertIsNotNone(session)
                ctx["_mind"] = session
                actual = self.daily._food(
                    self.food_state(), ctx, "lunch", 100
                )
                self.assertEqual(actual[1], baseline[1])
                self.assertLess(actual[1], 100)
                if actual[0] != baseline[0]:
                    found = (day, baseline, actual, ctx, session, bridge)
                    break
            if found is not None:
                break

        self.assertIsNotNone(
            found,
            "No real-menu equal-price preference swap was reachable in 366 dates",
        )
        day, baseline, actual, ctx, session, bridge = found
        draft = session["drafts"]["lunch"]
        self.assertEqual(draft["options"], [baseline[0], actual[0]])
        self.assertEqual(draft["selected"], actual[0])
        self.assertEqual(draft["source"], "guided")
        self.assertEqual(draft["kind"], "food")

        event = {
            "key": day + ":lunch",
            "kind": "meal",
            "day": day,
            "source": "choices",
            "operation_key": "committed-operation",
        }
        original_event = copy.deepcopy(event)
        self.link.attach(ctx, "lunch", event)
        self.assertEqual(event, original_event)
        self.assertNotIn("lunch", session["drafts"])
        self.assertEqual(session["events"][event["key"]], draft)
        bridge.record.assert_not_called()

        self.link.record_committed(
            session, "arbitrary/角色:42", day, [event, copy.deepcopy(event)]
        )
        bridge.record.assert_called_once_with(
            "arbitrary/角色:42",
            day,
            "committed-operation",
            "food",
            [baseline[0], actual[0]],
            actual[0],
            "guided",
        )

    async def test_real_food_does_not_rank_outside_eligible_window(self):
        scenarios = [
            {"mood": "positive"},
            {"mood": "negative"},
            {"mood": "tired"},
            {"_mind_emotion_ok": False},
            {"sick": True},
            {"care": True},
            {"busy": True},
            {"rain": True},
            {"temp_swing": 8},
        ]
        for changes in scenarios:
            with self.subTest(changes=changes):
                ctx = self.food_context()
                ctx.update(changes)
                forbidden_rank = Mock(
                    side_effect=AssertionError("ranking outside eligible window")
                )
                ctx["_mind"] = {
                    "active": True,
                    "rank": forbidden_rank,
                    "prefs": [],
                    "drafts": {},
                    "events": {},
                }
                baseline_ctx = {
                    key: value for key, value in ctx.items() if key != "_mind"
                }
                baseline = self.daily._food(
                    self.food_state(), baseline_ctx, "lunch", 100
                )
                actual = self.daily._food(
                    self.food_state(), ctx, "lunch", 100
                )
                self.assertEqual(actual, baseline)
                forbidden_rank.assert_not_called()
                self.assertEqual(ctx["_mind"]["drafts"], {})

        ctx = self.food_context()
        forbidden_rank = Mock(
            side_effect=AssertionError("ranking snack or zero-cost fallback")
        )
        ctx["_mind"] = {
            "active": True,
            "rank": forbidden_rank,
            "prefs": [],
            "drafts": {},
            "events": {},
        }
        self.daily._food(self.food_state(), ctx, "snack-afternoon", 100)
        fallback = self.daily._food(self.food_state(), ctx, "lunch", 1)
        self.assertEqual(fallback[1], 0)
        forbidden_rank.assert_not_called()
        self.assertEqual(ctx["_mind"]["drafts"], {})


if __name__ == "__main__":
    unittest.main()
