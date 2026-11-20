"""Bootstrap CLI for ads v2 keys (D-239): the first admin key cannot come from
an MCP tool (that needs ads:admin), so it is minted on the host.

  uv run python -m seleric_mcp.ads.cli mint --name parveen --role admin --email parveen@tervigon.com
  uv run python -m seleric_mcp.ads.cli list
  uv run python -m seleric_mcp.ads.cli revoke --name parveen
  uv run python -m seleric_mcp.ads.cli pending
  uv run python -m seleric_mcp.ads.cli decide <action_id> --as parveen --approve|--reject

`decide` runs AdsGateway.decide as the named admin key, so every check
applies (named approver email, not the requester, exactly once, policy and
switches re-checked). Host shell access is fully trusted; the control is that
the approver runs it themselves.
"""

from __future__ import annotations

import argparse
import json

from ..config import load_settings
from ..storage.db import Database
from .gateway import Caller
from .store import AdsStore

ROLE_SCOPES = {"viewer": ["ads:read"], "operator": ["ads:read", "ads:write"],
               "admin": ["ads:read", "ads:write", "ads:admin"]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="seleric_mcp.ads.cli")
    ap.add_argument("--env-file", help="extra .env to load (e.g. the server's, for brand_envs creds)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("mint")
    m.add_argument("--name", required=True)
    m.add_argument("--role", required=True, choices=sorted(ROLE_SCOPES))
    m.add_argument("--email")
    sub.add_parser("list")
    r = sub.add_parser("revoke")
    r.add_argument("--name", required=True)
    sub.add_parser("pending")
    d = sub.add_parser("decide")
    d.add_argument("action_id")
    d.add_argument("--as", dest="approver", required=True, help="name of your admin key")
    g = d.add_mutually_exclusive_group(required=True)
    g.add_argument("--approve", action="store_true")
    g.add_argument("--reject", action="store_true")
    d.add_argument("--note", default="")
    a = ap.parse_args(argv)
    if a.env_file:
        from dotenv import load_dotenv

        load_dotenv(a.env_file, override=False)
    settings = load_settings()
    db = Database(settings.db_path)
    store = AdsStore(db)
    if a.cmd == "pending":
        store.expire_pending()
        rows = [{k: r[k] for k in ("action_id", "tool", "brand_id", "account_id", "entity_id", "requester",
                                   "payload", "expires_at")} for r in store.list_actions("pending", None, 50)]
        print(json.dumps(rows, indent=2, default=str))
        return 0
    if a.cmd == "decide":
        import asyncio

        from ..observability.audit import AuditLog
        from .service import AdsService

        key = next((k for k in store.list_keys() if k["name"] == a.approver and not k["revoked_at"]), None)
        if key is None:
            ap.error(f"no active key named {a.approver!r}")
        caller = Caller(key["name"], key["role"], frozenset(x for x in key["scopes"].split(",") if x),
                        key.get("email"))  # same identity BearerTokenMiddleware gives this key
        ads = AdsService(settings, db, AuditLog(db))
        out = asyncio.run(ads.gateway.decide(a.action_id, caller, bool(a.approve), a.note))
        print(json.dumps(out, indent=2, default=str))
        return 0 if out.get("status") in ("executed", "rejected") else 1
    if a.cmd == "mint":
        if any(k["name"] == a.name and not k["revoked_at"] for k in store.list_keys()):
            ap.error(f"an active key named {a.name!r} exists")
        print(store.mint_key(a.name, a.role, ROLE_SCOPES[a.role], a.email))  # shown once
    elif a.cmd == "list":
        print(json.dumps(store.list_keys(), indent=2, default=str))
    else:
        return 0 if store.revoke_key(a.name) else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
