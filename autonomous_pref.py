"""Evidence-based, persona-independent preference storage.

Only structured event evidence is accepted. Nonempty source references identify
retries within a character/domain/item. Confidence is capped at one.
"""

import json
import sqlite3
from contextlib import closing
from datetime import date

from .afterglow import _text, _time

_DOMAIN_TO_KIND = {"food": "food", "use": "use", "leisure": "use"}


class AutonomousPrefStore:
    STATUSES = {"emerging", "formed", "fading", "shifted"}

    def __init__(self, db_path):
        self.db_path = str(db_path)
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS mind_auto_prefs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, cid TEXT NOT NULL,
                domain TEXT NOT NULL, item TEXT NOT NULL, status TEXT NOT NULL,
                confidence REAL NOT NULL, evidence_json TEXT NOT NULL,
                shifted_from TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL)""")
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_mind_auto_prefs_key ON mind_auto_prefs(cid, domain, item)")

    @staticmethod
    def _decode(row):
        item = dict(row)
        item["evidence"] = json.loads(item["evidence_json"])
        return item

    def observe_signal(self, cid, domain, item, *, local_date, pool_size=1,
                       explicit=False, positive_resonance=False, beat_higher_score=False,
                       silence_reason="", source_ref="", now_iso=None):
        if silence_reason:
            return {"accepted": False, "reason": "silence_ignored"}
        if not explicit and pool_size < 4 and not beat_higher_score:
            return {"accepted": False, "reason": "narrow_pool_noise"}
        cid, domain, item = (_text(cid, "cid"), _text(domain, "domain"), _text(item, "item"))
        local_date = date.fromisoformat(local_date).isoformat()
        now = _time(now_iso).isoformat()
        signal = dict(local_date=local_date, pool_size=pool_size, explicit=bool(explicit),
                      positive_resonance=bool(positive_resonance),
                      beat_higher_score=bool(beat_higher_score), source_ref=source_ref)
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            mapped_kind = _DOMAIN_TO_KIND.get(domain.lower(), domain.lower())
            if "mind_pref_rejections" in tables:
                rejected = conn.execute(
                    """
                    SELECT 1 FROM mind_pref_rejections
                    WHERE cid = ? AND kind IN (?, ?) AND value = ?
                    """,
                    (cid, domain, mapped_kind, item),
                ).fetchone()
                if rejected:
                    return {"accepted": False, "reason": "explicitly_rejected"}
            if "barriers" in tables:
                barrier = conn.execute(
                    """
                    SELECT 1 FROM barriers
                    WHERE cid = ? AND kind IN ('', ?, ?)
                      AND value IN ('', ?) AND day >= ?
                    """,
                    (cid, domain, mapped_kind, item, local_date),
                ).fetchone()
                if barrier:
                    return {"accepted": False, "reason": "revoked_barrier"}
            row = conn.execute("SELECT * FROM mind_auto_prefs WHERE cid=? AND domain=? AND item=?",
                               (cid, domain, item)).fetchone()
            evidence = json.loads(row["evidence_json"]) if row else []
            if source_ref and any(e["source_ref"] == source_ref for e in evidence):
                return {"accepted": False, "reason": "duplicate_source", **self._decode(row)}
            evidence.append(signal)
            wide = [e for e in evidence if e["pool_size"] >= 4]
            confirmed = any(e["explicit"] for e in evidence) or (
                len({e["local_date"] for e in wide}) >= 2
                and any(e["positive_resonance"] or e["beat_higher_score"] for e in evidence))
            status = "formed" if confirmed else "emerging"
            confidence = min(1.0, (0.7 if confirmed else 0.2) + 0.05 * len({e["local_date"] for e in evidence}))
            conn.execute("""INSERT INTO mind_auto_prefs
                (cid, domain, item, status, confidence, evidence_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cid, domain, item) DO UPDATE SET status=excluded.status,
                confidence=excluded.confidence, evidence_json=excluded.evidence_json,
                updated_at=excluded.updated_at""",
                (cid, domain, item, status, confidence, json.dumps(evidence, ensure_ascii=False), now, now))
            result = conn.execute("SELECT * FROM mind_auto_prefs WHERE cid=? AND domain=? AND item=?",
                                  (cid, domain, item)).fetchone()
            return {"accepted": True, **self._decode(result)}

    def apply_decay_or_shift(self, cid, *, current_date, fade_days=14,
                             competing_domain="", competing_item="", now_iso=None):
        today = date.fromisoformat(current_date)
        if fade_days < 1:
            raise ValueError("fade_days must be positive")
        now = _time(now_iso).isoformat()
        faded, shifted = [], []
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("SELECT * FROM mind_auto_prefs WHERE cid=?", (cid,)).fetchall()
            prefs = [self._decode(row) for row in rows]
            for pref in prefs:
                last = max(date.fromisoformat(e["local_date"]) for e in pref["evidence"])
                if pref["status"] == "formed" and (today - last).days >= fade_days:
                    pref["status"] = "fading"
                    pref["confidence"] *= 0.5
                    conn.execute("UPDATE mind_auto_prefs SET status='fading', confidence=?, updated_at=? WHERE id=?",
                                 (pref["confidence"], now, pref["id"]))
                    faded.append(pref["item"])
            competitor = next((p for p in prefs if p["domain"] == competing_domain
                               and p["item"] == competing_item and p["status"] == "formed"), None)
            if competitor:
                for old in prefs:
                    if (old["domain"] == competitor["domain"] and old["id"] != competitor["id"]
                            and old["status"] in {"fading", "formed"}
                            and old["confidence"] < competitor["confidence"]
                            and old["created_at"] <= competitor["created_at"]):
                        conn.execute("UPDATE mind_auto_prefs SET status='shifted', updated_at=? WHERE id=?",
                                     (now, old["id"]))
                        shifted.append(old["item"])
                if shifted:
                    # The strongest displaced preference is the immediate predecessor.
                    predecessor = max((p for p in prefs if p["item"] in shifted
                                       and p["domain"] == competitor["domain"]),
                                      key=lambda p: (p["confidence"], p["item"]))
                    conn.execute("UPDATE mind_auto_prefs SET shifted_from=?, updated_at=? WHERE id=?",
                                 (predecessor["item"], now, competitor["id"]))
        return {"faded": faded, "shifted": shifted}

    def list_prefs(self, cid, *, status="all", limit=20):
        if status != "all" and status not in self.STATUSES:
            raise ValueError("unknown preference status")
        query = "SELECT * FROM mind_auto_prefs WHERE cid=?"
        params = [cid]
        if status != "all":
            query += " AND status=?"
            params.append(status)
        query += " ORDER BY confidence DESC, domain, item LIMIT ?"
        params.append(max(0, int(limit)))
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            return [self._decode(row) for row in conn.execute(query, params)]
