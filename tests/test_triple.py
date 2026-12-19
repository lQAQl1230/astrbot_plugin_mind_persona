"""使用真实城市 tick、Mind 和本地情绪 HTTP 验证三插件协作。"""

import unittest
from copy import deepcopy
from datetime import datetime, timedelta

import test_mind_city as base
from astrbot_plugin_emotion_memory.core.engine import EmotionEngine
from astrbot_plugin_emotion_memory.core.server import EmotionHTTPServer


class TripleIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = base.MindCityIntegrationTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.cid = "triple-test-character"
        self.emotion = EmotionEngine(
            self.fixture.root / "emotion.json",
            character_id=self.cid,
            display_name="demo",
            settings={"enabled": True},
        )
        self.server = EmotionHTTPServer(self.emotion, port=0)
        self.addCleanup(self.server.stop)
        self.server.start()
        self.fixture.engine.emotion_engine_url = (
            f"http://127.0.0.1:{self.server.port}"
        )
        del self.fixture.engine.__dict__["_push_emotion_life_event"]
        self.fixture._seed_balance(self.fixture.engine, self.cid)

    def _tick(self, now):
        hint = self.fixture.engine._fetch_emotion_mood_hint(self.cid)
        allowed = base.mind_link.emotion_ok(hint)
        events = self.fixture._tick(
            self.fixture.engine, self.cid, now, _mind_emotion_ok=allowed
        )
        return events, allowed

    def _first_use(self):
        start = datetime(2025, 1, 2, 10, tzinfo=base.SHANGHAI_TZ)
        for offset in range(96):
            now = start + timedelta(days=offset)
            before = len(self.fixture.bridge.calls)
            events, allowed = self._tick(now)
            if any(event.get("kind") == "use" for event in events):
                calls = self.fixture.bridge.calls[before:]
                return now, allowed, calls
        self.fail("96 个城市当地日期内未找到使用事件")

    def _snapshot(self, now):
        return self.fixture.bridge.mind.snapshot(
            self.cid, now.strftime("%Y-%m-%d")
        )

    def _assert_recorded(self, now, calls):
        uses = [call for call in calls if call["kind"] == "use"]
        self.assertTrue(uses)
        self.assertEqual(uses[0]["source"], "free")
        self.assertIn(uses[0]["selected"], uses[0]["options"])
        self.assertTrue(self._snapshot(now)["recent"])

    def test_enabled_and_same_hour_deduplication(self):
        initial = self.emotion.axes["valence"]
        now, allowed, calls = self._first_use()
        self.assertTrue(allowed)
        self._assert_recorded(now, calls)
        self.assertGreater(self.emotion.axes["valence"], initial)
        snapshot = deepcopy(self._snapshot(now))
        valence = self.emotion.axes["valence"]
        self._tick(now)
        repeated = self._snapshot(now)
        self.assertEqual(repeated["recent"], snapshot["recent"])
        self.assertEqual(repeated["prefs"], snapshot["prefs"])
        self.assertEqual(self.emotion.axes["valence"], valence)

    def test_disabled_emotion_still_records_choice(self):
        self.emotion.update_settings({"enabled": False})
        axes = deepcopy(self.emotion.axes)
        now, allowed, calls = self._first_use()
        self.assertTrue(allowed)
        self._assert_recorded(now, calls)
        self.assertEqual(self.emotion.axes, axes)

    def test_disconnected_emotion_prevents_learning(self):
        self.fixture.engine.emotion_engine_url = ""
        axes = deepcopy(self.emotion.axes)
        now, allowed, calls = self._first_use()
        self.assertFalse(allowed)
        self.assertFalse([call for call in calls if call["kind"] == "use"])
        snapshot = self._snapshot(now)
        self.assertEqual(snapshot["recent"], [])
        self.assertEqual(snapshot["prefs"], [])
        self.assertEqual(self.emotion.axes, axes)


if __name__ == "__main__":
    unittest.main()
