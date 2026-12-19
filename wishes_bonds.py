"""v0.8.0 Long-term wishes & v0.9.0 partner bonds and proactive sharing urge."""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

_WISH_CATEGORIES = {"experience", "craft", "visit", "gift", "quiet_goal"}
_WISH_STATUSES = {"dreaming", "active", "fulfilled", "paused"}


def _now_dt() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _parse_iso(value: str | None) -> datetime:
    if not value:
        return _now_dt()
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _clean_text(value: str, limit: int = 80, *, allow_empty: bool = False) -> str:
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


class WishBondStore:
    """Persona-agnostic long-term wishes, partner bonds, and quiet-aware share urge."""

    def __init__(self, db_path: str | os.PathLike[str], max_active_wishes: int = 5) -> None:
        self.db_path = str(db_path)
        if self.db_path == ":memory:":
            raise ValueError("short connections require a file database")
        self.max_active_wishes = max(1, min(int(max_active_wishes), 20))
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS mind_wishes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cid TEXT NOT NULL,
                    title TEXT NOT NULL,
                    category TEXT NOT NULL,
                    origin_ref TEXT NOT NULL DEFAULT '',
                    progress INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'dreaming',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    fulfilled_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_mind_wishes_cid_status
                    ON mind_wishes(cid, status);

                CREATE TABLE IF NOT EXISTS mind_bonds (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cid TEXT NOT NULL,
                    partner_cid TEXT NOT NULL,
                    affinity_note TEXT NOT NULL DEFAULT '',
                    shared_moments_count INTEGER NOT NULL DEFAULT 0,
                    last_shared_at TEXT,
                    share_urge REAL NOT NULL DEFAULT 0.0,
                    cooldown_until TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_mind_bonds_pair
                    ON mind_bonds(cid, partner_cid);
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

    # ---- v0.8.0 Long-term Wishes ----

    def add_wish(
        self,
        cid: str,
        title: str,
        *,
        category: str = "experience",
        origin_ref: str = "",
        status: str = "active",
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        clean_cid = _clean_text(cid, 128)
        clean_title = _clean_text(title, 80)
        if category not in _WISH_CATEGORIES:
            raise ValueError(f"unsupported wish category: {category}")
        if status not in _WISH_STATUSES:
            raise ValueError(f"unsupported wish status: {status}")
        clean_origin = _clean_text(origin_ref, 128, allow_empty=True)
        ts = _parse_iso(now_iso).isoformat()

        with self._connect() as conn:
            if status in ("dreaming", "active"):
                active_cnt = conn.execute(
                    "SELECT COUNT(*) FROM mind_wishes WHERE cid = ? AND status IN ('dreaming', 'active')",
                    (clean_cid,),
                ).fetchone()[0]
                if active_cnt >= self.max_active_wishes:
                    raise ValueError(f"active wish limit ({self.max_active_wishes}) reached")
            fulfilled_at = ts if status == "fulfilled" else None
            progress = 100 if status == "fulfilled" else 0
            cur = conn.execute(
                """
                INSERT INTO mind_wishes (
                    cid, title, category, origin_ref, progress, status,
                    created_at, updated_at, fulfilled_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (clean_cid, clean_title, category, clean_origin, progress, status, ts, ts, fulfilled_at),
            )
            row = conn.execute(
                "SELECT * FROM mind_wishes WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
            return dict(row)

    def update_wish_progress(
        self,
        cid: str,
        wish_id: int,
        progress: int,
        *,
        status: str | None = None,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        clean_cid = _clean_text(cid, 128)
        pct = max(0, min(int(progress), 100))
        ts = _parse_iso(now_iso).isoformat()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM mind_wishes WHERE id = ? AND cid = ?",
                (int(wish_id), clean_cid),
            ).fetchone()
            if row is None:
                raise KeyError(f"wish {wish_id} not found for {clean_cid}")
            new_status = status or ("fulfilled" if pct >= 100 else row["status"])
            if new_status not in _WISH_STATUSES:
                raise ValueError(f"invalid wish status: {new_status}")
            fulfilled_at = ts if new_status == "fulfilled" else row["fulfilled_at"]
            conn.execute(
                """
                UPDATE mind_wishes
                SET progress = ?, status = ?, updated_at = ?, fulfilled_at = ?
                WHERE id = ? AND cid = ?
                """,
                (pct, new_status, ts, fulfilled_at, int(wish_id), clean_cid),
            )
            updated = conn.execute(
                "SELECT * FROM mind_wishes WHERE id = ? AND cid = ?",
                (int(wish_id), clean_cid),
            ).fetchone()
            return dict(updated)

    def list_wishes(
        self, cid: str, *, status: str = "all", limit: int = 20
    ) -> list[dict[str, Any]]:
        clean_cid = _clean_text(cid, 128)
        lim = max(1, min(int(limit), 100))
        where = "cid = ?"
        params: list[Any] = [clean_cid]
        if status != "all":
            if status not in _WISH_STATUSES:
                raise ValueError("invalid wish status filter")
            where += " AND status = ?"
            params.append(status)
        params.append(lim)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM mind_wishes
                WHERE {where}
                ORDER BY (status = 'fulfilled') ASC, updated_at DESC, id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    # ---- v0.9.0 Partner Bonds & Proactive Sharing Urge ----

    def record_bond_interaction(
        self,
        cid: str,
        partner_cid: str,
        *,
        affinity_note: str = "",
        shared_moment: bool = False,
        cooldown_hours: float = 6.0,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        clean_cid = _clean_text(cid, 128)
        clean_partner = _clean_text(partner_cid, 128)
        if clean_cid == clean_partner:
            raise ValueError("partner_cid cannot equal cid")
        clean_note = _clean_text(affinity_note, 100, allow_empty=True)
        now_dt = _parse_iso(now_iso)
        ts = now_dt.isoformat()
        cd_until = (
            (now_dt + timedelta(hours=max(0.5, min(float(cooldown_hours), 72.0)))).isoformat()
            if shared_moment
            else None
        )

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM mind_bonds WHERE cid = ? AND partner_cid = ?",
                (clean_cid, clean_partner),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO mind_bonds (
                        cid, partner_cid, affinity_note, shared_moments_count,
                        last_shared_at, share_urge, cooldown_until, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 0.0, ?, ?)
                    """,
                    (
                        clean_cid,
                        clean_partner,
                        clean_note,
                        1 if shared_moment else 0,
                        ts if shared_moment else None,
                        cd_until,
                        ts,
                    ),
                )
            else:
                new_cnt = int(existing["shared_moments_count"]) + (1 if shared_moment else 0)
                new_last = ts if shared_moment else existing["last_shared_at"]
                new_cd = cd_until if shared_moment else existing["cooldown_until"]
                new_note = clean_note or existing["affinity_note"]
                conn.execute(
                    """
                    UPDATE mind_bonds
                    SET affinity_note = ?, shared_moments_count = ?, last_shared_at = ?,
                        cooldown_until = ?, updated_at = ?
                    WHERE cid = ? AND partner_cid = ?
                    """,
                    (new_note, new_cnt, new_last, new_cd, ts, clean_cid, clean_partner),
                )
            row = conn.execute(
                "SELECT * FROM mind_bonds WHERE cid = ? AND partner_cid = ?",
                (clean_cid, clean_partner),
            ).fetchone()
            return dict(row)

    def evaluate_share_urge(
        self,
        cid: str,
        partner_cid: str,
        *,
        active_moments: list[dict[str, Any]],
        afterglow_intensity: float = 0.0,
        quiet_active: bool = False,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        """Compute quiet-safe, cooldown-respecting sharing urge grounded ONLY in active moments."""
        clean_cid = _clean_text(cid, 128)
        clean_partner = _clean_text(partner_cid, 128)
        now_dt = _parse_iso(now_iso)
        ts = now_dt.isoformat()

        # Filter strictly to non-archived moments
        eligible = [m for m in (active_moments or []) if not m.get("archived_at")]

        with self._connect() as conn:
            bond = conn.execute(
                "SELECT * FROM mind_bonds WHERE cid = ? AND partner_cid = ?",
                (clean_cid, clean_partner),
            ).fetchone()

            if quiet_active:
                reason = "quiet_solitude_active"
                urge = 0.0
                should_share = False
                suggested = None
            elif bond is not None and bond["cooldown_until"] and _parse_iso(bond["cooldown_until"]) > now_dt:
                reason = "cooldown_active"
                urge = 0.0
                should_share = False
                suggested = None
            elif not eligible:
                reason = "no_active_moment"
                urge = 0.0
                should_share = False
                suggested = None
            else:
                glow = max(0.0, min(float(afterglow_intensity), 1.0))
                moment_boost = min(0.55, 0.25 + 0.1 * min(len(eligible), 3))
                urge = round(min(1.0, moment_boost + 0.45 * glow), 4)
                should_share = urge >= 0.55
                reason = "ready_to_share" if should_share else "below_threshold"
                suggested = eligible[0] if should_share else None

            if bond is not None:
                conn.execute(
                    "UPDATE mind_bonds SET share_urge = ?, updated_at = ? WHERE id = ?",
                    (urge, ts, bond["id"]),
                )

            return {
                "cid": clean_cid,
                "partner_cid": clean_partner,
                "should_share": should_share,
                "share_urge": urge,
                "reason": reason,
                "suggested_moment": suggested,
            }

    def list_bonds(self, cid: str, *, limit: int = 20) -> list[dict[str, Any]]:
        clean_cid = _clean_text(cid, 128)
        lim = max(1, min(int(limit), 100))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM mind_bonds
                WHERE cid = ?
                ORDER BY shared_moments_count DESC, updated_at DESC
                LIMIT ?
                """,
                (clean_cid, lim),
            ).fetchall()
            return [dict(r) for r in rows]
