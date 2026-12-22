"""SQLite cache: one row per (kind, key) of raw Garmin JSON, plus a flat activities table. Thread-safe."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS cache (kind TEXT NOT NULL, key TEXT NOT NULL, fetched_at REAL NOT NULL, json TEXT NOT NULL,
                                  PRIMARY KEY (kind, key));
CREATE TABLE IF NOT EXISTS activities (id INTEGER PRIMARY KEY, start TEXT NOT NULL, type TEXT, fetched_at REAL NOT NULL,
                                       json TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS activities_start ON activities (start);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class Store:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)
            self._db.execute("PRAGMA journal_mode=WAL")

    def get(self, kind: str, key: str) -> tuple[object, float] | None:
        """(value, fetched_at) or None."""
        with self._lock:
            row = self._db.execute("SELECT json, fetched_at FROM cache WHERE kind=? AND key=?", (kind, key)).fetchone()
        return (json.loads(row[0]), row[1]) if row else None

    def put(self, kind: str, key: str, value) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT OR REPLACE INTO cache VALUES (?,?,?,?)", (kind, key, time.time(), json.dumps(value)))

    def keys(self, kind: str) -> set[str]:
        with self._lock:
            return {r[0] for r in self._db.execute("SELECT key FROM cache WHERE kind=?", (kind,))}

    def put_activities(self, acts: list[dict]) -> int:
        rows = []
        for a in acts:
            if not isinstance(a, dict) or a.get("activityId") is None:
                continue
            rows.append((int(a["activityId"]), str(a.get("startTimeLocal") or ""), (a.get("activityType") or {}).get("typeKey"),
                         time.time(), json.dumps(a)))
        with self._lock, self._db:
            self._db.executemany("INSERT OR REPLACE INTO activities VALUES (?,?,?,?,?)", rows)
        return len(rows)

    def activities(self, start: str, end: str, type_key: str = "", limit: int = 100) -> list[dict]:
        """Activities whose local start date is within [start, end] (YYYY-MM-DD), newest first."""
        q, args = "SELECT json FROM activities WHERE substr(start,1,10) BETWEEN ? AND ?", [start, end]
        if type_key:
            q += " AND type=?"; args.append(type_key)
        with self._lock:
            rows = self._db.execute(q + " ORDER BY start DESC LIMIT ?", (*args, limit)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def meta(self, key: str, value: str | None = None) -> str | None:
        with self._lock, self._db:
            if value is not None:
                self._db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, value))
                return value
            row = self._db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def counts(self) -> dict:
        with self._lock:
            out = dict(self._db.execute("SELECT kind, count(*) FROM cache GROUP BY kind").fetchall())
            out["activities"] = self._db.execute("SELECT count(*) FROM activities").fetchone()[0]
            rng = self._db.execute("SELECT min(key), max(key) FROM cache WHERE kind='stats'").fetchone()
        out["days_range"] = list(rng) if rng and rng[0] else None
        return out
