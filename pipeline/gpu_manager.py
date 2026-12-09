"""Single-writer GPU orchestration state, persisted in SQLite.

The Modefy API server, the idle sweeper and every job process need to agree on
which Vast instance exists, which GPU profile it serves and who is using it.
They used to share a JSON file with no lock, so two of them could read the same
state and overwrite each other. This module keeps the state in SQLite (WAL, one
writer at a time) and adds a lock around the Vast operations that span API
calls, so only one process rents, starts, stops or destroys an instance.
"""

from __future__ import annotations

import functools
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

try:
    import fcntl
except ImportError:  # pragma: no cover - the Modefy host and GPU images are Linux
    fcntl = None  # type: ignore[assignment]

DEFAULT_DB_PATH = "/var/lib/modefy/hi3d-vast.sqlite3"
DEFAULT_LEGACY_PATH = "/var/lib/modefy/hi3d-vast.json"

F = TypeVar("F", bound=Callable[..., Any])


@dataclass
class VastState:
    instance_id: str | int | None = None
    public_url: str | None = None
    created_at: float | None = None
    last_activity: float | None = None
    in_use: bool = False
    image: str | None = None
    offer_id: str | int | None = None
    last_error: str | None = None
    stopped_at: float | None = None
    api_token: str | None = None
    tunnel_pid: int | None = None
    tunnel_port: int | None = None
    leases: dict[str, dict[str, Any]] = field(default_factory=dict)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS leases (
    job_id TEXT PRIMARY KEY,
    pid INTEGER NOT NULL,
    boot TEXT NOT NULL DEFAULT '',
    at REAL NOT NULL,
    beat REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gpu_instances (
    instance_id TEXT PRIMARY KEY,
    gpu TEXT NOT NULL,
    status TEXT NOT NULL,
    public_url TEXT,
    api_token TEXT,
    offer_id TEXT,
    dph REAL NOT NULL DEFAULT 0,
    image TEXT,
    created_at REAL NOT NULL,
    last_seen REAL,
    last_used_at REAL,
    stopped_at REAL,
    last_error TEXT
);
CREATE TABLE IF NOT EXISTS gpu_assignments (
    job_id TEXT PRIMARY KEY,
    instance_id TEXT,
    gpu TEXT NOT NULL,
    status TEXT NOT NULL,
    requested_at REAL NOT NULL,
    assigned_at REAL,
    released_at REAL,
    heartbeat REAL,
    pid INTEGER NOT NULL DEFAULT 0,
    boot TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS gpu_assignments_active_instance
    ON gpu_assignments(instance_id) WHERE status = 'active';
CREATE TABLE IF NOT EXISTS gpu_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gpu_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    action TEXT NOT NULL,
    via TEXT NOT NULL,
    instance_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ok',
    detail TEXT NOT NULL DEFAULT '',
    managed INTEGER NOT NULL DEFAULT 1
);
"""


def storage_path() -> Path:
    raw = os.environ.get("HI3D_VAST_STATE_PATH")
    return Path(raw) if raw else Path(DEFAULT_DB_PATH)


def legacy_state_path() -> Path | None:
    raw = os.environ.get("HI3D_VAST_LEGACY_STATE_PATH")
    if raw:
        return Path(raw)
    if os.environ.get("HI3D_VAST_STATE_PATH"):
        return None
    return Path(DEFAULT_LEGACY_PATH)


_thread_locks: dict[str, threading.RLock] = {}
_flock_entries: dict[str, dict[str, Any]] = {}
_registry_guard = threading.Lock()


@contextmanager
def orchestration_lock(path: Path | str | None = None, blocking: bool = True) -> Iterator[bool]:
    """Serialize Vast mutations across threads and processes.

    Yields True when the lock was acquired. A non-blocking caller (the sweeper)
    gets False instead of queueing behind a rental that may take 20 minutes.
    Reentrant within one thread, so ensure_ready can call start_current.
    """
    key = str(Path(path or storage_path()).resolve())
    with _registry_guard:
        thread_lock = _thread_locks.setdefault(key, threading.RLock())
    if not thread_lock.acquire(blocking=blocking):
        yield False
        return
    try:
        with _registry_guard:
            entry = _flock_entries.setdefault(key, {"depth": 0, "handle": None})
            entry["depth"] += 1
            first = entry["depth"] == 1
        if first:
            acquired = False
            handle = None
            if fcntl is not None:
                lock_file = Path(key + ".lock")
                lock_file.parent.mkdir(parents=True, exist_ok=True)
                handle = open(lock_file, "a+")
                try:
                    flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
                    fcntl.flock(handle.fileno(), flags)
                    acquired = True
                except BlockingIOError:
                    handle.close()
                    handle = None
            else:
                acquired = True
            if not acquired:
                yield False
                return
            with _registry_guard:
                entry["handle"] = handle
        yield True
    finally:
        with _registry_guard:
            entry = _flock_entries.get(key)
            last = False
            held = None
            if entry is not None:
                entry["depth"] -= 1
                last = entry["depth"] == 0
                if last:
                    held = entry["handle"]
                    entry["handle"] = None
        if last and held is not None:
            try:
                fcntl.flock(held.fileno(), fcntl.LOCK_UN)
            finally:
                held.close()
        thread_lock.release()


def serialized(fn: F) -> F:
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with orchestration_lock():
            return fn(*args, **kwargs)

    return wrapper  # type: ignore[return-value]


def best_effort_serialized(fn: F) -> F:
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with orchestration_lock(blocking=False) as acquired:
            if not acquired:
                return {"action": "none", "reason": "busy"}
            return fn(*args, **kwargs)

    return wrapper  # type: ignore[return-value]


class GpuManager:
    """Owns the SQLite state file and the cross-process lock for one path."""

    def __init__(self, path: Path | str | None = None):
        self.path = Path(path or storage_path())
        self._prepared = False
        self._prepare_guard = threading.Lock()

    @contextmanager
    def locked(self, blocking: bool = True) -> Iterator[bool]:
        with orchestration_lock(self.path, blocking=blocking) as acquired:
            yield acquired

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_SCHEMA)
        return conn

    @contextmanager
    def connection(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.execute("COMMIT")
        except Exception:
            if write:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _prepare(self) -> None:
        if self._prepared:
            return
        with self._prepare_guard:
            if self._prepared:
                return
            with self.locked() as acquired:
                if acquired:
                    self._migrate_legacy()
            self._prepared = True

    def _migrate_legacy(self) -> None:
        legacy = legacy_state_path()
        if legacy is None or not legacy.exists():
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            marker = conn.execute("SELECT value FROM meta WHERE key='legacy_imported'").fetchone()
            if marker is not None:
                return
            if conn.execute("SELECT COUNT(*) FROM state").fetchone()[0]:
                return
            try:
                raw = json.loads(legacy.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return
            if not isinstance(raw, dict):
                return
        finally:
            conn.close()
        state = VastState()
        for item in fields(state):
            if item.name in raw:
                setattr(state, item.name, raw[item.name])
        self._write(state)
        conn = self._connect()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('legacy_imported', ?)",
                (str(legacy),),
            )
        finally:
            conn.close()

    def load(self) -> VastState:
        self._prepare()
        if not self.path.exists():
            return VastState()
        conn = self._connect()
        try:
            state = VastState()
            known = {item.name for item in fields(state) if item.name != "leases"}
            for row in conn.execute("SELECT key, value FROM state"):
                if row["key"] in known:
                    setattr(state, row["key"], json.loads(row["value"]))
            for row in conn.execute("SELECT job_id, pid, boot, at, beat FROM leases"):
                state.leases[str(row["job_id"])] = {
                    "pid": row["pid"],
                    "boot": row["boot"],
                    "at": row["at"],
                    "beat": row["beat"],
                }
            return state
        finally:
            conn.close()

    def save(self, state: VastState) -> None:
        self._prepare()
        self._write(state)

    def _write(self, state: VastState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM state")
            for item in fields(state):
                if item.name == "leases":
                    continue
                conn.execute(
                    "INSERT INTO state(key, value) VALUES(?, ?)",
                    (item.name, json.dumps(getattr(state, item.name))),
                )
            conn.execute("DELETE FROM leases")
            for job_id, lease in (state.leases or {}).items():
                conn.execute(
                    "INSERT INTO leases(job_id, pid, boot, at, beat) VALUES(?, ?, ?, ?, ?)",
                    (
                        str(job_id),
                        int(lease.get("pid") or 0),
                        str(lease.get("boot") or ""),
                        float(lease.get("at") or 0),
                        float(lease.get("beat") or lease.get("at") or 0),
                    ),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def clear(self) -> VastState:
        state = VastState()
        self.save(state)
        return state


_managers: dict[str, GpuManager] = {}
_managers_guard = threading.Lock()


def manager(path: Path | str | None = None) -> GpuManager:
    key = str(Path(path or storage_path()).resolve())
    with _managers_guard:
        if key not in _managers:
            _managers[key] = GpuManager(key)
        return _managers[key]


def state_path() -> Path:
    return storage_path()


def load_state(path: Path | None = None) -> VastState:
    return manager(path).load()


def save_state(state: VastState, path: Path | None = None) -> None:
    manager(path).save(state)


def clear_state(path: Path | None = None) -> VastState:
    return manager(path).clear()


def record_action(
    action: str,
    *,
    via: str = "manager",
    instance_id: str | int | None = None,
    status: str = "ok",
    detail: str = "",
    managed: bool = True,
) -> None:
    """Append one GPU action to the audit list. Never raises into the caller."""
    try:
        with manager().connection(write=True) as conn:
            conn.execute(
                "INSERT INTO gpu_actions(at, action, via, instance_id, status, detail, managed) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                (
                    time.time(),
                    str(action)[:80],
                    str(via)[:24],
                    str(instance_id or "")[:80],
                    str(status)[:16],
                    str(detail or "")[:500],
                    1 if managed else 0,
                ),
            )
            conn.execute(
                "DELETE FROM gpu_actions WHERE id NOT IN "
                "(SELECT id FROM gpu_actions ORDER BY id DESC LIMIT 500)"
            )
    except Exception:
        pass


def list_actions(limit: int = 50) -> list[dict[str, Any]]:
    """Newest-first GPU action rows for the UI."""
    try:
        with manager().connection() as conn:
            rows = conn.execute(
                "SELECT id, at, action, via, instance_id, status, detail, managed "
                "FROM gpu_actions ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 200)),),
            ).fetchall()
    except Exception:
        return []
    return [dict(row) for row in rows]
