"""ads_google_* (D-239): every write builds valid v25 MutateOperations, never
reaches the SDK without an approved permit, and runs through the same policy /
approval / ownership flow as Meta. Only the SDK client is faked."""

import dataclasses
import inspect
import json

import pytest
from google.ads.googleads.v25.services.types.google_ads_service import (
    GoogleAdsRow, MutateGoogleAdsResponse, SearchGoogleAdsStreamResponse)
from google.protobuf.json_format import ParseDict
from mcp.server.fastmcp import FastMCP

from seleric_mcp.ads import guard
from seleric_mcp.ads.gateway import Caller
from seleric_mcp.ads.google import sdk
from seleric_mcp.ads.google import tools as gt
from seleric_mcp.ads.service import AdsService
from seleric_mcp.ads.tools import register_ads_tools

C = "7713902754"
BUDGET, CAMP = f"customers/{C}/campaignBudgets/11", f"customers/{C}/campaigns/22"
AG, ADR, KW, ASSET = (f"customers/{C}/adGroups/33", f"customers/{C}/adGroupAds/33~44",
                      f"customers/{C}/adGroupCriteria/33~55", f"customers/{C}/assets/66")
SAMPLES = {
    "budget_create": dict(customer_id=C, name="SEL-b", amount_micros=500_000_000),
    "budget_update": dict(customer_id=C, budget_resource=BUDGET, amount_micros=520_000_000),
    "campaign_create": dict(customer_id=C, name="SEL-c", budget_resource=BUDGET,
                            start_date_time="2026-12-01 00:00:00", final_url_suffix="utm_source=google"),
    "campaign_update": dict(customer_id=C, campaign_resource=CAMP, status="PAUSED"),
    "ad_group_create": dict(customer_id=C, campaign_resource=CAMP, name="SEL-ag", cpc_bid_micros=10_000_000),
    "ad_group_update": dict(customer_id=C, ad_group_resource=AG, cpc_bid_micros=11_000_000),
    "responsive_search_ad_create": dict(customer_id=C, ad_group_resource=AG, headlines=["a", "b", "c"],
                                        descriptions=["d", "e"], final_urls=["https://tiltingheads.com/"],
                                        path1="beds"),
    "ad_update": dict(customer_id=C, ad_group_ad_resource=ADR, status="ENABLED"),
    "keywords_add": dict(customer_id=C, ad_group_resource=AG, keywords=[{"text": "dog bed", "match_type": "EXACT"},
                                                                     {"text": "cat bed"}]),
    "keyword_update": dict(customer_id=C, criterion_resource=KW, status="PAUSED"),
    "campaign_criteria_add": dict(customer_id=C, campaign_resource=CAMP, geo_target_ids=["2356"],
                                  language_ids=["1000"], negative_keywords=[{"text": "free"}]),
    "sitelink_asset_create": dict(customer_id=C, link_text="Beds", final_urls=["https://tiltingheads.com/b"]),
    "image_asset_create": dict(customer_id=C, name="SEL-img", image_url="https://cdn.shopify.com/a.png"),
    "campaign_asset_link": dict(customer_id=C, campaign_resource=CAMP, asset_resource=ASSET),
}


class FakeClient:
    """google-ads client stand-in: real v25 response protos, recorded calls."""

    def __init__(self, live):
        self.live, self.calls = live, []

    def get_service(self, name):
        return self

    def search_stream(self, customer_id, query):
        self.calls.append(("search", query))
        table = query.split(" FROM ")[1].split()[0]
        rows = [ParseDict({table: self.live.get(table, {})}, GoogleAdsRow()._pb)] if table in self.live else []
        batch = SearchGoogleAdsStreamResponse()
        batch._pb.results.extend(rows)
        return [batch]

    def mutate(self, customer_id, mutate_operations):
        self.calls.append(("mutate", [type(o).to_dict(o, use_integers_for_enums=False) for o in mutate_operations]))
        resp = MutateGoogleAdsResponse()
        for i, op in enumerate(mutate_operations):
            kind = next(f for f in ("campaign_budget", "campaign", "ad_group_ad", "ad_group_criterion", "ad_group",
                                    "campaign_criterion", "campaign_asset", "asset")
                        if f + "_operation" in op)
            path = {"campaign_budget": "campaignBudgets", "campaign": "campaigns", "ad_group": "adGroups",
                    "ad_group_ad": "adGroupAds", "ad_group_criterion": "adGroupCriteria",
                    "campaign_criterion": "campaignCriteria", "campaign_asset": "campaignAssets",
                    "asset": "assets"}[kind]
            ParseDict({f"{kind}_result": {"resource_name": f"customers/{customer_id}/{path}/9{i}"}},
                      resp._pb.mutate_operation_responses.add())
        return resp


@pytest.fixture()
def fake(monkeypatch):
    client = FakeClient({"campaign_budget": {"name": "SEL-b", "status": "ENABLED", "amount_micros": 500_000_000}})
    monkeypatch.setattr(sdk, "_client", lambda cfg: client)

    async def fake_download(url):
        return b"\x89PNG..."
    import seleric_mcp.ads.meta.vendor.utils as vu
    monkeypatch.setattr(vu, "download_image", fake_download)
    monkeypatch.setenv("ADS_MEDIA_HOSTS", "cdn.shopify.com")
    return client


async def test_every_write_builds_valid_v25_operations_and_is_guarded(fake):
    assert set(SAMPLES) == set(gt.WRITES)
    for name, (fn, *_rest) in gt.WRITES.items():
        with pytest.raises(guard.WriteBlocked):  # no permit -> nothing reaches the SDK
            await fn(**SAMPLES[name], google_config={})
        with guard.permit("t", dry_run=True) as p:
            out = await fn(**SAMPLES[name], google_config={})
        assert out.get("dry_run") and p.captured, name
        sdk.build_operations(p.captured[0]["params"]["operations"])  # parses as real v25 protos
    assert fake.calls == []
    with pytest.raises(Exception):
        sdk.build_operations([{"campaign_operation": {"create": {"no_such_field": 1}}}])
    with pytest.raises(ValueError):
        gt.resource("customers/1/campaigns/2' OR 1=1", "campaign")


@pytest.fixture()
def env(settings, db, audit, fake, monkeypatch):
    s = dataclasses.replace(settings, ads_tools_enabled=True, write_enabled=True)
    rows = {"google-ads": [{"brand_id": 20, "company_id": 1, "account_id": C, "access_token": "x",
                            "refresh_token": "R", "extra_data": {"developer_token": "D", "client_id": "I",
                                                                 "client_secret": "S"}}]}
    ads = AdsService(s, db, audit, brand_loader=lambda p: [dict(r) for r in rows.get(p, [])])
    mcp = FastMCP("t")
    register_ads_tools(mcp, ads, s)
    who = {"c": None}
    monkeypatch.setattr(ads, "caller", lambda: who["c"])
    op = Caller("agent", "operator", frozenset({"ads:read", "ads:write"}))
    boss = Caller("parveen", "admin", frozenset({"ads:read", "ads:write", "ads:admin"}), "parveen@tervigon.com")

    async def call(_t, _c=op, **kw):
        who["c"] = _c
        out = await mcp._tool_manager.call_tool(_t, kw)
        return json.loads(out) if isinstance(out, str) else out

    async def approve(r):
        assert r["status"] == "pending", r
        return await call("ads_approvals_decide", boss, action_id=r["action_id"], approve=True)

    return call, approve, ads


async def test_budget_then_campaign_flow(env, fake):
    call, approve, ads = env
    r = await call("ads_google_budget_create", customer_id=C, name="SEL-b", amount_micros=500_000_000)
    assert r["preview"]["change"]["daily_budget"] == 50_000 and r["preview"]["brand_id"] == "20"
    assert not [c for c in fake.calls if c[0] == "mutate"]
    done = await approve(r)
    assert done["status"] == "executed"
    budget = f"customers/{C}/campaignBudgets/90"
    assert ads.store.is_owned(budget)

    r = await call("ads_google_campaign_create", customer_id=C, name="SEL-c", budget_resource=budget)
    assert (await approve(r))["status"] == "executed"
    [_, (_, ops)] = [c for c in fake.calls if c[0] == "mutate"]
    camp = ops[0]["campaign_operation"]["create"]
    assert camp["status"] == "PAUSED" and camp["contains_eu_political_advertising"] == \
        "DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING"

    r = await call("ads_google_campaign_create", customer_id=C, name="SEL-x", budget_resource=BUDGET)
    assert r["status"] == "refused" and any("created_only" in x for x in r["reasons"])  # budget 11 not ours


async def test_google_policy_rules(env, fake):
    call, approve, ads = env
    r = await call("ads_google_budget_create", customer_id=C, name="SEL-b", amount_micros=2_000_000_000)
    assert r["status"] == "refused" and any("cap" in x for x in r["reasons"])  # ₹2,000 > ₹1,000
    r = await call("ads_google_budget_create", customer_id=C, name="b", amount_micros=1_000_000)
    assert any("SEL-" in x for x in r["reasons"])
    ads.store.add_owned(BUDGET, "google", "budget", "20", C, None, "seed")
    r = await call("ads_google_budget_update", customer_id=C, budget_resource=BUDGET, amount_micros=600_000_000)
    assert r["status"] == "refused" and any("10 %" in x for x in r["reasons"])  # live ₹500 -> ₹600
    r = await call("ads_google_budget_update", customer_id=C, budget_resource=BUDGET, amount_micros=540_000_000)
    assert r["status"] == "pending"
    ads.store.add_owned(CAMP, "google", "campaign", "20", C, None, "seed")
    r = await call("ads_google_campaign_update", customer_id=C, campaign_resource=CAMP, status="REMOVED")
    assert r["status"] == "refused" and any("DELETED" in x for x in r["reasons"])
    r = await call("ads_google_responsive_search_ad_create", customer_id=C, ad_group_resource=AG,
                   headlines=["a", "b", "c"], descriptions=["d", "e"], final_urls=["https://evil.com/"])
    assert r["status"] == "refused"
    assert not [c for c in fake.calls if c[0] == "mutate"]


async def test_reads_only_on_brand_accounts(env, fake):
    call, _, _ = env
    viewer = Caller("v", "viewer", frozenset({"ads:read"}))
    out = await call("ads_google_budgets_list", viewer, customer_id=C)
    assert out["rows"][0]["campaign_budget"]["name"] == "SEL-b"
    with pytest.raises(Exception):
        await call("ads_google_campaigns_list", viewer, customer_id="1234567890")
    with pytest.raises(Exception):
        await call("ads_google_budget_create", viewer, customer_id=C, name="SEL-b", amount_micros=1)
    with pytest.raises(Exception):
        await call("ads_google_ad_groups_list", viewer, customer_id=C, campaign_resource="x' OR '1'='1")


def test_google_tools_hide_credentials():
    for name, (fn, *_r) in gt.WRITES.items():
        assert "google_config" in inspect.signature(fn).parameters


async def test_removed_is_a_remove_operation_and_a_delete(fake, env):
    with guard.permit("t", dry_run=True) as p:
        await gt.campaign_update(customer_id=C, campaign_resource=CAMP, status="REMOVED", google_config={})
    ops = p.captured[0]["params"]["operations"]
    assert ops == [{"campaign_operation": {"remove": CAMP}}]
    sdk.build_operations(ops)  # valid v25
    with pytest.raises(ValueError):
        await gt.campaign_update(customer_id=C, campaign_resource=CAMP, status="REMOVED", name="x", google_config={})
    spec = gt.write_specs()["campaign_update"]
    assert spec.op_of({"customer_id": C, "campaign_resource": CAMP, "status": "REMOVED"}) == "delete"
    call, _, ads = env
    ads.store.add_owned(CAMP, "google", "campaign", "20", C, None, "seed")
    r = await call("ads_google_campaign_update", customer_id=C, campaign_resource=CAMP, status="REMOVED")
    assert r["status"] == "refused" and any("delete" in x for x in r["reasons"])
