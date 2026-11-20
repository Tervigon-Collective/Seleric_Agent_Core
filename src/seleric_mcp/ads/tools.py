"""MCP registration for ads v2 (D-239).

  ads_meta_*      vendored pipeboard Meta tools (+ duplicate, report)
  ads_actions_*   the caller's write actions: get / list / confirm (token mode)
  ads_approvals_* named approvers decide human-mode actions (ads:admin)
  ads_policy_*    get / set / history / rollback / simulate / export (set+rollback: ads:admin)
  ads_admin_*     switches, agent keys, OAuth client roles (ads:admin)

Every tool carries MCP annotations (readOnlyHint / destructiveHint) so agent
hosts (Rakazo Auto Review, Claude) classify reads and writes correctly.
"""

from __future__ import annotations

import inspect
import json
from typing import Any, Optional

import yaml
from mcp.types import ToolAnnotations

from .gateway import ADMIN, READ, WRITE
from .google import tools as google_tools
from .meta import tools as meta_tools
from .meta.vendor import TOOLS as VENDOR_TOOLS
from .policy import Action, Context, effective_rules, evaluate

READ_ANN = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)
CREATE_ANN = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
CHANGE_ANN = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)
LOCAL_READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
LOCAL_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)

WRITE_NOTE = ("\n\nGoverned by the Seleric ads policy (brand x caller role). Returns status "
              "'refused' (with reasons), 'pending' (approval: token -> call ads_actions_confirm; "
              "human -> a named approver decides, poll ads_actions_get) or 'executed'. "
              "Nothing changes on Meta until it is approved. Tip: ads_policy_simulate first.")
READ_NOTE = ("\n\nSeleric: read-only. Credentials come from core.brand_envs: the account's brand "
             "when account_id is given, else `brand_id` (default the default brand).")


def _register(mcp, name: str, fn, sig: inspect.Signature, doc: str, ann: ToolAnnotations) -> None:
    fn.__signature__ = sig
    fn.__name__ = name
    fn.__doc__ = doc
    mcp.tool(name=name, description=doc, annotations=ann)(fn)


def _meta_read(mcp, ads, name: str, fn, scope: str = READ) -> None:
    sig = meta_tools.vendored_signature(name, fn)
    needs_token = "access_token" in inspect.signature(fn).parameters
    has_brand = "brand_id" in sig.parameters
    params = list(sig.parameters.values())
    if needs_token and not has_brand:
        params.append(inspect.Parameter("brand_id", inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                        default=None, annotation=Optional[str]))

    async def tool(**kw):
        ads.gateway.require(ads.caller(), scope)
        if not needs_token:
            return await fn(**kw) if inspect.iscoroutinefunction(fn) else fn(**kw)
        token = await ads.meta.read_token(kw)
        if not has_brand:
            kw.pop("brand_id", None)
        result = await fn(**kw, access_token=token)
        if name == "get_ad_accounts":  # only the brands' own accounts, never every account the token sees
            known = await ads.envs.accounts("meta")
            data = meta_tools._loads(result)
            if isinstance(data, dict) and isinstance(data.get("data"), list):
                data["data"] = [a for a in data["data"] if a.get("id") in known]
                return json.dumps(data, indent=2)
        return result

    _register(mcp, f"ads_meta_{name}", tool, sig.replace(parameters=params),
              "[Meta Ads] " + (inspect.getdoc(fn) or name) + READ_NOTE, READ_ANN)


def _meta_write(mcp, ads, spec) -> None:
    key = spec.tool.removeprefix("ads_meta_")
    fn = VENDOR_TOOLS.get(key) or spec.run
    # The gateway returns an action dict, not the vendored string.
    sig = meta_tools.vendored_signature(key, fn).replace(return_annotation=dict)

    async def tool(**kw):
        from .meta.extra import prepare

        kw, why = prepare(key, kw, ads.store.is_owned)
        if why:
            return {"status": "refused", "tool": spec.tool, "reasons": why}
        return await ads.gateway.write(spec, ads.caller(), kw)

    ann = CREATE_ANN if spec.op in ("create", "upload", "duplicate") else CHANGE_ANN
    _register(mcp, spec.tool, tool, sig, "[Meta Ads] " + (inspect.getdoc(fn) or key) + WRITE_NOTE, ann)


def validate_policy(doc: Any) -> list[str]:
    """Structural check + a dry evaluation per brand x role, so a bad document
    is refused before it becomes the live version."""
    if not isinstance(doc, dict) or not isinstance(doc.get("defaults"), dict):
        return ["policy must be a mapping with a 'defaults' section"]
    if not isinstance(doc.get("brands") or {}, dict):
        return ["'brands' must be a mapping of brand id -> overrides"]
    errors = []
    roles = set((doc["defaults"].get("roles") or {})) | {"viewer", "operator", "admin"}
    from datetime import UTC, datetime
    for brand in list((doc.get("brands") or {})) + [None]:
        for role in roles:
            try:
                r = effective_rules(doc, brand, role)
                mode = (r.get("approval") or {}).get("default", "human")
                if mode not in ("auto", "token", "human"):
                    errors.append(f"brand {brand} role {role}: approval.default {mode!r} invalid")
                evaluate(doc, Action("meta", "create", "campaign", brand, payload={"name": "x", "daily_budget": 1}),
                         Context(role, None, 0, None, 0, datetime.now(UTC)))
            except Exception as exc:  # any type error in the doc
                errors.append(f"brand {brand} role {role}: {type(exc).__name__}: {exc}")
    return errors


def register_ads_tools(mcp, ads, settings) -> None:
    gw, store = ads.gateway, ads.store

    # ---- Meta: every vendored tool ----
    write_keys = set(meta_tools.WRITES)
    for name, fn in sorted(VENDOR_TOOLS.items()):
        if name in meta_tools.SKIPPED or name in write_keys:
            continue
        _meta_read(mcp, ads, name, fn)
    for spec in gw.specs.values():
        if spec.platform == "meta":
            _meta_write(mcp, ads, spec)
    for name, fn in meta_tools.READ_EXTRAS.items():
        _meta_read(mcp, ads, name, fn)
    from .meta import extra as meta_extra

    for name, fn in meta_extra.READS.items():
        _meta_read(mcp, ads, name, fn, ADMIN if name in meta_extra.ADMIN_READS else READ)

    @mcp.tool(annotations=CHANGE_ANN, description=(
        "[Meta Ads] Update many campaigns / ad sets / ads in one call. object_type: campaign | adset | ad; "
        "updates: list of the same arguments as ads_meta_update_<object_type> (each must include its id). "
        "Each item becomes its own governed action (policy + approval per entity); results are in order."
        + WRITE_NOTE))
    async def ads_meta_bulk_update(object_type: str, updates: list[dict]) -> dict:
        spec = gw.specs.get(f"ads_meta_update_{object_type}")
        if spec is None or object_type not in ("campaign", "adset", "ad"):
            return {"status": "error", "error": "object_type must be campaign, adset or ad"}
        if not 1 <= len(updates) <= 50:
            return {"status": "error", "error": "1 to 50 updates per call"}
        c = ads.caller()
        return {"results": [await gw.write(spec, c, dict(u)) for u in updates]}

    @mcp.tool(annotations=CREATE_ANN, description=(
        "[Meta Ads] Create many ads in one call: a list of ads_meta_create_ad arguments. "
        "Each item becomes its own governed action; results are in order." + WRITE_NOTE))
    async def ads_meta_bulk_create_ads(ads_list: list[dict]) -> dict:
        if not 1 <= len(ads_list) <= 50:
            return {"status": "error", "error": "1 to 50 ads per call"}
        c = ads.caller()
        spec = gw.specs["ads_meta_create_ad"]
        return {"results": [await gw.write(spec, c, dict(a)) for a in ads_list]}

    # ---- Google Ads (v25) ----
    for name, fn in google_tools.read_tools(ads.google).items():
        async def gread(_fn=fn, **kw):
            ads.gateway.require(ads.caller(), READ)
            return await _fn(**kw)
        _register(mcp, f"ads_google_{name}", gread, inspect.signature(fn),
                  "[Google Ads] " + (inspect.getdoc(fn) or name) + "\n\nSeleric: read-only; credentials from "
                  "core.brand_envs (customer_id must be a brand account).", READ_ANN)
    for spec in gw.specs.values():
        if spec.platform == "google":
            sig = inspect.signature(spec.run)
            sig = sig.replace(parameters=[p for p in sig.parameters.values() if p.name != "google_config"],
                              return_annotation=dict)

            async def gwrite(_spec=spec, **kw):
                return await gw.write(_spec, ads.caller(), kw)
            ann = CREATE_ANN if spec.op in ("create", "upload") else CHANGE_ANN
            _register(mcp, spec.tool, gwrite, sig, "[Google Ads] " + (inspect.getdoc(spec.run) or spec.tool)
                      + WRITE_NOTE.replace("on Meta", "on Google Ads"), ann)

    # ---- actions / approvals ----
    @mcp.tool(annotations=LOCAL_READ)
    async def ads_actions_get(action_id: str) -> dict:
        """Status, verdict, approver and platform result of one ads write action
        (yours, or any if you hold ads:admin)."""
        c = ads.caller()
        gw.require(c, READ)
        return gw.get(action_id, c) or {"error": "No such action visible to you."}

    @mcp.tool(annotations=LOCAL_READ)
    async def ads_actions_list(status: Optional[str] = None, brand_id: Optional[str] = None,
                               limit: int = 50) -> list[dict]:
        """List ads write actions, newest first. status: refused | pending | approved |
        rejected | executing | executed | failed | expired. Non-admins see their own."""
        c = ads.caller()
        gw.require(c, READ)
        store.expire_pending()
        rows = store.list_actions(status, brand_id, min(limit, 200))
        rows = [r for r in rows if ADMIN in c.scopes or r["requester"] == c.id]
        for r in rows:
            r.pop("token_hash", None)
        return rows

    @mcp.tool(annotations=CHANGE_ANN)
    async def ads_actions_confirm(action_id: str, confirmation_token: str) -> dict:
        """Execute a token-mode action you requested, after the user approved its
        preview. Single use; only the requester can confirm."""
        return await gw.confirm(action_id, confirmation_token, ads.caller())

    @mcp.tool(annotations=CHANGE_ANN)
    async def ads_approvals_decide(action_id: str, approve: bool, note: str = "") -> dict:
        """Approve (executes immediately, once) or reject a human-mode action.
        Needs ads:admin, a key whose email is in the brand's approvers, and you
        must not be the requester."""
        return await gw.decide(action_id, ads.caller(), approve, note)

    # ---- policy ----
    @mcp.tool(annotations=LOCAL_READ)
    async def ads_policy_get(brand_id: Optional[str] = None, role: str = "operator") -> dict:
        """Live policy document (version, author) and the effective rules for
        brand x role."""
        gw.require(ads.caller(), READ)
        doc = gw.policy()
        cur = store.current_policy()
        return {"version": cur["version"], "author": cur["author"], "created_at": cur["created_at"],
                "effective": effective_rules(doc, brand_id, role), "document": doc}

    @mcp.tool(annotations=LOCAL_WRITE)
    async def ads_policy_set(policy: str, note: str = "") -> dict:
        """Replace the live policy with a full YAML/JSON document (ads:admin). The
        old version is kept; see ads_policy_history / ads_policy_rollback."""
        c = ads.caller()
        gw.require(c, ADMIN)
        try:
            doc = yaml.safe_load(policy)
        except yaml.YAMLError as exc:
            return {"status": "error", "errors": [f"not YAML/JSON: {exc}"]}
        errors = validate_policy(doc)
        if errors:
            return {"status": "error", "errors": errors}
        gw.policy()  # make sure the seed exists as version 1
        v = store.save_policy(doc, c.email or c.id, note)
        gw.audit.write("ads.policy.set", c.email or c.id, {"version": v, "note": note})
        return {"status": "ok", "version": v}

    @mcp.tool(annotations=LOCAL_READ)
    async def ads_policy_history(limit: int = 20) -> list[dict]:
        """Policy versions, newest first (version, author, note, time)."""
        gw.require(ads.caller(), READ)
        gw.policy()
        return store.policy_history(min(limit, 200))

    @mcp.tool(annotations=LOCAL_WRITE)
    async def ads_policy_rollback(version: int, note: str = "") -> dict:
        """Make an older policy version live again (saved as a new version; ads:admin)."""
        c = ads.caller()
        gw.require(c, ADMIN)
        doc = store.policy_version(version)
        if doc is None:
            return {"status": "error", "errors": [f"no version {version}"]}
        v = store.save_policy(doc, c.email or c.id, note or f"rollback to v{version}")
        gw.audit.write("ads.policy.rollback", c.email or c.id, {"version": v, "from": version})
        return {"status": "ok", "version": v}

    @mcp.tool(annotations=LOCAL_READ)
    async def ads_policy_export() -> str:
        """Live policy as YAML, for a PR to ads/policy_seed.yaml."""
        gw.require(ads.caller(), READ)
        return yaml.safe_dump(gw.policy(), sort_keys=False)

    @mcp.tool(annotations=READ_ANN)
    async def ads_policy_simulate(tool: str, arguments: dict) -> dict:
        """Would this write be refused, need a token, need a human, or run
        automatically? Evaluates the live policy on live state; stores and sends
        nothing. tool = an ads_* write tool name, arguments = its arguments."""
        c = ads.caller()
        spec = next((s for s in gw.specs.values() if s.tool == tool), None)
        if spec is None:
            return {"error": f"{tool} is not an ads write tool."}
        return await gw.simulate(spec, c, arguments)

    # ---- admin: switches, keys, OAuth roles ----
    @mcp.tool(annotations=LOCAL_READ)
    async def ads_admin_switches_get() -> dict:
        """Kill switch, dry-run and per-platform/brand freezes (env + DB)."""
        gw.require(ads.caller(), READ)
        return {"env_kill (WRITE_ENABLED=false)": gw.kill_env, "env_dry_run": gw.dry_run_env,
                "db": store.switches()}

    @mcp.tool(annotations=LOCAL_WRITE)
    async def ads_admin_switches_set(key: str, on: bool) -> dict:
        """Set a switch (ads:admin): 'kill' (no ads writes at all), 'dry_run' (writes
        stop before the platform), 'freeze:<meta|google>:<brand_id>'."""
        c = ads.caller()
        gw.require(c, ADMIN)
        parts = key.split(":")
        if not (key in ("kill", "dry_run") or (len(parts) == 3 and parts[0] == "freeze"
                                               and parts[1] in ("meta", "google") and parts[2])):
            return {"status": "error", "error": "key must be kill, dry_run or freeze:<meta|google>:<brand>"}
        store.set_switch(key, on, c.email or c.id)
        gw.audit.write("ads.switch", c.email or c.id, {"key": key, "on": on})
        return {"status": "ok", "switches": store.switches()}

    @mcp.tool(annotations=LOCAL_READ)
    async def ads_admin_keys_list() -> list[dict]:
        """Per-agent / per-person API keys (no secrets) (ads:admin)."""
        gw.require(ads.caller(), ADMIN)
        return store.list_keys()

    @mcp.tool(annotations=LOCAL_WRITE)
    async def ads_admin_keys_mint(name: str, role: str, email: Optional[str] = None) -> dict:
        """Create an API key (ads:admin). role: viewer | operator | admin; email is
        required for people who approve. The secret is shown once."""
        c = ads.caller()
        gw.require(c, ADMIN)
        scopes = {"viewer": [READ], "operator": [READ, WRITE], "admin": [READ, WRITE, ADMIN]}.get(role)
        if scopes is None:
            return {"status": "error", "error": "role must be viewer, operator or admin"}
        if any(k["name"] == name and not k["revoked_at"] for k in store.list_keys()):
            return {"status": "error", "error": f"an active key named {name!r} exists"}
        secret = store.mint_key(name, role, scopes, email)
        gw.audit.write("ads.key.mint", c.email or c.id, {"name": name, "role": role, "email": email})
        return {"status": "ok", "name": name, "role": role, "secret": secret}

    @mcp.tool(annotations=LOCAL_WRITE)
    async def ads_admin_keys_revoke(name: str) -> dict:
        """Revoke an API key by name (ads:admin)."""
        c = ads.caller()
        gw.require(c, ADMIN)
        ok = store.revoke_key(name)
        gw.audit.write("ads.key.revoke", c.email or c.id, {"name": name, "ok": ok})
        return {"status": "ok" if ok else "error"}

    @mcp.tool(annotations=LOCAL_WRITE)
    async def ads_admin_oauth_role_set(client: str, role: str) -> dict:
        """Give an OAuth client (its id, as in caller 'oauth:<client>') an ads role
        (ads:admin). Unmapped OAuth clients are viewers."""
        c = ads.caller()
        gw.require(c, ADMIN)
        if role not in ("viewer", "operator", "admin"):
            return {"status": "error", "error": "role must be viewer, operator or admin"}
        store.set_oauth_role(client, role)
        gw.audit.write("ads.oauth_role", c.email or c.id, {"client": client, "role": role})
        return {"status": "ok"}
