"""Read-only bridge for viewing per-pet handoff archives and continuity state in mind_panel.

Strictly read-only:
- Never writes to mind.sqlite3 or any file on disk.
- Never modifies shared pet_bridge/handoff_engine.py.
- Enforces exact role isolation (star.bot_name == cid, exact string equality without case folding).
- Eliminates symlink/directory-swap TOCTOU via handle-verified opening (root lstat + file lstat +
  O_NOFOLLOW + fstat samestat + Windows GetFinalPathNameByHandleW + post-open root & file samestat
  re-verification, or POSIX dir_fd).
- overview() only exposes handle-verified archive metadata + strictly whitelisted non-verbatim
  continuity fields (never raw chat text or untrusted snapshot labels);
  archive preview is loaded strictly on demand after admin authentication and filename validation.
"""

import json
import os
import re
import stat
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


_SAFE_ARCHIVE_NAME = re.compile(r"^[A-Za-z0-9_\u4e00-\u9fff][A-Za-z0-9_.\-\u4e00-\u9fff]{0,127}\.md$")
_WINDOWS_RESERVED_STEMS = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_SNAPSHOT_FILENAME = ".pilot_continuity_state.json"


def _is_safe_archive_name(filename) -> bool:
    if not isinstance(filename, str) or not _SAFE_ARCHIVE_NAME.fullmatch(filename):
        return False
    if "/" in filename or "\\" in filename or ".." in filename or "\x00" in filename:
        return False
    if filename.split(".", 1)[0].upper() in _WINDOWS_RESERVED_STEMS:
        return False
    return True
_MAX_STATE_BYTES = 32 * 1024
_MAX_LINECOUNT_BYTES = 256 * 1024
_DEFAULT_PREVIEW_CHARS = 2400
_EXPIRING_SOON_SEC = 6 * 3600

_KIND_LABELS = {
    "commitment": "约定备忘",
    "question": "待答问题",
    "tone": "语境基调",
}
_ALLOWED_QUESTION_SUMMARIES = frozenset({
    "有一项时间/日程类待答问题",
    "有一项地点/选择类待答问题",
    "有一项原因/排查类待答问题",
    "有一条未答问题待承接",
})
_DEFAULT_QUESTION_SUMMARY = "有一条未答问题待承接"
_ALLOWED_TONE_SUMMARIES = frozenset({"安抚与耐心", "专注讨论"})

_COMMITMENT_DAYS = ("今天", "明天", "后天", "大后天") + tuple(
    prefix + day for prefix in ("周", "下周") for day in "一二三四五六日"
)
_COMMITMENT_PERIODS = ("早上", "上午", "中午", "下午", "傍晚", "晚上")
_COMMITMENT_HOURS = (
    tuple("零一二三四五六七八九")
    + ("十",)
    + tuple("十" + digit for digit in "一二三四五六七八九")
    + ("二十", "二十一", "二十二", "二十三")
)
_COMMITMENT_ACTIVITIES = (
    "看电影", "吃饭", "看书", "打游戏", "散步", "喝咖啡", "聊天",
    "看动漫", "听歌", "旅行", "看比赛", "学习", "喝茶", "跑步",
    "健身", "逛街", "打球", "骑车",
    "写歌", "练歌", "排练", "画画", "写代码", "修bug", "做饭",
    "吃火锅", "逛漫展", "开黑", "连麦", "写作业", "复习", "看剧",
    "追番", "整理笔记", "散心", "买菜", "开会",
    "约定提醒",
)


def _alt(values):
    return "(?:" + "|".join(re.escape(s) for s in sorted(values, key=lambda s: (-len(s), s))) + ")"


_SAFE_COMMITMENT_SUMMARY = re.compile(
    rf"^{_alt(_COMMITMENT_DAYS)} · (?:{_alt(_COMMITMENT_PERIODS)} · )?"
    rf"{_alt(_COMMITMENT_HOURS)}点(?:半)? · {_alt(_COMMITMENT_ACTIVITIES)}$"
)


def _unavailable(reason="未检测到交接插件"):
    return {
        "available": False,
        "pilot_enabled": False,
        "reason": reason,
        "total_archives": 0,
        "latest_ts": None,
        "latest_label": "",
        "continuity": {
            "snapshot_present": False,
            "updated_at": None,
            "handoff_file": "",
            "items": [],
            "note": reason,
        },
        "archives": [],
    }


def _resolve_source(context, cid):
    if context is None or not isinstance(cid, str) or not cid or cid != cid.strip():
        return None, "无法确认当前观察角色"
    getter = getattr(context, "get_registered_star", None)
    if not callable(getter):
        return None, "当前运行环境未提供交接插件查询"
    meta = getter("ctx_compressor")
    if meta is None or not getattr(meta, "activated", False):
        return None, "未安装或未启用交接插件"
    star = getattr(meta, "star_cls", None)
    if star is None:
        return None, "交接插件实例暂不可用"
    bot_name = getattr(star, "bot_name", None)
    handoff = getattr(star, "handoff", None)
    ws = getattr(handoff, "ws", None)
    handoffs_dir = getattr(handoff, "handoffs_dir", None)
    ws_root = getattr(ws, "root", None)
    if (
        not isinstance(bot_name, str)
        or not bot_name
        or bot_name != bot_name.strip()
        or not handoffs_dir
        or not ws_root
    ):
        return None, "交接插件工作区不可用"
    if bot_name != cid:
        return None, "交接插件所属角色与当前观察角色不一致"
    cfg = getattr(star, "cfg", None)
    pilot_enabled = isinstance(cfg, dict) and cfg.get("enable_pilot_continuity", False) is True
    return {
        "bot_name": bot_name,
        "pilot_enabled": pilot_enabled,
        "ws_root": Path(ws_root),
        "handoffs_dir": Path(handoffs_dir),
    }, ""


def _is_reparse_or_symlink(st_result) -> bool:
    if stat.S_ISLNK(st_result.st_mode):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    if reparse_flag and (getattr(st_result, "st_file_attributes", 0) & reparse_flag):
        return True
    return False


def _final_path_for_fd_nt(fd: int) -> Path:
    import ctypes
    import msvcrt

    handle = msvcrt.get_osfhandle(fd)
    buf_len = 32768
    buf = ctypes.create_unicode_buffer(buf_len)
    kernel32 = ctypes.windll.kernel32
    kernel32.GetFinalPathNameByHandleW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
    ]
    kernel32.GetFinalPathNameByHandleW.restype = ctypes.c_uint32
    length = kernel32.GetFinalPathNameByHandleW(ctypes.c_void_p(handle), buf, buf_len, 0)
    if length == 0 or length >= buf_len:
        raise OSError("无法核验已打开文件句柄的最终路径")
    raw = buf.value
    if raw.startswith("\\\\?\\UNC\\"):
        raw = "\\\\" + raw[8:]
    elif raw.startswith("\\\\?\\"):
        raw = raw[4:]
    return Path(raw)


def _open_regular_under(root: Path, filename: str):
    """Safely open a direct child regular file under `root` and verify both root & file handles.

    Returns (binary_file_obj, fstat_result). Raises OSError/ValueError on any violation.
    """
    if (
        not isinstance(filename, str)
        or not filename
        or "/" in filename
        or "\\" in filename
        or ".." in filename
        or "\x00" in filename
        or filename.split(".", 1)[0].upper() in _WINDOWS_RESERVED_STEMS
    ):
        raise ValueError("文件名无效")

    root_lstat = os.lstat(root)
    if not stat.S_ISDIR(root_lstat.st_mode) or _is_reparse_or_symlink(root_lstat):
        raise ValueError("目标目录无效或为符号链接")
    resolved_root = root.resolve(strict=True)
    target = resolved_root / filename

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)

    if os.name != "nt" and hasattr(os, "O_DIRECTORY") and os.open in getattr(os, "supports_dir_fd", ()):
        dir_fd = os.open(resolved_root, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
        try:
            dir_fst = os.fstat(dir_fd)
            if not stat.S_ISDIR(dir_fst.st_mode) or not os.path.samestat(root_lstat, dir_fst):
                raise ValueError("目标目录状态已变化")
            fd = os.open(filename, flags, dir_fd=dir_fd)
        finally:
            os.close(dir_fd)
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                raise ValueError("目标不是普通文件")
            fh = os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
        return fh, fst

    pre_lstat = os.lstat(target)
    if not stat.S_ISREG(pre_lstat.st_mode) or _is_reparse_or_symlink(pre_lstat):
        raise ValueError("目标不是普通文件或为符号链接")

    fd = os.open(target, flags)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or not os.path.samestat(pre_lstat, fst):
            raise ValueError("文件句柄与目标节点不一致")
        if os.name == "nt":
            final_p = _final_path_for_fd_nt(fd)
            if (
                os.path.normcase(str(final_p.parent)) != os.path.normcase(str(resolved_root))
                or final_p.name != filename
            ):
                raise ValueError("已打开文件句柄超出允许目录范围")
            # Re-verify root directory identity & non-reparse status after open to close dir-swap races
            post_root_lstat = os.lstat(root)
            if (
                not stat.S_ISDIR(post_root_lstat.st_mode)
                or _is_reparse_or_symlink(post_root_lstat)
                or not os.path.samestat(root_lstat, post_root_lstat)
            ):
                raise ValueError("根目录在打开过程中发生变化")
            parent_lstat = os.lstat(final_p.parent)
            if (
                not stat.S_ISDIR(parent_lstat.st_mode)
                or _is_reparse_or_symlink(parent_lstat)
                or not os.path.samestat(root_lstat, parent_lstat)
            ):
                raise ValueError("已打开句柄父目录与根目录身份不一致")
        post_lstat = os.lstat(target)
        if (
            not stat.S_ISREG(post_lstat.st_mode)
            or _is_reparse_or_symlink(post_lstat)
            or not os.path.samestat(post_lstat, fst)
        ):
            raise ValueError("目标文件在打开过程中发生变化")
        fh = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    return fh, fst


def _format_ts(ts_val, tz, fmt="%Y-%m-%d %H:%M"):
    try:
        return datetime.fromtimestamp(float(ts_val), tz=tz).strftime(fmt)
    except Exception:
        return ""


def _inspect_archive_verified(root: Path, filename: str):
    """Open archive via handle-verified open and return (mtime, size_bytes, line_count)."""
    try:
        fh, fst = _open_regular_under(root, filename)
    except Exception:
        return None
    try:
        with fh:
            size_bytes = int(fst.st_size)
            mtime = float(fst.st_mtime)
            if size_bytes > _MAX_LINECOUNT_BYTES:
                lines = None
            else:
                data = fh.read(_MAX_LINECOUNT_BYTES + 1)
                if len(data) > _MAX_LINECOUNT_BYTES:
                    lines = None
                elif not data:
                    lines = 0
                else:
                    lines = data.count(b"\n") + (0 if data.endswith(b"\n") else 1)
        return mtime, size_bytes, lines
    except Exception:
        return None


def _read_continuity_snapshot(ws_root: Path, bot_name: str, now_ts: int, pilot_enabled: bool):
    try:
        fh, fst = _open_regular_under(ws_root, _SNAPSHOT_FILENAME)
    except FileNotFoundError:
        note = (
            "未检测到续接快照（下次长私聊交接后自动生成）"
            if pilot_enabled
            else "私聊续接增强未启用，仅展示交接存档列表"
        )
        return {
            "snapshot_present": False,
            "updated_at": None,
            "handoff_file": "",
            "items": [],
            "note": note,
        }
    except Exception:
        return {
            "snapshot_present": False,
            "updated_at": None,
            "handoff_file": "",
            "items": [],
            "note": "续接快照暂不可读，已跳过",
        }

    try:
        with fh:
            if fst.st_size > _MAX_STATE_BYTES:
                return {
                    "snapshot_present": False,
                    "updated_at": None,
                    "handoff_file": "",
                    "items": [],
                    "note": "续接快照超出安全读取上限，已跳过",
                }
            raw_bytes = fh.read(_MAX_STATE_BYTES + 1)
        if len(raw_bytes) > _MAX_STATE_BYTES:
            return {
                "snapshot_present": False,
                "updated_at": None,
                "handoff_file": "",
                "items": [],
                "note": "续接快照超出安全读取上限，已跳过",
            }
        data = json.loads(raw_bytes.decode("utf-8"))
        snap_bot = data.get("bot") if isinstance(data, dict) else None
        if not isinstance(data, dict) or not isinstance(snap_bot, str) or snap_bot != bot_name:
            return {
                "snapshot_present": False,
                "updated_at": None,
                "handoff_file": "",
                "items": [],
                "note": "续接快照角色不匹配，已跳过",
            }
        raw_items = data.get("items")
        active_items = []
        if isinstance(raw_items, list):
            for it in raw_items[:3]:
                if not isinstance(it, dict):
                    continue
                kind = str(it.get("kind") or "")
                if kind not in _KIND_LABELS:
                    continue
                summary = str(it.get("summary") or "").strip()
                if not summary:
                    continue
                if kind == "question":
                    if summary not in _ALLOWED_QUESTION_SUMMARIES:
                        summary = _DEFAULT_QUESTION_SUMMARY
                elif kind == "tone":
                    if summary not in _ALLOWED_TONE_SUMMARIES:
                        continue
                elif kind == "commitment":
                    if not _SAFE_COMMITMENT_SUMMARY.fullmatch(summary):
                        continue
                expires_at = it.get("expires_at")
                epoch = it.get("epoch")
                if not isinstance(expires_at, (int, float)) or isinstance(expires_at, bool):
                    continue
                remaining = int(expires_at) - now_ts
                if remaining <= 0:
                    continue
                active_items.append({
                    "kind": kind,
                    "label": _KIND_LABELS[kind],
                    "summary": summary,
                    "epoch": int(epoch) if isinstance(epoch, (int, float)) and not isinstance(epoch, bool) else None,
                    "expires_at": int(expires_at),
                    "remaining_sec": remaining,
                    "expiring_soon": remaining <= _EXPIRING_SOON_SEC,
                })
        updated_at = data.get("updated_at")
        updated_int = int(updated_at) if isinstance(updated_at, (int, float)) and not isinstance(updated_at, bool) else None
        hfile = str(data.get("handoff_file") or "")
        if hfile and not _is_safe_archive_name(hfile):
            hfile = ""
        return {
            "snapshot_present": True,
            "updated_at": updated_int,
            "handoff_file": hfile,
            "items": active_items,
            "note": "" if active_items else "当前无挂起续接备忘，会话干净清爽。",
        }
    except Exception:
        return {
            "snapshot_present": False,
            "updated_at": None,
            "handoff_file": "",
            "items": [],
            "note": "续接快照暂不可读，已跳过",
        }


def read_handoff_summary(context, cid, *, tz_name="Asia/Shanghai", limit=10, now_ts=None):
    """Read-only summary of handoff archives & active continuity items for overview()."""
    source, err = _resolve_source(context, cid)
    if source is None:
        return _unavailable(err)

    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo("Asia/Shanghai")

    ts_now = int(time.time()) if now_ts is None else int(now_ts)
    handoffs_dir = source["handoffs_dir"]
    candidate_entries = []
    try:
        dir_st = os.lstat(handoffs_dir)
        dir_ok = stat.S_ISDIR(dir_st.st_mode) and not _is_reparse_or_symlink(dir_st)
    except OSError:
        dir_ok = False

    if dir_ok:
        try:
            for item in handoffs_dir.iterdir():
                name = item.name
                if not _is_safe_archive_name(name):
                    continue
                try:
                    lst = os.lstat(item)
                except OSError:
                    continue
                if not stat.S_ISREG(lst.st_mode) or _is_reparse_or_symlink(lst):
                    continue
                candidate_entries.append((lst.st_mtime, name))
        except OSError:
            candidate_entries = []

    candidate_entries.sort(key=lambda row: (row[0], row[1]), reverse=True)
    total = len(candidate_entries)
    max_items = max(1, min(20, int(limit)))

    # Inspect displayed entries strictly through verified file handles (mtime, size_bytes, lines)
    archives = []
    for _, name in candidate_entries:
        if len(archives) >= max_items:
            break
        inspected = _inspect_archive_verified(handoffs_dir, name)
        if inspected is None:
            total = max(0, total - 1)
            continue
        mtime, size_bytes, lines = inspected
        archives.append({
            "name": name,
            "mtime": int(mtime),
            "date_label": _format_ts(mtime, tz, "%Y-%m-%d %H:%M"),
            "size_bytes": size_bytes,
            "lines": lines,
        })

    archives.sort(key=lambda row: (row["mtime"], row["name"]), reverse=True)
    latest_ts = archives[0]["mtime"] if archives else None
    latest_label = _format_ts(latest_ts, tz, "%m-%d %H:%M") if latest_ts is not None else ""

    continuity = _read_continuity_snapshot(
        source["ws_root"], source["bot_name"], ts_now, source["pilot_enabled"]
    )
    return {
        "available": True,
        "pilot_enabled": source["pilot_enabled"],
        "reason": "",
        "total_archives": total,
        "latest_ts": latest_ts,
        "latest_label": latest_label,
        "continuity": continuity,
        "archives": archives,
    }


def read_handoff_preview(context, cid, filename, *, max_chars=_DEFAULT_PREVIEW_CHARS):
    """On-demand read-only preview of a single handoff archive with handle-verified path safety."""
    source, err = _resolve_source(context, cid)
    if source is None:
        raise ValueError(err)
    if not _is_safe_archive_name(filename):
        raise ValueError("存档文件名无效")

    handoffs_dir = source["handoffs_dir"]
    try:
        fh, fst = _open_regular_under(handoffs_dir, filename)
    except FileNotFoundError:
        raise ValueError("未找到指定交接存档")
    except (OSError, ValueError):
        raise ValueError("无法安全读取指定交接存档")

    limit = max(200, min(8000, int(max_chars)))
    # Read bounded bytes strictly from the verified handle (avoiding any path re-open/stat TOCTOU)
    with fh:
        raw_bytes = fh.read(limit * 4 + 1024)
        extra = fh.read(1)
    text = raw_bytes.decode("utf-8", errors="replace")
    truncated = bool(extra) or len(text) > limit
    preview = text[:limit].rstrip() if truncated else text
    return {
        "name": filename,
        "preview": preview,
        "truncated": truncated,
        "size_bytes": int(fst.st_size),
    }
