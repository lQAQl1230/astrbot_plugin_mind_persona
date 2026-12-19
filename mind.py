"""Local, role-isolated preference learning using completed city choices."""

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone


_KINDS = {"food", "use"}
_MODES = {"observe", "rank", "paused", "off"}
_SOURCES = {"free", "guided", "forced"}


def _day(value):
    if not isinstance(value, str):
        raise ValueError("day must be YYYY-MM-DD")
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("day must be YYYY-MM-DD")
    return parsed


def _text(value, limit=128):
    return (
        isinstance(value, str)
        and bool(value.strip())
        and len(value) <= limit
        and all(character.isprintable() for character in value)
    )


def _options(options):
    return (
        isinstance(options, list)
        and bool(options)
        and all(_text(value) for value in options)
        and len(options) <= 64
        and len(set(options)) == len(options)
    )


def rank(prefs, kind, options):
    """Move a sole matching administrator-confirmed preference one place forward."""
    if kind not in _KINDS or not _options(options):
        raise ValueError("invalid kind or options")
    result = options.copy()
    matches = [
        preference["value"]
        for preference in prefs
        if isinstance(preference, dict)
        and preference.get("kind") == kind
        and preference.get("confirmed") is True
        and preference.get("value") in result
    ]
    if len(matches) == 1:
        index = result.index(matches[0])
        if index:
            result[index - 1], result[index] = result[index], result[index - 1]
    return result


class Mind:
    def __init__(self, db_path, mode="observe"):
        if mode not in _MODES:
            raise ValueError("invalid mode")
        self.db_path = str(db_path)
        if self.db_path == ":memory:":
            raise ValueError("short connections require a file database")
        self.mode = mode
        if mode == "off":
            return
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS roles (
                    cid TEXT PRIMARY KEY,
                    last_day TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    cid TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    day TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    selected TEXT NOT NULL,
                    source TEXT NOT NULL,
                    learned INTEGER NOT NULL,
                    UNIQUE(cid, event_id)
                );
                CREATE TABLE IF NOT EXISTS event_keys (
                    cid TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    PRIMARY KEY(cid, event_id)
                );
                CREATE TABLE IF NOT EXISTS evidence (
                    cid TEXT NOT NULL,
                    day TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    value TEXT NOT NULL,
                    PRIMARY KEY(cid, day, kind)
                );
                CREATE TABLE IF NOT EXISTS preferences (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    cid TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    value TEXT NOT NULL,
                    last_day TEXT NOT NULL,
                    confirmed INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(cid, kind, value)
                );
                CREATE TABLE IF NOT EXISTS barriers (
                    cid TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    value TEXT NOT NULL,
                    day TEXT NOT NULL,
                    PRIMARY KEY(cid, kind, value)
                );
                CREATE TABLE IF NOT EXISTS mind_pref_rejections (
                    cid TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    value TEXT NOT NULL,
                    rejected_day TEXT NOT NULL,
                    rejected_at TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT 'explicit_reject',
                    PRIMARY KEY(cid, kind, value)
                );
                """
            )
            connection.execute("BEGIN IMMEDIATE")
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(preferences)")
            }
            if "confirmed" not in columns:
                connection.execute(
                    "ALTER TABLE preferences "
                    "ADD COLUMN confirmed INTEGER NOT NULL DEFAULT 0"
                )
            connection.execute(
                """
                INSERT OR IGNORE INTO event_keys(cid, event_id)
                SELECT cid, event_id FROM events
                """
            )

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.db_path, timeout=1.0)) as connection:
            connection.row_factory = sqlite3.Row
            with connection:
                yield connection

    def _identity(self, cid, day):
        if not _text(cid, 256):
            raise ValueError("invalid role identity")
        return _day(day)

    def _advance(self, connection, cid, day):
        row = connection.execute(
            "SELECT last_day FROM roles WHERE cid = ?", (cid,)
        ).fetchone()
        if row and day < row["last_day"]:
            raise ValueError("date moved backwards")
        connection.execute(
            """
            INSERT INTO roles(cid, last_day) VALUES (?, ?)
            ON CONFLICT(cid) DO UPDATE SET last_day = excluded.last_day
            """,
            (cid, day),
        )
        cutoff = (_day(day) - timedelta(days=14)).isoformat()
        connection.execute(
            "DELETE FROM preferences WHERE cid = ? AND last_day <= ?",
            (cid, cutoff),
        )
        connection.execute(
            "DELETE FROM evidence WHERE cid = ? AND day <= ?", (cid, cutoff)
        )
        connection.execute(
            "DELETE FROM events WHERE cid = ? AND day <= ?", (cid, cutoff)
        )

    def snapshot(self, cid, day):
        if self.mode == "off":
            return {"prefs": [], "recent": []}
        self._identity(cid, day)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._advance(connection, cid, day)
            prefs = []
            for row in connection.execute(
                """
                SELECT p.kind, p.value, p.confirmed, p.last_day FROM preferences p
                WHERE p.cid = ?
                  AND NOT EXISTS (
                      SELECT 1 FROM mind_pref_rejections r
                      WHERE r.cid = p.cid AND r.kind = p.kind AND r.value = p.value
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM barriers b
                      WHERE b.cid = p.cid AND b.kind IN ('', p.kind)
                        AND b.value IN ('', p.value) AND b.day >= p.last_day
                  )
                ORDER BY p.seq
                """,
                (cid,),
            ):
                days = [
                    evidence["day"]
                    for evidence in connection.execute(
                        """
                        SELECT day FROM evidence
                        WHERE cid = ? AND kind = ? AND value = ?
                        ORDER BY day
                        """,
                        (cid, row["kind"], row["value"]),
                    )
                ]
                prefs.append(
                    {
                        "kind": row["kind"],
                        "value": row["value"],
                        "days": days,
                        "confirmed": row["confirmed"] == 1,
                    }
                )
            recent = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT day, kind, selected, source, learned FROM events
                    WHERE cid = ? ORDER BY seq DESC LIMIT 10
                    """,
                    (cid,),
                )
            ]
            return {"prefs": prefs, "recent": recent[::-1]}

    def record(self, cid, day, event_id, kind, options, selected, source, _outcome=None):
        def _mark(**fields):
            if isinstance(_outcome, dict):
                _outcome.update(fields)

        if self.mode == "off":
            _mark(error=False, recorded=False)
            return False
        try:
            self._identity(cid, day)
        except (ValueError, TypeError):
            _mark(error=True, recorded=False)
            return False
        if (
            not _text(event_id, 256)
            or kind not in _KINDS
            or source not in _SOURCES
            or not _options(options)
            or not isinstance(selected, str)
            or selected not in options
        ):
            _mark(error=True, recorded=False)
            return False
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                "SELECT 1 FROM event_keys WHERE cid = ? AND event_id = ?",
                (cid, event_id),
            ).fetchone():
                _mark(duplicate=True, recorded=False)
                return False
            try:
                self._advance(connection, cid, day)
            except ValueError:
                _mark(error=True, recorded=False)
                return False
            learned = False
            blocked_flag = False
            if source != "free":
                _mark(non_free=True)
            elif len(options) < 2:
                _mark(narrow_pool=True)
            if (
                self.mode in {"observe", "rank"}
                and source == "free"
                and len(options) >= 2
                and selected == options[0]
            ):
                blocked = connection.execute(
                    """
                    SELECT 1 FROM barriers
                    WHERE cid = ? AND kind IN ('', ?)
                      AND value IN ('', ?) AND day >= ?
                    """,
                    (cid, kind, selected, day),
                ).fetchone()
                rejected = connection.execute(
                    """
                    SELECT 1 FROM mind_pref_rejections
                    WHERE cid = ? AND kind = ? AND value = ?
                    """,
                    (cid, kind, selected),
                ).fetchone()
                if blocked or rejected:
                    blocked_flag = True
                else:
                    cursor = connection.execute(
                        """
                        INSERT OR IGNORE INTO evidence(cid, day, kind, value)
                        VALUES (?, ?, ?, ?)
                        """,
                        (cid, day, kind, selected),
                    )
                    learned = cursor.rowcount == 1
            if learned:
                self._activate(connection, cid, day, kind, selected)
            connection.execute(
                """
                INSERT INTO events(
                    cid, event_id, day, kind, selected, source, learned
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (cid, event_id, day, kind, selected, source, int(learned)),
            )
            connection.execute(
                "INSERT INTO event_keys(cid, event_id) VALUES (?, ?)",
                (cid, event_id),
            )
            _mark(recorded=True, learned=learned, blocked=blocked_flag)
            return True

    def _activate(self, connection, cid, day, kind, value):
        barrier = connection.execute(
            """
            SELECT MAX(day) FROM barriers
            WHERE cid = ? AND kind IN ('', ?) AND value IN ('', ?)
            """,
            (cid, kind, value),
        ).fetchone()[0]
        existing = connection.execute(
            """
            SELECT last_day FROM preferences WHERE cid = ? AND kind = ? AND value = ?
            """,
            (cid, kind, value),
        ).fetchone()
        if existing and (not barrier or existing["last_day"] > barrier):
            connection.execute(
                """
                UPDATE preferences SET last_day = ?
                WHERE cid = ? AND kind = ? AND value = ?
                """,
                (day, cid, kind, value),
            )
            return
        cutoff = (_day(day) - timedelta(days=6)).isoformat()
        count = connection.execute(
            """
            SELECT COUNT(*) FROM evidence
            WHERE cid = ? AND kind = ? AND value = ? AND day >= ?
              AND (? IS NULL OR day > ?)
            """,
            (cid, kind, value, cutoff, barrier, barrier),
        ).fetchone()[0]
        total = connection.execute(
            """
            SELECT COUNT(*) FROM preferences p
            WHERE p.cid = ?
              AND NOT EXISTS (
                  SELECT 1 FROM mind_pref_rejections r
                  WHERE r.cid = p.cid AND r.kind = p.kind AND r.value = p.value
              )
              AND NOT EXISTS (
                  SELECT 1 FROM barriers b
                  WHERE b.cid = p.cid AND b.kind IN ('', p.kind)
                    AND b.value IN ('', p.value) AND b.day >= p.last_day
              )
            """,
            (cid,),
        ).fetchone()[0]
        if count >= 2 and total < 3:
            if existing:
                connection.execute(
                    """
                    UPDATE preferences SET last_day = ?, confirmed = 0
                    WHERE cid = ? AND kind = ? AND value = ?
                    """,
                    (day, cid, kind, value),
                )
            else:
                connection.execute(
                    """
                    INSERT INTO preferences(cid, kind, value, last_day)
                    VALUES (?, ?, ?, ?)
                    """,
                    (cid, kind, value, day),
                )

    def set_confirmed(self, cid, day, kind, value, confirmed):
        """Set administrator confirmation on an existing, unexpired common choice.

        Confirmation records an administrator designation, not an AI inner state.
        Removing confirmation retains the common choice and its evidence.
        """
        if self.mode in {"off", "paused"}:
            return False
        try:
            self._identity(cid, day)
        except (ValueError, TypeError):
            return False
        if (
            not isinstance(kind, str)
            or kind not in _KINDS
            or not _text(value)
            or not isinstance(confirmed, bool)
        ):
            return False
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._advance(connection, cid, day)
            except ValueError:
                return False
            cursor = connection.execute(
                """
                UPDATE preferences SET confirmed = ?
                WHERE cid = ? AND kind = ? AND value = ?
                """,
                (int(confirmed), cid, kind, value),
            )
            return cursor.rowcount == 1

    def clear(self, cid, day, kind=None, value=None):
        if self.mode == "off":
            return
        self._identity(cid, day)
        if kind is not None and kind not in _KINDS:
            raise ValueError("invalid kind")
        if value is not None and (kind is None or not _text(value)):
            raise ValueError("value requires a valid kind")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._advance(connection, cid, day)
            conditions = ["cid = ?"]
            parameters = [cid]
            if kind is not None:
                conditions.append("kind = ?")
                parameters.append(kind)
            if value is not None:
                conditions.append("value = ?")
                parameters.append(value)
            where = " AND ".join(conditions)
            for table in ("preferences", "evidence"):
                connection.execute(
                    f"DELETE FROM {table} WHERE {where}", parameters
                )
            event_where = " AND ".join(
                "selected = ?" if condition == "value = ?" else condition
                for condition in conditions
            )
            connection.execute(
                f"UPDATE events SET selected = '' WHERE {event_where}",
                parameters,
            )
            connection.execute(
                """
                INSERT INTO barriers(cid, kind, value, day) VALUES (?, ?, ?, ?)
                ON CONFLICT(cid, kind, value)
                DO UPDATE SET day = MAX(barriers.day, excluded.day)
                """,
                (cid, kind or "", value or "", day),
            )

    def reject(self, cid, day, kind, value, reason="explicit_reject"):
        """Explicitly reject a preference: remove current rows, set barrier, and persist rejection.

        Unlike unconfirming (unfavorite), explicit rejection blocks both old event replays
        and future cross-day reactivation until explicitly unrejected by an administrator.
        """
        if self.mode == "off":
            return False
        self._identity(cid, day)
        if kind not in _KINDS or not _text(value):
            raise ValueError("invalid kind or value")
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._advance(connection, cid, day)
            connection.execute(
                """
                UPDATE preferences SET confirmed = 0
                WHERE cid = ? AND kind = ? AND value = ?
                """,
                (cid, kind, value),
            )
            connection.execute(
                """
                INSERT INTO barriers(cid, kind, value, day) VALUES (?, ?, ?, ?)
                ON CONFLICT(cid, kind, value)
                DO UPDATE SET day = MAX(barriers.day, excluded.day)
                """,
                (cid, kind, value, day),
            )
            connection.execute(
                """
                INSERT INTO mind_pref_rejections(
                    cid, kind, value, rejected_day, rejected_at, reason
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(cid, kind, value) DO UPDATE SET
                    rejected_day = MAX(mind_pref_rejections.rejected_day, excluded.rejected_day),
                    rejected_at = excluded.rejected_at,
                    reason = excluded.reason
                """,
                (cid, kind, value, day, now_iso, reason),
            )
            return True

    def unreject(self, cid, kind, value):
        """Lift an explicit rejection while keeping historical barriers intact."""
        if self.mode == "off":
            return False
        if not _text(cid, 256) or kind not in _KINDS or not _text(value):
            return False
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "DELETE FROM mind_pref_rejections WHERE cid = ? AND kind = ? AND value = ?",
                (cid, kind, value),
            )
            return cursor.rowcount > 0
