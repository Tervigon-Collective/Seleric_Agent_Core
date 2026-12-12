"""MCP tools over serve.live_orders — Tier A last-touch live attribution (CH MVs).

Provisional open-window totals and breakdowns for the Agent hot-path refresher.
Gold remains SSOT after handover; these tools never invent formulas.
"""

from __future__ import annotations

import base64
import json
import os
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import structlog

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP

    from ..gateway.server import AppContext

logger = structlog.get_logger()
IST = ZoneInfo("Asia/Kolkata")
_DEFAULT_CUBE_ENV = Path("/opt/seleric/mage-ai/infra/cube/.env")
_STALE_AFTER_S = 300


def _read_cube_env() -> dict[str, str]:
    path = Path(os.environ.get("SELERIC_CUBE_ENV", str(_DEFAULT_CUBE_ENV)))
    env: dict[str, str] = {}
    if not path.is_file():
        return env
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.strip().split("=", 1)
            env[k] = v.strip().strip("'\"")
    return env


def _ch_conn() -> dict[str, str]:
    env = _read_cube_env()
    host = os.environ.get("SELERIC_CH_HOST") or env.get("CUBEJS_DB_HOST", "")
    user = os.environ.get("SELERIC_CH_USER") or env.get("CUBEJS_DB_USER", "")
    password = os.environ.get("SELERIC_CH_PASSWORD") or env.get("CUBEJS_DB_PASS", "")
    port = os.environ.get("SELERIC_CH_PORT") or env.get("CUBEJS_DB_PORT", "8123")
    if not (host and user):
        raise RuntimeError("ClickHouse not configured (set SELERIC_CH_* or Cube env)")
    return {"host": host, "user": user, "password": password, "port": str(port)}


def ch_json_rows(sql: str) -> list[dict[str, Any]]:
    conn = _ch_conn()
    auth = base64.b64encode(f"{conn['user']}:{conn['password']}".encode()).decode()
    url = f"http://{conn['host']}:{conn['port']}/?default_format=JSONEachRow"
    req = urllib.request.Request(url, data=sql.encode(), headers={"Authorization": "Basic " + auth})
    timeout_s = float(os.environ.get("HOT_CH_TIMEOUT_S", "8"))
    try:
        raw = urllib.request.urlopen(req, timeout=timeout_s).read().decode()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")[:500]
        raise RuntimeError(f"ClickHouse HTTP {exc.code}: {body}") from exc
    except TimeoutError as exc:
        raise RuntimeError(f"ClickHouse timeout after {timeout_s}s ({conn['host']}:{conn['port']})") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"ClickHouse unreachable ({conn['host']}:{conn['port']}): {exc.reason}") from exc
    rows: list[dict[str, Any]] = []
    for line in raw.splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def _day(day: str | None) -> date:
    if day:
        return date.fromisoformat(day[:10])
    return datetime.now(IST).date()


def _err(operation: str, message: str, *, code: str = "LIVE_ATTRIBUTION_ERROR") -> dict[str, Any]:
    return {
        "success": False,
        "operation": operation,
        "error": {"code": code, "message": message},
    }


def _ok(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {"success": True, "operation": operation, **payload}


_BASE_FILTER = """
  brand_id = {brand}
  AND toDate(toTimeZone(order_created_at, 'Asia/Kolkata')) = toDate('{day}')
  AND ifNull(is_test, 0) = 0
  AND ifNull(is_superseded_order, 0) = 0
  AND cancelled_at IS NULL
"""


def query_today(brand_id: str | int, day: str | None = None) -> dict[str, Any]:
    d = _day(day)
    brand = int(brand_id)
    sql = f"""
SELECT
  sum(net_revenue) AS net_sales,
  sum(gross_revenue) AS gross,
  count() AS orders,
  countIf(is_new_customer) AS new_customers,
  max(as_of) AS as_of,
  avg(attribution_confidence) AS avg_confidence,
  countIf(data_source = 'live') AS live_rows,
  countIf(data_source = 'gold') AS gold_rows
FROM serve.live_orders
WHERE {_BASE_FILTER.format(brand=brand, day=d.isoformat())}
FORMAT JSONEachRow
"""
    rows = ch_json_rows(sql)
    row = rows[0] if rows else {}
    as_of = row.get("as_of")
    stale = False
    if as_of:
        try:
            ts = datetime.fromisoformat(str(as_of).replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=IST)
            age = (datetime.now(IST) - ts.astimezone(IST)).total_seconds()
            stale = age > _STALE_AFTER_S
        except ValueError:
            stale = True
    else:
        stale = True
    live_n = int(row.get("live_rows") or 0)
    gold_n = int(row.get("gold_rows") or 0)
    data_source = "live" if live_n >= gold_n else "gold" if gold_n else "none"
    return {
        "brand_id": str(brand),
        "day": d.isoformat(),
        "net_sales": float(row.get("net_sales") or 0),
        "gross": float(row.get("gross") or 0),
        "orders": int(row.get("orders") or 0),
        "new_customers": int(row.get("new_customers") or 0),
        "as_of": str(as_of) if as_of is not None else None,
        "avg_confidence": float(row["avg_confidence"]) if row.get("avg_confidence") is not None else None,
        "data_source": data_source,
        "live_rows": live_n,
        "gold_rows": gold_n,
        "stale": stale,
        "provisional": True,
        "attribution_engine": "live_tier_a",
        "source": "serve.live_orders",
    }


_DIMS = {
    "lt_channel": "lt_channel",
    "lt_campaign_id": "lt_campaign_id",
    "lt_ad_id": "lt_ad_id",
}


def query_breakdown(
    brand_id: str | int,
    day: str | None = None,
    dimensions: list[str] | None = None,
) -> dict[str, Any]:
    d = _day(day)
    brand = int(brand_id)
    dims = dimensions or ["lt_channel"]
    bad = [x for x in dims if x not in _DIMS]
    if bad:
        raise ValueError(f"unsupported dimensions {bad}; use {sorted(_DIMS)}")
    select_dims = ", ".join(_DIMS[x] for x in dims)
    # campaign/ad name helpers
    extra = ""
    if "lt_campaign_id" in dims:
        extra += ", any(lt_campaign_name) AS lt_campaign_name"
    if "lt_ad_id" in dims:
        extra += ", any(lt_ad_name) AS lt_ad_name"
    sql = f"""
SELECT
  {select_dims}{extra},
  sum(net_revenue) AS net_sales,
  count() AS orders,
  max(as_of) AS as_of
FROM serve.live_orders
WHERE {_BASE_FILTER.format(brand=brand, day=d.isoformat())}
GROUP BY {select_dims}
ORDER BY net_sales DESC
LIMIT 500
FORMAT JSONEachRow
"""
    rows = ch_json_rows(sql)
    out_rows = []
    for r in rows:
        item = {k: r.get(k) for k in dims}
        if "lt_campaign_id" in dims:
            item["lt_campaign_name"] = r.get("lt_campaign_name")
        if "lt_ad_id" in dims:
            item["lt_ad_name"] = r.get("lt_ad_name")
        item["net_sales"] = float(r.get("net_sales") or 0)
        item["orders"] = int(r.get("orders") or 0)
        item["as_of"] = str(r["as_of"]) if r.get("as_of") is not None else None
        out_rows.append(item)
    return {
        "brand_id": str(brand),
        "day": d.isoformat(),
        "dimensions": dims,
        "rows": out_rows,
        "provisional": True,
        "attribution_engine": "live_tier_a",
        "source": "serve.live_orders",
    }


def query_funnel_today(brand_id: str | int, day: str | None = None) -> dict[str, Any]:
    """Today's live web funnel from serve.live_funnel_hourly (← live.funnel_sessions / atomic.events)."""
    d = _day(day)
    brand = int(brand_id)
    sql = f"""
SELECT
  sum(sessions) AS sessions,
  sum(pdp_sessions) AS pdp_sessions,
  sum(atc_sessions) AS atc_sessions,
  sum(checkout_sessions) AS checkout_sessions,
  sum(converted_sessions) AS converted_sessions,
  sum(purchases) AS purchases,
  sum(sessionless_purchases) AS sessionless_purchases,
  sum(revenue) AS revenue,
  max(as_of) AS as_of,
  any(data_source) AS data_source
FROM serve.live_funnel_hourly
WHERE brand_id = {brand}
  AND report_date = toDate('{d.isoformat()}')
FORMAT JSONEachRow
"""
    rows = ch_json_rows(sql)
    row = rows[0] if rows else {}
    hourly_sql = f"""
SELECT
  report_hour,
  sum(sessions) AS sessions,
  sum(atc_sessions) AS atc_sessions,
  sum(checkout_sessions) AS checkout_sessions,
  sum(converted_sessions) AS converted_sessions,
  sum(purchases) AS purchases
FROM serve.live_funnel_hourly
WHERE brand_id = {brand}
  AND report_date = toDate('{d.isoformat()}')
GROUP BY report_hour
ORDER BY report_hour
FORMAT JSONEachRow
"""
    hourly = [
        {
            "hour": int(r.get("report_hour") or 0),
            "sessions": float(r.get("sessions") or 0),
            "atc_sessions": float(r.get("atc_sessions") or 0),
            "checkout_sessions": float(r.get("checkout_sessions") or 0),
            "converted_sessions": float(r.get("converted_sessions") or 0),
            "purchases": float(r.get("purchases") or 0),
        }
        for r in ch_json_rows(hourly_sql)
    ]
    sessions = float(row.get("sessions") or 0)
    atc = float(row.get("atc_sessions") or 0)
    checkout = float(row.get("checkout_sessions") or 0)
    converted = float(row.get("converted_sessions") or 0)
    purchases = float(row.get("purchases") or 0)
    return {
        "brand_id": str(brand),
        "day": d.isoformat(),
        "sessions": sessions,
        "pdp_sessions": float(row.get("pdp_sessions") or 0),
        "atc_sessions": atc,
        "checkout_sessions": checkout,
        "converted_sessions": converted,
        "purchases": purchases,
        "sessionless_purchases": float(row.get("sessionless_purchases") or 0),
        "revenue": float(row.get("revenue") or 0),
        "atc_rate": (atc / sessions) if sessions > 0 else None,
        "checkout_rate": (checkout / sessions) if sessions > 0 else None,
        "conversion_rate": (converted / sessions) if sessions > 0 else None,
        "purchase_cvr": (purchases / sessions) if sessions > 0 else None,
        "hourly": hourly,
        "as_of": str(row["as_of"]) if row.get("as_of") is not None else None,
        "data_source": row.get("data_source") or "live",
        "source": "serve.live_funnel_hourly",
        "provisional": True,
    }


def query_bars(brand_id: str | int, days: int = 28, end: str | None = None) -> dict[str, Any]:
    """Daily net sales bars ending at ``end`` (IST), inclusive."""
    end_d = _day(end)
    start_d = end_d - timedelta(days=max(1, days) - 1)
    brand = int(brand_id)
    sql = f"""
SELECT
  toDate(toTimeZone(order_created_at, 'Asia/Kolkata')) AS day,
  sum(net_revenue) AS net_sales,
  count() AS orders,
  max(as_of) AS as_of
FROM serve.live_orders
WHERE brand_id = {brand}
  AND toDate(toTimeZone(order_created_at, 'Asia/Kolkata')) >= toDate('{start_d.isoformat()}')
  AND toDate(toTimeZone(order_created_at, 'Asia/Kolkata')) <= toDate('{end_d.isoformat()}')
  AND ifNull(is_test, 0) = 0
  AND ifNull(is_superseded_order, 0) = 0
  AND cancelled_at IS NULL
GROUP BY day
ORDER BY day
FORMAT JSONEachRow
"""
    rows = [
        {
            "day": str(r["day"])[:10],
            "net_sales": float(r.get("net_sales") or 0),
            "orders": int(r.get("orders") or 0),
            "as_of": str(r["as_of"]) if r.get("as_of") is not None else None,
            "provisional": True,
            "source": "live_attribution",
        }
        for r in ch_json_rows(sql)
    ]
    return {
        "brand_id": str(brand),
        "start": start_d.isoformat(),
        "end": end_d.isoformat(),
        "rows": rows,
        "attribution_engine": "live_tier_a",
        "source": "serve.live_orders",
    }


def register_live_attribution_tools(mcp: "FastMCP", ctx: "AppContext") -> None:
    """Register live_attribution_* tools (always on — read-only CH serve)."""

    @mcp.tool()
    def live_attribution_today(brand_id: str, day: str | None = None) -> dict:
        """live.attribution.today — IST-day totals from serve.live_orders (Tier A last-touch).

        Provisional open-window sales for the Agent hot path. Returns net_sales, gross,
        orders, new_customers, as_of, data_source mix, avg attribution confidence.
        Gold is SSOT after handover; multi-touch / gclid_match are not included."""
        try:
            return _ok("live_attribution_today", query_today(brand_id, day))
        except Exception as exc:
            logger.warning("live_attribution_today_failed", brand_id=brand_id, error=str(exc))
            return _err("live_attribution_today", str(exc)[:400])

    @mcp.tool()
    def live_attribution_breakdown(
        brand_id: str,
        day: str | None = None,
        dimensions: list[str] | None = None,
    ) -> dict:
        """live.attribution.breakdown — attributed net sales by lt_channel / lt_campaign_id / lt_ad_id.

        Same serve.live_orders Tier A window as live_attribution_today. dimensions default
        to [lt_channel]. Use for Meta campaign accuracy on the open day."""
        try:
            return _ok(
                "live_attribution_breakdown",
                query_breakdown(brand_id, day, dimensions),
            )
        except Exception as exc:
            logger.warning("live_attribution_breakdown_failed", brand_id=brand_id, error=str(exc))
            return _err("live_attribution_breakdown", str(exc)[:400])

    @mcp.tool()
    def live_attribution_bars(brand_id: str, days: int = 28, end: str | None = None) -> dict:
        """live.attribution.bars — daily net_sales bars from serve.live_orders (rolling IST days)."""
        try:
            return _ok("live_attribution_bars", query_bars(brand_id, days=days, end=end))
        except Exception as exc:
            logger.warning("live_attribution_bars_failed", brand_id=brand_id, error=str(exc))
            return _err("live_attribution_bars", str(exc)[:400])

    @mcp.tool()
    def live_attribution_funnel(brand_id: str, day: str | None = None) -> dict:
        """live.attribution.funnel — IST-day website funnel from serve.live_funnel_hourly.

        Sessions / ATC / checkout / converted / purchases (atomic.events → live.funnel_sessions,
        refreshed ~30s). Use for Campaign Execution and realtime funnel reads — not Cube batch."""
        try:
            return _ok("live_attribution_funnel", query_funnel_today(brand_id, day))
        except Exception as exc:
            logger.warning("live_attribution_funnel_failed", brand_id=brand_id, error=str(exc))
            return _err("live_attribution_funnel", str(exc)[:400])
