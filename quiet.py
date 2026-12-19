"""Optional quiet bookkeeping, isolated from learning and preferences."""

import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path


REASONS = frozenset({
    "quiet",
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
})

_LABELS = {
    "quiet": "明确选择独处",
    "sleep": "睡眠",
    "busy": "忙碌",
    "weather": "天气限制",
    "prob_skip": "概率跳过",
    "unanswered": "未获回应",
    "offline": "离线",
    "no_activity": "无可用活动",
    "cooldown": "冷却中",
    "invalid": "机会或时段无效",
    "shared": "已主动分享",
}

_STATE = "mind_quiet_state_v1"
_SLOTS = "mind_quiet_slots_v1"


def _valid_day(day):
    if not isinstance(day, str):
        return False
    try:
        return date.fromisoformat(day).isoformat() == day
    except (TypeError, ValueError):
        return False


def _valid_cid(cid):
    return isinstance(cid, str) and bool(cid.strip())


def _valid_slot(slot, day):
    if not _valid_day(day) or not isinstance(slot, str):
        return False
    prefix = day + ":"
    if not slot.startswith(prefix):
        return False
    minute = slot[len(prefix):]
    if not minute or len(minute) > 4:
        return False
    if any(character not in "0123456789" for character in minute):
        return False
    number = int(minute)
    return 0 <= number <= 1439 and minute == str(number)


@contextmanager
def _connection(db_path, writable=False):
    connection = None
    try:
        path = Path(db_path).resolve(strict=True)
        if not path.is_file():
            raise ValueError("Quiet database is not an existing file")
        mode = "rw" if writable else "ro"
        connection = sqlite3.connect(
            path.as_uri() + "?mode=" + mode,
            uri=True,
            timeout=0.25,
            isolation_level=None,
        )
        connection.execute("PRAGMA busy_timeout = 250")
        if not writable:
            connection.execute("PRAGMA query_only = ON")
        connection.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
        yield connection
    finally:
        if connection is not None:
            try:
                if connection.in_transaction:
                    connection.rollback()
            finally:
                connection.close()


def available(db_path):
    """Validate the existing database without creating files or tables."""
    try:
        with _connection(db_path):
            return True
    except Exception:
        return False


def _initialize(connection):
    connection.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_STATE} (
            cid TEXT PRIMARY KEY,
            last_reason TEXT NOT NULL,
            last_at TEXT NOT NULL,
            quiet_day TEXT NOT NULL DEFAULT '',
            quiet_slot TEXT NOT NULL DEFAULT ''
        )
        """
    )
    connection.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_SLOTS} (
            cid TEXT NOT NULL,
            day TEXT NOT NULL,
            slot TEXT NOT NULL,
            PRIMARY KEY (cid, day, slot)
        )
        """
    )


def _exists(connection, table):
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone() is not None


def held(db_path, cid, slot, day):
    """Read only this role's explicit quiet claim for today's exact slot."""
    if not _valid_cid(cid) or not _valid_slot(slot, day):
        return False
    try:
        with _connection(db_path) as connection:
            if not _exists(connection, _SLOTS):
                return False
            return connection.execute(
                f"SELECT 1 FROM {_SLOTS} WHERE cid = ? AND day = ? AND slot = ?",
                (cid, day, slot),
            ).fetchone() is not None
    except Exception:
        return False


def note(db_path, cid, slot, reason, now):
    """Record a reason atomically; only quiet can write an explicit claim.

    The caller supplies its current Shanghai datetime. Repeated quiet claims
    return False and leave both the last reason and its timestamp unchanged.
    """
    if not _valid_cid(cid):
        return False
    if not isinstance(reason, str) or reason not in REASONS:
        return False
    if not isinstance(slot, str) or not isinstance(now, datetime):
        return False
    try:
        if now.tzinfo is None or now.utcoffset() != timedelta(hours=8):
            return False
        day = now.date().isoformat()
        if slot != "" and not _valid_slot(slot, day):
            return False
        if reason == "quiet" and not _valid_slot(slot, day):
            return False
        at = now.isoformat(timespec="microseconds")
        with _connection(db_path, writable=True) as connection:
            connection.execute("BEGIN IMMEDIATE")
            _initialize(connection)
            if reason == "quiet":
                duplicate = connection.execute(
                    f"SELECT 1 FROM {_SLOTS} "
                    "WHERE cid = ? AND day = ? AND slot = ?",
                    (cid, day, slot),
                ).fetchone()
                if duplicate is not None:
                    connection.rollback()
                    return False
                connection.execute(
                    f"INSERT INTO {_SLOTS} (cid, day, slot) VALUES (?, ?, ?)",
                    (cid, day, slot),
                )
                connection.execute(
                    f"DELETE FROM {_SLOTS} WHERE cid = ? AND day <> ?",
                    (cid, day),
                )
            row = connection.execute(
                f"SELECT quiet_day, quiet_slot FROM {_STATE} WHERE cid = ?",
                (cid,),
            ).fetchone()
            quiet_day, quiet_slot = row if row is not None else ("", "")
            if reason == "quiet":
                quiet_day, quiet_slot = day, slot
            if row is None:
                connection.execute(
                    f"INSERT INTO {_STATE} "
                    "(cid, last_reason, last_at, quiet_day, quiet_slot) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (cid, reason, at, quiet_day, quiet_slot),
                )
            elif reason == "quiet":
                connection.execute(
                    f"UPDATE {_STATE} SET last_reason = ?, last_at = ?, "
                    "quiet_day = ?, quiet_slot = ? WHERE cid = ?",
                    (reason, at, quiet_day, quiet_slot, cid),
                )
            else:
                connection.execute(
                    f"UPDATE {_STATE} SET last_reason = ?, last_at = ? "
                    "WHERE cid = ?",
                    (reason, at, cid),
                )
            connection.commit()
            return True
    except Exception:
        return False


def describe(db_path, cid, day):
    """Return a read-only summary restricted to the explicitly bound role."""
    if not _valid_cid(cid) or not _valid_day(day):
        return "安静记录不可用。"
    try:
        with _connection(db_path) as connection:
            if not _exists(connection, _STATE):
                return "当前绑定角色暂无安静记录。"
            row = connection.execute(
                f"SELECT last_reason, last_at, quiet_day, quiet_slot "
                f"FROM {_STATE} WHERE cid = ?",
                (cid,),
            ).fetchone()
            if row is None:
                return "当前绑定角色暂无安静记录。"
            reason, at, quiet_day, quiet_slot = row
            if not isinstance(reason, str) or reason not in REASONS:
                return "安静记录不可用。"
            if not isinstance(at, str):
                return "安静记录不可用。"
            timestamp = datetime.fromisoformat(at)
            if (
                timestamp.tzinfo is None
                or timestamp.utcoffset() != timedelta(hours=8)
            ):
                return "安静记录不可用。"
            quiet_text = "今日尚无明确独处记录"
            if quiet_day == day:
                if not _valid_slot(quiet_slot, day):
                    return "安静记录不可用。"
                if not _exists(connection, _SLOTS):
                    return "安静记录不可用。"
                marker = connection.execute(
                    f"SELECT 1 FROM {_SLOTS} "
                    "WHERE cid = ? AND day = ? AND slot = ?",
                    (cid, day, quiet_slot),
                ).fetchone()
                if marker is None:
                    return "安静记录不可用。"
                minute = int(quiet_slot[len(day) + 1:])
                quiet_text = (
                    f"今日最近明确独处时段：{minute // 60:02d}:"
                    f"{minute % 60:02d}（{quiet_slot}）"
                )
            return (
                f"最近原因：{_LABELS[reason]}\n"
                f"记录时间：{timestamp.isoformat(timespec='seconds')}\n"
                f"{quiet_text}\n"
                "时区：Asia/Shanghai；其他跳过原因不代表主动独处。"
            )
    except Exception:
        return "安静记录暂不可读。"
