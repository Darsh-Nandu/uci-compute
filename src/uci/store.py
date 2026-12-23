"""SQLite job store. Safe for several processes: every call opens its own connection."""
from __future__ import annotations

import fcntl
import json
import sqlite3
import time
from contextlib import contextmanager

from . import config, disk
from .models import ACTIVE

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  state TEXT NOT NULL,
  provider TEXT NOT NULL,
  created_at REAL NOT NULL,
  started_at REAL,
  ended_at REAL,
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  request TEXT NOT NULL,
  offer TEXT NOT NULL,
  remote TEXT NOT NULL DEFAULT '{}',
  result TEXT NOT NULL DEFAULT '{}',
  attempts TEXT NOT NULL DEFAULT '[]',
  message TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state);
"""
_JSON = ("request", "offer", "remote", "result", "attempts")
_COLUMNS = {"name", "state", "provider", "started_at", "ended_at", "cancel_requested", "message", *_JSON}


@contextmanager
def _db():
    con = sqlite3.connect(config.data_dir() / "uci.db", timeout=20)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript(_SCHEMA)
        with con:
            yield con
    finally:
        con.close()


def _row(row: sqlite3.Row) -> dict:
    job = dict(row)
    for key in _JSON:
        job[key] = json.loads(job[key])
    job["cancel_requested"] = bool(job["cancel_requested"])
    return job


def create(job_id: str, name: str, provider: str, request: dict, offer: dict) -> dict:
    with _db() as con:
        con.execute(
            "INSERT INTO jobs (id, name, state, provider, created_at, request, offer) VALUES (?,?,?,?,?,?,?)",
            (job_id, name, "queued", provider, time.time(), json.dumps(request), json.dumps(offer)),
        )
    return get(job_id)


@disk.patiently(config.data_dir)
def update(job_id: str, **fields) -> None:
    unknown = set(fields) - _COLUMNS
    if unknown:
        raise ValueError(f"unknown columns: {unknown}")
    values = [json.dumps(v) if k in _JSON else v for k, v in fields.items()]
    sets = ", ".join(f"{k}=?" for k in fields)
    with _db() as con:
        con.execute(f"UPDATE jobs SET {sets} WHERE id=?", (*values, job_id))


@disk.patiently(config.data_dir)
def get(job_id: str) -> dict | None:
    with _db() as con:
        row = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    return _row(row) if row else None


def find(prefix: str) -> list[dict]:
    """Jobs whose id starts with `prefix`."""
    with _db() as con:
        rows = con.execute("SELECT * FROM jobs WHERE substr(id,1,?)=? LIMIT 5", (len(prefix), prefix)).fetchall()
    return [_row(r) for r in rows]


def recent(limit: int = 50) -> list[dict]:
    with _db() as con:
        rows = con.execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    return [_row(r) for r in rows]


def active(provider: str | None = None) -> list[dict]:
    query = f"SELECT * FROM jobs WHERE state IN ({','.join('?' * len(ACTIVE))})"
    args: list = list(ACTIVE)
    if provider:
        query += " AND provider=?"
        args.append(provider)
    with _db() as con:
        return [_row(r) for r in con.execute(query, args).fetchall()]


def finished_since(provider: str, since: float) -> list[dict]:
    with _db() as con:
        rows = con.execute(
            "SELECT * FROM jobs WHERE provider=? AND started_at IS NOT NULL AND ended_at>=?", (provider, since)
        ).fetchall()
    return [_row(r) for r in rows]


def delete(job_id: str) -> None:
    with _db() as con:
        con.execute("DELETE FROM jobs WHERE id=?", (job_id,))


@contextmanager
def lock(name: str, blocking: bool = True):
    """Cross-process lock. Yields False when non-blocking and already held."""
    path = config.data_dir() / f"{name}.lock"
    with path.open("w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True
