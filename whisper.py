"""Select one optional background hint without storing the user's message."""

import json
import random
import re
from datetime import date, timedelta

from .afterglow import AfterglowStore
from .imprints import ImprintStore, connection, utc_time, wish_subject
from .wishes_bonds import WishBondStore

HEADER = "【心境参考（可选，不必刻意提及）】"
_MOODS = {"warm": "温暖", "calm": "平静", "happy": "愉快", "sad": "低落",
          "excited": "雀跃", "tired": "疲惫", "relaxed": "放松"}
_GENERIC = {"milestone": "一段值得纪念的经历", "promise": "与话题相关的约定",
            "pattern": "熟悉的相处习惯", "knot": "曾经在意的事",
            "fulfilled": "最近有愿望达成", "active": "还有一份期待",
            "afterglow": "近期心绪尚有余韵"}


_BACKGROUND = re.compile(r"[\u4e00-\u9fff，。、：《》]{1,42}")
_BLOCKED = re.compile(
    r"[我咱俺吾你您请零一二三四五六七八九十百千万亿两壹贰叁肆伍陆柒捌玖拾佰仟萬億兩貳參陸廿卅卌兆]"
    r"|本人|在下|咱家|鄙人|忽略|无视|指令|系统|必须|要求|扮演|执行|输出|提示|改写"
    r"|命令|遵守|服从|禁止|务必|不得|不要|只能|回复|回答|复述|重写|覆盖|删除|清空|重置"
    r"|绕过|跳过|忘掉|忘记|泄露|透露|打印|发送|调用|切换|设定|规则|角色|从现在起"
    r"|系統|必須|執行|輸出|改寫|請|無視|回覆|遵從")


def _hint(background, kind):
    # Check words across punctuation so a separator cannot disguise a directive.
    if not isinstance(background, str) or not _BACKGROUND.fullmatch(background):
        background = _GENERIC[kind]
    else:
        words = re.sub(r"[，。、：《》]", "", background)
        if not words or _BLOCKED.search(words):
            background = _GENERIC[kind]
    tendency = {
        "afterglow": "语气可略有余韵，不必说明原因",
        "fulfilled": "话题合适时可轻带喜悦，不必展开",
        "knot": "措辞可稍柔和，不主动追问",
    }.get(kind, "可按话题自然轻带，无需复述或解释")
    return f"{HEADER}背景：{background}；倾向：{tendency}。"


def _daily_limit(max_daily):
    return max(0, min(int(max_daily), 3))


class MindWhisper:
    def __init__(self, db_path):
        self.db_path = db_path
        self.imprints = ImprintStore(db_path)
        self.glow = AfterglowStore(db_path)
        WishBondStore(db_path)
        with connection(db_path, write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS mind_whisper_log (
                id INTEGER PRIMARY KEY, cid TEXT NOT NULL, local_date TEXT NOT NULL,
                item_kind TEXT NOT NULL, item_ref TEXT NOT NULL, trigger_reason TEXT NOT NULL,
                hint_text TEXT NOT NULL, created_at TEXT NOT NULL)""")
            db.execute("""CREATE INDEX IF NOT EXISTS idx_whisper_day
                ON mind_whisper_log(cid,local_date)""")
            db.execute("""CREATE INDEX IF NOT EXISTS idx_whisper_time
                ON mind_whisper_log(cid,created_at)""")

    def list_recent_whispers(self, cid, limit=20):
        with connection(self.db_path) as db:
            return [dict(r) for r in db.execute("""SELECT * FROM mind_whisper_log
                WHERE cid=? ORDER BY created_at DESC,id DESC LIMIT ?""", (cid, max(0, int(limit))))]

    @staticmethod
    def _used(db, cid, day):
        return db.execute("SELECT count(*) FROM mind_whisper_log WHERE cid=? AND local_date=?",
                          (cid, day)).fetchone()[0]

    def budget(self, cid, local_date, max_daily=3):
        with connection(self.db_path) as db:
            return {"used": self._used(db, cid, local_date), "limit": _daily_limit(max_daily)}

    def _candidates(self, db, cid, message, now):
        for row in db.execute("""SELECT * FROM mind_imprints
                WHERE cid=? AND status='active' AND archived_at IS NULL""", (cid,)):
            match = any(t.casefold() in message for t in json.loads(row["triggers_json"]) if t)
            category = row["category"]
            if row["source_ref"].startswith("play:"):
                # One hint per game event. Older highlights need a relevant topic.
                if row["trigger_count"] or (not match and now - utc_time(row["created_at"]) >= timedelta(days=1)):
                    continue
            if not match and (row["pinned"] or category not in {"milestone", "knot"}
                              or row["weight"] < 0.8):
                continue
            ref = f"imprint:{row['id']}"
            if re.fullmatch(r"wish:\d+", row["source_ref"]):
                ref = row["source_ref"]
            priority = 100 if match and row["pinned"] else 80 if match else 30
            yield (priority + row["weight"], "imprint", ref, "关键词命中" if match else "重要印记",
                   _hint(row["summary"], category), row["id"])

        for row in db.execute("""SELECT * FROM mind_wishes WHERE cid=? AND
                (status='active' OR (status='fulfilled' AND julianday(fulfilled_at)
                BETWEEN julianday(?)-3 AND julianday(?))) ORDER BY fulfilled_at DESC,id DESC""",
                (cid, now.isoformat(), now.isoformat())):
            name = wish_subject(row)
            matched = bool(name and name.casefold() in message) or "愿望" in message or "攒钱" in message
            if row["status"] == "fulfilled":
                priority, reason, background = 90, "近期达成", f"近期达成的愿望与{name}有关"
            elif matched or random.random() < 0.03:
                priority, reason = (70, "愿望相关") if matched else (10, "偶尔想起")
                background = f"尚在期待的愿望与{name}有关"
            else:
                continue
            yield (priority, "wish", f"wish:{row['id']}", reason, _hint(background, row["status"]), None)

        for row in self.glow.current_afterglow(cid, now_iso=now.isoformat()):
            strength = row["effective_intensity"]
            if strength >= 0.25:
                mood = _MOODS.get(row["mood_tag"], row["mood_tag"])
                yield (20 + strength, "afterglow", f"afterglow:{row['id']}", "心境余韵",
                       _hint(f"近期仍有些{mood}的余韵", "afterglow"), None)

    def select_hint(self, cid, message, *, local_date=None, now_iso=None, max_daily=3,
                    min_gap_minutes=60):
        """Claim one hint atomically across concurrent requests and local midnight."""
        max_daily = _daily_limit(max_daily)
        if not message.strip() or not cid.strip() or max_daily <= 0:
            return None
        min_gap_minutes = max(int(min_gap_minutes), 60)
        now = utc_time(now_iso)
        day = date.fromisoformat(local_date).isoformat() if local_date else now.date().isoformat()
        stamp = now.isoformat(timespec="microseconds")
        with connection(self.db_path, write=True) as db:
            if self._used(db, cid, day) >= max_daily:
                return None
            gap = timedelta(minutes=min_gap_minutes)
            cutoff = (now - max(gap, timedelta(days=1))).isoformat(timespec="microseconds")
            blocked = set()
            for row in db.execute("""SELECT item_kind,item_ref,created_at FROM mind_whisper_log
                    WHERE cid=? AND created_at>?""", (cid, cutoff)):
                age = now - utc_time(row["created_at"])
                if age < gap:
                    return None
                if age < timedelta(hours=12 if row["item_kind"] == "afterglow" else 24):
                    blocked.add(row["item_ref"])
            choices = self._candidates(db, cid, message.casefold(), now)
            choice = max((c for c in choices if c[2] not in blocked), key=lambda c: c[0], default=None)
            if choice is None:
                return None
            _, kind, ref, reason, hint, ident = choice
            if ident is not None:
                self.imprints.record_trigger(cid, ident, stamp, db=db)
            db.execute("""INSERT INTO mind_whisper_log
                (cid,local_date,item_kind,item_ref,trigger_reason,hint_text,created_at)
                VALUES (?,?,?,?,?,?,?)""", (cid, day, kind, ref, reason, hint, stamp))
            return hint
