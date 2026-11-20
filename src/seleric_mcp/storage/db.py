"""SQLite storage: query results, audit log, datasets, ads v2 state (ads/store.py).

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
-- Ads v2 (D-239, ads/store.py): per-agent API keys (hashed), OAuth client roles,
-- versioned policy documents (DB is truth), the action / approval queue,
-- Seleric-created entities and switches (kill, dry_run, freeze:<platform>:<brand>).
CREATE TABLE IF NOT EXISTS ads_api_keys (
    key_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    role TEXT NOT NULL,
    scopes TEXT NOT NULL,
    email TEXT,
    created_at TEXT NOT NULL,
    revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS ads_oauth_roles (
    client TEXT PRIMARY KEY,
    role TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ads_policy_versions (
    version INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_json TEXT NOT NULL,
    author TEXT NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ads_actions (
    action_id TEXT PRIMARY KEY,
    tool TEXT NOT NULL,
    platform TEXT NOT NULL,
    op TEXT NOT NULL,
    brand_id TEXT,
    account_id TEXT,
    entity_id TEXT,
    parent_id TEXT,
    kwargs_json TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    verdict_json TEXT NOT NULL,
    mode TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN
        ('refused','pending','approved','rejected','executing','executed','failed','expired')),
    requester TEXT NOT NULL,
    requester_role TEXT NOT NULL,
    approver TEXT,
    decision_note TEXT,
    token_hash TEXT,
    result_json TEXT,
    error TEXT,
    budget_increase_minor INTEGER,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    decided_at TEXT,
    executed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_ads_actions_status ON ads_actions(status, created_at);
CREATE INDEX IF NOT EXISTS idx_ads_actions_requester ON ads_actions(requester, created_at);
CREATE TABLE IF NOT EXISTS ads_owned_entities (
    entity_id TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    brand_id TEXT,
    account_id TEXT,
    parent_id TEXT,
    action_id TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ads_switches (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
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
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(ads_actions)")}
            if "decision_note" not in cols:  # ads_actions made before the column existed
                self._conn.execute("ALTER TABLE ads_actions ADD COLUMN decision_note TEXT")
            # D-239 cut-over: entities Seleric created through the old D-238 Meta tools
            # stay manageable under `created_only` (idempotent; old table is left as is).
            if self._conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta_owned_entities'").fetchone():
                self._conn.execute(
                    """INSERT OR IGNORE INTO ads_owned_entities
                       (entity_id, platform, entity_type, brand_id, account_id, parent_id, action_id, created_at)
                       SELECT entity_id, 'meta', entity_type, brand_id, account_id, parent_id, 'd238-import', created_at
                       FROM meta_owned_entities""")

    def execute(self, sql: str, params: tuple = ()) -> None:
        with self._lock, self._conn:
            self._conn.execute(sql, params)

    def execute_rowcount(self, sql: str, params: tuple = ()) -> int:
        with self._lock, self._conn:
            return self._conn.execute(sql, params).rowcount

    def fetchone(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def fetchall(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def close(self) -> None:
        with self._lock:
            self._conn.close()
