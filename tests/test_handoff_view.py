"""Unit & security tests for read-only Handoff Journal view in mind_persona."""

import json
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

import test_v1_1_panel_and_auto as base  # noqa: E402
from astrbot_plugin_mind_persona.handoff_view import (  # noqa: E402
    read_handoff_preview,
    read_handoff_summary,
)


class HandoffViewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = base.V11PanelAndAutoTests(methodName="runTest")
        try:
            await self.fixture.asyncSetUp()
        except BaseException:
            self.fixture.doCleanups()
            raise
        self.addCleanup(self.fixture.doCleanups)
        self.temp = self.fixture.temp
        self.ws_root = Path(self.temp.name) / "ws_hajimi"
        self.handoffs_dir = self.ws_root / "handoffs"
        self.handoffs_dir.mkdir(parents=True, exist_ok=True)

    async def asyncTearDown(self):
        await self.fixture.asyncTearDown()

    def _attach_ctx_star(self, plugin, *, bot_name="hajimi", activated=True, pilot_enabled=True):
        ctx_star = SimpleNamespace(
            bot_name=bot_name,
            cfg={"enable_pilot_continuity": pilot_enabled},
            handoff=SimpleNamespace(
                handoffs_dir=str(self.handoffs_dir),
                ws=SimpleNamespace(root=str(self.ws_root)),
            ),
        )
        ctx_meta = SimpleNamespace(activated=activated, star_cls=ctx_star)
        orig_getter = plugin._context.get_registered_star
        plugin._context = SimpleNamespace(
            get_registered_star=lambda name: ctx_meta if name == "ctx_compressor" else orig_getter(name)
        )

    async def test_graceful_degradation_when_missing_inactive_or_wrong_bot(self):
        plugin = self.fixture._make_v11_plugin(mode="observe")
        # 1. ctx_compressor not installed
        with base._web_patch(base.FakeWebRequest("admin")):
            ov = await plugin.overview()
        self.assertFalse(ov["handoff"]["available"])

        # 2. ctx_compressor inactive
        self._attach_ctx_star(plugin, bot_name="hajimi", activated=False)
        with base._web_patch(base.FakeWebRequest("admin")):
            ov_off = await plugin.overview()
        self.assertFalse(ov_off["handoff"]["available"])

        # 3. ctx_compressor belongs to another pet (strict role isolation)
        (self.handoffs_dir / "other_note.md").write_text("SECRET_OTHER_PET_BODY", encoding="utf-8")
        self._attach_ctx_star(plugin, bot_name="feiyu", activated=True)
        with base._web_patch(base.FakeWebRequest("admin")):
            ov_other = await plugin.overview()
        self.assertFalse(ov_other["handoff"]["available"])
        self.assertNotIn("SECRET_OTHER_PET_BODY", json.dumps(ov_other, ensure_ascii=False))
        with base._web_patch(base.FakeWebRequest("admin", {"cid": "hajimi", "name": "other_note.md"})):
            prev_other = await plugin.panel_handoff_preview()
        self.assertFalse(prev_other["ok"])

    async def test_overview_exposes_metadata_and_live_continuity_without_body_or_db_writes(self):
        plugin = self.fixture._make_v11_plugin(mode="observe")
        self._attach_ctx_star(plugin, bot_name="hajimi", activated=True, pilot_enabled=True)

        # Create 12 valid archives + 2 ignored files (hidden & non-md)
        for idx in range(12):
            p = self.handoffs_dir / f"20261217_12{idx:02d}_sess.md"
            p.write_text(f"# 交接 {idx}\nPRIVATE_BODY_TOKEN_{idx}\n", encoding="utf-8")
            os.utime(p, (1800000000 + idx * 60, 1800000000 + idx * 60))
        (self.handoffs_dir / ".hidden.md").write_text("HIDDEN_SECRET", encoding="utf-8")
        (self.handoffs_dir / "notes.txt").write_text("NON_MD_SECRET", encoding="utf-8")

        now_ts = 1800010000
        snap = {
            "schema_version": "2.0",
            "bot": "hajimi",
            "session_key": "a" * 20,
            "updated_at": now_ts - 60,
            "handoff_file": "20261217_1211_sess.md",
            "items": [
                {
                    "kind": "commitment",
                    "label": "约定备忘",
                    "summary": "明天 · 晚上 · 八点 · 听歌",
                    "epoch": now_ts - 3600,
                    "expires_at": now_ts + 20 * 3600,
                },
                {
                    "kind": "tone",
                    "label": "语境基调",
                    "summary": "安抚与耐心",
                    "epoch": now_ts - 1800,
                    "expires_at": now_ts + 3 * 3600,
                },
                {
                    "kind": "question",
                    "label": "待答问题",
                    "summary": "这条已经过期",
                    "epoch": now_ts - 15 * 3600,
                    "expires_at": now_ts - 10,
                },
            ],
        }
        (self.ws_root / ".pilot_continuity_state.json").write_text(
            json.dumps(snap, ensure_ascii=False), encoding="utf-8"
        )

        uri = Path(plugin._db_path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            before_dump = tuple(conn.iterdump())

        with patch("astrbot_plugin_mind_persona.handoff_view.time.time", return_value=now_ts):
            with patch.object(plugin._mind, "snapshot", side_effect=AssertionError("overview must be read-only")):
                with base._web_patch(base.FakeWebRequest("admin")):
                    ov = await plugin.overview()

        with closing(sqlite3.connect(uri, uri=True)) as conn:
            after_dump = tuple(conn.iterdump())
        self.assertEqual(after_dump, before_dump)

        h = ov["handoff"]
        self.assertTrue(h["available"])
        self.assertTrue(h["pilot_enabled"])
        self.assertEqual(h["total_archives"], 12)
        self.assertEqual(len(h["archives"]), 10)
        self.assertEqual(h["archives"][0]["name"], "20261217_1211_sess.md")
        self.assertEqual(h["archives"][0]["lines"], 2)

        # Raw body & hidden files must NEVER appear in overview()
        encoded = json.dumps(ov, ensure_ascii=False)
        self.assertNotIn("PRIVATE_BODY_TOKEN", encoded)
        self.assertNotIn("HIDDEN_SECRET", encoded)
        self.assertNotIn("NON_MD_SECRET", encoded)

        # Expired question filtered out in real time; <=6h tone flagged expiring_soon
        c_items = h["continuity"]["items"]
        self.assertEqual([it["kind"] for it in c_items], ["commitment", "tone"])
        self.assertFalse(c_items[0]["expiring_soon"])
        self.assertTrue(c_items[1]["expiring_soon"])

    async def test_preview_auth_scope_anti_traversal_and_truncation(self):
        plugin = self.fixture._make_v11_plugin(mode="observe")
        self._attach_ctx_star(plugin, bot_name="hajimi", activated=True, pilot_enabled=True)
        (self.ws_root / "outside.md").write_text("OUTSIDE_SECRET", encoding="utf-8")
        (self.handoffs_dir / "valid_2026.md").write_text("第一行内容\n" + "A" * 3000, encoding="utf-8")
        (self.handoffs_dir / ".dot.md").write_text("DOT_SECRET", encoding="utf-8")

        # Unauthenticated rejected
        with base._web_patch(base.FakeWebRequest("", {"cid": "hajimi", "name": "valid_2026.md"})):
            res_unauth = await plugin.panel_handoff_preview()
        self.assertFalse(res_unauth["ok"])

        # Out-of-scope cid rejected
        with base._web_patch(base.FakeWebRequest("admin", {"cid": "feiyu", "name": "valid_2026.md"})):
            res_cid = await plugin.panel_handoff_preview()
        self.assertFalse(res_cid["ok"])

        # Path traversal, invalid filenames & Windows reserved device names all rejected
        for bad_name in (
            "../outside.md",
            r"..\outside.md",
            "sub/valid_2026.md",
            ".dot.md",
            "bad..name.md",
            "note.txt",
            "CON.md",
            "nul.md",
            "PRN.md",
            "AUX.md",
            "COM1.md",
            "LPT1.md",
            "CON.extra.md",
            "",
            None,
            "nonexistent.md",
        ):
            with self.subTest(bad_name=bad_name):
                with base._web_patch(base.FakeWebRequest("admin", {"cid": "hajimi", "name": bad_name})):
                    res_bad = await plugin.panel_handoff_preview()
                self.assertFalse(res_bad["ok"])
                self.assertNotIn("OUTSIDE_SECRET", json.dumps(res_bad, ensure_ascii=False))

        # Valid preview succeeds and truncates cleanly
        with base._web_patch(base.FakeWebRequest("admin", {"cid": "hajimi", "name": "valid_2026.md"})):
            res_ok = await plugin.panel_handoff_preview()
        self.assertTrue(res_ok["ok"])
        self.assertEqual(res_ok["name"], "valid_2026.md")
        self.assertTrue(res_ok["truncated"])
        self.assertIn("第一行内容", res_ok["preview"])
        self.assertLessEqual(len(res_ok["preview"]), 2400)

        # mode == "off" fails closed
        plugin._mode = "off"
        with base._web_patch(base.FakeWebRequest("admin", {"cid": "hajimi", "name": "valid_2026.md"})):
            res_off = await plugin.panel_handoff_preview()
        self.assertFalse(res_off["ok"])

    def test_corrupt_or_mismatched_continuity_snapshot_degrades_safely(self):
        ctx = SimpleNamespace(
            get_registered_star=lambda name: SimpleNamespace(
                activated=True,
                star_cls=SimpleNamespace(
                    bot_name="hajimi",
                    cfg={"enable_pilot_continuity": True},
                    handoff=SimpleNamespace(
                        handoffs_dir=str(self.handoffs_dir),
                        ws=SimpleNamespace(root=str(self.ws_root)),
                    ),
                ),
            ) if name == "ctx_compressor" else None
        )
        # Corrupt JSON
        (self.ws_root / ".pilot_continuity_state.json").write_text("{broken", encoding="utf-8")
        res1 = read_handoff_summary(ctx, "hajimi", now_ts=1800000000)
        self.assertTrue(res1["available"])
        self.assertFalse(res1["continuity"]["snapshot_present"])

        # Wrong bot in snapshot
        (self.ws_root / ".pilot_continuity_state.json").write_text(
            json.dumps({"bot": "feiyu", "items": []}), encoding="utf-8"
        )
        res2 = read_handoff_summary(ctx, "hajimi", now_ts=1800000000)
        self.assertFalse(res2["continuity"]["snapshot_present"])

        # Oversize snapshot (>32KB)
        (self.ws_root / ".pilot_continuity_state.json").write_text("x" * 40000, encoding="utf-8")
        res3 = read_handoff_summary(ctx, "hajimi", now_ts=1800000000)
        self.assertFalse(res3["continuity"]["snapshot_present"])

        # Direct preview rejects traversal too
        with self.assertRaises(ValueError):
            read_handoff_preview(ctx, "hajimi", "../.pilot_continuity_state.json")

        # Raw user question text, forged labels, & non-structured commitment text are NEVER exposed
        (self.ws_root / ".pilot_continuity_state.json").write_text(
            json.dumps({
                "bot": "hajimi",
                "updated_at": 1800000000,
                "items": [
                    {
                        "kind": "question",
                        "label": "INJECTED_Q_LABEL",
                        "summary": "SECRET_RAW_USER_QUESTION_为什么",
                        "epoch": 1799999000,
                        "expires_at": 1800010000,
                    },
                    {
                        "kind": "commitment",
                        "label": "INJECTED_C_LABEL",
                        "summary": "明天 · 上午 · 九点 · 私人敏感词",
                        "epoch": 1799999000,
                        "expires_at": 1800010000,
                    },
                    {
                        "kind": "tone",
                        "label": "INJECTED_T_LABEL",
                        "summary": "专注讨论",
                        "epoch": 1799999000,
                        "expires_at": 1800010000,
                    },
                ],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        res_sanitized = read_handoff_summary(ctx, "hajimi", now_ts=1800000000)
        items = res_sanitized["continuity"]["items"]
        self.assertEqual([it["kind"] for it in items], ["question", "tone"])
        self.assertEqual(items[0]["label"], "待答问题")
        self.assertEqual(items[0]["summary"], "有一条未答问题待承接")
        self.assertEqual(items[1]["label"], "语境基调")
        dumped = json.dumps(res_sanitized, ensure_ascii=False)
        for forbidden in ("SECRET_RAW_USER_QUESTION", "私人敏感词", "INJECTED_"):
            self.assertNotIn(forbidden, dumped)

    async def test_strict_exact_case_role_isolation_and_hot_reload_binding_guard(self):
        plugin = self.fixture._make_v11_plugin(mode="observe")
        (self.handoffs_dir / "case_check.md").write_text("CASE_SECRET", encoding="utf-8")

        # Case-mismatch and padded whitespace in star.bot_name MUST be rejected (exact match only)
        for bad_bot in ("Hajimi", "HAJIMI", " hajimi", "hajimi "):
            with self.subTest(bad_bot=bad_bot):
                self._attach_ctx_star(plugin, bot_name=bad_bot, activated=True, pilot_enabled=True)
                with base._web_patch(base.FakeWebRequest("admin")):
                    ov = await plugin.overview()
                self.assertFalse(ov["handoff"]["available"])
                with base._web_patch(base.FakeWebRequest("admin", {"cid": "hajimi", "name": "case_check.md"})):
                    prev = await plugin.panel_handoff_preview()
                self.assertFalse(prev["ok"])
                self.assertNotIn("CASE_SECRET", json.dumps(prev, ensure_ascii=False))

        # Exact match star, but snapshot JSON has case/whitespace-mismatched bot -> rejected
        self._attach_ctx_star(plugin, bot_name="hajimi", activated=True, pilot_enabled=True)
        for bad_snap_bot in ("Hajimi", " hajimi "):
            (self.ws_root / ".pilot_continuity_state.json").write_text(
                json.dumps({"bot": bad_snap_bot, "items": []}, ensure_ascii=False), encoding="utf-8"
            )
            with base._web_patch(base.FakeWebRequest("admin")):
                ov = await plugin.overview()
            self.assertTrue(ov["handoff"]["available"])
            self.assertFalse(ov["handoff"]["continuity"]["snapshot_present"])

        # Hot-reload guard: bound_engine still points to old engine, while _candidate() returns a NEW engine
        new_engine = SimpleNamespace(social_cid="feiyu", tz_name="Asia/Shanghai", mind_bridge=None)
        with patch.object(plugin, "_candidate", return_value=(new_engine, "new")):
            with base._web_patch(base.FakeWebRequest("admin", {"cid": "hajimi", "name": "case_check.md"})):
                prev_swap = await plugin.panel_handoff_preview()
        self.assertFalse(prev_swap["ok"])
        self.assertNotIn("CASE_SECRET", json.dumps(prev_swap, ensure_ascii=False))

    def test_handle_verification_blocks_toctou_symlink_swap_and_escape(self):
        import astrbot_plugin_mind_persona.handoff_view as hv

        (self.handoffs_dir / "race.md").write_text("RACE_CONTENT", encoding="utf-8")
        (self.ws_root / ".pilot_continuity_state.json").write_text(
            json.dumps({"bot": "hajimi", "items": []}), encoding="utf-8"
        )
        ctx = SimpleNamespace(
            get_registered_star=lambda name: SimpleNamespace(
                activated=True,
                star_cls=SimpleNamespace(
                    bot_name="hajimi",
                    cfg={"enable_pilot_continuity": True},
                    handoff=SimpleNamespace(
                        handoffs_dir=str(self.handoffs_dir),
                        ws=SimpleNamespace(root=str(self.ws_root)),
                    ),
                ),
            ) if name == "ctx_compressor" else None
        )

        # 1. Simulate inode swap between lstat() and open() (samestat -> False)
        with patch("astrbot_plugin_mind_persona.handoff_view.os.path.samestat", return_value=False):
            with self.assertRaises(ValueError):
                read_handoff_preview(ctx, "hajimi", "race.md")
            summary = read_handoff_summary(ctx, "hajimi", now_ts=1800000000)
            self.assertFalse(summary["continuity"]["snapshot_present"])
            # Archive failing handle verification must NOT appear in listing either
            self.assertEqual(summary["archives"], [])
            self.assertEqual(summary["total_archives"], 0)

        # 2. Simulate root directory identity swap on Windows (file samestat OK, root samestat False)
        if os.name == "nt":
            calls = {"n": 0}
            real_samestat = os.path.samestat

            def fail_on_root_recheck(a, b):
                calls["n"] += 1
                if calls["n"] == 2:
                    return False
                return real_samestat(a, b)

            with patch("astrbot_plugin_mind_persona.handoff_view.os.path.samestat", side_effect=fail_on_root_recheck):
                with self.assertRaises(ValueError):
                    read_handoff_preview(ctx, "hajimi", "race.md")

            escaped = self.ws_root / "outside_secret.md"
            with patch.object(hv, "_final_path_for_fd_nt", return_value=escaped):
                with self.assertRaises(ValueError):
                    read_handoff_preview(ctx, "hajimi", "race.md")

        # 3. Simulate Windows reparse point flag on file
        with patch.object(hv, "_is_reparse_or_symlink", return_value=True):
            with self.assertRaises(ValueError):
                read_handoff_preview(ctx, "hajimi", "race.md")

    async def test_astrbot_v4_plugin_request_async_json_without_get_json(self):
        """Real AstrBot v4 PluginRequest exposes async json() and has NO get_json()."""
        plugin = self.fixture._make_v11_plugin(mode="observe")
        self._attach_ctx_star(plugin, bot_name="hajimi", activated=True, pilot_enabled=True)
        (self.handoffs_dir / "v4_note.md").write_text("# v4 预览正常\n正文内容", encoding="utf-8")

        class V4PluginRequest:
            def __init__(self, username, payload):
                self.username = username
                self._payload = payload

            async def json(self, default=None):
                return self._payload

        with base._web_patch(V4PluginRequest("admin", {"cid": "hajimi", "name": "v4_note.md"})):
            res_prev = await plugin.panel_handoff_preview()
        self.assertTrue(res_prev["ok"])
        self.assertIn("v4 预览正常", res_prev["preview"])

        # Same helper fixes _panel_post (mode/pref/moment) on AstrBot v4 PluginRequest too
        with base._web_patch(V4PluginRequest("admin", {"cid": "hajimi", "policy": "auto", "mode": "observe"})):
            res_mode = await plugin.panel_mode()
        self.assertTrue(res_mode["ok"])
        self.assertEqual(res_mode["policy"], "auto")


if __name__ == "__main__":
    unittest.main()
