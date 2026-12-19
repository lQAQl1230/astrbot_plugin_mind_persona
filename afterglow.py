"""Read-only emotional background snapshots, independent of emotion scoring.

Callers must supply event summaries, never private conversation transcripts.
Naive timestamps are interpreted as UTC. Stored timestamps use UTC throughout.
"""

import math
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone


def _time(value=None):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00")) if value else datetime.now(timezone.utc)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc)


def _text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be nonempty text")
    return value.strip()


def _clamp(value, low, high):
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("value must be finite")
    return max(low, min(high, value))


class AfterglowStore:
    def __init__(self, db_path):
        self.db_path = str(db_path)
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS mind_afterglow (
                id INTEGER PRIMARY KEY AUTOINCREMENT, cid TEXT NOT NULL,
                local_date TEXT NOT NULL, mood_tag TEXT NOT NULL,
                intensity REAL NOT NULL, source_ref TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '', decay_hours REAL NOT NULL DEFAULT 24.0,
                created_at TEXT NOT NULL, expires_at TEXT NOT NULL)""")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mind_afterglow_expiry ON mind_afterglow(cid, expires_at)")

    def record(self, cid, mood_tag, intensity, *, local_date, source_ref="", note="", decay_hours=24.0, now_iso=None):
        cid = _text(cid, "cid")
        mood_tag = _text(mood_tag, "mood_tag")
        if len(mood_tag) > 32:
            raise ValueError("mood_tag must be at most 32 characters")
        local_date = date.fromisoformat(local_date).isoformat()
        intensity = _clamp(intensity, 0.05, 1.0)
        decay_hours = _clamp(decay_hours, 1.0, 168.0)
        created = _time(now_iso)
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("""INSERT INTO mind_afterglow
                (cid, local_date, mood_tag, intensity, source_ref, note, decay_hours, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (cid, local_date, mood_tag, intensity, source_ref, note, decay_hours,
                 created.isoformat(), (created + timedelta(hours=decay_hours)).isoformat()))
            return dict(conn.execute("SELECT * FROM mind_afterglow WHERE id=?", (cursor.lastrowid,)).fetchone())

    def current_afterglow(self, cid, *, now_iso=None, limit=5):
        now = _time(now_iso)
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM mind_afterglow WHERE cid=? AND expires_at>?",
                                (cid, now.isoformat())).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            remaining = (_time(item["expires_at"]) - now).total_seconds()
            ratio = min(1.0, remaining / (item["decay_hours"] * 3600))
            item["effective_intensity"] = round(item["intensity"] * ratio, 4)
            if item["effective_intensity"] >= 0.05 and _time(item["created_at"]) <= now:
                items.append(item)
        items.sort(key=lambda item: (-item["effective_intensity"], item["id"]))
        return items[:max(0, int(limit))]

    def summary_background(self, cid, *, now_iso=None):
        items = self.current_afterglow(cid, now_iso=now_iso)
        return {"dominant": items[0]["mood_tag"] if items else None,
                "effective_intensity": items[0]["effective_intensity"] if items else 0.0,
                "items": items}
