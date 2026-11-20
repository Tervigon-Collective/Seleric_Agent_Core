"""Ads gateway (D-239): the only path from an ads tool to a platform write.

    write(spec, caller, kwargs)
      scope -> server-derived account/brand -> switches -> live state -> policy
      -> refused | auto (execute now) | token (preview + token) | human (pending + notify)
    confirm(action_id, token, caller)   token mode, requester only
    decide(action_id, approver, approve) human mode, named approver, never the requester
    execute(action_id)                  approved -> executing (atomic, once), re-check, run in guard.permit

Platform specifics live behind ``PlatformAdapter``; tool specifics behind ``WriteSpec``.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import structlog

from . import guard
from .policy import BUDGET_KINDS, Action, Context, evaluate, load_seed
from .store import AdsStore, hash_secret

logger = structlog.get_logger()

READ, WRITE, ADMIN = "ads:read", "ads:write", "ads:admin"
SECRET_KWARGS = frozenset({"access_token", "appsecret_proof", "developer_token", "refresh_token", "google_config"})


@dataclass(frozen=True)
class Caller:
    id: str  # api key name, "service", "oauth:<client>", "local"
    role: str  # viewer | operator | admin
    scopes: frozenset[str]
    email: str | None = None


@dataclass
class WriteSpec:
    tool: str
    platform: str
    op: str
    entity_type: str
    run: Callable[..., Awaitable[Any]]  # called with kwargs + credential kwargs
    # kwargs -> normalised policy payload (name, status, budgets in minor units, urls, ...)
    normalize: Callable[[dict], dict] = lambda kw: {}
    # kwargs -> (account_id, entity_id, parent_id); account may be None (derived server side)
    target: Callable[[dict], tuple[str | None, str | None, str | None]] = lambda kw: (None, None, None)
    # platform result -> id of the created entity (creates / duplicates / uploads)
    created_id: Callable[[Any], str | None] = lambda r: None
    created_type: str | None = None
    # kwargs -> op when it depends on the call (e.g. a status-only update is set_status)
    op_for: Callable[[dict], str] | None = None
    # Entities outside an ad account (catalog products, pages, audiences' users):
    # the caller's account_id names the brand, and `run` must verify on the
    # platform that the entity belongs to that account before writing.
    account_from_kwargs: bool = False

    def op_of(self, kwargs: dict) -> str:
        return self.op_for(kwargs) if self.op_for else self.op


class PlatformAdapter(Protocol):
    async def account_of(self, entity_type: str, entity_id: str) -> str | None: ...
    async def brand_of(self, account_id: str | None) -> str | None: ...
    async def current(self, entity_type: str, entity_id: str, brand_id: str | None) -> dict: ...
    async def credentials(self, brand_id: str, account_id: str | None) -> dict: ...
    def is_error(self, result: Any) -> str | None: ...


@dataclass
class AdsGateway:
    store: AdsStore
    audit: Any  # observability.audit.AuditLog
    adapters: dict[str, PlatformAdapter]
    specs: dict[str, WriteSpec] = field(default_factory=dict)
    kill_env: bool = False  # env WRITE_ENABLED=false -> True
    dry_run_env: bool = False
    notify: Callable[[dict], Awaitable[None]] | None = None
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    # ---------- policy document ----------
    def policy(self) -> dict:
        cur = self.store.current_policy()
        if cur is None:
            self.store.save_policy(load_seed(), "seed", "policy_seed.yaml")
            cur = self.store.current_policy()
        return cur["doc"]

    def register(self, spec: WriteSpec) -> None:
        self.specs[spec.tool] = spec

    # ---------- helpers ----------
    @staticmethod
    def require(caller: Caller, scope: str) -> None:
        if scope not in caller.scopes:
            raise PermissionError(f"Caller {caller.id!r} lacks scope {scope}.")

    def _blocked(self, platform: str, brand_id: str | None) -> str | None:
        if self.kill_env or self.store.switch("kill"):
            return "Ads writes are switched off (global kill switch)."
        if self.store.switch(f"freeze:{platform}:{brand_id}"):
            return f"{platform} writes are frozen for brand {brand_id}."
        return None

    def _dry_run(self) -> bool:
        return self.dry_run_env or self.store.switch("dry_run")

    async def _resolve(self, spec: WriteSpec, kwargs: dict):
        adapter = self.adapters[spec.platform]
        account, entity, parent = spec.target(kwargs)
        # Policy brand is derived on the server from the target's real account,
        # never from a caller-supplied brand.
        if entity and spec.op_of(kwargs) != "create":
            found = await adapter.account_of(spec.entity_type, entity)
            account = found or (account if spec.account_from_kwargs else None)
        elif parent and not account:
            account = await adapter.account_of("parent", parent) or None
        return account, entity, parent, await adapter.brand_of(account)

    async def _evaluate(self, spec, caller_id, role, kwargs, account, entity, parent, brand, exclude=None):
        adapter = self.adapters[spec.platform]
        payload = spec.normalize(kwargs)
        op = spec.op_of(kwargs)
        current = None
        if entity and op in ("update", "set_status") and brand is not None:
            current = await adapter.current(spec.entity_type, entity, brand)
        if op == "create":
            owned = self.store.is_owned(parent) if parent else None
        else:
            owned = self.store.is_owned(entity) if entity else None
        now = self.now()
        start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        writes = self.store.writes_since(caller_id, now - timedelta(hours=1)) - (1 if exclude else 0)
        ctx = Context(role=role, owned=owned, writes_last_hour=max(writes, 0),
                      last_budget_change_at=self.store.last_budget_change(entity),
                      budget_increase_today_minor=self.store.budget_increase_since(account, start_of_day),
                      now=now)
        action = Action(platform=spec.platform, op=op, entity_type=spec.entity_type, brand_id=brand,
                        account_id=account, entity_id=entity, payload=payload, current=current)
        increase = None
        for kind in BUDGET_KINDS:
            if payload.get(kind) is not None:
                live = int((current or {}).get(kind) or 0)
                increase = (increase or 0) + max(int(payload[kind]) - live, 0)
        return evaluate(self.policy(), action, ctx), payload, current, increase

    def _audit(self, event: str, actor: str, **payload) -> None:
        self.audit.write(f"ads.{event}", actor, payload)

    # ---------- entry points ----------
    async def write(self, spec: WriteSpec, caller: Caller, kwargs: dict) -> dict:
        self.require(caller, WRITE)
        bad = SECRET_KWARGS & {k for k, v in kwargs.items() if v not in (None, "")}
        if bad:
            return {"status": "refused", "reasons": [f"Credentials may not be passed ({', '.join(sorted(bad))})."]}
        kwargs = {k: v for k, v in kwargs.items() if v is not None and k not in SECRET_KWARGS}
        account, entity, parent, brand = await self._resolve(spec, kwargs)
        verdict, payload, current, _ = await self._evaluate(
            spec, caller.id, caller.role, kwargs, account, entity, parent, brand)
        blocked = self._blocked(spec.platform, brand)
        reasons = ([blocked] if blocked else []) + verdict.reasons
        mode = verdict.approval if not reasons else "none"
        status = "refused" if reasons else ("approved" if mode == "auto" else "pending")
        token = secrets.token_urlsafe(24) if status == "pending" and mode == "token" else None
        action_id = self.store.create_action(
            tool=spec.tool, platform=spec.platform, op=spec.op_of(kwargs), brand_id=brand, account_id=account,
            entity_id=entity, parent_id=parent, kwargs=kwargs, payload=payload,
            verdict={**verdict.as_dict(), "reasons": reasons}, mode=mode, status=status,
            requester=caller.id, requester_role=caller.role, token_hash=hash_secret(token) if token else None)
        self._audit(f"write.{status}", caller.id, action_id=action_id, tool=spec.tool, brand_id=brand,
                    account_id=account, entity_id=entity, kwargs=kwargs, reasons=reasons, mode=mode)
        preview = {"tool": spec.tool, "brand_id": brand, "account_id": account, "entity_id": entity,
                   "parent_id": parent, "change": payload, "live": current, "dry_run": self._dry_run()}
        if status == "refused":
            return {"status": "refused", "action_id": action_id, "reasons": reasons, "preview": preview}
        if mode == "auto":
            return await self.execute(action_id)
        if mode == "token":
            return {"status": "pending", "approval": "token", "action_id": action_id,
                    "confirmation_token": token, "preview": preview,
                    "next": "Show the preview to the user; call ads_actions_confirm(action_id, "
                            "confirmation_token) to execute. Nothing has changed yet."}
        if self.notify:
            try:
                await self.notify(self.store.get_action(action_id))
            except Exception as exc:  # a mail failure must not lose the queued action
                logger.warning("ads_notify_failed", action_id=action_id, error=str(exc))
        return {"status": "pending", "approval": "human", "action_id": action_id,
                "approvers": verdict.approvers, "preview": preview,
                "next": "Waiting for a named approver. Poll ads_actions_get(action_id). Nothing has changed yet."}

    async def simulate(self, spec: WriteSpec, caller: Caller, kwargs: dict) -> dict:
        """Dry policy evaluation: what would happen, nothing stored or sent."""
        self.require(caller, READ)
        kwargs = {k: v for k, v in kwargs.items() if v is not None and k not in SECRET_KWARGS}
        account, entity, parent, brand = await self._resolve(spec, kwargs)
        verdict, payload, current, _ = await self._evaluate(
            spec, caller.id, caller.role, kwargs, account, entity, parent, brand)
        blocked = self._blocked(spec.platform, brand)
        reasons = ([blocked] if blocked else []) + verdict.reasons
        return {"would": "refuse" if reasons else verdict.approval, "reasons": reasons,
                "approvers": verdict.approvers, "brand_id": brand, "account_id": account,
                "entity_id": entity, "change": payload, "live": current, "dry_run": self._dry_run()}

    async def confirm(self, action_id: str, token: str, caller: Caller) -> dict:
        self.require(caller, WRITE)
        a = self.store.get_action(action_id)
        if not a or a["mode"] != "token" or a["requester"] != caller.id:
            return {"status": "error", "reason": "No token-mode action of yours with that id."}
        if not token or a["token_hash"] != hash_secret(token):
            return {"status": "error", "reason": "Invalid confirmation token."}
        if not self.store.transition(action_id, "pending", "approved", approver=caller.id,
                                     decided_at=self.now().isoformat()):
            return {"status": "error", "reason": f"Action is {self.store.get_action(action_id)['status']}."}
        return await self.execute(action_id)

    async def decide(self, action_id: str, approver: Caller, approve: bool, note: str = "") -> dict:
        self.require(approver, ADMIN)
        a = self.store.get_action(action_id)
        if not a or a["mode"] != "human":
            return {"status": "error", "reason": "No human-approval action with that id."}
        if approver.id == a["requester"]:
            return {"status": "error", "reason": "The requester cannot approve its own action."}
        allowed = [e.lower() for e in a["verdict"].get("approvers") or []]
        if not approver.email or approver.email.lower() not in allowed:
            return {"status": "error", "reason": "You are not a named approver for this brand."}
        to = "approved" if approve else "rejected"
        if not self.store.transition(action_id, "pending", to, approver=approver.email,
                                     decided_at=self.now().isoformat(),
                                     decision_note=f"key {approver.id}" + (f": {note}" if note else "")):
            return {"status": "error", "reason": f"Action is {self.store.get_action(action_id)['status']}."}
        self._audit(f"write.{to}", approver.email, action_id=action_id, note=note)
        return await self.execute(action_id) if approve else {"status": "rejected", "action_id": action_id}

    async def execute(self, action_id: str) -> dict:
        if not self.store.transition(action_id, "approved", "executing"):
            return {"status": "error", "reason": "Action is not approved or already executing/executed."}
        a = self.store.get_action(action_id)
        spec = self.specs[a["tool"]]
        adapter = self.adapters[spec.platform]

        def fail(reason: str, **extra) -> dict:
            self.store.transition(action_id, "executing", "failed", error=reason,
                                  executed_at=self.now().isoformat(), **extra)
            self._audit("write.failed", a["requester"], action_id=action_id, reason=reason)
            return {"status": "failed", "action_id": action_id, "reason": reason}

        # Re-check on fresh live state: switches, policy (approval may be hours old).
        blocked = self._blocked(spec.platform, a["brand_id"])
        if blocked:
            return fail(blocked)
        verdict, _, _, increase = await self._evaluate(
            spec, a["requester"], a["requester_role"], a["kwargs"], a["account_id"], a["entity_id"],
            a["parent_id"], a["brand_id"], exclude=action_id)
        if not verdict.allowed:
            return fail("Policy no longer allows this: " + "; ".join(verdict.reasons))
        dry = self._dry_run()
        try:
            creds = await adapter.credentials(a["brand_id"], a["account_id"])
            with guard.permit(action_id, dry_run=dry) as p:
                result = await spec.run(**a["kwargs"], **creds)
        except Exception as exc:
            return fail(f"{type(exc).__name__}: {exc}")
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except ValueError:
                pass
        err = adapter.is_error(result)
        if err:
            return fail(err, result_json=result)
        if dry:
            result = {"dry_run": True, "requests": p.captured, "stub_result": result}
        else:
            new_ids = spec.created_id(result)
            for new_id in new_ids if isinstance(new_ids, list) else [new_ids] if new_ids else []:
                self.store.add_owned(new_id, spec.platform, spec.created_type or spec.entity_type,
                                     a["brand_id"], a["account_id"], a["entity_id"] or a["parent_id"], action_id)
        self.store.transition(action_id, "executing", "executed", result_json=result,
                              executed_at=self.now().isoformat(),
                              budget_increase_minor=None if dry else increase)
        self._audit("write.executed", a["requester"], action_id=action_id, dry_run=dry, result=result)
        return {"status": "executed", "action_id": action_id, "dry_run": dry, "result": result}

    def get(self, action_id: str, caller: Caller) -> dict | None:
        a = self.store.get_action(action_id)
        if a and (a["requester"] == caller.id or ADMIN in caller.scopes):
            a.pop("token_hash", None)
            return a
        return None
