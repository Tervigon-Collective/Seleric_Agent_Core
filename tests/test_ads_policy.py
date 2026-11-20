"""Policy engine (D-239): pure evaluation of an ads action against the
effective policy for brand x caller role."""

from datetime import UTC, datetime, timedelta

import pytest

from seleric_mcp.ads.policy import Action, Context, effective_rules, evaluate, load_seed

NOW = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)


@pytest.fixture
def doc():
    return load_seed()


def ctx(**kw):
    base = dict(role="operator", owned=True, writes_last_hour=0,
                last_budget_change_at=None, budget_increase_today_minor=0, now=NOW)
    base.update(kw)
    return Context(**base)


def create_campaign(**payload):
    p = {"name": "SEL-test", "status": "PAUSED", "objective": "OUTCOME_SALES"}
    p.update(payload)
    return Action(platform="meta", op="create", entity_type="campaign", brand_id="20",
                  account_id="act_1685189008684458", payload=p)


def update(entity_type="adset", current=None, **payload):
    return Action(platform="meta", op="update", entity_type=entity_type, brand_id="20",
                  account_id="act_1", entity_id="123", payload=payload, current=current)


def test_read_is_auto(doc):
    v = evaluate(doc, Action(platform="meta", op="read", entity_type="campaign", brand_id="21"), ctx())
    assert v.allowed and v.approval == "auto"


def test_seed_paused_create_on_brand_20_needs_human(doc):
    v = evaluate(doc, create_campaign(daily_budget=50000), ctx(owned=None))
    assert v.allowed, v.reasons
    assert v.approval == "human"
    assert v.approvers == ["parveen@tervigon.com"]


def test_create_must_be_paused(doc):
    v = evaluate(doc, create_campaign(status="ACTIVE"), ctx(owned=None))
    assert not v.allowed and any("PAUSED" in r for r in v.reasons)


def test_other_brand_writes_disabled(doc):
    a = create_campaign()
    a.brand_id = "21"
    v = evaluate(doc, a, ctx(owned=None))
    assert not v.allowed and any("not enabled" in r for r in v.reasons)


def test_unknown_brand_refused(doc):
    a = create_campaign()
    a.brand_id = None
    assert not evaluate(doc, a, ctx(owned=None)).allowed


def test_viewer_cannot_write(doc):
    assert not evaluate(doc, create_campaign(), ctx(role="viewer", owned=None)).allowed


def test_daily_cap(doc):
    assert not evaluate(doc, create_campaign(daily_budget=100001), ctx(owned=None)).allowed
    assert evaluate(doc, create_campaign(daily_budget=100000), ctx(owned=None)).allowed


def test_lifetime_cap_is_30x(doc):
    assert evaluate(doc, create_campaign(lifetime_budget=3_000_000), ctx(owned=None)).allowed
    assert not evaluate(doc, create_campaign(lifetime_budget=3_000_001), ctx(owned=None)).allowed


def test_raise_over_10_pct_refused_cut_always_allowed(doc):
    cur = {"daily_budget": "50000"}
    assert evaluate(doc, update(current=cur, daily_budget=55000), ctx()).allowed
    assert not evaluate(doc, update(current=cur, daily_budget=55001), ctx()).allowed
    big = {"daily_budget": "500000"}  # above the cap already: a cut is still fine
    assert evaluate(doc, update(current=big, daily_budget=400000), ctx()).allowed


def test_budget_update_with_unknown_live_value_refused(doc):
    assert not evaluate(doc, update(current={}, daily_budget=1000), ctx()).allowed


def test_created_only(doc):
    v = evaluate(doc, update(current={"daily_budget": "100"}, daily_budget=100), ctx(owned=False))
    assert not v.allowed and any("created" in r for r in v.reasons)


def test_delete_forbidden_archive_allowed(doc):
    d = Action(platform="meta", op="delete", entity_type="ad", brand_id="20", entity_id="1")
    assert not evaluate(doc, d, ctx()).allowed
    s = update(entity_type="ad", status="DELETED")
    s.op = "set_status"
    assert not evaluate(doc, s, ctx()).allowed
    s.payload = {"status": "ARCHIVED"}
    v = evaluate(doc, s, ctx())
    assert v.allowed and v.approval == "human"


def test_name_prefix(doc):
    assert not evaluate(doc, create_campaign(name="Test"), ctx(owned=None)).allowed


def test_landing_domain_and_utms(doc):
    def creative(url):
        return Action(platform="meta", op="create", entity_type="creative", brand_id="20",
                      payload={"name": "SEL-c", "urls": [url]})
    good = "https://www.tiltingheads.com/p?utm_source=meta&utm_medium=paid&utm_campaign=x"
    assert evaluate(doc, creative(good), ctx(owned=None)).allowed
    assert not evaluate(doc, creative(good.replace("tiltingheads.com", "evil.com")), ctx(owned=None)).allowed
    assert not evaluate(doc, creative("https://tiltingheads.com/p"), ctx(owned=None)).allowed
    # suffix trick must not pass as a subdomain
    assert not evaluate(doc, creative(good.replace("www.tiltingheads.com", "eviltiltingheads.com")), ctx(owned=None)).allowed


def test_rate_limit(doc):
    assert not evaluate(doc, create_campaign(), ctx(owned=None, writes_last_hour=30)).allowed
    assert evaluate(doc, create_campaign(), ctx(owned=None, writes_last_hour=29)).allowed


def test_budget_cooldown(doc):
    cur = {"daily_budget": "50000"}
    recent = ctx(last_budget_change_at=NOW - timedelta(minutes=30))
    assert not evaluate(doc, update(current=cur, daily_budget=52000), recent).allowed
    assert evaluate(doc, update(current=cur, daily_budget=40000), recent).allowed  # cuts skip cooldown
    old = ctx(last_budget_change_at=NOW - timedelta(minutes=61))
    assert evaluate(doc, update(current=cur, daily_budget=52000), old).allowed


def test_quiet_hours_and_objectives_and_daily_change(doc):
    doc["brands"]["20"]["rules"]["quiet_hours"] = {"start": "15:00", "end": "16:00", "tz": "Asia/Kolkata"}
    # NOW 10:00 UTC = 15:30 IST
    assert not evaluate(doc, create_campaign(), ctx(owned=None)).allowed
    doc["brands"]["20"]["rules"]["quiet_hours"] = None
    doc["brands"]["20"]["rules"]["objectives_allowed"] = ["OUTCOME_TRAFFIC"]
    assert not evaluate(doc, create_campaign(), ctx(owned=None)).allowed
    doc["brands"]["20"]["rules"]["objectives_allowed"] = []
    doc["brands"]["20"]["rules"]["budget"]["max_daily_increase_minor"] = 1000
    cur = {"daily_budget": "50000"}
    assert not evaluate(doc, update(current=cur, daily_budget=50500), ctx(budget_increase_today_minor=600)).allowed


def test_role_overlay_changes_approval(doc):
    doc["brands"]["20"].setdefault("roles", {})["admin"] = {"approval": {"default": "token"}}
    assert evaluate(doc, create_campaign(), ctx(role="admin", owned=None)).approval == "token"
    assert evaluate(doc, create_campaign(), ctx(role="operator", owned=None)).approval == "human"


def test_effective_rules_merge_does_not_mutate(doc):
    before = repr(doc)
    effective_rules(doc, "20", "admin")
    assert repr(doc) == before


def test_bid_cap(doc):
    doc["brands"]["20"]["rules"]["bid_max_minor"] = 500
    assert not evaluate(doc, update(current={}, bid_amount=501), ctx()).allowed
