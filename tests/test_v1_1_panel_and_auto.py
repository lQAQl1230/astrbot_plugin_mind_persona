"""Unit tests for v1.1.0 panel direct control and auto/manual policy evolution."""

import os
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

import test_shell  # noqa: E402
from astrbot_plugin_mind_persona.policy import PolicyStore  # noqa: E402


class FakeWebRequest:
    def __init__(self, username="admin", body=None):
        self.username = username
        self._body = body if body is not None else {}

    async def get_json(self):
        return self._body


def _web_patch(req):
    mod = SimpleNamespace(json_response=lambda data: data, request=req)
    return patch.dict(sys.modules, {"astrbot.api.web": mod})


class V11PanelAndAutoTests(test_shell.ShellTests):
    def _make_v11_plugin(self, mode="observe"):
        db_path = os.path.join(self.temp.name, "v11_mind.sqlite3")
        plugin = self.main.MindPlugin.__new__(self.main.MindPlugin)
        plugin._config = {"mode": mode, "only_cid": "hajimi", "enable_recall": True, "enable_quiet": True}
        plugin._mode = mode
        plugin._stopping = False
        plugin._fault = ""
        plugin._state = "已绑定本进程城市引擎"
        plugin._db_path = db_path
        plugin._mind = self.core.Mind(db_path, mode=mode)
        plugin._policy_store = PolicyStore(db_path)
        plugin._moments = self.main.MomentStore(db_path, active_limit=20)
        plugin._afterglow = self.main.AfterglowStore(db_path)
        plugin._auto_prefs = self.main.AutonomousPrefStore(db_path)
        plugin._wishes_bonds = self.main.WishBondStore(db_path)
        engine = SimpleNamespace(
            social_cid="hajimi",
            mind_api_version=1,
            tz_name="Asia/Shanghai",
            daily_enabled=True,
            mind_bridge=plugin,
            storage=SimpleNamespace(get_setting=lambda k, d=None: d),
        )
        star = SimpleNamespace(activated=True, star_cls=SimpleNamespace(engine=engine))
        plugin._context = SimpleNamespace(
            get_registered_star=lambda name: star if name == "astrbot_plugin_city_life" else None
        )
        plugin._bound_engine = engine
        return plugin

    def _seed_stable_auto_pref(self, plugin, first_day="2026-12-11"):
        for idx, d in enumerate((first_day, "2026-12-12", "2026-12-13"), 1):
            plugin._auto_prefs.observe_signal(
                "hajimi",
                "food",
                "抹茶拿铁",
                local_date=d,
                pool_size=4,
                positive_resonance=True,
                source_ref=f"seed_{idx}",
            )
        with closing(sqlite3.connect(plugin._db_path)) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO roles (cid, last_day) VALUES (?, ?)",
                ("hajimi", first_day),
            )
            conn.execute(
                "UPDATE mind_auto_prefs SET created_at=? WHERE cid='hajimi'",
                (f"{first_day}T08:00:00+00:00",),
            )

    async def test_auto_evolution_graduates_only_after_3_days_and_stable_pref(self):
        plugin = self._make_v11_plugin(mode="observe")
        self.assertEqual(plugin._mode, "observe")

        req = FakeWebRequest("admin", {"policy": "auto", "mode": "observe", "cid": "hajimi"})
        with _web_patch(req):
            res = await plugin.panel_mode()
        self.assertTrue(res["ok"])
        self.assertEqual(res["policy"], "auto")
        self.assertEqual(res["effective_mode"], "observe")

        self._seed_stable_auto_pref(plugin, first_day="2026-12-11")
        store = PolicyStore(plugin._db_path)

        # Day 2 (< 3 days) => stays observe
        mode_day2, pol2, evo2 = store.evaluate("hajimi", "2026-12-12", "observe")
        self.assertEqual(pol2, "auto")
        self.assertEqual(mode_day2, "observe")
        self.assertEqual(evo2["observed_days"], 2)
        self.assertFalse(evo2["graduated"])

        # Day 3 (>= 3 observed days + >= 1 stable pref) => automatically promotes to rank
        mode_day3, pol3, evo3 = store.evaluate("hajimi", "2026-12-13", "observe")
        self.assertEqual(pol3, "auto")
        self.assertEqual(mode_day3, "rank")
        self.assertEqual(evo3["observed_days"], 3)
        self.assertTrue(evo3["graduated"])
        self.assertIn("温和生效", evo3["hint"])

    async def test_manual_policy_never_overwritten_by_auto_evolution(self):
        plugin = self._make_v11_plugin(mode="observe")
        store = PolicyStore(plugin._db_path)
        store.set("hajimi", "manual", "paused")
        self._seed_stable_auto_pref(plugin, first_day="2026-12-01")
        mode, policy, evo = store.evaluate("hajimi", "2026-12-13", "observe")
        self.assertEqual(policy, "manual")
        self.assertEqual(mode, "paused")
        self.assertFalse(evo["graduated"])
        self.assertEqual(evo["hint"], "按你的决定执行")

    async def test_panel_post_auth_and_moment_and_pref_actions(self):
        plugin = self._make_v11_plugin(mode="observe")

        # Unauthenticated request rejected
        with _web_patch(FakeWebRequest("", {"policy": "manual", "mode": "rank", "cid": "hajimi"})):
            res_unauth = await plugin.panel_mode()
        self.assertFalse(res_unauth["ok"])

        # Authenticated moment collect -> archive -> restore
        with _web_patch(FakeWebRequest("admin", {"action": "collect", "summary": "窗边听雨喝热饮", "cid": "hajimi"})):
            res_col = await plugin.panel_moment()
        self.assertTrue(res_col["ok"])
        self.assertEqual(res_col["moments"]["counts"]["active"], 1)
        mid = res_col["moments"]["items"][0]["id"]

        with _web_patch(FakeWebRequest("admin", {"action": "archive", "moment_id": mid, "cid": "hajimi"})):
            res_arch = await plugin.panel_moment()
        self.assertTrue(res_arch["ok"])
        self.assertEqual(res_arch["moments"]["counts"]["archived"], 1)

        with _web_patch(FakeWebRequest("admin", {"action": "restore", "moment_id": mid, "cid": "hajimi"})):
            res_res = await plugin.panel_moment()
        self.assertTrue(res_res["ok"])
        self.assertEqual(res_res["moments"]["counts"]["active"], 1)

        # Authenticated manual mode switch to rank
        with _web_patch(FakeWebRequest("admin", {"policy": "manual", "mode": "rank", "cid": "hajimi"})):
            res_rank = await plugin.panel_mode()
        self.assertTrue(res_rank["ok"])
        self.assertEqual(res_rank["effective_mode"], "rank")
        self.assertEqual(plugin._mode, "rank")


if __name__ == "__main__":
    unittest.main()
