"""Bootstrap CLI for ads v2 keys (D-239): the first admin key cannot come from
an MCP tool (that needs ads:admin), so it is minted on the host.

  uv run python -m seleric_mcp.ads.cli mint --name parveen --role admin --email parveen@tervigon.com
  uv run python -m seleric_mcp.ads.cli list
  uv run python -m seleric_mcp.ads.cli revoke --name parveen
"""

from __future__ import annotations

import argparse
import json

from ..config import load_settings
from ..storage.db import Database
from .store import AdsStore

ROLE_SCOPES = {"viewer": ["ads:read"], "operator": ["ads:read", "ads:write"],
               "admin": ["ads:read", "ads:write", "ads:admin"]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="seleric_mcp.ads.cli")
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("mint")
    m.add_argument("--name", required=True)
    m.add_argument("--role", required=True, choices=sorted(ROLE_SCOPES))
    m.add_argument("--email")
    sub.add_parser("list")
    r = sub.add_parser("revoke")
    r.add_argument("--name", required=True)
    a = ap.parse_args(argv)
    store = AdsStore(Database(load_settings().db_path))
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
