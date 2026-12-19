"""使用真实城市 tick、日常选择和 Mind 的离线集成测试。

夹具只提供城市环境、已拥有的资产，并关闭饮食和购物分支，
使断言集中于游戏机与书架的真实使用选择。使用意愿仍由城市
原有随机算法决定，通过回放日期寻找可达事件，不强制抽签结果。
"""

import importlib
import tempfile
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from astrbot_plugin_mind_persona.mind import Mind, rank
from astrbot_plugin_city_life.core.engine import CityLifeEngine


SHANGHAI_TZ = timezone(timedelta(hours=8))
CORE_PACKAGE = CityLifeEngine.__module__.rsplit(".", 1)[0]
daily_life = importlib.import_module(CORE_PACKAGE + ".daily_life")
daily_choices = importlib.import_module(CORE_PACKAGE + ".daily_choices")
mind_link = importlib.import_module(CORE_PACKAGE + ".mind_link")


class MindBridge:
    """保留实际传参，并直接转发到真实 Mind。"""

    def __init__(self, db_path, mode="observe"):
        self.mind = Mind(str(db_path), mode=mode)
        self.mode = mode
        self.calls = []
        self.prepare_calls = []

    def prepare(self, cid, day):
        self.prepare_calls.append((cid, day))
        snapshot = self.mind.snapshot(cid, day)
        return snapshot["prefs"], self.mode in ("rank", "paused"), rank

    def record(self, cid, day, event_id, kind, options, selected, source):
        self.calls.append({
            "cid": cid,
            "day": day,
            "event_id": event_id,
            "kind": kind,
            "options": list(options),
            "selected": selected,
            "source": source,
        })
        return self.mind.record(
            cid, day, event_id, kind, list(options), selected, source
        )


class MindCityIntegrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.engine = self._new_engine("city")
        self.bridge = MindBridge(self.root / "mind.sqlite3")
        self.engine.mind_bridge = self.bridge

    def _new_engine(self, name):
        directory = self.root / name
        directory.mkdir(parents=True, exist_ok=True)
        engine = CityLifeEngine(
            data_dir=str(directory),
            enable_desktop_toast=False,
        )
        engine.daily_enabled = True
        engine.health_enabled = False
        # 外部情绪插件不参与本文件的测试，也不发送通知或网络请求。
        engine._push_emotion_life_event = lambda *args, **kwargs: None
        return engine

    def _seed_balance(self, engine, cid, balance=100):
        stamp = datetime(2025, 1, 1, tzinfo=SHANGHAI_TZ).isoformat()
        with engine.storage._connect(immediate=True) as conn:
            engine.storage._ensure_wallet(conn, cid, stamp)
            conn.execute(
                "UPDATE wallets SET balance=? WHERE character_id=?",
                (balance, cid),
            )

    def _balance(self, engine, cid):
        return float(engine.storage.get_economy(cid)["wallet"]["balance"])

    def _context(self, cid, now, **changes):
        ctx = {
            "character_id": cid,
            "cid": cid,
            "day": now.strftime("%Y-%m-%d"),
            "hour": now.hour,
            "home": True,
            "busy": False,
            "rain": False,
            "sick": False,
            "care": False,
            "mood": "neutral",
            "temp_swing": 0,
            "balance": 100.0,
            "health_enabled": False,
            "_mind_emotion_ok": mind_link.emotion_ok({"enabled": False}),
        }
        ctx.update(changes)
        return ctx

    def _tick(self, engine, cid, now, **context_changes):
        real_use = daily_choices._use
        ctx = self._context(cid, now, **context_changes)

        def use_owned_assets(state, choice_ctx, daily):
            previous = {
                item["name"]: item.get("last_use")
                for item in state.get("assets", [])
                if isinstance(item, dict) and "name" in item
            }
            state["assets"] = [
                {"name": name, "last_use": previous.get(name)}
                for name in ("游戏机", "书架")
            ]
            return real_use(state, choice_ctx, daily)

        with patch.object(
            engine,
            "get_panel_settings",
            return_value={"enable_ai_autonomy": True},
        ), patch.object(
            daily_life, "_context", return_value=deepcopy(ctx)
        ), patch.object(
            daily_choices, "_eat", return_value=[]
        ), patch.object(
            daily_choices, "_wish", return_value=[]
        ), patch.object(
            daily_choices, "_use", side_effect=use_owned_assets
        ):
            return daily_life.tick(engine, cid, now)

    def _find_free_choice(self, cid):
        self._seed_balance(self.engine, cid)
        start = datetime(2025, 1, 2, 10, tzinfo=SHANGHAI_TZ)
        for offset in range(96):
            now = start + timedelta(days=offset)
            before = len(self.bridge.calls)
            events = self._tick(self.engine, cid, now)
            calls = self.bridge.calls[before:]
            for call in calls:
                if call["kind"] == "use" and call["source"] == "free":
                    self.assertTrue(any(e.get("kind") == "use" for e in events))
                    return now, events, call
        self.fail("96 个城市当地日期内未找到可记录的自由使用事件")

    def _assert_committed(self, events, call):
        matches = [
            event for event in events
            if event.get("operation_key") == call["event_id"]
        ]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["source"], "choices")
        self.assertEqual(matches[0]["day"], call["day"])
        self.assertEqual(matches[0]["kind"], "use")

    def _train_preference(self, bridge, cid, now, value, other):
        for index in (2, 1):
            day = (now - timedelta(days=index)).strftime("%Y-%m-%d")
            accepted = bridge.mind.record(
                cid,
                day,
                "fixture:{}:{}".format(cid, day),
                "use",
                [value, other],
                value,
                "free",
            )
            self.assertTrue(accepted)
        day = now.strftime("%Y-%m-%d")
        prefs = bridge.mind.snapshot(cid, day)["prefs"]
        self.assertTrue(
            any(p["kind"] == "use" and p["value"] == value for p in prefs),
            "两个不同当地日期的城市选择应形成常用记录",
        )
        self.assertTrue(all(p["confirmed"] is False for p in prefs))
        self.assertEqual(rank(deepcopy(prefs), "use", [other, value]), [other, value])
        self.assertTrue(bridge.mind.set_confirmed(cid, day, "use", value, True))
        prefs = bridge.mind.snapshot(cid, day)["prefs"]
        self.assertTrue(
            any(
                p["kind"] == "use" and p["value"] == value
                and p["confirmed"] is True
                for p in prefs
            ),
            "管理员明确确认后才具有排序资格",
        )
        return deepcopy(prefs)

    def test_unicode_roles_are_isolated_and_use_committed_event_ids(self):
        first = "访客🌙/甲"
        second = "Δεύτερος·乙🐉"
        first_now, first_events, first_call = self._find_free_choice(first)
        first_snapshot = deepcopy(
            self.bridge.mind.snapshot(first, first_now.strftime("%Y-%m-%d"))
        )
        second_now, second_events, second_call = self._find_free_choice(second)

        self._assert_committed(first_events, first_call)
        self._assert_committed(second_events, second_call)
        self.assertEqual(first_call["cid"], first)
        self.assertEqual(second_call["cid"], second)
        self.assertTrue(first_snapshot["recent"])
        self.assertTrue(
            self.bridge.mind.snapshot(
                second, second_now.strftime("%Y-%m-%d")
            )["recent"]
        )
        self.assertEqual(
            self.bridge.mind.snapshot(first, first_now.strftime("%Y-%m-%d")),
            first_snapshot,
        )
        untouched = self.bridge.mind.snapshot(
            "尚未互动的角色✨", second_now.strftime("%Y-%m-%d")
        )
        self.assertEqual(untouched["prefs"], [])
        self.assertEqual(untouched["recent"], [])

    def test_explicit_emotion_off_records_and_observe_preserves_city_output(self):
        cid = "观察者🧭"
        self.assertTrue(mind_link.emotion_ok({"enabled": False}))
        now, observed_events, call = self._find_free_choice(cid)

        plain = self._new_engine("plain")
        self._seed_balance(plain, cid)
        plain_events = self._tick(plain, cid, now)

        self.assertEqual(observed_events, plain_events)
        self.assertEqual(self._balance(self.engine, cid), self._balance(plain, cid))
        self.assertEqual(call["selected"], call["options"][0])
        self.assertEqual(call["source"], "free")
        self.assertTrue(
            self.bridge.mind.snapshot(cid, call["day"])["recent"]
        )

    def test_same_day_restart_does_not_repeat_city_or_mind_record(self):
        cid = "重启检查🔁"
        now, _, call = self._find_free_choice(cid)
        before = deepcopy(self.bridge.mind.snapshot(cid, call["day"]))
        balance = self._balance(self.engine, cid)

        restarted = self._new_engine("city")
        restarted_bridge = MindBridge(self.root / "mind.sqlite3")
        restarted.mind_bridge = restarted_bridge

        self.assertEqual(self._tick(restarted, cid, now), [])
        self.assertEqual(
            self._tick(restarted, cid, now + timedelta(hours=1)), []
        )
        self.assertEqual(restarted_bridge.calls, [])
        self.assertEqual(
            restarted_bridge.mind.snapshot(cid, call["day"]), before
        )
        self.assertEqual(self._balance(restarted, cid), balance)

        # 即使桥重复收到同一已提交 operation_key，真实 Mind 也应幂等。
        self.assertFalse(restarted_bridge.record(
            cid, call["day"], call["event_id"], call["kind"],
            call["options"], call["selected"], call["source"],
        ))
        self.assertEqual(
            restarted_bridge.mind.snapshot(cid, call["day"]), before
        )

    def test_restricted_environment_settles_without_learning(self):
        cid = "受限环境🌧"
        now, _, _ = self._find_free_choice(cid)
        restricted = self._new_engine("restricted")
        bridge = MindBridge(self.root / "restricted-mind.sqlite3")
        restricted.mind_bridge = bridge
        self._seed_balance(restricted, cid)

        events = self._tick(restricted, cid, now, rain=True)

        self.assertTrue(any(e.get("kind") == "use" for e in events))
        self.assertEqual(bridge.calls, [])
        self.assertEqual(bridge.mind.snapshot(cid, now.strftime("%Y-%m-%d"))["recent"], [])

        # 同时验证 Mind 自身拒绝 forced 来源积累偏好。
        for offset in (0, 1):
            day = (now + timedelta(days=offset)).strftime("%Y-%m-%d")
            bridge.mind.record(
                cid, day, "forced:{}".format(offset), "use",
                ["游戏机", "书架"], "书架", "forced",
            )
        self.assertEqual(bridge.mind.snapshot(cid, day)["prefs"], [])

    def test_bridge_exceptions_do_not_interrupt_city_settlement(self):
        cid = "故障隔离🛠"
        now, expected, _ = self._find_free_choice(cid)

        for failing_method in ("prepare", "record"):
            with self.subTest(failing_method=failing_method):
                engine = self._new_engine("failure-" + failing_method)
                bridge = MindBridge(
                    self.root / ("failure-" + failing_method + ".sqlite3")
                )
                engine.mind_bridge = bridge
                self._seed_balance(engine, cid)
                with patch.object(
                    bridge, failing_method, side_effect=RuntimeError("fixture")
                ) as failing:
                    actual = self._tick(engine, cid, now)
                self.assertTrue(failing.called)
                self.assertEqual(actual, expected)
                self.assertEqual(self._balance(engine, cid), 100.0)
                self.assertEqual(self._tick(engine, cid, now), [])

    def test_rank_changes_real_asset_choice_without_reinforcing_guidance(self):
        cid = "排序验证🎮"
        now, original_events, original = self._find_free_choice(cid)
        first, preferred = original["options"]
        self.assertNotEqual(first, preferred)

        engine = self._new_engine("ranked")
        bridge = MindBridge(self.root / "ranked-mind.sqlite3", mode="rank")
        engine.mind_bridge = bridge
        self._seed_balance(engine, cid)
        before = self._train_preference(bridge, cid, now, preferred, first)

        options = list(original["options"])
        ordered = rank(deepcopy(before), "use", options)
        self.assertEqual(ordered, [preferred, first])
        self.assertEqual(options, original["options"])
        self.assertIsNot(ordered, options)

        events = self._tick(engine, cid, now)
        calls = [call for call in bridge.calls if call["kind"] == "use"]
        self.assertEqual(len(calls), 1)
        guided = calls[0]
        self.assertEqual(guided["options"], original["options"])
        self.assertEqual(guided["selected"], preferred)
        self.assertEqual(guided["source"], "guided")
        self._assert_committed(events, guided)

        original_use = [e for e in original_events if e.get("kind") == "use"]
        ranked_use = [e for e in events if e.get("kind") == "use"]
        self.assertEqual(len(original_use), 1)
        self.assertEqual(len(ranked_use), 1)
        self.assertIn(first, original_use[0]["text"])
        self.assertIn(preferred, ranked_use[0]["text"])
        self.assertNotEqual(original_use[0]["text"], ranked_use[0]["text"])
        self.assertEqual(self._balance(engine, cid), 100.0)
        self.assertEqual(
            bridge.mind.snapshot(cid, original["day"])["prefs"], before
        )

    def test_city_disabled_never_prepares_or_records_mind(self):
        cid = "城市关闭⏸"
        self._seed_balance(self.engine, cid)
        self.engine.daily_enabled = False
        now = datetime(2025, 1, 2, 10, tzinfo=SHANGHAI_TZ)

        self.assertEqual(self._tick(self.engine, cid, now), [])
        self.assertEqual(self.bridge.prepare_calls, [])
        self.assertEqual(self.bridge.calls, [])
        self.assertEqual(self._balance(self.engine, cid), 100.0)
        self.assertEqual(
            self.bridge.mind.snapshot(cid, now.strftime("%Y-%m-%d"))["recent"],
            [],
        )

    def test_emotion_unavailable_preserves_city_and_blocks_learning(self):
        cid = "情绪失联📡"
        now, expected, _ = self._find_free_choice(cid)
        self.assertFalse(mind_link.emotion_ok(None))
        self.assertFalse(mind_link.emotion_ok({}))

        engine = self._new_engine("emotion-unavailable")
        bridge = MindBridge(self.root / "emotion-unavailable.sqlite3")
        engine.mind_bridge = bridge
        self._seed_balance(engine, cid)

        events = self._tick(
            engine, cid, now,
            _mind_emotion_ok=mind_link.emotion_ok(None),
        )

        self.assertEqual(events, expected)
        self.assertTrue(any(e.get("kind") == "use" for e in events))
        self.assertEqual(bridge.calls, [])
        snapshot = bridge.mind.snapshot(cid, now.strftime("%Y-%m-%d"))
        self.assertEqual(snapshot["prefs"], [])
        self.assertEqual(snapshot["recent"], [])
        self.assertEqual(self._balance(engine, cid), 100.0)


if __name__ == "__main__":
    unittest.main()
