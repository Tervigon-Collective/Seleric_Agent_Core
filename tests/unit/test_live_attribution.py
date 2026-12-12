"""live_attribution MCP helpers: parse CH rows without a live ClickHouse."""

from __future__ import annotations

from seleric_mcp.live import attribution as attr


def test_query_today_shapes(monkeypatch) -> None:
    monkeypatch.setattr(
        attr,
        "ch_json_rows",
        lambda sql: [{
            "net_sales": 82100.5,
            "gross": 90000,
            "orders": 27,
            "new_customers": 12,
            "as_of": "2026-03-10 12:00:00",
            "avg_confidence": 0.88,
            "live_rows": 20,
            "gold_rows": 7,
        }],
    )
    out = attr.query_today("20", day="2026-03-10")
    assert out["brand_id"] == "20"
    assert out["day"] == "2026-03-10"
    assert out["net_sales"] == 82100.5
    assert out["orders"] == 27
    assert out["new_customers"] == 12
    assert out["data_source"] == "live"
    assert out["attribution_engine"] == "live_tier_a"
    assert out["provisional"] is True


def test_query_breakdown_campaign(monkeypatch) -> None:
    monkeypatch.setattr(
        attr,
        "ch_json_rows",
        lambda sql: [{
            "lt_campaign_id": "111",
            "lt_campaign_name": "TH-SKU",
            "net_sales": 1000,
            "orders": 2,
            "as_of": "2026-03-10 12:00:00",
        }],
    )
    out = attr.query_breakdown("20", day="2026-03-10", dimensions=["lt_campaign_id"])
    assert out["rows"][0]["lt_campaign_id"] == "111"
    assert out["rows"][0]["lt_campaign_name"] == "TH-SKU"
    assert out["rows"][0]["net_sales"] == 1000


def test_query_breakdown_rejects_bad_dim() -> None:
    try:
        attr.query_breakdown("20", dimensions=["not_a_dim"])
        assert False, "expected ValueError"
    except ValueError as exc:
        assert "unsupported" in str(exc)
