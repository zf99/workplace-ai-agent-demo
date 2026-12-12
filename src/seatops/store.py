"""SeatOps' own database: runs, change sets, approvals, roles and the audit log.

Deliberately separate from the vendor's database. This is the system of record
for *decisions* (who asked, who approved, what was executed); the vendor stays
the system of record for seats.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import time
from collections.abc import Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS roles (
    employee_id TEXT NOT NULL, role TEXT NOT NULL, PRIMARY KEY (employee_id, role)
);
CREATE TABLE IF NOT EXISTS runs (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE,
    created_at REAL NOT NULL, updated_at REAL NOT NULL,
    requester_id TEXT NOT NULL, request_text TEXT NOT NULL, model TEXT NOT NULL,
    status TEXT NOT NULL, outcome TEXT NOT NULL DEFAULT '{}',
    transcript TEXT NOT NULL DEFAULT '[]', stats TEXT NOT NULL DEFAULT '{}',
    change_set_id TEXT
);
CREATE TABLE IF NOT EXISTS change_sets (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE,
    created_at REAL NOT NULL, updated_at REAL NOT NULL,
    run_id TEXT, requester_id TEXT, proposed_by TEXT NOT NULL,
    status TEXT NOT NULL, summary TEXT NOT NULL, rationale TEXT NOT NULL,
    moves TEXT NOT NULL, plan_hash TEXT NOT NULL, risk TEXT NOT NULL,
    reverts TEXT, error TEXT
);
CREATE TABLE IF NOT EXISTS change_set_steps (
    change_set_id TEXT NOT NULL, idx INTEGER NOT NULL,
    employee_id TEXT NOT NULL, from_seat TEXT, to_seat TEXT, expected_version INTEGER,
    status TEXT NOT NULL DEFAULT 'pending', applied_version INTEGER,
    replayed INTEGER NOT NULL DEFAULT 0, error TEXT, applied_at REAL,
    PRIMARY KEY (change_set_id, idx)
);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT, change_set_id TEXT NOT NULL,
    decision TEXT NOT NULL, actor_id TEXT NOT NULL, comment TEXT NOT NULL DEFAULT '',
    plan_hash TEXT NOT NULL, ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, actor TEXT NOT NULL,
    action TEXT NOT NULL, run_id TEXT, change_set_id TEXT, payload TEXT NOT NULL,
    prev_hash TEXT NOT NULL, hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_by_run ON audit_log (run_id, id);
CREATE INDEX IF NOT EXISTS audit_by_change_set ON audit_log (change_set_id, id);
"""

GENESIS_HASH = "0" * 64
_SECRET_KEYS = {"authorization", "access_token", "client_secret", "api_key", "password"}
_JSON_COLUMNS = {"outcome", "transcript", "stats", "moves", "risk", "payload"}

# Correlation ids for audit entries written deep in the call stack (for example
# by the connector's event hook) without threading them through every call.
_correlation: ContextVar[dict[str, str | None] | None] = ContextVar("correlation", default=None)


@contextlib.contextmanager
def correlate(*, run_id: str | None = None, change_set_id: str | None = None) -> Iterator[None]:
    current = dict(_correlation.get() or {})
    if run_id is not None:
        current["run_id"] = run_id
    if change_set_id is not None:
        current["change_set_id"] = change_set_id
    token = _correlation.set(current)
    try:
        yield
    finally:
        _correlation.reset(token)


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: "[redacted]" if k.lower() in _SECRET_KEYS else _redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value]
    return value


def _digest(prev: str, ts: float, actor: str, action: str, run_id: str | None,
            change_set_id: str | None, payload: str) -> str:
    h = hashlib.sha256()
    for part in (prev, repr(ts), actor, action, run_id or "", change_set_id or "", payload):
        h.update(part.encode())
        h.update(b"\x1f")
    return h.hexdigest()


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    for key in _JSON_COLUMNS & out.keys():
        out[key] = json.loads(out[key])
    return out


class Store:
    def __init__(self, db_path: Path | str) -> None:
        self.db = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript(SCHEMA)

    @contextlib.contextmanager
    def tx(self) -> Iterator[None]:
        """A write transaction. Nested use joins the outer transaction."""
        if self.db.in_transaction:
            yield
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def close(self) -> None:
        self.db.close()

    def wipe(self) -> None:
        with self.tx():
            for table in ("audit_log", "approvals", "change_set_steps", "change_sets", "runs", "roles"):
                self.db.execute(f"DELETE FROM {table}")
            self.db.execute("DELETE FROM sqlite_sequence")

    # ----- audit log (append-only, hash-chained) -----

    def audit(self, actor: str, action: str, payload: dict[str, Any] | None = None, *,
              run_id: str | None = None, change_set_id: str | None = None) -> int:
        ids = _correlation.get() or {}
        run_id = run_id or ids.get("run_id")
        change_set_id = change_set_id or ids.get("change_set_id")
        text = json.dumps(_redact(payload or {}), sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False, default=str)
        ts = time.time()
        with self.tx():
            last = self.db.execute("SELECT hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
            prev = last["hash"] if last else GENESIS_HASH
            cursor = self.db.execute(
                "INSERT INTO audit_log(ts, actor, action, run_id, change_set_id, payload, "
                "prev_hash, hash) VALUES(?,?,?,?,?,?,?,?)",
                (ts, actor, action, run_id, change_set_id, text, prev,
                 _digest(prev, ts, actor, action, run_id, change_set_id, text)),
            )
        return int(cursor.lastrowid or 0)

    def audit_entries(self, *, after: int = 0, limit: int = 500, run_id: str | None = None,
                      change_set_id: str | None = None, newest_first: bool = False) -> list[dict[str, Any]]:
        where, args = ["id > ?"], [after]
        if run_id:
            where.append("run_id = ?")
            args.append(run_id)
        if change_set_id:
            where.append("change_set_id = ?")
            args.append(change_set_id)
        order = "DESC" if newest_first else "ASC"
        rows = self.db.execute(
            f"SELECT * FROM audit_log WHERE {' AND '.join(where)} ORDER BY id {order} LIMIT ?",
            (*args, limit),
        )
        return [_row(r) for r in rows]  # type: ignore[misc]

    def verify_audit(self) -> dict[str, Any]:
        """Recompute the hash chain. Any edited, removed or reordered row breaks it."""
        prev, count = GENESIS_HASH, 0
        for r in self.db.execute("SELECT * FROM audit_log ORDER BY id"):
            expected = _digest(prev, r["ts"], r["actor"], r["action"], r["run_id"],
                               r["change_set_id"], r["payload"])
            if r["prev_hash"] != prev or r["hash"] != expected:
                return {"ok": False, "entries": count, "broken_at": r["id"]}
            prev, count = r["hash"], count + 1
        return {"ok": True, "entries": count, "broken_at": None, "head": prev}

    # ----- roles -----

    def set_roles(self, employee_ids: tuple[str, ...] | list[str], role: str) -> None:
        with self.tx():
            self.db.execute("DELETE FROM roles WHERE role = ?", (role,))
            self.db.executemany("INSERT INTO roles(employee_id, role) VALUES(?, ?)",
                                [(e, role) for e in employee_ids])

    def roles_of(self, employee_id: str) -> list[str]:
        rows = self.db.execute("SELECT role FROM roles WHERE employee_id = ? ORDER BY role",
                               (employee_id,))
        return [r["role"] for r in rows]

    def has_role(self, employee_id: str, role: str) -> bool:
        return role in self.roles_of(employee_id)

    def members_of(self, role: str) -> list[str]:
        rows = self.db.execute("SELECT employee_id FROM roles WHERE role = ? ORDER BY employee_id",
                               (role,))
        return [r["employee_id"] for r in rows]

    # ----- generic helpers -----

    def _insert(self, table: str, prefix: str, fields: dict[str, Any]) -> str:
        """Insert a row and give it a readable sequential id such as CS-0007."""
        now = time.time()
        fields = {**fields, "created_at": now, "updated_at": now}
        columns = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        with self.tx():
            cursor = self.db.execute(f"INSERT INTO {table}({columns}) VALUES({marks})",
                                     [_encode(v) for v in fields.values()])
            row_id = f"{prefix}-{cursor.lastrowid:04d}"
            self.db.execute(f"UPDATE {table} SET id = ? WHERE seq = ?", (row_id, cursor.lastrowid))
        return row_id

    def _update(self, table: str, row_id: str, fields: dict[str, Any]) -> None:
        fields = {**fields, "updated_at": time.time()}
        assignments = ", ".join(f"{k} = ?" for k in fields)
        with self.tx():
            self.db.execute(f"UPDATE {table} SET {assignments} WHERE id = ?",
                            [*(_encode(v) for v in fields.values()), row_id])

    # ----- runs -----

    def create_run(self, *, requester_id: str, request_text: str, model: str) -> str:
        return self._insert("runs", "RUN", {"requester_id": requester_id,
                                             "request_text": request_text, "model": model,
                                             "status": "queued"})

    def update_run(self, run_id: str, **fields: Any) -> None:
        self._update("runs", run_id, fields)

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        return _row(self.db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone())

    def list_runs(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM runs ORDER BY seq DESC LIMIT ?", (limit,))
        return [_row(r) for r in rows]  # type: ignore[misc]

    # ----- change sets -----

    def create_change_set(self, *, steps: list[dict[str, Any]], **fields: Any) -> str:
        with self.tx():
            cs_id = self._insert("change_sets", "CS", fields)
            self.db.executemany(
                "INSERT INTO change_set_steps(change_set_id, idx, employee_id, from_seat, to_seat, "
                "expected_version) VALUES(?,?,?,?,?,?)",
                [(cs_id, s["idx"], s["employee_id"], s["from_seat"], s["to_seat"],
                  s["expected_version"]) for s in steps],
            )
        return cs_id

    def get_change_set(self, cs_id: str) -> dict[str, Any] | None:
        cs = _row(self.db.execute("SELECT * FROM change_sets WHERE id = ?", (cs_id,)).fetchone())
        if cs is None:
            return None
        cs["steps"] = [dict(r) for r in self.db.execute(
            "SELECT * FROM change_set_steps WHERE change_set_id = ? ORDER BY idx", (cs_id,))]
        cs["approvals"] = [dict(r) for r in self.db.execute(
            "SELECT * FROM approvals WHERE change_set_id = ? ORDER BY id", (cs_id,))]
        reverted = self.db.execute(
            "SELECT id, status FROM change_sets WHERE reverts = ? ORDER BY seq DESC LIMIT 1",
            (cs_id,)).fetchone()
        cs["reverted_by"] = dict(reverted) if reverted else None
        return cs

    def list_change_sets(self, *, run_id: str | None = None, status: str | None = None,
                         limit: int = 100) -> list[dict[str, Any]]:
        where, args = ["1=1"], []
        if run_id:
            where.append("run_id = ?")
            args.append(run_id)
        if status:
            where.append("status = ?")
            args.append(status)
        rows = self.db.execute(
            f"SELECT id FROM change_sets WHERE {' AND '.join(where)} ORDER BY seq DESC LIMIT ?",
            (*args, limit))
        return [self.get_change_set(r["id"]) for r in rows]  # type: ignore[misc]

    def update_change_set(self, cs_id: str, **fields: Any) -> None:
        self._update("change_sets", cs_id, fields)

    def transition(self, cs_id: str, from_statuses: set[str] | tuple[str, ...], to_status: str,
                   **fields: Any) -> bool:
        """Compare-and-set on status. False means another actor got there first."""
        fields = {**fields, "status": to_status, "updated_at": time.time()}
        assignments = ", ".join(f"{k} = ?" for k in fields)
        marks = ", ".join("?" for _ in from_statuses)
        with self.tx():
            cursor = self.db.execute(
                f"UPDATE change_sets SET {assignments} WHERE id = ? AND status IN ({marks})",
                [*(_encode(v) for v in fields.values()), cs_id, *from_statuses])
        return cursor.rowcount == 1

    def update_step(self, cs_id: str, idx: int, **fields: Any) -> None:
        assignments = ", ".join(f"{k} = ?" for k in fields)
        with self.tx():
            self.db.execute(
                f"UPDATE change_set_steps SET {assignments} WHERE change_set_id = ? AND idx = ?",
                [*fields.values(), cs_id, idx])

    def add_approval(self, *, change_set_id: str, decision: str, actor_id: str, comment: str,
                     plan_hash: str) -> None:
        with self.tx():
            self.db.execute(
                "INSERT INTO approvals(change_set_id, decision, actor_id, comment, plan_hash, ts) "
                "VALUES(?,?,?,?,?,?)",
                (change_set_id, decision, actor_id, comment, plan_hash, time.time()))


def _encode(value: Any) -> Any:
    return json.dumps(value, ensure_ascii=False) if isinstance(value, dict | list) else value
