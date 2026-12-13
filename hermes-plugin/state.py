"""The router's local state: one SQLite file, standard library only.

Holds everything a restart must not lose and nothing it must not repeat:

* ``cursor`` per source — the opaque cursor each ``Source`` hands back
  (a ``since`` timestamp plus an ETag, in whatever shape the source defines);
* the ``seen`` set — one row per ``(source, event id)`` routed, so a poll that
  runs twice (crash before the cursor advanced, overlap window, replay) acts once;
* the ``threads`` registry — the Kanban card that owns each ``thread_key``
  (one card per external thread);
* ``actions`` — routed agent-to-agent actions with timestamps, the sliding
  window the anti-ping-pong limit reads;
* ``escalations`` — the one owner card per thread that overflow events go to;
* ``pending`` — work whose role pool is full: the card waits here (nothing is created)
  until a profile of that role has a free slot.

The file lives under the Hermes home (``HERMESQ_STATE_PATH`` overrides it) and
is pruned opportunistically by the poll loop, never inside a route.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS source_cursors (
    name TEXT PRIMARY KEY, cursor TEXT, updated_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS seen_events (
    source TEXT NOT NULL, event_id TEXT NOT NULL, seen_at INTEGER NOT NULL,
    PRIMARY KEY (source, event_id));
CREATE TABLE IF NOT EXISTS threads (
    thread_key TEXT PRIMARY KEY, task_id TEXT NOT NULL, updated_at INTEGER NOT NULL,
    implementer TEXT);
CREATE TABLE IF NOT EXISTS thread_actions (
    thread_key TEXT NOT NULL, target TEXT NOT NULL, at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS thread_actions_window
    ON thread_actions (thread_key, at);
CREATE TABLE IF NOT EXISTS escalations (
    thread_key TEXT PRIMARY KEY, task_id TEXT NOT NULL, updated_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS pending (
    thread_key TEXT PRIMARY KEY, role TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
    swarm INTEGER NOT NULL, at INTEGER NOT NULL);
"""


class RouterState:
    """Small, synchronous; every method is one statement. Built on the dispatch-tick thread and
    used on the router's own thread, one caller at a time, hence ``check_same_thread=False``."""

    def __init__(self, path: Path):
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # -- cursors ---------------------------------------------------------------------------------

    def cursor(self, source: str) -> Optional[str]:
        row = self._conn.execute("SELECT cursor FROM source_cursors WHERE name = ?", (source,)).fetchone()
        return row[0] if row and row[0] is not None else None

    def set_cursor(self, source: str, cursor: Optional[str], now: int) -> None:
        self._conn.execute(
            "INSERT INTO source_cursors (name, cursor, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET cursor = excluded.cursor, updated_at = excluded.updated_at",
            (source, cursor, now),
        )
        self._conn.commit()

    # -- dedupe ----------------------------------------------------------------------------------

    def mark_seen(self, source: str, event_id: str, now: int) -> bool:
        """True when the event is new; False when it was already routed."""
        with self._conn:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO seen_events (source, event_id, seen_at) VALUES (?, ?, ?)",
                (source, event_id, now),
            )
        return cur.rowcount > 0

    def prune_seen(self, *, now: int, max_age_seconds: int) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM seen_events WHERE seen_at < ?", (now - max_age_seconds,))

    # -- threads ---------------------------------------------------------------------------------

    def thread_task(self, thread_key: str) -> Optional[str]:
        row = self._conn.execute("SELECT task_id FROM threads WHERE thread_key = ?", (thread_key,)).fetchone()
        return row[0] if row else None

    def set_thread_task(self, thread_key: str, task_id: str, now: int) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO threads (thread_key, task_id, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(thread_key) DO UPDATE SET task_id = excluded.task_id, updated_at = excluded.updated_at, "
                "implementer = NULL",
                (thread_key, task_id, now),
            )

    def thread_implementer(self, thread_key: str) -> Optional[str]:
        """The profile that asked for the review (the card's implementer), when known."""
        row = self._conn.execute("SELECT implementer FROM threads WHERE thread_key = ?", (thread_key,)).fetchone()
        return row[0] if row else None

    def set_implementer(self, thread_key: str, profile: str) -> None:
        with self._conn:
            self._conn.execute("UPDATE threads SET implementer = ? WHERE thread_key = ?", (profile, thread_key))

    # -- anti-ping-pong window -------------------------------------------------------------------

    def record_action(self, thread_key: str, target: str, now: int) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO thread_actions (thread_key, target, at) VALUES (?, ?, ?)",
                (thread_key, target, now),
            )

    def actions_in_window(self, thread_key: str, *, now: int, window_seconds: int) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM thread_actions WHERE thread_key = ? AND at > ?",
            (thread_key, now - window_seconds),
        ).fetchone()
        return int(row[0])

    def prune_actions(self, *, now: int, max_age_seconds: int) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM thread_actions WHERE at < ?", (now - max_age_seconds,))

    # -- owner escalations ----------------------------------------------------------------------

    def escalation_task(self, thread_key: str) -> Optional[str]:
        row = self._conn.execute("SELECT task_id FROM escalations WHERE thread_key = ?", (thread_key,)).fetchone()
        return row[0] if row else None

    def set_escalation(self, thread_key: str, task_id: str, now: int) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO escalations (thread_key, task_id, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(thread_key) DO UPDATE SET task_id = excluded.task_id, updated_at = excluded.updated_at",
                (thread_key, task_id, now),
            )

    # -- work waiting for a free slot in its role pool ---------------------------------------------

    def add_pending(self, thread_key: str, role: str, title: str, body: str, swarm: bool, now: int) -> bool:
        """Park the work; False when the thread is already parked (the first event is kept)."""
        with self._conn:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO pending (thread_key, role, title, body, swarm, at) VALUES (?, ?, ?, ?, ?, ?)",
                (thread_key, role, title, body, int(swarm), now),
            )
        return cur.rowcount > 0

    def pending(self) -> list:
        rows = self._conn.execute(
            "SELECT thread_key, role, title, body, swarm, at FROM pending ORDER BY at, rowid").fetchall()
        return [{"thread_key": r[0], "role": r[1], "title": r[2], "body": r[3], "swarm": bool(r[4]), "at": r[5]}
                for r in rows]

    def drop_pending(self, thread_key: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM pending WHERE thread_key = ?", (thread_key,))
