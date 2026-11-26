"""SQLite storage: query results, pending actions, idempotency keys, audit log.

Single-process server with low write volume, so stdlib sqlite3 in WAL mode is
sufficient. Async callers run blocking DB work via asyncio.to_thread at the
call sites that need it; individual operations are short.
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

_DDL = """
CREATE TABLE IF NOT EXISTS query_results (
    query_id TEXT PRIMARY KEY,
    parent_query_id TEXT,
    request_json TEXT NOT NULL,
    cube_query_json TEXT NOT NULL,
    result_json TEXT NOT NULL,
    compare_result_json TEXT,
    provenance_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_actions (
    action_request_id TEXT PRIMARY KEY,
    action_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN
        ('PENDING','APPROVED','REJECTED','EXECUTED','EXPIRED','FAILED')),
    preview_json TEXT,
    token_hash TEXT UNIQUE,
    token_expires_at TEXT,
    token_consumed_at TEXT,
    executor_response_json TEXT,
    failure_reason TEXT,
    audit_ref TEXT,
    created_at TEXT NOT NULL,
    executed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_pending_actions_status ON pending_actions(status);

CREATE TABLE IF NOT EXISTS audit_log (
    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
    audit_ref TEXT,
    event TEXT NOT NULL,
    actor TEXT NOT NULL,
    trace_id TEXT,
    payload_json TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_log_event ON audit_log(event, created_at);

-- Client-supplied-key idempotency for the granular Ads write tools (blueprint
-- §13). The key is the caller's idempotency_key, scoped per tool, and we store the full prior
-- result so a replay returns it verbatim. Same key + same request_hash => HIT
-- (return stored result); same key + different request_hash => CONFLICT.
CREATE TABLE IF NOT EXISTS ads_idempotency (
    tool_name TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (tool_name, idempotency_key)
);

-- Meta entities created through the meta_* tools. With META_WRITE_TARGETS=
-- created_only, every change to an existing entity (and every child create)
-- must target an id in this table; anything else stays read-only.
CREATE TABLE IF NOT EXISTS meta_owned_entities (
    entity_id TEXT PRIMARY KEY,
    entity_type TEXT NOT NULL,
    brand_id TEXT,
    account_id TEXT,
    parent_id TEXT,
    created_at TEXT NOT NULL
);

-- Structured per-tool-call operation log for the Ads tools (blueprint §16).
CREATE TABLE IF NOT EXISTS ads_operations (
    operation_id TEXT PRIMARY KEY,
    tool_name TEXT NOT NULL,
    account_id TEXT,
    entity_ids TEXT,
    status TEXT NOT NULL,
    request_id TEXT,
    error_code TEXT,
    idempotency_key TEXT,
    duration_ms INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ads_operations_tool ON ads_operations(tool_name, created_at);

-- Persisted datasets (build_dataset_query): aligned tables kept until deleted. Rows are a
-- JSON array of objects; (brand_key, module_key) scopes every read, list and delete.
CREATE TABLE IF NOT EXISTS datasets (
    handle TEXT PRIMARY KEY,
    name TEXT,
    brand_key TEXT NOT NULL,
    module_key TEXT NOT NULL,
    request_json TEXT NOT NULL,
    schema_json TEXT NOT NULL,
    rows_json TEXT NOT NULL,
    provenance_json TEXT NOT NULL,
    row_count INTEGER NOT NULL,
    size_bytes INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_datasets_scope ON datasets(brand_key, module_key, created_at);

-- Last built value index per brand (catalogue_service/value_index.py), so a
-- restarted server resolves values on its first question instead of rebuilding
-- from Cube first. brand_key '' = no brand scope.
CREATE TABLE IF NOT EXISTS value_index_snapshots (
    brand_key TEXT PRIMARY KEY,
    catalogue_version TEXT NOT NULL,
    built_at REAL NOT NULL,
    payload_json TEXT NOT NULL
);

-- ChatGPT (and other OAuth hosts) register clients dynamically; without
-- persistence a restart makes every stored client_id "unknown" and forces
-- a full reconnect. Refresh tokens let the host renew without re-login.
CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id TEXT PRIMARY KEY,
    redirect_uris_json TEXT NOT NULL,
    token_endpoint_auth_method TEXT NOT NULL,
    client_name TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS oauth_refresh_tokens (
    token TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    resource TEXT NOT NULL,
    expires_at REAL NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (client_id) REFERENCES oauth_clients(client_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_oauth_refresh_expires ON oauth_refresh_tokens(expires_at);
"""


def utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()


class Database:
    """Thread-safe wrapper around a single SQLite file."""

    def __init__(self, path: Path | str):
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        with self._lock, self._conn:
            self._conn.executescript(_DDL)

    def execute(self, sql: str, params: tuple = ()) -> None:
        with self._lock, self._conn:
            self._conn.execute(sql, params)

    def fetchone(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def fetchall(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def close(self) -> None:
        with self._lock:
            self._conn.close()
