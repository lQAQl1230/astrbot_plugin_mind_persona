"""Persisted panel decisions, unified ranking resolution, rejections, and ingest funnel stats."""
import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


DOMAIN_TO_KIND = {
    "food": "food",
    "use": "use",
    "leisure": "use",
}
VALID_POLICIES = {"auto", "manual"}
VALID_MODES = {"observe", "rank", "paused", "off"}
VALID_KINDS = {"food", "use"}
MAX_RANK_SLOTS = 3
TARGET_OBSERVED_DAYS = 3
AUTO_FADE_DAYS = 14
BASE_EXPIRY_DAYS = 14

RANK_REASON_LABELS = {
    "domain_unmapped": "类别未映射到城市饮食/休闲，仅作观察",
    "explicitly_rejected": "已明确拒绝，禁止重新激活",
    "revoked_barrier": "此前已撤销，旧事件不可回灌",
    "status_emerging": "仍在萌芽观察期，未达形成门槛",
    "status_fading": "已进入衰退期，不参与排序",
    "status_shifted": "已被新倾向替代（已转向），不参与排序",
    "faded_expired": "超过 14 天未强化，已衰退退出排序",
    "low_confidence": "置信度不足 0.70，暂不参与排序",
    "insufficient_evidence": "未满足反噪声形成证据，暂不参与排序",
    "slot_full_manual_priority": "排序槽位已满 3 项，手动偏爱优先",
    "policy_uninitialized": "未显式开启自动演进，保持安全观察",
    "policy_manual": "手动模式按管理员指定执行，不启用自动候选",
    "observation_pending": "观察期未满 3 天，暂不参与排序",
    "covered_by_manual": "已由管理员确认偏爱覆盖",
}


def map_domain_to_kind(domain):
    """Map autonomous preference domain to city ranking kind ('food' | 'use'), or None."""
    if not isinstance(domain, str):
        return None
    return DOMAIN_TO_KIND.get(domain.strip().lower())


def _valid_day(value):
    if not isinstance(value, str):
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _existing_tables(conn):
    return {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


def _load_rejections(conn, tables, cid):
    if "mind_pref_rejections" not in tables:
        return {}
    rows = conn.execute(
        """
        SELECT kind, value, rejected_day, rejected_at, reason
        FROM mind_pref_rejections
        WHERE cid = ?
        ORDER BY rejected_at DESC, kind, value
        """,
        (cid,),
    ).fetchall()
    return {
        (row["kind"], row["value"]): {
            "kind": row["kind"],
            "value": row["value"],
            "rejected_day": row["rejected_day"],
            "rejected_at": row["rejected_at"],
            "reason": row["reason"],
        }
        for row in rows
        if isinstance(row["kind"], str) and isinstance(row["value"], str)
    }


def _load_barriers(conn, tables, cid):
    if "barriers" not in tables:
        return {}
    rows = conn.execute(
        "SELECT kind, value, day FROM barriers WHERE cid = ?", (cid,)
    ).fetchall()
    return {
        (row["kind"], row["value"]): row["day"]
        for row in rows
        if isinstance(row["day"], str) and _valid_day(row["day"])
    }


def _barrier_blocks(barriers, kind, value, latest_day):
    if not barriers or not _valid_day(latest_day):
        return False
    for key in (("", ""), (kind, ""), ("", value), (kind, value)):
        bday = barriers.get(key)
        if bday and bday >= latest_day:
            return True
    return False


def _auto_evidence_formed(evidence, *, require_two_days=False):
    """Re-verify autonomous preference formation bar without lowering thresholds."""
    if not isinstance(evidence, list) or not evidence:
        return False, []
    valid_entries = []
    for entry in evidence:
        if not isinstance(entry, dict):
            continue
        if entry.get("silence_reason"):
            continue
        lday = entry.get("local_date")
        if not _valid_day(lday):
            continue
        valid_entries.append(entry)
    if not valid_entries:
        return False, []
    days = sorted({e["local_date"] for e in valid_entries})
    if require_two_days and len(days) < 2:
        return False, days
    if any(bool(e.get("explicit")) for e in valid_entries):
        return True, days
    wide_days = {
        e["local_date"]
        for e in valid_entries
        if isinstance(e.get("pool_size"), int) and e.get("pool_size", 0) >= 4
    }
    has_signal = any(
        bool(e.get("positive_resonance")) or bool(e.get("beat_higher_score"))
        for e in valid_entries
    )
    return (len(wide_days) >= 2 and has_signal), days


def resolve_ranking_state(
    conn,
    cid,
    day,
    *,
    policy="uninitialized",
    effective_mode="observe",
    allow_auto_promotion=False,
    cutoff_days=BASE_EXPIRY_DAYS,
    fade_days=AUTO_FADE_DAYS,
    max_slots=MAX_RANK_SLOTS,
):
    """Pure read-only single source of truth for preference ranking & panel status.

    Never writes to SQLite, never advances roles.last_day, never calls Mind.snapshot().
    Manual administrator-confirmed preferences always take priority up to max_slots (3)
    and are never evicted by autonomous preference candidates.
    """
    today = date.fromisoformat(day)
    cutoff = (today - timedelta(days=cutoff_days)).isoformat()
    tables = _existing_tables(conn)
    rejections = _load_rejections(conn, tables, cid)
    barriers = _load_barriers(conn, tables, cid)

    base_prefs = []
    manual_rankable = []
    if "preferences" in tables:
        pref_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(preferences)")
        }
        confirmed_col = "confirmed" if "confirmed" in pref_cols else "0"
        has_evidence = "evidence" in tables
        rows = conn.execute(
            f"""
            SELECT kind, value, last_day, {confirmed_col} AS confirmed
            FROM preferences
            WHERE cid = ? AND last_day > ? AND last_day <= ?
              AND kind IN ('food', 'use')
            ORDER BY seq
            """,
            (cid, cutoff, day),
        ).fetchall()
        for row in rows:
            val = row["value"]
            kind = row["kind"]
            if not isinstance(val, str) or not val.strip():
                continue
            days = []
            if has_evidence:
                days = [
                    ev["day"]
                    for ev in conn.execute(
                        """
                        SELECT day FROM evidence
                        WHERE cid = ? AND kind = ? AND value = ?
                          AND day > ? AND day <= ?
                        ORDER BY day
                        """,
                        (cid, kind, val, cutoff, day),
                    )
                    if _valid_day(ev["day"])
                ]
            is_confirmed = type(row["confirmed"]) is int and row["confirmed"] == 1
            is_rejected = (kind, val) in rejections
            is_barrier_blocked = _barrier_blocks(barriers, kind, val, row["last_day"])
            entry = {
                "kind": kind,
                "value": val,
                "days": days,
                "last_day": row["last_day"],
                "confirmed": is_confirmed,
                "rejected": is_rejected,
                "barrier_blocked": is_barrier_blocked,
                "rank_source": (
                    "manual_confirmed"
                    if (is_confirmed and not is_rejected and not is_barrier_blocked)
                    else "common_only"
                ),
                "participating_in_rank": False,
                "rank_reason": "",
            }
            if is_rejected:
                entry["rank_reason"] = RANK_REASON_LABELS["explicitly_rejected"]
            elif is_barrier_blocked:
                entry["rank_reason"] = RANK_REASON_LABELS["revoked_barrier"]
            elif not is_confirmed:
                entry["rank_reason"] = "常用记录（未确认偏爱，仅观察不排序）"
            elif effective_mode not in {"rank", "paused"}:
                entry["rank_reason"] = "已由管理员确认偏爱，但当前模式未启用排序"
            else:
                entry["rank_reason"] = "管理员已确认偏爱，正在参与城市排序"
            base_prefs.append(entry)
            if is_confirmed and not is_rejected and not is_barrier_blocked and len(manual_rankable) < max_slots:
                manual_rankable.append(
                    {
                        "kind": kind,
                        "value": val,
                        "days": list(days),
                        "confirmed": True,
                        "rank_source": "manual_confirmed",
                    }
                )

    manual_keys = {(item["kind"], item["value"]) for item in manual_rankable}
    remaining_slots = max(0, max_slots - len(manual_rankable))

    auto_prefs = []
    auto_promotable = []
    seen_auto_keys = set(manual_keys)
    if "mind_auto_prefs" in tables:
        rows = conn.execute(
            """
            SELECT * FROM mind_auto_prefs
            WHERE cid = ?
            ORDER BY confidence DESC, domain, item
            """,
            (cid,),
        ).fetchall()
        for row in rows:
            item_dict = dict(row)
            try:
                evidence = json.loads(item_dict.get("evidence_json") or "[]")
            except (TypeError, ValueError):
                evidence = []
            item_dict["evidence"] = evidence
            mapped_kind = map_domain_to_kind(item_dict.get("domain"))
            val = item_dict.get("item") if isinstance(item_dict.get("item"), str) else ""
            status = item_dict.get("status")
            confidence = float(item_dict.get("confidence") or 0.0)
            barrier_day = max(
                (barriers.get(key) for key in (("", ""), (mapped_kind or "", ""), ("", val), (mapped_kind or "", val)) if barriers.get(key)),
                default=None,
            )
            evidence_upto_day = [
                e for e in evidence
                if isinstance(e, dict)
                and _valid_day(e.get("local_date"))
                and e["local_date"] <= day
                and (not barrier_day or e["local_date"] > barrier_day)
            ]
            formed_ok, ev_days_upto_today = _auto_evidence_formed(
                evidence_upto_day, require_two_days=bool(barrier_day)
            )
            last_ev_day = ev_days_upto_today[-1] if ev_days_upto_today else None
            is_rejected = bool(mapped_kind and (mapped_kind, val) in rejections)

            block_reason = ""
            if mapped_kind is None:
                block_reason = "domain_unmapped"
            elif is_rejected:
                block_reason = "explicitly_rejected"
            elif barrier_day and not last_ev_day:
                block_reason = "revoked_barrier"
            elif status != "formed":
                block_reason = f"status_{status}"
            elif not last_ev_day or (today - date.fromisoformat(last_ev_day)).days >= fade_days:
                block_reason = "faded_expired"
            elif confidence < 0.7:
                block_reason = "low_confidence"
            elif not formed_ok:
                block_reason = "insufficient_evidence"

            eligible = block_reason == ""
            item_dict["mapped_kind"] = mapped_kind
            item_dict["rejected"] = is_rejected
            item_dict["last_evidence_date"] = last_ev_day
            item_dict["eligible_for_rank"] = eligible
            item_dict["participating_in_rank"] = False
            item_dict["rank_block_reason"] = block_reason

            if eligible:
                key = (mapped_kind, val)
                if key in manual_keys:
                    item_dict["rank_block_reason"] = "covered_by_manual"
                    item_dict["participating_in_rank"] = effective_mode in {"rank", "paused"}
                elif key not in seen_auto_keys:
                    if len(auto_promotable) < remaining_slots:
                        seen_auto_keys.add(key)
                        auto_promotable.append(
                            {
                                "kind": mapped_kind,
                                "value": val,
                                "days": list(ev_days_upto_today),
                                "confirmed": True,
                                "rank_source": "auto_formed",
                                "domain": item_dict.get("domain"),
                                "confidence": confidence,
                            }
                        )
                        if allow_auto_promotion and effective_mode == "rank":
                            item_dict["participating_in_rank"] = True
                        else:
                            if policy == "uninitialized":
                                item_dict["rank_block_reason"] = "policy_uninitialized"
                            elif policy == "manual":
                                item_dict["rank_block_reason"] = "policy_manual"
                            else:
                                item_dict["rank_block_reason"] = "observation_pending"
                    else:
                        item_dict["rank_block_reason"] = "slot_full_manual_priority"

            if item_dict["participating_in_rank"]:
                item_dict["rank_status_label"] = (
                    "已由管理员偏爱参与排序"
                    if item_dict["rank_block_reason"] == "covered_by_manual"
                    else "已自动晋升并参与城市排序"
                )
            else:
                item_dict["rank_status_label"] = RANK_REASON_LABELS.get(
                    item_dict["rank_block_reason"], "仅观察，未参与排序"
                )
            auto_prefs.append(item_dict)

    graduable_prefs = manual_rankable + auto_promotable
    if effective_mode in {"rank", "paused"}:
        if allow_auto_promotion and effective_mode == "rank":
            active_ranking_prefs = list(graduable_prefs)
        else:
            active_ranking_prefs = list(manual_rankable)
    else:
        active_ranking_prefs = []

    active_keys = {(p["kind"], p["value"]) for p in active_ranking_prefs}
    for entry in base_prefs:
        if entry["confirmed"] and not entry["rejected"] and (entry["kind"], entry["value"]) in active_keys:
            entry["participating_in_rank"] = True

    return {
        "base_prefs": base_prefs,
        "auto_prefs": auto_prefs,
        "manual_rankable": manual_rankable,
        "auto_promotable": auto_promotable,
        "graduable_prefs": graduable_prefs,
        "active_ranking_prefs": active_ranking_prefs,
        "rejections": list(rejections.values()),
    }


def read_ingest_stats(conn, cid, day=None, limit_days=14):
    """Pure read-only daily ingest funnel query; never fabricates historical rows."""
    tables = _existing_tables(conn)
    earliest_event_day = None
    if "events" in tables:
        row = conn.execute(
            "SELECT MIN(day) FROM events WHERE cid = ?", (cid,)
        ).fetchone()
        if row and _valid_day(row[0]):
            earliest_event_day = row[0]

    if "mind_ingest_stats" not in tables:
        return {
            "recorded": False,
            "status": "unrecorded",
            "label": "未记录",
            "days": [],
            "totals": None,
            "breakdown": None,
            "has_unrecorded_history": bool(earliest_event_day),
            "note": "历史未记录（升级后从城市选择入口开始按天采样）",
        }

    stat_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(mind_ingest_stats)")
    }
    base_learned_expr = "base_learned" if "base_learned" in stat_cols else "0 AS base_learned"
    auto_accepted_expr = "auto_accepted" if "auto_accepted" in stat_cols else "accepted AS auto_accepted"
    blocked_expr = "blocked" if "blocked" in stat_cols else "0 AS blocked"

    if day and _valid_day(day):
        rows = conn.execute(
            f"""
            SELECT local_date, candidates, non_free, narrow_pool, duplicate,
                   accepted, error, {blocked_expr}, {base_learned_expr}, {auto_accepted_expr}, updated_at
            FROM mind_ingest_stats
            WHERE cid = ? AND local_date <= ?
            ORDER BY local_date DESC
            LIMIT ?
            """,
            (cid, day, max(1, int(limit_days))),
        ).fetchall()
    else:
        rows = conn.execute(
            f"""
            SELECT local_date, candidates, non_free, narrow_pool, duplicate,
                   accepted, error, {blocked_expr}, {base_learned_expr}, {auto_accepted_expr}, updated_at
            FROM mind_ingest_stats
            WHERE cid = ?
            ORDER BY local_date DESC
            LIMIT ?
            """,
            (cid, max(1, int(limit_days))),
        ).fetchall()

    if not rows:
        return {
            "recorded": False,
            "status": "unrecorded",
            "label": "未记录",
            "days": [],
            "totals": None,
            "breakdown": None,
            "has_unrecorded_history": bool(earliest_event_day),
            "note": "历史未记录（升级后从城市选择入口开始按天采样）",
        }

    days_list = [dict(row) for row in rows]
    totals = {
        "candidates": sum(int(r["candidates"]) for r in days_list),
        "non_free": sum(int(r["non_free"]) for r in days_list),
        "narrow_pool": sum(int(r["narrow_pool"]) for r in days_list),
        "duplicate": sum(int(r["duplicate"]) for r in days_list),
        "accepted": sum(int(r["accepted"]) for r in days_list),
        "error": sum(int(r["error"]) for r in days_list),
        "blocked": sum(int(r["blocked"]) for r in days_list),
    }
    breakdown = {
        "base_learned": sum(int(r["base_learned"]) for r in days_list),
        "auto_accepted": sum(int(r["auto_accepted"]) for r in days_list),
    }
    earliest_stat_day = min(r["local_date"] for r in days_list)
    has_unrecorded = bool(earliest_event_day and earliest_event_day < earliest_stat_day)
    note = (
        f"自 {earliest_stat_day} 起按天采样（更早历史日期未记录，不倒推）"
        if has_unrecorded
        else f"已按天聚合 {len(days_list)} 天入口过滤统计（仅计数，不存对话或候选列表）"
    )
    return {
        "recorded": True,
        "status": "recorded",
        "label": "已采样",
        "days": days_list,
        "totals": totals,
        "breakdown": breakdown,
        "has_unrecorded_history": has_unrecorded,
        "note": note,
    }


def evaluate_policy_readonly(conn, cid, day, fallback):
    """Pure read-only policy + unified ranking evaluation on an open SQLite connection."""
    today = date.fromisoformat(day)
    tables = _existing_tables(conn)
    row = (
        conn.execute("SELECT * FROM mind_policy_v1 WHERE cid=?", (cid,)).fetchone()
        if "mind_policy_v1" in tables
        else None
    )

    dates = []
    for table, column in (
        ("events", "day"),
        ("roles", "last_day"),
        ("mind_afterglow", "created_at"),
        ("mind_auto_prefs", "created_at"),
        ("preferences", "last_day"),
    ):
        if table in tables:
            value = conn.execute(
                f"SELECT MIN({column}) FROM {table} WHERE cid=?", (cid,)
            ).fetchone()[0]
            if value:
                try:
                    parsed = date.fromisoformat(str(value)[:10])
                    if parsed <= today:
                        dates.append(parsed)
                except ValueError:
                    pass
    observed = (today - min(dates)).days + 1 if dates else 0

    active_sample_days = 0
    if "events" in tables:
        active_sample_days = conn.execute(
            """
            SELECT COUNT(DISTINCT day) FROM events
            WHERE cid = ? AND source = 'free' AND learned = 1 AND day <= ?
            """,
            (cid, day),
        ).fetchone()[0]

    policy_initialized = row is not None
    policy = row["policy"] if row else "uninitialized"
    stored_graduated_at = row["auto_graduated_at"] if row else None

    # First pass: inspect candidate pool without prematurely asserting rank mode.
    preview_ranking = resolve_ranking_state(
        conn,
        cid,
        day,
        policy=policy,
        effective_mode="observe",
        allow_auto_promotion=(policy == "auto"),
    )
    graduable_count = len(preview_ranking["graduable_prefs"])

    graduated = False
    graduated_at = None
    if not policy_initialized:
        mode = fallback if fallback in VALID_MODES else "observe"
    elif policy == "manual":
        mode = row["manual_mode"]
    else:
        # Explicit persisted auto policy: requires >=3 observed days AND >=1 actual rankable pref.
        if observed >= TARGET_OBSERVED_DAYS and graduable_count > 0:
            mode = "rank"
            graduated = True
            graduated_at = stored_graduated_at or _now_iso()
        else:
            mode = "observe"
            graduated = False
            graduated_at = None

    final_ranking = resolve_ranking_state(
        conn,
        cid,
        day,
        policy=policy,
        effective_mode=mode,
        allow_auto_promotion=(policy == "auto" and graduated),
    )
    active_rank_count = len(final_ranking["active_ranking_prefs"])
    manual_count = len(final_ranking["manual_rankable"])
    auto_cand_count = len(final_ranking["auto_promotable"])

    if not policy_initialized:
        if mode == "observe":
            if observed >= TARGET_OBSERVED_DAYS and graduable_count > 0:
                hint = (
                    f"未显式开启自动演进，保持安全观察（观察跨度 {observed}/3 天，"
                    f"有效采样 {active_sample_days} 天，已有 {graduable_count} 项达标候选待授权）"
                )
            else:
                hint = (
                    f"未显式开启自动演进，保持默认观察（观察跨度 {observed}/3 天，"
                    f"有效采样 {active_sample_days} 天，可排序偏好 0 项）"
                )
        else:
            hint = f"沿用配置默认模式（{mode}，未保存面板策略）"
        reason = hint
    elif policy == "manual":
        hint = "按你的决定执行"
        if mode in {"rank", "paused"}:
            reason = f"手动模式（{mode}）：仅按管理员确认偏爱排序，当前实际生效 {active_rank_count} 项"
        else:
            reason = f"手动模式（{mode}）：按你的决定执行，当前不参与城市排序"
    elif graduated:
        hint = (
            f"已观察满 3 天并形成稳定倾向（实际生效 {active_rank_count} 项），"
            "已温和生效，随时可切回观察"
        )
        reason = (
            f"自动演进已生效：观察跨度 {observed}/3 天（有效采样 {active_sample_days} 天），"
            f"手动偏爱 {manual_count} 项 + 自动晋升 {auto_cand_count} 项"
        )
    else:
        if observed < TARGET_OBSERVED_DAYS:
            hint = (
                f"已观察 {observed}/3 天（有效采样 {active_sample_days} 天），"
                "满 3 天且形成有效可排序偏好后温和生效"
            )
            reason = hint
        else:
            hint = (
                f"已观察 {observed}/3 天（有效采样 {active_sample_days} 天），"
                "暂无可参与排序的稳定偏好，继续观察"
            )
            reason = hint

    evolution = dict(
        observed_days=observed,
        active_sample_days=active_sample_days,
        target_days=TARGET_OBSERVED_DAYS,
        stable_pref_count=graduable_count,
        active_rank_count=active_rank_count,
        manual_rank_count=manual_count,
        auto_promotable_count=auto_cand_count,
        policy_initialized=policy_initialized,
        graduated=graduated,
        graduated_at=graduated_at,
        hint=hint,
        reason=reason,
    )
    return mode, policy, evolution, final_ranking


class PolicyStore:
    def __init__(self, db_path):
        self.db_path = str(db_path)
        with closing(sqlite3.connect(self.db_path, timeout=5.0)) as conn, conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS mind_policy_v1 (
                    cid TEXT PRIMARY KEY,
                    policy TEXT NOT NULL,
                    manual_mode TEXT NOT NULL,
                    auto_graduated_at TEXT,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS mind_pref_rejections (
                    cid TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    value TEXT NOT NULL,
                    rejected_day TEXT NOT NULL,
                    rejected_at TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT 'explicit_reject',
                    PRIMARY KEY(cid, kind, value)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS mind_ingest_stats (
                    cid TEXT NOT NULL,
                    local_date TEXT NOT NULL,
                    candidates INTEGER NOT NULL DEFAULT 0,
                    non_free INTEGER NOT NULL DEFAULT 0,
                    narrow_pool INTEGER NOT NULL DEFAULT 0,
                    duplicate INTEGER NOT NULL DEFAULT 0,
                    accepted INTEGER NOT NULL DEFAULT 0,
                    error INTEGER NOT NULL DEFAULT 0,
                    blocked INTEGER NOT NULL DEFAULT 0,
                    base_learned INTEGER NOT NULL DEFAULT 0,
                    auto_accepted INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(cid, local_date)
                )
                """
            )
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(mind_ingest_stats)")
            }
            for col in ("blocked", "base_learned", "auto_accepted"):
                if col not in cols:
                    conn.execute(
                        f"ALTER TABLE mind_ingest_stats ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0"
                    )
                    if col == "auto_accepted":
                        conn.execute(
                            "UPDATE mind_ingest_stats SET auto_accepted = accepted "
                            "WHERE auto_accepted = 0 AND accepted > 0"
                        )

    def get_policy_state(self, cid):
        """Return 'uninitialized' | 'auto' | 'manual' without modifying DB."""
        uri = Path(self.db_path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            tables = _existing_tables(conn)
            if "mind_policy_v1" not in tables:
                return "uninitialized"
            row = conn.execute(
                "SELECT policy FROM mind_policy_v1 WHERE cid = ?", (cid,)
            ).fetchone()
            return row["policy"] if row else "uninitialized"

    def set(self, cid, policy, mode):
        if policy not in VALID_POLICIES or mode not in VALID_MODES:
            raise ValueError("策略或模式无效")
        with closing(sqlite3.connect(self.db_path, timeout=5.0)) as conn, conn:
            conn.execute(
                """
                INSERT INTO mind_policy_v1 VALUES (?, ?, ?, NULL, ?)
                ON CONFLICT(cid) DO UPDATE SET policy=excluded.policy,
                    manual_mode=excluded.manual_mode,
                    auto_graduated_at=NULL,
                    updated_at=excluded.updated_at
                """,
                (cid, policy, mode, _now_iso()),
            )

    def evaluate(self, cid, day, fallback, readonly=False):
        mode, policy, evolution, _ = self.evaluate_with_ranking(
            cid, day, fallback, readonly=readonly
        )
        return mode, policy, evolution

    def evaluate_with_ranking(self, cid, day, fallback, readonly=False):
        if readonly:
            uri = Path(self.db_path).resolve().as_uri() + "?mode=ro"
            ctx = closing(sqlite3.connect(uri, uri=True, timeout=5.0))
        else:
            ctx = closing(sqlite3.connect(self.db_path, timeout=5.0))
        with ctx as conn:
            conn.row_factory = sqlite3.Row
            if readonly:
                conn.execute("PRAGMA query_only = ON")
            else:
                conn.execute("BEGIN IMMEDIATE")
            mode, policy, evolution, ranking = evaluate_policy_readonly(
                conn, cid, day, fallback
            )
            if not readonly and policy == "auto":
                tables = _existing_tables(conn)
                if "mind_policy_v1" in tables:
                    row = conn.execute(
                        "SELECT auto_graduated_at FROM mind_policy_v1 WHERE cid = ?",
                        (cid,),
                    ).fetchone()
                    if row is not None:
                        stored = row["auto_graduated_at"]
                        target = evolution["graduated_at"] if evolution["graduated"] else None
                        if stored != target:
                            conn.execute(
                                """
                                UPDATE mind_policy_v1
                                SET auto_graduated_at = ?, updated_at = ?
                                WHERE cid = ?
                                """,
                                (target, _now_iso(), cid),
                            )
            if not readonly:
                conn.commit()
            return mode, policy, evolution, ranking

    def reject_preference(self, cid, kind, value, day, reason="explicit_reject"):
        if kind not in VALID_KINDS or not isinstance(value, str) or not value.strip():
            raise ValueError("拒绝参数无效")
        date.fromisoformat(day)
        now = _now_iso()
        with closing(sqlite3.connect(self.db_path, timeout=5.0)) as conn, conn:
            conn.execute(
                """
                INSERT INTO mind_pref_rejections(cid, kind, value, rejected_day, rejected_at, reason)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(cid, kind, value) DO UPDATE SET
                    rejected_day = MAX(mind_pref_rejections.rejected_day, excluded.rejected_day),
                    rejected_at = excluded.rejected_at,
                    reason = excluded.reason
                """,
                (cid, kind, value.strip(), day, now, reason),
            )

    def unreject_preference(self, cid, kind, value):
        if kind not in VALID_KINDS or not isinstance(value, str) or not value.strip():
            return False
        with closing(sqlite3.connect(self.db_path, timeout=5.0)) as conn, conn:
            cur = conn.execute(
                "DELETE FROM mind_pref_rejections WHERE cid = ? AND kind = ? AND value = ?",
                (cid, kind, value.strip()),
            )
            return cur.rowcount > 0

    def is_rejected(self, cid, kind, value):
        if kind not in VALID_KINDS or not isinstance(value, str) or not value.strip():
            return False
        uri = Path(self.db_path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            conn.execute("PRAGMA query_only = ON")
            tables = _existing_tables(conn)
            if "mind_pref_rejections" not in tables:
                return False
            row = conn.execute(
                "SELECT 1 FROM mind_pref_rejections WHERE cid = ? AND kind = ? AND value = ?",
                (cid, kind, value.strip()),
            ).fetchone()
            return row is not None

    def list_rejections(self, cid):
        uri = Path(self.db_path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            tables = _existing_tables(conn)
            return list(_load_rejections(conn, tables, cid).values())

    def record_ingest(
        self,
        cid,
        day,
        *,
        candidates=0,
        non_free=0,
        narrow_pool=0,
        duplicate=0,
        accepted=0,
        error=0,
        blocked=0,
        base_learned=0,
        auto_accepted=0,
    ):
        if not isinstance(cid, str) or not cid.strip() or not _valid_day(day):
            return False
        now = _now_iso()
        with closing(sqlite3.connect(self.db_path, timeout=5.0)) as conn, conn:
            conn.execute(
                """
                INSERT INTO mind_ingest_stats(
                    cid, local_date, candidates, non_free, narrow_pool,
                    duplicate, accepted, error, blocked, base_learned, auto_accepted, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cid, local_date) DO UPDATE SET
                    candidates = mind_ingest_stats.candidates + excluded.candidates,
                    non_free = mind_ingest_stats.non_free + excluded.non_free,
                    narrow_pool = mind_ingest_stats.narrow_pool + excluded.narrow_pool,
                    duplicate = mind_ingest_stats.duplicate + excluded.duplicate,
                    accepted = mind_ingest_stats.accepted + excluded.accepted,
                    error = mind_ingest_stats.error + excluded.error,
                    blocked = mind_ingest_stats.blocked + excluded.blocked,
                    base_learned = mind_ingest_stats.base_learned + excluded.base_learned,
                    auto_accepted = mind_ingest_stats.auto_accepted + excluded.auto_accepted,
                    updated_at = excluded.updated_at
                """,
                (
                    cid,
                    day,
                    int(candidates),
                    int(non_free),
                    int(narrow_pool),
                    int(duplicate),
                    int(accepted),
                    int(error),
                    int(blocked),
                    int(base_learned),
                    int(auto_accepted),
                    now,
                ),
            )
            return True

    def get_ingest_stats(self, cid, day=None, limit_days=14):
        uri = Path(self.db_path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            return read_ingest_stats(conn, cid, day=day, limit_days=limit_days)
