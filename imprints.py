"""Bounded relationship memories, separate from personality and factual recall."""

import hashlib
import json
import math
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone


# Independent allowlist at the receiving boundary. Never learn a game-supplied string.
PLAY_MILESTONES = {
    "tavern_first_card": ("酒馆初作", "酒馆里的首张自创人物卡完成了", ("酒馆", "角色卡"), 0.86, "happy"),
    "tavern_multiplayer": ("酒馆同游", "和伙伴在酒馆合演了故事", ("酒馆", "合演"), 0.80, "warm"),
    "trpg_highlight": ("跑团高光", "跑团冒险中有了亮眼表现", ("跑团", "大成功", "MVP"), 0.85, "excited"),
    "trpg_fumble": ("跑团翻车", "跑团时意外翻车，笑着推进了冒险", ("跑团", "大失败", "翻车"), 0.80, "relaxed"),
    "trpg_campaign_milestone": ("战役纪念", "长线跑团战役迎来了新的里程碑", ("跑团", "战役", "结团"), 0.88, "warm"),
}


@contextmanager
def connection(path, *, write=False):
    with closing(sqlite3.connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=5000")
        if write:
            db.execute("BEGIN IMMEDIATE")
        yield db


def utc_time(value=None):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00")) if value else datetime.now(timezone.utc)
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _card(row):
    item = dict(row)
    for key in ("triggers", "evidence_days"):
        item[key] = json.loads(item.pop(key + "_json"))
    return item


def wish_subject(row):
    origin = row["origin_ref"]
    if origin.startswith("city_wish:"):
        return origin.split(":", 1)[1].strip()
    return re.sub(r"（约¥.*?）", "", row["title"]).removeprefix("攒钱买").strip()


class ImprintStore:
    def __init__(self, db_path):
        self.db_path = db_path
        with connection(db_path, write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS mind_imprints (
                id INTEGER PRIMARY KEY, cid TEXT NOT NULL, category TEXT NOT NULL,
                summary TEXT NOT NULL, triggers_json TEXT NOT NULL, source_ref TEXT NOT NULL,
                pinned INTEGER NOT NULL, status TEXT NOT NULL, evidence_days_json TEXT NOT NULL,
                weight REAL NOT NULL, trigger_count INTEGER NOT NULL DEFAULT 0,
                last_triggered_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                archived_at TEXT)""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_imprint_source
                ON mind_imprints(cid,source_ref) WHERE source_ref <> ''""")
            db.execute("""CREATE INDEX IF NOT EXISTS idx_imprint_pool
                ON mind_imprints(cid,status,archived_at)""")

    @staticmethod
    def _make_room(db, cid, stamp):
        rows = db.execute("""SELECT id,pinned FROM mind_imprints
            WHERE cid=? AND status='active' AND archived_at IS NULL
            ORDER BY pinned, weight, COALESCE(last_triggered_at,updated_at), id""", (cid,)).fetchall()
        if len(rows) < 25:
            return
        if rows[0]["pinned"]:
            raise ValueError("all active imprints are pinned")
        db.execute("UPDATE mind_imprints SET archived_at=? WHERE id=?", (stamp, rows[0]["id"]))

    def record_imprint(self, cid, category, summary, *, triggers=(), source_ref="",
                       pinned=False, weight=0.5, local_date=None, now_iso=None, once=False):
        if category not in {"milestone", "promise", "knot", "pattern"}:
            raise ValueError("invalid category")
        if not isinstance(cid, str) or not cid.strip() or not isinstance(source_ref, str):
            raise ValueError("invalid identity")
        if (not isinstance(summary, str) or not summary.strip()
                or not summary.isprintable() or len(summary) > 80):
            raise ValueError("expected a printable summary of 1–80 characters")
        if isinstance(triggers, str):
            triggers = [triggers]
        tags = list(dict.fromkeys(t.strip() for t in triggers if isinstance(t, str) and t.strip()))
        source_ref = source_ref.strip()
        if category == "pattern" and not source_ref:
            norm = " ".join(summary.split()).casefold()
            source_ref = f"pattern:{hashlib.sha1(norm.encode('utf-8')).hexdigest()[:16]}"
        weight = float(weight)
        if not math.isfinite(weight) or not 0 <= weight <= 1:
            raise ValueError("invalid weight")
        now = utc_time(now_iso)
        stamp = now.isoformat()
        day = date.fromisoformat(local_date).isoformat() if local_date else now.date().isoformat()
        with connection(self.db_path, write=True) as db:
            old = db.execute("""SELECT * FROM mind_imprints
                WHERE cid=? AND source_ref=? AND source_ref<>''""", (cid, source_ref)).fetchone()
            if old:
                if once:
                    return None
                if old["category"] != category:
                    raise ValueError("source category mismatch")
                item = _card(old)
                if day in item["evidence_days"] or item["archived_at"]:
                    return item
                days = sorted([*item["evidence_days"], day])
                if item["status"] == "candidate":
                    self._make_room(db, cid, stamp)
                ident = item["id"]
                db.execute("""UPDATE mind_imprints SET evidence_days_json=?,status='active',
                    weight=min(1.0,weight+0.05),updated_at=? WHERE id=?""",
                           (json.dumps(days), stamp, ident))
            else:
                status = "candidate" if category == "pattern" else "active"
                if status == "active":
                    self._make_room(db, cid, stamp)
                ident = db.execute("""INSERT INTO mind_imprints
                    (cid,category,summary,triggers_json,source_ref,pinned,status,
                     evidence_days_json,weight,created_at,updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (cid, category, summary.strip(), json.dumps(tags), source_ref,
                     int(category == "promise" or bool(pinned)), status,
                     json.dumps([day]), weight, stamp, stamp)).lastrowid
            return _card(db.execute("SELECT * FROM mind_imprints WHERE id=?", (ident,)).fetchone())

    def record_play_milestone(self, cid, kind, event_id, label, summary, *, local_date, now_iso):
        """Return the fixed afterglow mood only for a newly committed milestone."""
        template = PLAY_MILESTONES.get(kind)
        if (not template or not isinstance(event_id, str)
                or not re.fullmatch(rf"play:{kind}:[0-9a-f]{{64}}", event_id)
                or (label, summary) != template[:2]):
            return None
        tag, text, triggers, weight, mood = template
        item = self.record_imprint(cid, "milestone", text, triggers=(tag, *triggers),
                                   source_ref=event_id, weight=weight, local_date=local_date,
                                   now_iso=now_iso, once=True)
        return mood if item else None

    def list_imprints(self, cid, include_archived=False, include_candidates=False, limit=30):
        with connection(self.db_path) as db:
            return [_card(r) for r in db.execute("""SELECT * FROM mind_imprints WHERE cid=?
                AND (? OR archived_at IS NULL) AND (? OR status='active')
                ORDER BY pinned DESC,weight DESC,id DESC LIMIT ?""",
                (cid, include_archived, include_candidates, max(0, int(limit))))]

    def archive_imprint(self, cid, imprint_id):
        with connection(self.db_path, write=True) as db:
            return bool(db.execute("""UPDATE mind_imprints SET archived_at=?
                WHERE cid=? AND id=? AND archived_at IS NULL""",
                (utc_time().isoformat(), cid, imprint_id)).rowcount)

    def record_trigger(self, cid, imprint_id, now_iso=None, *, db=None):
        if db is None:
            with connection(self.db_path, write=True) as tx:
                return self.record_trigger(cid, imprint_id, now_iso, db=tx)
        return bool(db.execute("""UPDATE mind_imprints SET trigger_count=trigger_count+1,
            last_triggered_at=? WHERE cid=? AND id=? AND status='active' AND archived_at IS NULL""",
            (utc_time(now_iso).isoformat(), cid, imprint_id)).rowcount)

    def collect_milestones(self, cid):
        """Import only unseen sources. Polling the same event is never fresh evidence."""
        with connection(self.db_path) as db:
            rows = db.execute("""SELECT event_id AS ref,summary,local_date,created_at,
                    NULL AS title,NULL AS origin_ref FROM mind_moments m
                WHERE cid=? AND event_id GLOB 'song:*' AND archived_at IS NULL
                AND NOT EXISTS (SELECT 1 FROM mind_imprints i WHERE i.cid=m.cid
                    AND i.source_ref<>'' AND i.source_ref=m.event_id)
                UNION ALL
                SELECT 'wish:'||id,NULL,NULL,coalesce(fulfilled_at,updated_at),title,origin_ref
                FROM mind_wishes w WHERE cid=? AND status='fulfilled'
                AND NOT EXISTS (SELECT 1 FROM mind_imprints i WHERE i.cid=w.cid
                    AND i.source_ref<>'' AND i.source_ref='wish:'||w.id)
                ORDER BY created_at""", (cid, cid)).fetchall()
        for row in rows:
            if row["summary"]:
                match = re.search(r"《([^》]+)》", row["summary"])
                name = match[1] if match else row["summary"]
                tags = [name, "写歌", "新歌", "歌曲"]
                summary = f"歌曲《{name[:45]}》留在相册，值得纪念"
            else:
                name = wish_subject(row)
                tags = [name, "愿望"]
                summary = f"关于{name[:45]}的愿望达成，期待有了回报"
            self.record_imprint(cid, "milestone", summary, triggers=tags,
                                source_ref=row["ref"], local_date=row["local_date"] or row["created_at"][:10])
