"""v0.5.0 Life moments collection, album metadata, and non-destructive archive."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
from typing import Any

_SOURCE_MODULES = {"city", "recall", "weather", "schedule", "manual"}
_UNSAFE_PATH_RE = re.compile(r"(?:^/|^[a-zA-Z]:|\\|\.\.)")


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _valid_day(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("local_date must be YYYY-MM-DD")
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("local_date must be YYYY-MM-DD")
    return value


def _valid_text(value: str, limit: int = 80, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError("expected string")
    cleaned = value.strip()
    if not cleaned:
        if allow_empty:
            return ""
        raise ValueError("text cannot be empty")
    if len(cleaned) > limit or any(not ch.isprintable() for ch in cleaned):
        raise ValueError(f"text must be printable and <= {limit} chars")
    return cleaned


def _valid_media_ref(value: str) -> str:
    if not value:
        return ""
    if not isinstance(value, str):
        raise ValueError("media_ref must be a string")
    cleaned = value.strip()
    if not cleaned:
        return ""
    if len(cleaned) > 256 or _UNSAFE_PATH_RE.search(cleaned):
        raise ValueError("media_ref must be a safe relative POSIX path")
    if any(not ch.isprintable() for ch in cleaned):
        raise ValueError("media_ref contains non-printable characters")
    return cleaned


class MomentStore:
    """Explicit life-moment collection with 20-item active pool & lossless archive."""

    def __init__(self, db_path: str | os.PathLike[str], active_limit: int = 20) -> None:
        self.db_path = str(db_path)
        if self.db_path == ":memory:":
            raise ValueError("short connections require a file database")
        if not isinstance(active_limit, int) or active_limit < 1 or active_limit > 200:
            raise ValueError("active_limit must be between 1 and 200")
        self.active_limit = active_limit
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS mind_moments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cid TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    local_date TEXT NOT NULL,
                    city TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL,
                    source_module TEXT NOT NULL,
                    source_snapshot TEXT NOT NULL,
                    media_ref TEXT NOT NULL DEFAULT '',
                    weight REAL NOT NULL DEFAULT 1.0,
                    recall_count INTEGER NOT NULL DEFAULT 0,
                    last_recalled_at TEXT,
                    created_at TEXT NOT NULL,
                    archived_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_mind_moments_cid_arch
                    ON mind_moments(cid, archived_at);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_mind_moments_cid_event
                    ON mind_moments(cid, event_id);
                """
            )

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.db_path, timeout=5.0)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        snap_raw = row["source_snapshot"] or "{}"
        try:
            snapshot = json.loads(snap_raw)
        except Exception:
            snapshot = {}
        return {
            "id": int(row["id"]),
            "cid": str(row["cid"]),
            "event_id": str(row["event_id"]),
            "local_date": str(row["local_date"]),
            "city": str(row["city"]),
            "summary": str(row["summary"]),
            "source_module": str(row["source_module"]),
            "source_snapshot": snapshot,
            "media_ref": str(row["media_ref"]),
            "weight": float(row["weight"]),
            "recall_count": int(row["recall_count"]),
            "last_recalled_at": row["last_recalled_at"],
            "created_at": str(row["created_at"]),
            "archived_at": row["archived_at"],
            "status": "archived" if row["archived_at"] else "active",
        }

    def _enforce_active_limit(
        self,
        conn: sqlite3.Connection,
        cid: str,
        *,
        exclude_id: int,
        now_iso: str,
    ) -> dict[str, Any] | None:
        active_cnt = conn.execute(
            "SELECT COUNT(*) FROM mind_moments WHERE cid = ? AND archived_at IS NULL",
            (cid,),
        ).fetchone()[0]
        if active_cnt <= self.active_limit:
            return None
        victim = conn.execute(
            """
            SELECT * FROM mind_moments
            WHERE cid = ? AND archived_at IS NULL AND id != ?
            ORDER BY weight ASC, COALESCE(last_recalled_at, created_at) ASC, id ASC
            LIMIT 1
            """,
            (cid, exclude_id),
        ).fetchone()
        if victim is None:
            return None
        conn.execute(
            "UPDATE mind_moments SET archived_at = ?, weight = 0.1 WHERE id = ? AND cid = ?",
            (now_iso, victim["id"], cid),
        )
        updated = conn.execute(
            "SELECT * FROM mind_moments WHERE id = ? AND cid = ?",
            (victim["id"], cid),
        ).fetchone()
        return self._row_to_dict(updated)

    def collect(
        self,
        cid: str,
        summary: str,
        *,
        local_date: str,
        source_module: str = "manual",
        event_id: str = "",
        city: str = "",
        media_ref: str = "",
        mood_bg: str = "",
        label: str = "",
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        clean_cid = _valid_text(cid, limit=128)
        clean_summary = _valid_text(summary, limit=80)
        clean_date = _valid_day(local_date)
        if source_module not in _SOURCE_MODULES:
            raise ValueError(f"unsupported source_module: {source_module}")
        clean_event = _valid_text(event_id, limit=128, allow_empty=True)
        if not clean_event:
            clean_event = f"manual:{uuid.uuid4().hex[:12]}"
        clean_city = _valid_text(city, limit=64, allow_empty=True)
        clean_media = _valid_media_ref(media_ref)
        clean_mood = _valid_text(mood_bg, limit=32, allow_empty=True)
        clean_label = _valid_text(label, limit=64, allow_empty=True)
        ts = now_iso or _now_iso()

        snapshot = {
            "event_id": clean_event,
            "local_date": clean_date,
            "city": clean_city,
            "source_module": source_module,
            "label": clean_label or clean_summary[:24],
            "mood_bg": clean_mood,
        }

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM mind_moments WHERE cid = ? AND event_id = ?",
                (clean_cid, clean_event),
            ).fetchone()
            if existing is not None:
                return {
                    "item": self._row_to_dict(existing),
                    "duplicate": True,
                    "archived_overflow": None,
                }
            cur = conn.execute(
                """
                INSERT INTO mind_moments (
                    cid, event_id, local_date, city, summary, source_module,
                    source_snapshot, media_ref, weight, recall_count,
                    last_recalled_at, created_at, archived_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1.0, 0, NULL, ?, NULL)
                """,
                (
                    clean_cid,
                    clean_event,
                    clean_date,
                    clean_city,
                    clean_summary,
                    source_module,
                    json.dumps(snapshot, ensure_ascii=False),
                    clean_media,
                    ts,
                ),
            )
            new_id = int(cur.lastrowid)
            overflow = self._enforce_active_limit(
                conn, clean_cid, exclude_id=new_id, now_iso=ts
            )
            row = conn.execute(
                "SELECT * FROM mind_moments WHERE id = ? AND cid = ?",
                (new_id, clean_cid),
            ).fetchone()
            return {
                "item": self._row_to_dict(row),
                "duplicate": False,
                "archived_overflow": overflow,
            }

    def archive(
        self, cid: str, moment_id: int, *, now_iso: str | None = None
    ) -> dict[str, Any]:
        clean_cid = _valid_text(cid, limit=128)
        ts = now_iso or _now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM mind_moments WHERE id = ? AND cid = ?",
                (int(moment_id), clean_cid),
            ).fetchone()
            if row is None:
                raise KeyError(f"moment {moment_id} not found for cid {clean_cid}")
            if row["archived_at"] is None:
                conn.execute(
                    "UPDATE mind_moments SET archived_at = ?, weight = 0.1 WHERE id = ? AND cid = ?",
                    (ts, int(moment_id), clean_cid),
                )
                row = conn.execute(
                    "SELECT * FROM mind_moments WHERE id = ? AND cid = ?",
                    (int(moment_id), clean_cid),
                ).fetchone()
            return self._row_to_dict(row)

    def restore(
        self, cid: str, moment_id: int, *, now_iso: str | None = None
    ) -> dict[str, Any]:
        clean_cid = _valid_text(cid, limit=128)
        ts = now_iso or _now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM mind_moments WHERE id = ? AND cid = ?",
                (int(moment_id), clean_cid),
            ).fetchone()
            if row is None:
                raise KeyError(f"moment {moment_id} not found for cid {clean_cid}")
            conn.execute(
                "UPDATE mind_moments SET archived_at = NULL, weight = 1.0 WHERE id = ? AND cid = ?",
                (int(moment_id), clean_cid),
            )
            overflow = self._enforce_active_limit(
                conn, clean_cid, exclude_id=int(moment_id), now_iso=ts
            )
            updated = conn.execute(
                "SELECT * FROM mind_moments WHERE id = ? AND cid = ?",
                (int(moment_id), clean_cid),
            ).fetchone()
            return {
                "item": self._row_to_dict(updated),
                "archived_overflow": overflow,
            }

    def list_moments(
        self, cid: str, *, status: str = "all", limit: int = 50
    ) -> list[dict[str, Any]]:
        clean_cid = _valid_text(cid, limit=128)
        if status not in ("all", "active", "archived"):
            raise ValueError("status must be all, active, or archived")
        lim = max(1, min(int(limit), 200))
        where = "cid = ?"
        if status == "active":
            where += " AND archived_at IS NULL"
        elif status == "archived":
            where += " AND archived_at IS NOT NULL"
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM mind_moments
                WHERE {where}
                ORDER BY (archived_at IS NOT NULL) ASC, created_at DESC, id DESC
                LIMIT ?
                """,
                (clean_cid, lim),
            ).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def active_for_recall(self, cid: str, *, limit: int = 5) -> list[dict[str, Any]]:
        clean_cid = _valid_text(cid, limit=128)
        lim = max(1, min(int(limit), self.active_limit))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM mind_moments
                WHERE cid = ? AND archived_at IS NULL
                ORDER BY weight DESC, created_at DESC, id DESC
                LIMIT ?
                """,
                (clean_cid, lim),
            ).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def mark_recalled(
        self, cid: str, moment_id: int, *, now_iso: str | None = None
    ) -> bool:
        clean_cid = _valid_text(cid, limit=128)
        ts = now_iso or _now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE mind_moments
                SET recall_count = recall_count + 1, last_recalled_at = ?
                WHERE id = ? AND cid = ? AND archived_at IS NULL
                """,
                (ts, int(moment_id), clean_cid),
            )
            return cur.rowcount > 0

    def verify_source(self, cid: str, moment_id: int) -> dict[str, Any]:
        clean_cid = _valid_text(cid, limit=128)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM mind_moments WHERE id = ? AND cid = ?",
                (int(moment_id), clean_cid),
            ).fetchone()
            if row is None:
                return {"ok": False, "reason": "not_found"}
            item = self._row_to_dict(row)
            snap = item["source_snapshot"]
            ok = (
                isinstance(snap, dict)
                and snap.get("event_id") == item["event_id"]
                and snap.get("local_date") == item["local_date"]
                and snap.get("source_module") == item["source_module"]
            )
            return {
                "ok": ok,
                "moment_id": item["id"],
                "cid": item["cid"],
                "status": item["status"],
                "snapshot": snap,
            }

    def counts(self, cid: str) -> dict[str, int]:
        clean_cid = _valid_text(cid, limit=128)
        with self._connect() as conn:
            active = conn.execute(
                "SELECT COUNT(*) FROM mind_moments WHERE cid = ? AND archived_at IS NULL",
                (clean_cid,),
            ).fetchone()[0]
            archived = conn.execute(
                "SELECT COUNT(*) FROM mind_moments WHERE cid = ? AND archived_at IS NOT NULL",
                (clean_cid,),
            ).fetchone()[0]
            return {
                "active": int(active),
                "archived": int(archived),
                "total": int(active + archived),
                "limit": self.active_limit,
            }
