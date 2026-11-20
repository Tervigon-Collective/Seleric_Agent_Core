"""Caller identity (D-239): per-agent keys carry ads scopes; the shared service
token and unmapped OAuth clients are ads read-only."""

from types import SimpleNamespace

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from seleric_mcp.ads.store import AdsStore
from seleric_mcp.gateway.auth import BearerTokenMiddleware
from seleric_mcp.gateway.oauth import mint_access_token
from seleric_mcp.storage.db import Database


async def echo(request):
    s = request.scope["state"]
    return JSONResponse({"scopes": sorted(s["seleric_scopes"]), "caller": s["seleric_caller"]})


def make(tmp_path):
    store = AdsStore(Database(tmp_path / "t.db"))
    settings = SimpleNamespace(
        caller_scopes=frozenset({"metrics:read", "ads:read", "ads:write", "ads:admin"}),
        mcp_oauth_enabled=True, mcp_public_base_url="https://mcp.test",
        mcp_oauth_signing_key="k" * 32)
    app = Starlette(routes=[Route("/mcp", echo, methods=["GET"])])
    mw = BearerTokenMiddleware(app, "service-secret", settings=settings,
                               key_lookup=store.lookup_key, oauth_role=store.oauth_role)
    return TestClient(mw), store, settings


def get(client, bearer):
    return client.get("/mcp", headers={"Authorization": f"Bearer {bearer}"})


def test_service_token_is_ads_read_only(tmp_path):
    client, *_ = make(tmp_path)
    body = get(client, "service-secret").json()
    assert body["caller"]["id"] == "service" and "ads:write" not in body["scopes"]
    assert "ads:read" in body["scopes"] and "metrics:read" in body["scopes"]


def test_agent_key(tmp_path):
    client, store, _ = make(tmp_path)
    secret = store.mint_key("rakazo", "operator", ["ads:read", "ads:write"])
    body = get(client, secret).json()
    assert body["caller"] == {"id": "rakazo", "kind": "api_key", "role": "operator", "email": None}
    assert "ads:write" in body["scopes"] and "ads:admin" not in body["scopes"]
    store.revoke_key("rakazo")
    assert get(client, secret).status_code == 401


def test_oauth_viewer_until_mapped(tmp_path):
    client, store, settings = make(tmp_path)
    tok = mint_access_token(settings, sub="client-abc")
    body = get(client, tok).json()
    assert body["caller"]["id"] == "oauth:client-abc" and body["caller"]["role"] == "viewer"
    assert "ads:write" not in body["scopes"]
    store.set_oauth_role("client-abc", "operator")
    assert "ads:write" in get(client, tok).json()["scopes"]


def test_unknown_bearer_401(tmp_path):
    client, *_ = make(tmp_path)
    assert get(client, "nope").status_code == 401


def test_cli_mint_list_revoke(tmp_path, monkeypatch, capsys):
    import dataclasses

    from seleric_mcp.ads import cli
    from seleric_mcp.config import load_settings

    s = dataclasses.replace(load_settings(), db_path=tmp_path / "c.db")
    monkeypatch.setattr(cli, "load_settings", lambda: s)
    assert cli.main(["mint", "--name", "p", "--role", "admin", "--email", "p@x.com"]) == 0
    secret = capsys.readouterr().out.strip()
    assert secret.startswith("sk_ads_")
    from seleric_mcp.ads.store import AdsStore
    from seleric_mcp.storage.db import Database
    row = AdsStore(Database(s.db_path)).lookup_key(secret)
    assert row["role"] == "admin" and "ads:admin" in row["scopes"] and row["email"] == "p@x.com"
    assert cli.main(["revoke", "--name", "p"]) == 0
    assert AdsStore(Database(s.db_path)).lookup_key(secret) is None


def test_cli_decide_runs_gateway_checks(tmp_path, monkeypatch, capsys):
    import dataclasses

    from seleric_mcp.ads import cli
    from seleric_mcp.ads.store import AdsStore
    from seleric_mcp.config import load_settings
    from seleric_mcp.storage.db import Database

    s = dataclasses.replace(load_settings(), db_path=tmp_path / "d.db")
    monkeypatch.setattr(cli, "load_settings", lambda: s)
    cli.main(["mint", "--name", "boss", "--role", "admin", "--email", "x@y.com"])
    cli.main(["mint", "--name", "agent", "--role", "operator"])
    capsys.readouterr()
    store = AdsStore(Database(s.db_path))
    aid = store.create_action(tool="ads_meta_create_campaign", platform="meta", op="create",
                        brand_id="20", account_id="act_1", entity_id=None, requester="agent",
                        requester_role="operator", payload={}, verdict={"approvers": ["p@tervigon.com"]},
                        mode="human", status="pending", kwargs={})
    import pytest

    with pytest.raises(PermissionError):  # an operator key cannot approve
        cli.main(["decide", aid, "--as", "agent", "--approve"])
    assert cli.main(["decide", aid, "--as", "boss", "--approve"]) == 1  # not a named approver
    assert "approver" in capsys.readouterr().out
    assert store.get_action(aid)["status"] == "pending"
    assert cli.main(["decide", aid, "--as", "boss", "--reject"]) == 1  # reject is also approver-only


def test_d238_owned_entities_carry_over(tmp_path):
    import sqlite3

    from seleric_mcp.storage.db import Database

    path = tmp_path / "old.db"
    c = sqlite3.connect(path)
    c.execute("""CREATE TABLE meta_owned_entities (entity_id TEXT PRIMARY KEY, entity_type TEXT, brand_id TEXT,
                 account_id TEXT, parent_id TEXT, created_at TEXT)""")
    c.execute("INSERT INTO meta_owned_entities VALUES ('111','campaign','20','act_1',NULL,'2026-11-18T00:00:00')")
    c.commit(); c.close()
    for _ in range(2):  # idempotent across restarts
        db = Database(path)
    rows = [dict(r) for r in db.fetchall("select * from ads_owned_entities")]
    assert rows == [{"entity_id": "111", "platform": "meta", "entity_type": "campaign", "brand_id": "20",
                     "account_id": "act_1", "parent_id": None, "action_id": "d238-import",
                     "created_at": "2026-11-18T00:00:00"}]
