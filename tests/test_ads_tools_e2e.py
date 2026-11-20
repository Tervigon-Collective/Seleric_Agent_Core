"""Ads v2 end to end through the registered MCP tools: tool -> policy ->
pending -> named approver -> vendored pipeboard function inside the write
guard -> Graph (mock transport). Proves no Graph write happens before approval,
writes happen exactly once, and reads stay on the brand's own token."""

import dataclasses
import json

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from seleric_mcp.ads.gateway import Caller
from seleric_mcp.ads.meta.vendor import api as meta_api
from seleric_mcp.ads.service import AdsService
from seleric_mcp.ads.tools import register_ads_tools

ACCOUNT = "act_1685189008684458"
OPERATOR = Caller("key:agent", "operator", frozenset({"ads:read", "ads:write"}))
APPROVER = Caller("key:parveen", "admin", frozenset({"ads:read", "ads:write", "ads:admin"}), "parveen@tervigon.com")
OTHER_ADMIN = Caller("key:other", "admin", frozenset({"ads:read", "ads:write", "ads:admin"}), "x@tervigon.com")
CAMPAIGN = dict(account_id=ACCOUNT, name="SEL-TEST-1", objective="OUTCOME_TRAFFIC", status="PAUSED",
                daily_budget=50000, special_ad_categories=[])


class Graph:
    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []
        self.next_id = 120

    def handler(self, req: httpx.Request) -> httpx.Response:
        params = dict(req.url.params)
        if req.method != "GET" and req.content:
            params.update(dict(httpx.QueryParams(req.content.decode())))
        path = req.url.path.split("/", 2)[2]  # drop /v24.0/
        self.calls.append((req.method, path, params))
        if req.method == "POST" and path.endswith("/campaigns"):
            self.next_id += 1
            return httpx.Response(200, json={"id": str(self.next_id)})
        if req.method in ("POST", "DELETE"):
            self.next_id += 1
            return httpx.Response(200, json={"id": str(self.next_id), "success": True})
        if params.get("fields") == "business":
            return httpx.Response(200, json={"business": {"id": "B2" if "OTHER" in path else "B1"}})
        if path.endswith("/promote_pages"):
            return httpx.Response(200, json={"data": [{"id": "PAGE1"}]})
        if params.get("fields") == "access_token":
            return httpx.Response(200, json={"access_token": "PAGETOK"})
        if params.get("fields") == "product_catalog":
            return httpx.Response(200, json={"product_catalog": {"id": "CAT1"}})
        if path.endswith("/adspixels"):
            return httpx.Response(200, json={"data": [{"id": "PX1"}]})
        if path == "me/adaccounts":
            return httpx.Response(200, json={"data": [{"id": ACCOUNT, "name": "TH"}, {"id": "act_999", "name": "x"}]})
        if params.get("fields") == "account_id":
            return httpx.Response(200, json={"id": path, "account_id": ACCOUNT.removeprefix("act_")})
        if path.endswith("/campaigns"):
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, json={"id": path, "status": "PAUSED", "daily_budget": "50000"})

    def writes(self):
        return [c for c in self.calls if c[0] != "GET"]


@pytest.fixture()
def env(settings, db, audit, monkeypatch):
    graph = Graph()
    real = httpx.AsyncClient
    monkeypatch.setattr(meta_api.httpx, "AsyncClient",
                        lambda *a, **k: real(transport=httpx.MockTransport(graph.handler)))
    s = dataclasses.replace(settings, ads_tools_enabled=True, write_enabled=True)
    rows = [{"brand_id": 20, "company_id": 1, "account_id": ACCOUNT.removeprefix("act_"),
             "access_token": "TOK20", "refresh_token": None, "extra_data": None}]
    ads = AdsService(s, db, audit, brand_loader=lambda platform: [dict(r) for r in rows] if platform == "meta" else [])
    mcp = FastMCP("t")
    register_ads_tools(mcp, ads, s)
    who = {"c": OPERATOR}
    monkeypatch.setattr(ads, "caller", lambda: who["c"])

    async def call(_tool, _caller=OPERATOR, **args):
        who["c"] = _caller
        out = await mcp._tool_manager.call_tool(_tool, args)
        if isinstance(out, str) and out[:1] in "[{":
            return json.loads(out)
        return out

    return call, graph, ads


async def test_create_needs_human_then_runs_once(env):
    call, graph, ads = env
    sim = await call("ads_policy_simulate", tool="ads_meta_create_campaign", arguments=CAMPAIGN)
    assert sim["would"] == "human" and sim["approvers"] == ["parveen@tervigon.com"], sim

    r = await call("ads_meta_create_campaign", **CAMPAIGN)
    assert r["status"] == "pending" and r["approval"] == "human"
    assert graph.writes() == []  # nothing sent before approval

    bad = await call("ads_approvals_decide", OTHER_ADMIN, action_id=r["action_id"], approve=True)
    assert bad["status"] == "error"  # not a named approver for brand 20

    done = await call("ads_approvals_decide", APPROVER, action_id=r["action_id"], approve=True)
    assert done["status"] == "executed", done
    [(method, path, params)] = graph.writes()
    assert path == f"{ACCOUNT}/campaigns" and params["name"] == "SEL-TEST-1" and params["status"] == "PAUSED"
    assert params["access_token"] == "TOK20"

    again = await call("ads_approvals_decide", APPROVER, action_id=r["action_id"], approve=True)
    assert again["status"] == "error" and len(graph.writes()) == 1  # exactly once
    assert ads.store.is_owned("121")
    got = await call("ads_actions_get", action_id=r["action_id"])
    assert got["status"] == "executed" and "token_hash" not in got


async def test_policy_refusals_send_nothing(env):
    call, graph, _ = env
    r = await call("ads_meta_create_campaign", **{**CAMPAIGN, "name": "Test 1"})
    assert r["status"] == "refused" and any("SEL-" in x for x in r["reasons"])
    r = await call("ads_meta_create_campaign", **{**CAMPAIGN, "daily_budget": 200000})
    assert r["status"] == "refused" and any("cap" in x for x in r["reasons"])
    r = await call("ads_meta_create_campaign", **{**CAMPAIGN, "status": "ACTIVE"})
    assert r["status"] == "refused"
    r = await call("ads_meta_update_campaign", campaign_id="555", status="PAUSED")  # not Seleric-created
    assert r["status"] == "refused" and any("created_only" in x for x in r["reasons"])
    assert graph.writes() == []


async def test_viewer_cannot_write_and_dry_run_sends_nothing(env):
    call, graph, _ = env
    viewer = Caller("oauth:chatgpt", "viewer", frozenset({"ads:read"}))
    with pytest.raises(Exception):
        await call("ads_meta_create_campaign", viewer, **CAMPAIGN)
    assert (await call("ads_admin_switches_set", APPROVER, key="dry_run", on=True))["status"] == "ok"
    r = await call("ads_meta_create_campaign", **CAMPAIGN)
    done = await call("ads_approvals_decide", APPROVER, action_id=r["action_id"], approve=True)
    assert done["status"] == "executed" and graph.writes() == []
    assert (await call("ads_admin_switches_set", APPROVER, key="kill", on=True))["status"] == "ok"
    r = await call("ads_meta_create_campaign", **CAMPAIGN)
    assert r["status"] == "refused"


async def test_reads_use_brand_token_and_only_brand_accounts(env):
    call, graph, _ = env
    accts = await call("ads_meta_get_ad_accounts")
    assert [a["id"] for a in accts["data"]] == [ACCOUNT]
    await call("ads_meta_get_campaigns", account_id=ACCOUNT)
    assert graph.calls[-1][2]["access_token"] == "TOK20"
    with pytest.raises(Exception):
        await call("ads_meta_get_campaigns", account_id="act_999")


async def test_policy_set_validates_and_versions(env):
    call, _, _ = env
    assert (await call("ads_policy_set", APPROVER, policy="- not a mapping"))["status"] == "error"
    with pytest.raises(Exception):
        await call("ads_policy_set", OPERATOR, policy="defaults: {}")
    doc = await call("ads_policy_export")
    v = await call("ads_policy_set", APPROVER, policy=doc.replace("max_raise_pct: 10", "max_raise_pct: 5"))
    assert v == {"status": "ok", "version": 2}
    assert (await call("ads_policy_get", brand_id="20"))["effective"]["budget"]["max_raise_pct"] == 5
    assert (await call("ads_policy_rollback", APPROVER, version=1))["version"] == 3


async def test_vendored_writes_cannot_reach_graph_without_a_permit(monkeypatch):
    """Every vendored write function, called directly (no gateway, no permit),
    must send zero mutating requests; a GET with ?method=POST counts as a write."""
    import inspect

    from seleric_mcp.ads.guard import WriteBlocked, check
    from seleric_mcp.ads.meta import tools as meta_tools
    from seleric_mcp.ads.meta.vendor import TOOLS

    with pytest.raises(WriteBlocked):
        check("GET", "https://graph.facebook.com/v24.0/123", {"method": "post"})

    graph = Graph()
    real = httpx.AsyncClient
    monkeypatch.setattr(meta_api.httpx, "AsyncClient",
                        lambda *a, **k: real(transport=httpx.MockTransport(graph.handler)))
    samples = {"account_id": ACCOUNT, "campaign_id": "1", "adset_id": "2", "ad_id": "3", "creative_id": "4",
               "name": "SEL-x", "objective": "OUTCOME_TRAFFIC", "status": "PAUSED", "image_url":
               "https://cdn.shopify.com/a.jpg", "image_hash": "h", "page_id": "5", "budget_value": 1,
               "budget_value_type": "ABSOLUTE", "time_start": 1, "time_end": 2, "creative": {"creative_id": "4"},
               "targeting": {"geo_locations": {"countries": ["IN"]}}, "optimization_goal": "LINK_CLICKS",
               "billing_event": "IMPRESSIONS", "daily_budget": 100, "link_url": "https://tiltingheads.com/",
               "message": "m", "headline": "h", "special_ad_categories": [],
               "object_type": "campaign", "object_id": "1", "video_url": "https://cdn.shopify.com/v.mp4",
               "subtype": "CUSTOM", "origin_audience_id": "AUD1", "audience_id": "AUD1", "schema": "EMAIL",
               "values": ["a@b.c"], "pixel_id": "PX1", "rule": {"url": {"i_contains": "x"}},
               "evaluation_spec": {}, "execution_spec": {}, "rule_id": "R1", "catalog_id": "CAT1",
               "retailer_id": "S1", "title": "t", "price": "1.00", "currency": "INR", "url": "https://tiltingheads.com/",
               "product_id": "P1", "questions": [{"type": "EMAIL"}], "privacy_policy_url": "https://tiltingheads.com/pp",
               "follow_up_action_url": "https://tiltingheads.com/", "image_url": "https://cdn.shopify.com/a.png",
               "file": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="}
    OPTIONAL_USED = {"name", "status", "image_hash", "file", "page_id", "link_url", "message"}
    from seleric_mcp.ads.meta import extra

    fns = {n: TOOLS[n] for n in meta_tools.WRITES} | {"duplicate": meta_tools.duplicate,
                                                        "upload_ad_video": meta_tools.upload_ad_video}
    fns |= {n: v[0] for n, v in extra._SPECS.items()}
    for name, fn in fns.items():
        kw = {p: samples[p] for p, v in inspect.signature(fn).parameters.items()
              if p in samples and (v.default is inspect.Parameter.empty or p in OPTIONAL_USED)}
        try:
            await fn(**kw, access_token="TOK")
        except WriteBlocked:
            pass
        assert graph.writes() == [], (name, graph.writes())
        assert not [c for c in graph.calls if str(c[2].get("method", "GET")).upper() != "GET"], name


async def test_tool_results_survive_fastmcp_output_conversion(env, settings, db, audit):
    """The wire path (FastMCP.call_tool converts and validates results) must accept
    every result shape: write dict, read string, Google dict."""
    from mcp.server.fastmcp import FastMCP as F

    call, graph, ads = env
    mcp = F("wire")
    register_ads_tools(mcp, ads, dataclasses.replace(settings, ads_tools_enabled=True, write_enabled=True))
    out = await mcp.call_tool("ads_meta_create_campaign", {**CAMPAIGN, "name": "bad"})
    assert "refused" in out[0][0].text if isinstance(out, tuple) else "refused" in out[0].text
    out = await mcp.call_tool("ads_meta_get_campaigns", {"account_id": ACCOUNT})
    assert out
    out = await mcp.call_tool("ads_actions_list", {})
    assert out is not None


async def test_audiences_hash_people_and_need_ownership(env):
    import hashlib

    call, graph, ads = env
    r = await call("ads_meta_create_custom_audience", account_id=ACCOUNT, name="SEL-buyers")
    done = await call("ads_approvals_decide", APPROVER, action_id=r["action_id"], approve=True)
    assert done["status"] == "executed"
    (_, path, params) = graph.writes()[-1]
    assert path == f"{ACCOUNT}/customaudiences" and params["customer_file_source"] == "USER_PROVIDED_ONLY"
    aud = done["result"]["id"]
    assert ads.store.is_owned(aud)

    r = await call("ads_meta_add_users_to_audience", audience_id=aud, schema="EMAIL", values=[" A@X.com "])
    assert (await call("ads_approvals_decide", APPROVER, action_id=r["action_id"], approve=True))["status"] == "executed"
    (_, path, params) = graph.writes()[-1]
    assert path == f"{aud}/users" and "a@x.com" not in params["payload"].lower()
    assert hashlib.sha256(b"a@x.com").hexdigest() in params["payload"]
    stored = json.dumps([dict(r) for r in ads.store.db.fetchall("select * from ads_actions")]) + \
        json.dumps([dict(r) for r in ads.store.db.fetchall("select * from audit_log")])
    assert "a@x.com" not in stored.lower()  # plain text never stored, shown or audited

    r = await call("ads_meta_add_users_to_audience", audience_id="999", schema="EMAIL", values=["b@x.com"])
    assert r["status"] == "refused" and any("created_only" in x for x in r["reasons"])
    r = await call("ads_meta_delete_custom_audience", audience_id=aud)
    assert r["status"] == "refused" and any("delete" in x for x in r["reasons"])
    r = await call("ads_meta_create_lookalike_audience", account_id=ACCOUNT, name="LAL", origin_audience_id=aud)
    assert r["status"] == "refused" and any("SEL-" in x for x in r["reasons"])


async def test_rules_start_disabled_and_catalog_checks(env):
    call, graph, ads = env
    ads.store.add_owned("801", "meta", "campaign", "20", ACCOUNT, None, "seed")
    spent = {"field": "spent", "value": 100, "operator": "GREATER_THAN"}
    spec = {"filters": [spent, {"field": "campaign.id", "value": ["801"], "operator": "IN"}]}
    for bad_ev, bad_ex in [({"filters": [spent]}, "PAUSE"),  # whole account
                           ({"filters": [spent, {"field": "campaign.id", "value": ["999"], "operator": "IN"}]}, "PAUSE"),
                           (spec, "CHANGE_BUDGET"), (spec, "UNPAUSE")]:
        r = await call("ads_meta_create_ad_rule", account_id=ACCOUNT, name="SEL-rule", evaluation_spec=bad_ev,
                       execution_spec={"execution_type": bad_ex})
        assert r["status"] == "refused" and "action_id" not in r, (bad_ev, bad_ex)
    r = await call("ads_meta_create_ad_rule", account_id=ACCOUNT, name="SEL-rule", evaluation_spec=spec,
                   execution_spec={"execution_type": "PAUSE"}, status="ENABLED")
    assert r["status"] == "refused"  # must be created DISABLED
    r = await call("ads_meta_create_ad_rule", account_id=ACCOUNT, name="SEL-rule", evaluation_spec=spec,
                   execution_spec={"execution_type": "PAUSE"})
    assert r["status"] == "pending"

    n = len(graph.writes())
    r = await call("ads_meta_create_product_set", account_id=ACCOUNT, catalog_id="CAT_OTHER", name="SEL-set")
    out = await call("ads_approvals_decide", APPROVER, action_id=r["action_id"], approve=True)
    assert out["status"] == "failed" and "does not belong" in out["reason"] and len(graph.writes()) == n
    r = await call("ads_meta_create_product_set", account_id=ACCOUNT, catalog_id="CAT1", name="SEL-set")
    assert (await call("ads_approvals_decide", APPROVER, action_id=r["action_id"], approve=True))["status"] == "executed"

    prod = dict(account_id=ACCOUNT, catalog_id="CAT1", retailer_id="S1", title="Dog bed", price="499.00",
                currency="INR", image_url="https://tiltingheads.com/i.jpg")
    r = await call("ads_meta_add_catalog_product", **prod, url="https://evil.com/p")
    assert r["status"] == "refused"
    r = await call("ads_meta_add_catalog_product", **prod, url="https://tiltingheads.com/p")
    assert r["status"] == "pending"  # product pages need no UTMs
    r = await call("ads_meta_update_catalog_product", account_id=ACCOUNT, catalog_id="CAT1", product_id="P9",
                   price="1.00")
    assert r["status"] == "refused" and r["preview"]["brand_id"] == "20"  # existing product: created_only


async def test_leads_admin_only_and_bulk_per_entity(env):
    call, graph, ads = env
    with pytest.raises(Exception):
        await call("ads_meta_get_leads", account_id=ACCOUNT, page_id="PAGE1", form_id="F1")
    forms = await call("ads_meta_get_lead_gen_forms", account_id=ACCOUNT, page_id="PAGE1")
    assert graph.calls[-1][2]["access_token"] == "PAGETOK" and "error" not in forms
    assert "error" in await call("ads_meta_get_lead_gen_forms", account_id=ACCOUNT, page_id="NOTMINE")

    ads.store.add_owned("701", "meta", "campaign", "20", ACCOUNT, None, "seed")
    out = await call("ads_meta_bulk_update", object_type="campaign",
                     updates=[{"campaign_id": "701", "status": "PAUSED"}, {"campaign_id": "702", "status": "PAUSED"}])
    assert [r["status"] for r in out["results"]] == ["pending", "refused"]
    assert (await call("ads_meta_bulk_update", object_type="creative", updates=[{}]))["status"] == "error"


def test_nested_graph_error_is_an_error():
    from seleric_mcp.ads.meta.tools import MetaAdapter

    nested = json.dumps({"data": json.dumps({"error": {"message": "HTTP Error: 400", "code": 10}})})
    assert "HTTP Error" in MetaAdapter.is_error(nested)
    assert MetaAdapter.is_error(json.dumps({"data": "plain text"})) is None
    assert MetaAdapter.is_error(json.dumps({"data": [{"id": "1"}]})) is None


def test_created_ids_from_creative_and_image_results():
    from seleric_mcp.ads.meta.tools import _created_id

    assert _created_id({"success": True, "creative_id": "296", "details": {}}) == "296"
    assert _created_id({"success": True, "image_hash": "2c22", "images": []}) == "2c22"
    assert _created_id({"id": "1"}) == "1"


async def test_decision_note_is_not_an_error(env):
    call, graph, ads = env
    r = await call("ads_meta_create_campaign", **CAMPAIGN)
    done = await call("ads_approvals_decide", APPROVER, action_id=r["action_id"], approve=True, note="ok by owner")
    assert done["status"] == "executed"
    row = ads.store.get_action(r["action_id"])
    assert row["error"] is None and row["decision_note"].endswith(": ok by owner")
