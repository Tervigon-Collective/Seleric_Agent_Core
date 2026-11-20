"""SQLite state for ads v2 (D-239): API keys, OAuth role map, policy versions,
actions (the approval queue), Seleric-created entities and switches.
Tables are created by ``storage/db.py``'s DDL.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from ..storage.db import Database, utcnow_iso

KEY_PREFIX = "sk_ads_"
ACTION_TTL = timedelta(hours=24)


def hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _row(r) -> dict | None:
    return dict(r) if r is not None else None


class AdsStore:
    def __init__(self, db: Database):
        self.db = db

    # ---- API keys (per agent / per person) ----
    def mint_key(self, name: str, role: str, scopes: list[str], email: str | None = None) -> str:
        secret = KEY_PREFIX + secrets.token_urlsafe(32)
        self.db.execute(
            """INSERT INTO ads_api_keys (key_id, name, key_hash, role, scopes, email, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (uuid.uuid4().hex[:12], name, hash_secret(secret), role, ",".join(scopes), email, utcnow_iso()),
        )
        return secret

    def lookup_key(self, secret: str) -> dict | None:
        if not secret.startswith(KEY_PREFIX):
            return None
        return _row(self.db.fetchone(
            "SELECT * FROM ads_api_keys WHERE key_hash = ? AND revoked_at IS NULL", (hash_secret(secret),)))

    def list_keys(self) -> list[dict]:
        return [dict(r) for r in self.db.fetchall(
            "SELECT key_id, name, role, scopes, email, created_at, revoked_at FROM ads_api_keys ORDER BY created_at")]

    def revoke_key(self, name: str) -> bool:
        return self.db.execute_rowcount(
            "UPDATE ads_api_keys SET revoked_at = ? WHERE name = ? AND revoked_at IS NULL",
            (utcnow_iso(), name)) > 0

    # ---- OAuth client -> role ----
    def oauth_role(self, client: str) -> str | None:
        r = self.db.fetchone("SELECT role FROM ads_oauth_roles WHERE client = ?", (client,))
        return r["role"] if r else None

    def set_oauth_role(self, client: str, role: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO ads_oauth_roles (client, role, updated_at) VALUES (?,?,?)",
                        (client, role, utcnow_iso()))

    # ---- policy versions (DB is truth) ----
    def current_policy(self) -> dict | None:
        r = self.db.fetchone("SELECT * FROM ads_policy_versions ORDER BY version DESC LIMIT 1")
        return None if r is None else {**dict(r), "doc": json.loads(r["doc_json"])}

    def save_policy(self, doc: dict, author: str, note: str = "") -> int:
        self.db.execute(
            "INSERT INTO ads_policy_versions (doc_json, author, note, created_at) VALUES (?,?,?,?)",
            (json.dumps(doc, sort_keys=True), author, note, utcnow_iso()))
        return self.current_policy()["version"]

    def policy_history(self, limit: int = 20) -> list[dict]:
        return [dict(r) for r in self.db.fetchall(
            "SELECT version, author, note, created_at FROM ads_policy_versions ORDER BY version DESC LIMIT ?",
            (limit,))]

    def policy_version(self, version: int) -> dict | None:
        r = self.db.fetchone("SELECT doc_json FROM ads_policy_versions WHERE version = ?", (version,))
        return json.loads(r["doc_json"]) if r else None

    # ---- actions (approval queue) ----
    def create_action(self, **f) -> str:
        action_id = "act-" + uuid.uuid4().hex[:16]
        now = datetime.now(UTC)
        self.db.execute(
            """INSERT INTO ads_actions (action_id, tool, platform, op, brand_id, account_id, entity_id,
                 parent_id, kwargs_json, payload_json, verdict_json, mode, status, requester, requester_role,
                 token_hash, created_at, expires_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (action_id, f["tool"], f["platform"], f["op"], f.get("brand_id"), f.get("account_id"),
             f.get("entity_id"), f.get("parent_id"), json.dumps(f["kwargs"]), json.dumps(f["payload"]),
             json.dumps(f["verdict"]), f["mode"], f["status"], f["requester"], f["requester_role"],
             f.get("token_hash"), now.isoformat(), (now + ACTION_TTL).isoformat()))
        return action_id

    def get_action(self, action_id: str) -> dict | None:
        r = _row(self.db.fetchone("SELECT * FROM ads_actions WHERE action_id = ?", (action_id,)))
        if r:
            for k in ("kwargs", "payload", "verdict", "result"):
                r[k] = json.loads(r.pop(f"{k}_json") or "null")
        return r

    def list_actions(self, status: str | None = None, brand_id: str | None = None, limit: int = 50) -> list[dict]:
        sql, args = "SELECT action_id FROM ads_actions WHERE 1=1", []
        if status:
            sql, args = sql + " AND status = ?", args + [status]
        if brand_id:
            sql, args = sql + " AND brand_id = ?", args + [str(brand_id)]
        rows = self.db.fetchall(sql + " ORDER BY created_at DESC LIMIT ?", tuple(args + [limit]))
        return [self.get_action(r["action_id"]) for r in rows]

    def transition(self, action_id: str, frm: str, to: str, **fields) -> bool:
        """Atomic status change; False when the row is not in ``frm`` (or expired
        for a pending row) — the exactly-once gate."""
        sets = ", ".join(["status = ?"] + [f"{k} = ?" for k in fields])
        vals = [to] + [json.dumps(v) if k.endswith("_json") else v for k, v in fields.items()]
        sql = f"UPDATE ads_actions SET {sets} WHERE action_id = ? AND status = ?"
        args = vals + [action_id, frm]
        if frm == "pending":
            sql, args = sql + " AND expires_at > ?", args + [utcnow_iso()]
        return self.db.execute_rowcount(sql, tuple(args)) == 1

    def expire_pending(self) -> int:
        return self.db.execute_rowcount(
            "UPDATE ads_actions SET status = 'expired' WHERE status = 'pending' AND expires_at <= ?",
            (utcnow_iso(),))

    def writes_since(self, requester: str, since: datetime) -> int:
        return self.db.fetchone(
            "SELECT COUNT(*) n FROM ads_actions WHERE requester = ? AND created_at >= ? AND status != 'refused'",
            (requester, since.isoformat()))["n"]

    def last_budget_change(self, entity_id: str | None) -> datetime | None:
        if not entity_id:
            return None
        r = self.db.fetchone(
            """SELECT MAX(executed_at) t FROM ads_actions WHERE entity_id = ? AND status = 'executed'
               AND budget_increase_minor IS NOT NULL""", (entity_id,))
        return datetime.fromisoformat(r["t"]) if r and r["t"] else None

    def budget_increase_since(self, account_id: str | None, since: datetime) -> int:
        if not account_id:
            return 0
        return self.db.fetchone(
            """SELECT COALESCE(SUM(budget_increase_minor), 0) n FROM ads_actions WHERE account_id = ?
               AND status = 'executed' AND executed_at >= ?""", (account_id, since.isoformat()))["n"]

    # ---- Seleric-created entities ----
    def add_owned(self, entity_id: str, platform: str, entity_type: str, brand_id, account_id,
                  parent_id, action_id: str) -> None:
        self.db.execute(
            """INSERT OR IGNORE INTO ads_owned_entities
               (entity_id, platform, entity_type, brand_id, account_id, parent_id, action_id, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (str(entity_id), platform, entity_type, None if brand_id is None else str(brand_id),
             account_id, parent_id, action_id, utcnow_iso()))

    def is_owned(self, entity_id: str | None) -> bool:
        return bool(entity_id) and self.db.fetchone(
            "SELECT 1 FROM ads_owned_entities WHERE entity_id = ?", (str(entity_id),)) is not None

    # ---- switches: 'kill', 'dry_run', 'freeze:<platform>:<brand>' (value '1' = on) ----
    def switch(self, key: str) -> bool:
        r = self.db.fetchone("SELECT value FROM ads_switches WHERE key = ?", (key,))
        return bool(r and r["value"] == "1")

    def set_switch(self, key: str, on: bool, by: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO ads_switches (key, value, updated_by, updated_at) VALUES (?,?,?,?)",
                        (key, "1" if on else "0", by, utcnow_iso()))

    def switches(self) -> dict:
        return {r["key"]: r["value"] == "1" for r in self.db.fetchall("SELECT key, value FROM ads_switches")}
