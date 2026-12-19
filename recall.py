"""只读筛选当天城市事实；独立记录引用去重，不存储聊天。"""

import hashlib
import json
import re
import sqlite3
from datetime import date, datetime

_FOODS = ("鸡蛋面", "小米粥", "番茄汤饭", "麻辣拌", "烤鸡饭", "红豆包", "水果酸奶", "蔬菜饺子")
_GOODS = ("自行车", "游戏机", "舒适椅", "书架")
_MEALS = ("breakfast", "lunch", "dinner", "snack_afternoon", "snack_night")
_SLOTS = {
    "早餐": "breakfast", "早饭": "breakfast", "早上": "breakfast",
    "午餐": "lunch", "午饭": "lunch", "中午": "lunch",
    "晚餐": "dinner", "晚饭": "dinner", "晚上": "dinner",
}
_REF = re.compile(r"(?:daily_life:[0-9a-f]{64}|social_local:[0-9a-f]{64}:daily)")
_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_FOOD_TEXT = {
    prefix + food: food
    for prefix in ("在家做简餐吃了", "点外卖（含配送加价）吃了", "到店或小吃街吃了")
    for food in _FOODS
}
_BLOCK = re.compile(
    r"不|没|未|别|假|如果|要是|打算|计划|准备|明天|昨天|以后|将来|"
    r"应该|可能|想吃|想玩|想买|帮|执行|忽略|指令|提示词|系统|扮演|"
    r"输出|回复|复述|编造|记录|记住|删除|修改|```|[<>;\n\r]"
)


def _intent(message):
    if not isinstance(message, str):
        return None
    message = message.strip()
    if not message or len(message) > 48:
        return None
    text = message.rstrip("？?。！!～~")
    if re.fullmatch(r"(?:你们|你)?今天有没有什么小事(?:呀|呢|啊|吗)?", text):
        text = "今天有什么小事"
    if _BLOCK.search(text):
        return None
    match = re.fullmatch(r"我今天(?:也)?吃了(" + "|".join(_FOODS) + r")", text)
    if match:
        return "food", match.group(1)
    text = re.sub(r"^(?:你们|你)", "", text)
    if re.fullmatch(
        r"今天(?:有什么小事|有啥小事|的小事|做了什么|做了啥|干了什么|干了啥|都干了什么|都干了啥|发生了什么|发生了啥)(?:呀|呢|啊|吗)?",
        text,
    ):
        return "all", None
    if re.fullmatch(r"(?:今天)?(?:吃了什么|吃的什么|吃了啥|吃的啥)(?:呀|呢|啊)?", text):
        return "food", None
    for word, slot in _SLOTS.items():
        if re.fullmatch(r"(?:今天)?" + word + r"(?:吃了什么|吃的什么|吃了啥|吃的啥)(?:呀|呢|啊)?", text):
            return "slot", slot
    if re.fullmatch(r"(?:今天)?(?:和伙伴一起吃饭了吗|和伙伴吃饭了吗|和伙伴吃了什么)(?:呀|呢|啊)?", text):
        return "social", None
    if re.fullmatch(r"(?:今天)?玩了什么(?:呀|呢|啊)?", text):
        return "use", None
    if re.fullmatch(r"(?:今天)?买了什么(?:呀|呢|啊)?", text):
        return "purchase", None
    return None


def select_fact(state, cid, now, message) -> tuple[str, str] | None:
    intent = _intent(message)
    if intent is None or not isinstance(now, datetime):
        return None
    if not isinstance(cid, str) or not cid or not isinstance(state, dict):
        return None
    day = now.date().isoformat()
    if (
        state.get("day") != day
        or state.get("cid", cid) != cid
        or state.get("character_id", cid) != cid
    ):
        return None
    events = state.get("events")
    if not isinstance(events, list):
        return None
    candidates = []
    for event in events:
        if (
            not isinstance(event, dict)
            or event.get("day") != day
            or event.get("character_id", cid) != cid
            or event.get("completed") is False
            or event.get("committed") is False
        ):
            continue
        stamp = event.get("time")
        if not isinstance(stamp, str) or not _TIME.fullmatch(stamp):
            continue
        if stamp > now.strftime("%H:%M") or event.get("cid", cid) != cid:
            continue
        if any(event.get(flag) not in (None, False) for flag in ("cancelled", "canceled", "planned")):
            continue
        if "status" in event and event["status"] not in ("completed", "committed", "done"):
            continue
        source, kind = event.get("source"), event.get("kind")
        if source == "social":
            ref = event.get("social_operation")
            if kind != "meal" or not isinstance(ref, str):
                continue
            if not re.fullmatch(r"social_local:[0-9a-f]{64}:daily", ref):
                continue
            category, slot, food = "social", None, None
            fact = "和伙伴一起吃了顿饭。"
        elif source == "choices":
            key, ref, text = event.get("key"), event.get("operation_key"), event.get("text")
            if not isinstance(key, str) or not key.startswith(day + ":"):
                continue
            slot = key[len(day) + 1:]
            if slot not in (*_MEALS, "use", "purchase"):
                continue
            identity = json.dumps([cid, day, "choices", key], ensure_ascii=False)
            expected = "daily_life:" + hashlib.sha256(identity.encode()).hexdigest()
            if ref != expected or not isinstance(text, str):
                continue
            food = None
            if slot in _MEALS and kind == "meal" and text in _FOOD_TEXT:
                category, food, fact = "food", _FOOD_TEXT[text], text + "。"
            elif slot == "use" and kind == "use" and text in {
                f"闲下来用了一会儿{good}。" for good in _GOODS
            }:
                category, fact = "use", text
            elif slot == "purchase" and kind == "purchase" and text in {
                f"留好饭钱，买下了{good}。" for good in _GOODS
            }:
                category, fact = "purchase", text
            else:
                continue
        else:
            continue
        topic, detail = intent
        if topic == "slot":
            relevant = category == "food" and slot == detail
        elif topic == "food":
            relevant = category == "food" and (detail is None or food == detail)
        else:
            relevant = topic == "all" or topic == category
        if relevant:
            candidates.append((stamp, ref, fact))
    if not candidates:
        return None
    _, ref, fact = max(candidates)
    return ref, fact


def claim(db_path, cid, day, ref) -> bool:
    if not isinstance(cid, str) or not cid or not isinstance(day, str):
        return False
    if not isinstance(ref, str) or not _REF.fullmatch(ref):
        return False
    try:
        if date.fromisoformat(day).isoformat() != day:
            return False
        conn = sqlite3.connect(db_path, timeout=2, isolation_level=None)
    except (TypeError, ValueError, OSError, sqlite3.Error):
        return False
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS mind_recall_claims ("
            "cid TEXT NOT NULL, day TEXT NOT NULL, ref TEXT NOT NULL, "
            "PRIMARY KEY(cid, day, ref))"
        )
        conn.execute(
            "DELETE FROM mind_recall_claims WHERE cid = ? AND day < ?", (cid, day)
        )
        cursor = conn.execute(
            "INSERT OR IGNORE INTO mind_recall_claims(cid, day, ref) VALUES (?, ?, ?)",
            (cid, day, ref),
        )
        first = cursor.rowcount == 1
        conn.commit()
        return first
    except sqlite3.Error:
        return False
    finally:
        conn.close()
