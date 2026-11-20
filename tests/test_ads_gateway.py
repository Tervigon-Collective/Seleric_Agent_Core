"""Ads gateway (D-239): approval modes, exactly-once execution, switches,
dry-run, server-derived brand, write guard. Platform faked."""

import pytest

from seleric_mcp.ads import guard
from seleric_mcp.ads.gateway import ADMIN, READ, WRITE, AdsGateway, Caller, WriteSpec
from seleric_mcp.ads.store import AdsStore
from seleric_mcp.observability.audit import AuditLog
from seleric_mcp.storage.db import Database

ACCOUNTS = {"act_20": "20", "act_21": "21"}
OWNER = {"c20": "act_20", "c21": "act_21", "s20": "act_20"}

AGENT = Caller("seleric_agent", "operator", frozenset({READ, WRITE}))
APPROVER = Caller("parveen", "admin", frozenset({READ, WRITE, ADMIN}), email="parveen@tervigon.com")
STRANGER = Caller("other_admin", "admin", frozenset({READ, WRITE, ADMIN}), email="x@y.com")


class FakeMeta:
    def __init__(self):
        self.calls = []
        self.live = {}

    async def account_of(self, entity_type, entity_id):
        return OWNER.get(entity_id)

    async def brand_of(self, account_id):
        return ACCOUNTS.get(account_id)

    async def current(self, entity_type, entity_id, brand_id):
        return self.live.get(entity_id, {})

    async def credentials(self, brand_id, account_id):
        return {"access_token": f"tok-{brand_id}"}

    def is_error(self, result):
        return result.get("error") if isinstance(result, dict) else None


@pytest.fixture
def env(tmp_path):
    db = Database(tmp_path / "t.db")
    store = AdsStore(db)
    meta = FakeMeta()
    gw = AdsGateway(store=store, audit=AuditLog(db), adapters={"meta": meta})

    async def create_campaign(account_id, name, status="PAUSED", daily_budget=None, access_token=None, **_):
        guard.check("POST", f"https://graph/{account_id}/campaigns", {"access_token": access_token})
        meta.calls.append(("create", account_id, name, access_token))
        return '{"id": "c-new"}'

    async def update_campaign(campaign_id, daily_budget=None, status=None, access_token=None):
        guard.check("POST", f"https://graph/{campaign_id}", {"daily_budget": daily_budget})
        meta.calls.append(("update", campaign_id, daily_budget))
        return {"success": True}

    gw.register(WriteSpec(
        tool="ads_meta_create_campaign", platform="meta", op="create", entity_type="campaign",
        run=create_campaign, created_id=lambda r: r.get("id"),
        normalize=lambda kw: {k: kw[k] for k in ("name", "status", "daily_budget") if k in kw},
        target=lambda kw: (kw.get("account_id"), None, None)))
    gw.register(WriteSpec(
        tool="ads_meta_update_campaign", platform="meta", op="update", entity_type="campaign",
        run=update_campaign,
        normalize=lambda kw: {k: kw[k] for k in ("status", "daily_budget") if k in kw},
        target=lambda kw: (None, kw["campaign_id"], None)))
    return gw, store, meta, db


CREATE = {"account_id": "act_20", "name": "SEL-test", "status": "PAUSED", "daily_budget": 50000}


async def test_human_flow_executes_once(env):
    gw, store, meta, _ = env
    r = await gw.write(gw.specs["ads_meta_create_campaign"], AGENT, dict(CREATE))
    assert r["status"] == "pending" and r["approval"] == "human", r
    assert meta.calls == []
    aid = r["action_id"]
    with pytest.raises(PermissionError):  # no admin scope
        await gw.decide(aid, AGENT, True)
    assert (await gw.decide(aid, STRANGER, True))["status"] == "error"  # not a named approver
    done = await gw.decide(aid, APPROVER, True)
    assert done["status"] == "executed", done
    assert meta.calls == [("create", "act_20", "SEL-test", "tok-20")]
    assert store.is_owned("c-new")
    again = await gw.decide(aid, APPROVER, True)
    assert again["status"] == "error" and len(meta.calls) == 1
    assert (await gw.execute(aid))["status"] == "error" and len(meta.calls) == 1


async def test_requester_cannot_self_approve(env):
    gw, *_ = env
    me = Caller("parveen", "admin", APPROVER.scopes, email="parveen@tervigon.com")
    r = await gw.write(gw.specs["ads_meta_create_campaign"], me, dict(CREATE))
    assert (await gw.decide(r["action_id"], APPROVER, True))["reason"].startswith("The requester")


async def test_reject(env):
    gw, store, meta, _ = env
    r = await gw.write(gw.specs["ads_meta_create_campaign"], AGENT, dict(CREATE))
    assert (await gw.decide(r["action_id"], APPROVER, False, "no"))["status"] == "rejected"
    assert store.get_action(r["action_id"])["status"] == "rejected" and meta.calls == []


async def test_refused_by_policy_never_runs(env):
    gw, store, meta, _ = env
    r = await gw.write(gw.specs["ads_meta_create_campaign"], AGENT, {**CREATE, "status": "ACTIVE"})
    assert r["status"] == "refused" and meta.calls == []
    assert store.get_action(r["action_id"])["status"] == "refused"


async def test_caller_credentials_refused(env):
    gw, _, meta, _ = env
    r = await gw.write(gw.specs["ads_meta_create_campaign"], AGENT, {**CREATE, "access_token": "mine"})
    assert r["status"] == "refused" and meta.calls == []


async def test_scope_required(env):
    gw, *_ = env
    with pytest.raises(PermissionError):
        await gw.write(gw.specs["ads_meta_create_campaign"], Caller("v", "viewer", frozenset({READ})), CREATE)


async def test_token_mode(env):
    gw, store, meta, _ = env
    doc = gw.policy()
    doc["brands"]["20"]["rules"]["approval"] = {"default": "token"}
    store.save_policy(doc, "test")
    r = await gw.write(gw.specs["ads_meta_create_campaign"], AGENT, dict(CREATE))
    assert r["approval"] == "token" and meta.calls == []
    other = Caller("someone", "operator", AGENT.scopes)
    assert (await gw.confirm(r["action_id"], r["confirmation_token"], other))["status"] == "error"
    assert (await gw.confirm(r["action_id"], "wrong", AGENT))["status"] == "error"
    assert (await gw.confirm(r["action_id"], r["confirmation_token"], AGENT))["status"] == "executed"
    assert (await gw.confirm(r["action_id"], r["confirmation_token"], AGENT))["status"] == "error"
    assert len(meta.calls) == 1


async def test_brand_derived_from_target_not_caller(env):
    gw, store, meta, _ = env
    store.add_owned("c21", "meta", "campaign", "21", "act_21", None, "x")
    meta.live["c21"] = {"daily_budget": "50000"}
    # c21 belongs to brand 21 (writes disabled) even if the caller claims brand 20
    r = await gw.write(gw.specs["ads_meta_update_campaign"], AGENT,
                       {"campaign_id": "c21", "daily_budget": 50000, "brand_id": "20"})
    assert r["status"] == "refused" and r["preview"]["brand_id"] == "21"


async def test_unowned_existing_entity_refused(env):
    gw, _, meta, _ = env
    meta.live["c20"] = {"daily_budget": "50000"}
    r = await gw.write(gw.specs["ads_meta_update_campaign"], AGENT, {"campaign_id": "c20", "daily_budget": 40000})
    assert r["status"] == "refused" and any("created" in x for x in r["reasons"])


async def test_kill_switch_after_approval(env):
    gw, store, meta, _ = env
    r = await gw.write(gw.specs["ads_meta_create_campaign"], AGENT, dict(CREATE))
    store.set_switch("kill", True, "test")
    out = await gw.decide(r["action_id"], APPROVER, True)
    assert out["status"] == "failed" and "kill" in out["reason"] and meta.calls == []


async def test_freeze_per_brand_platform(env):
    gw, store, meta, _ = env
    store.set_switch("freeze:meta:20", True, "test")
    r = await gw.write(gw.specs["ads_meta_create_campaign"], AGENT, dict(CREATE))
    assert r["status"] == "refused" and any("frozen" in x for x in r["reasons"])


async def test_policy_rechecked_at_execution(env):
    gw, store, meta, _ = env
    r = await gw.write(gw.specs["ads_meta_create_campaign"], AGENT, dict(CREATE))
    doc = gw.policy()
    doc["brands"]["20"]["rules"]["budget"]["daily_max_minor"] = 1000  # tightened after the request
    store.save_policy(doc, "test")
    out = await gw.decide(r["action_id"], APPROVER, True)
    assert out["status"] == "failed" and meta.calls == []


async def test_dry_run_captures_without_sending(env):
    gw, store, meta, _ = env
    store.set_switch("dry_run", True, "test")
    r = await gw.write(gw.specs["ads_meta_create_campaign"], AGENT, dict(CREATE))
    out = await gw.decide(r["action_id"], APPROVER, True)
    assert out["dry_run"] and out["result"]["requests"][0]["method"] == "POST"
    assert "access_token" not in out["result"]["requests"][0]["params"]
    assert not store.is_owned("c-new")


async def test_expired_pending_cannot_be_approved(env):
    gw, store, meta, db = env
    r = await gw.write(gw.specs["ads_meta_create_campaign"], AGENT, dict(CREATE))
    db.execute("UPDATE ads_actions SET expires_at = '2000-01-01' WHERE action_id = ?", (r["action_id"],))
    assert (await gw.decide(r["action_id"], APPROVER, True))["status"] == "error" and meta.calls == []


async def test_platform_error_marks_failed(env):
    gw, store, meta, _ = env

    async def boom(**kw):
        return '{"error": "Invalid parameter"}'
    gw.specs["ads_meta_create_campaign"].run = boom
    r = await gw.write(gw.specs["ads_meta_create_campaign"], AGENT, dict(CREATE))
    out = await gw.decide(r["action_id"], APPROVER, True)
    assert out["status"] == "failed" and store.get_action(r["action_id"])["status"] == "failed"


def test_guard_blocks_writes_without_permit():
    assert guard.check("GET", "u") is None
    with pytest.raises(guard.WriteBlocked):
        guard.check("POST", "u")
    with guard.permit("a1"):
        assert guard.check("POST", "u") is None


async def test_audit_rows_for_writes(env):
    gw, _, _, db = env
    r = await gw.write(gw.specs["ads_meta_create_campaign"], AGENT, dict(CREATE))
    await gw.decide(r["action_id"], APPROVER, True)
    events = [row["event"] for row in db.fetchall("SELECT event FROM audit_log ORDER BY audit_id")]
    assert events == ["ads.write.pending", "ads.write.approved", "ads.write.executed"]


def test_api_keys_hashed_and_revocable(env):
    _, store, _, db = env
    secret = store.mint_key("rakazo", "operator", [READ, WRITE])
    assert secret not in str([dict(r) for r in db.fetchall("SELECT * FROM ads_api_keys")])
    assert store.lookup_key(secret)["name"] == "rakazo"
    assert store.revoke_key("rakazo") and store.lookup_key(secret) is None
