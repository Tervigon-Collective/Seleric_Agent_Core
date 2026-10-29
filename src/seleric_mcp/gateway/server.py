"""MCP gateway: the only surface any LLM client talks to. Registers identical
tool schemas regardless of transport (stdio or streamable-http) — no
client-specific branches, which is what keeps this model-agnostic.

NOTE: Do not add ``from __future__ import annotations`` here. FastMCP 1.12
inspects parameter annotations with ``issubclass(..., Context)`` and crashes
when annotations are stringified (PEP 563).
"""

import asyncio
import json
import os
import re
import time
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import structlog
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from ..actions.broker import ActionBroker
from ..actions.executors.pipeboard import PipeboardExecutor
from ..actions.stores import ActionStore, IdempotencyStore
from ..ads.google.client import GoogleAdsApiClient
from ..ads.google.credentials import GoogleCredentialStore
from ..ads.google.tools import register_google_ads_tools
from ..ads.idempotency import AdsIdempotencyStore, OperationLog
from ..ads.meta.client import MetaAdsClient
from ..ads.meta.credentials import MetaCredentialStore
from ..ads.meta.tools import register_meta_ads_tools
from ..app.dataset_builder import DatasetBuilder, DatasetSpec, get_page, slice_rows, summary as dataset_summary
from ..app.dataset_store import DatasetError, DatasetStore
from ..app.insight_engine import explain as insight_explain
from ..app.models import FilterSpec, PlanError, QueryRequest, SortSpec, TimeRange
from ..app.query_planner import QueryPlanner
from ..app.result_store import ResultStore
from ..catalogue_service.loader import load_catalogue
from ..catalogue_service.value_index import ValueIndex
from ..catalogue_service.service import CatalogueService
from ..config import Settings
from ..observability.audit import AuditLog
from ..observability.logging import new_trace_id
from ..semantic_layer.cube_client import CubeClient
from ..semantic_layer.semantic_sql import run_semantic_sql, schema_from_meta, SqlValidationError
from ..storage.db import Database
from . import prompts as prompt_templates

logger = structlog.get_logger()

_CADENCE_LAG_RE = re.compile(r"T-(\d+)")


def _cadence_lag_days(cadence: str) -> int | None:
    """Expected data lag in days from a views.yaml expected_cadence string.
    'daily, T-1, IST' -> 1; hourly cadences -> 0. None means the cadence is
    unparseable and the view is never gated on freshness."""
    if not cadence:
        return None
    m = _CADENCE_LAG_RE.search(cadence)
    if m:
        return int(m.group(1))
    low = cadence.lower()
    if "hourly" in low:
        return 0
    if "daily" in low:
        return 1
    return None


class AppContext:
    """Wires every layer once; shared by all tools. All behavior tunables come
    from Settings (env-overridable) — nothing is fixed here."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.db = Database(settings.db_path)
        self._tool_call_times: dict[str, list[float]] = {}  # tool name -> [timestamp, ...]
        self.catalogue = CatalogueService(
            load_catalogue(settings.catalogue_dir),
            auto_threshold=settings.resolve_auto_threshold,
            ambiguous_threshold=settings.resolve_ambiguous_threshold,
            runner_up_margin=settings.resolve_runner_up_margin,
            serve_db=settings.serve_db,
        )
        self.cube = CubeClient(settings)
        self.result_store = ResultStore(
            self.db, ttl=timedelta(minutes=settings.result_ttl_minutes)
        )
        self.planner = QueryPlanner(
            self.catalogue,
            self.cube,
            self.result_store,
            default_brand_id=settings.default_brand_id or None,
        )
        self.datasets = DatasetStore(
            self.db,
            max_rows=settings.dataset_max_rows,
            max_bytes_per_brand=settings.dataset_max_bytes_per_brand,
        )
        self.dataset_builder = DatasetBuilder(
            self.planner,
            self.datasets,
            default_brand_id=settings.default_brand_id or None,
            latest_date=self.view_latest_date,
            part_row_cap=settings.dataset_part_row_cap,
        )
        self.values = ValueIndex(
            self.catalogue,
            self.cube,
            default_brand_id=settings.default_brand_id or None,
            window_days=settings.value_index_window_days,
            row_cap=settings.value_index_row_cap,
            ttl_s=settings.value_index_ttl_seconds,
            concurrency=settings.value_index_concurrency,
            fuzzy_threshold=settings.value_match_fuzzy_threshold,
            max_share=settings.value_match_max_share,
            db=self.db,
        )
        self.audit = AuditLog(self.db)
        self.broker = ActionBroker(
            settings=settings,
            catalogue=self.catalogue,
            cube=self.cube,
            executors={"pipeboard": PipeboardExecutor(settings)},
            action_store=ActionStore(self.db),
            idempotency=IdempotencyStore(
                self.db, window=timedelta(hours=settings.idempotency_window_hours)
            ),
            audit=self.audit,
        )
        # --- Meta Ads management layer (ads/meta/) ---
        self.meta_ads = MetaAdsClient(settings)
        self.meta_creds = MetaCredentialStore(settings)
        # --- Google Ads management layer (ads/google/) ---
        self.google_ads = GoogleAdsApiClient(settings)
        self.google_creds = GoogleCredentialStore(settings)
        self.ads_idempotency = AdsIdempotencyStore(
            self.db, window=timedelta(hours=settings.idempotency_window_hours)
        )
        self.ads_ops = OperationLog(self.db)
        self._freshness_cache: tuple[float, dict] | None = None
        self._view_latest_cache: dict[str, tuple[float, str | None]] = {}
        self._sql_schema_cache: tuple[float, dict[str, frozenset[str]]] | None = None

    async def sql_schema(self, ttl_s: float = 600.0) -> dict[str, frozenset[str]]:
        """Columns per governed view from Cube's /meta (what semantic_sql may name).
        Cached; an unreachable Cube returns the last schema or {} (then the
        keyword check in validate_semantic_sql still applies)."""
        cached = self._sql_schema_cache
        if cached and time.monotonic() - cached[0] < ttl_s:
            return cached[1]
        try:
            schema = schema_from_meta(await self.cube.meta())
        except Exception as exc:  # noqa: BLE001 - fall back to the cached/keyword check
            logger.warning("semantic_sql_schema_unavailable", error=repr(exc))
            return cached[1] if cached else {}
        self._sql_schema_cache = (time.monotonic(), schema)
        return schema

    @property
    def actor(self) -> str:
        # Single shared service token for MVP => single logical actor.
        return "service-token"

    def check_tool_call_rate(self, tool_name: str, max_calls: int = 4, window_seconds: int = 60) -> tuple[bool, str]:
        """Check if a tool has been called more than max_calls times in the last window_seconds.

        Returns (should_continue, message). If should_continue is False, the tool should fail with the message.
        """
        now = time.time()
        calls = self._tool_call_times.get(tool_name, [])
        # Keep only calls within the window
        calls = [t for t in calls if now - t < window_seconds]
        self._tool_call_times[tool_name] = calls + [now]

        if len(calls) >= max_calls:
            return (False,
                    f"{tool_name} called {len(calls) + 1} times in {window_seconds}s. "
                    "No metric supports your query. Use query_metrics to answer a different question, "
                    "or call final_result to report that the requested metric does not exist.")
        return (True, "")

    async def freshness_report(self) -> dict:
        ttl = self.settings.freshness_cache_ttl_seconds
        if self._freshness_cache and time.monotonic() - self._freshness_cache[0] < ttl:
            return self._freshness_cache[1]
        report: dict[str, Any] = {}
        for name, view in self.catalogue.cat.views.items():
            entry: dict[str, Any] = {"expected": view.freshness.model_dump()}
            if view.date_dimension:
                try:
                    res = await self.cube.load(
                        {
                            "dimensions": [f"{name}.{view.date_dimension}"],
                            "order": {f"{name}.{view.date_dimension}": "desc"},
                            "limit": 1,
                        }
                    )
                    if res.data:
                        entry["latest_data_at"] = res.data[0].get(f"{name}.{view.date_dimension}")
                    entry["cube_last_refresh"] = res.last_refresh_time
                except Exception as exc:
                    entry["error"] = f"unavailable: {exc}"
            report[name] = entry
        payload = {"views": report, "catalogue_version": self.catalogue.version}
        self._freshness_cache = (time.monotonic(), payload)
        return payload

    def _translate_probe_filters(self, view_name: str, filters: list[dict] | None) -> list[dict]:
        """Map the request's brand filter to a Cube member filter for one view —
        same member mapping the planner uses. Freshness is a property of a
        brand's pipeline, so only ``brand_id`` scopes the probe: a content filter
        (payment_method = other) narrows to a slice whose newest row can be weeks
        old on a pipeline that loaded today, and probing that slice refused live
        queries as stale_data (thread_e75c2615). Unknown dimensions are skipped;
        a probe is never stiffer than the query it guards."""
        out: list[dict] = []
        for f in filters or []:
            dim = self.catalogue.resolve_dimension(str(f.get("dimension") or ""))
            if dim is None or dim.id != "brand_id" or view_name not in dim.views:
                continue
            entry: dict = {"member": dim.views[view_name], "operator": f["operator"]}
            values = f.get("values")
            if values:
                entry["values"] = values
            out.append(entry)
        return out

    async def view_latest_date(self, view_name: str, brand_key: str) -> str | None:
        """Newest date a view holds for one brand (the stale-data probe), for dataset watermarks."""
        probe = [{"dimension": "brand_id", "operator": "equals", "values": [brand_key]}] if brand_key else None
        return await self._latest_data_date(view_name, self._translate_probe_filters(view_name, probe))

    async def _latest_data_date(
        self, view_name: str, filters: list[dict] | None = None
    ) -> str | None:
        """Latest value of the view's date dimension via a 1-row Cube probe
        (cached per view/filter-slice for freshness_cache_ttl_seconds). None
        when the view has no date dimension or the probe fails. Scoping the
        probe by the query's brand means a fresh brand cannot mask a stale
        pipeline for the brand actually being queried."""
        ttl = self.settings.freshness_cache_ttl_seconds
        key = view_name
        if filters:
            key = f"{view_name}\n{json.dumps(filters, sort_keys=True)}"
        cached = self._view_latest_cache.get(key)
        if cached and time.monotonic() - cached[0] < ttl:
            return cached[1]
        view = self.catalogue.cat.views.get(view_name)
        latest: str | None = None
        if view is not None and view.date_dimension:
            member = f"{view_name}.{view.date_dimension}"
            try:
                res = await self.cube.load(
                    {
                        "dimensions": [member],
                        "filters": filters or [],
                        "order": {member: "desc"},
                        "limit": 1,
                    }
                )
                if res.data:
                    latest = res.data[0].get(member)
            except Exception:
                latest = None
        self._view_latest_cache[key] = (time.monotonic(), latest)
        return latest

    async def stale_views(
        self, metric_ids: list[str], filters: list[dict] | None = None
    ) -> dict[str, dict]:
        """Fail-closed freshness gate: map of view -> staleness detail for every
        view backing the requested metrics whose latest data date is POSITIVELY
        known to be older than its cadence allows (+ grace). Only the views
        actually queried are probed. Views whose freshness could not be
        determined (probe error, unparseable cadence, no date dimension) are
        NOT blocked — only confirmed staleness refuses, so a transient Cube
        hiccup cannot take every metric down."""
        if not self.settings.freshness_enforcement:
            return {}
        views_needed: dict[str, list[str]] = {}
        for mid in metric_ids:
            resolved = self.catalogue.resolve_metric_id(mid)
            canonical = resolved[0] if resolved else mid
            m = self.catalogue.get_metric(canonical)
            if m is not None:
                views_needed.setdefault(m.cube_mapping.view, []).append(canonical)
        if not views_needed:
            return {}
        today_ist = datetime.now(ZoneInfo("Asia/Kolkata")).date()
        stale: dict[str, dict] = {}
        for view_name, mids in views_needed.items():
            view = self.catalogue.cat.views.get(view_name)
            if view is None:
                continue
            cadence = view.freshness.expected_cadence if view.freshness else ""
            lag = _cadence_lag_days(cadence)
            if lag is None:
                continue
            latest_raw = await self._latest_data_date(
                view_name, self._translate_probe_filters(view_name, filters)
            )
            if not latest_raw:
                continue
            try:
                latest = date.fromisoformat(str(latest_raw)[:10])
            except ValueError:
                continue
            allowed = lag + self.settings.freshness_grace_days
            if (today_ist - latest).days > allowed:
                stale[view_name] = {
                    "metrics": mids,
                    "latest_data_at": str(latest_raw),
                    "expected_cadence": cadence,
                    "allowed_lag_days": allowed,
                    "days_behind": (today_ist - latest).days,
                }
        return stale


def _transport_security_from_env() -> TransportSecuritySettings | None:
    """DNS-rebinding allowlist for streamable-http behind nginx.

    FastMCP defaults to localhost-only Host checks when host=127.0.0.1.
    Set MCP_ALLOWED_HOSTS / MCP_ALLOWED_ORIGINS (comma-separated) for the
    public domain, e.g. mcp.seleric.com / https://mcp.seleric.com.
    """
    hosts_raw = os.getenv("MCP_ALLOWED_HOSTS", "").strip()
    origins_raw = os.getenv("MCP_ALLOWED_ORIGINS", "").strip()
    if not hosts_raw and not origins_raw:
        return None
    hosts = [h.strip() for h in hosts_raw.split(",") if h.strip()]
    origins = [o.strip() for o in origins_raw.split(",") if o.strip()]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts or ["127.0.0.1:*", "localhost:*", "[::1]:*"],
        allowed_origins=origins,
    )


def build_server(settings: Settings) -> FastMCP:
    ctx = AppContext(settings)
    transport_security = _transport_security_from_env()
    mcp = FastMCP(
        "seleric-mcp",
        instructions=prompt_templates.NO_HALLUCINATION_GUARD,
        # Bind identity for security defaults; uvicorn --host still controls listen addr.
        host="0.0.0.0" if transport_security is not None else "127.0.0.1",
        transport_security=transport_security,
    )

    def _log_call(tool: str, **fields: Any) -> str:
        trace_id = new_trace_id()
        logger.info("tool_call", tool=tool, trace_id=trace_id, **fields)
        # Any traffic (incl. health probes) keeps every brand's value index
        # built; a persisted snapshot already serves requests meanwhile.
        ctx.values.warm_all()
        return trace_id

    def _is_zero_result(result: dict, measures: list[str]) -> bool:
        rows = result.get("rows") or []
        for row in rows:
            for m in measures:
                v = row.get(m)
                try:
                    if v is not None and float(v) != 0:
                        return False
                except (TypeError, ValueError):
                    return False
        return True

    async def _flag_missing_filter_values(result: Any, request: QueryRequest) -> None:
        """A zero/empty result filtered on a value that does not occur in that
        dimension (Cube returns a 0 row for it) is marked, with where the value
        does occur. Non-zero results are never touched: they prove the value
        exists."""
        if not isinstance(result, dict) or result.get("error"):
            return
        view = (result.get("provenance") or {}).get("cube_view")
        if not view or not _is_zero_result(result, list(request.measures)):
            return
        brand = ctx.values.default_brand_id
        checks: list[tuple[str, list[str]]] = []
        for f in request.filters:
            dim = ctx.catalogue.resolve_dimension_id(f.dimension) or f.dimension
            values = [str(v) for v in (f.values or [])]
            if dim == "brand_id":
                if f.operator == "equals" and values:
                    brand = values[0]
                continue
            if f.operator == "equals":
                checks.append((dim, values))
        missing = await ctx.values.verify_filter_values(brand, view, checks)
        if not missing:
            return
        result["value_not_found"] = missing
        warnings = result.setdefault("warnings", [])
        for m in missing:
            where = "; ".join(f"{x['dimension']} ({x['view']}): {', '.join(x['values'])}" for x in m["found_in"])
            warnings.append(
                f"{', '.join(m['values'])} does not occur in {m['dimension']} on {m['view']} "
                f"(checked live) — the 0/empty result reflects that, not zero activity."
                + (f" The data records it in: {where}." if where else " It is not recorded in any dimension.")
            )

    def _check_metric_scopes(metric_ids: list[str]) -> dict | None:
        """Enforce access_policy.scopes (declared on every catalogue metric)
        against the caller's granted scopes — mirrors the existing check for
        actions (actions/broker.py: scopes_required <= caller_scopes), which
        previously had no metrics_query/metrics_drilldown equivalent despite
        every metric declaring a scopes list. Returns an access-denied payload
        if any requested metric requires a scope the caller doesn't have;
        None if authorized. Unknown metric ids are skipped here — QueryPlanner
        raises its own clear PlanError for those.

        NOTE: access_policy.roles_allowed (e.g. net_profit: [exec, finance])
        is NOT enforced here — this deployment is a single shared
        service-token actor (see AppContext.actor) with no per-caller role
        identity to check it against. roles_allowed stays informational/
        documentation-only until this service authenticates individual users
        rather than one shared token; only the scopes-based check below is a
        real enforcement point today.
        """
        denied: dict[str, list[str]] = {}
        for mid in metric_ids:
            resolved = ctx.catalogue.resolve_metric_id(mid)
            canonical = resolved[0] if resolved else mid
            m = ctx.catalogue.get_metric(canonical)
            if m is None:
                continue
            missing = sorted(set(m.access_policy.scopes) - ctx.settings.caller_scopes)
            if missing:
                denied[canonical] = missing
        if not denied:
            return None
        return {
            "error": "Caller lacks required scopes for one or more requested metrics.",
            "missing_scopes_by_metric": denied,
            "caller_scopes": sorted(ctx.settings.caller_scopes),
        }

    def _resolve_module(param: str | None) -> tuple[str | None, dict | None]:
        """Effective module = the config pin (gateway.module) if set, else the
        per-call ``param``, else None (unscoped). A per-call module that
        contradicts a pin is refused. Returns (effective_module, refusal)."""
        pinned = ctx.settings.module or None
        holders = _modules_holding(param)
        if len(holders) == 1:
            param = holders[0]  # a view name passed as the module: the one module that serves the view
        if pinned:
            if param and param != pinned:
                return None, {
                    "error": (
                        f"This MCP instance is pinned to module '{pinned}'; the "
                        f"requested module '{param}' is not allowed."
                    ),
                    "pinned_module": pinned,
                }
            return pinned, None
        return (param or None), None

    def _modules_holding(name: str | None) -> list[str]:
        """The modules that serve view ``name``, when ``name`` is a view id and not a module id."""
        if not name or ctx.catalogue.get_module(name) is not None or name not in ctx.catalogue.cat.views:
            return []
        return sorted(m.id for m in ctx.catalogue.list_modules() if name in ctx.catalogue.module_views(m.id))

    def _unknown_module(module: str) -> dict | None:
        """Access-denied payload if ``module`` is not a known module id."""
        if ctx.catalogue.get_module(module) is not None:
            return None
        holders = _modules_holding(module)
        return {
            "error": f"Unknown module '{module}'." + (
                f" '{module}' is a view, not a module; it is served by modules {', '.join(holders)}: pass one of them."
                if holders else ""),
            "valid_modules": [m.id for m in ctx.catalogue.list_modules()],
        }

    def _check_metric_module(metric_ids: list[str], module: str) -> dict | None:
        """Enforce module scope: refuse any requested metric that does not
        resolve to a metric on one of the module's allowed views. Mirrors
        _check_metric_scopes — returns a structured denial, or None if every
        metric is in scope."""
        out = sorted(
            {mid for mid in metric_ids if not ctx.catalogue.is_metric_in_module(mid, module)}
        )
        if not out:
            return None
        return {
            "error": (
                f"One or more requested metrics are outside module '{module}'. "
                "This module can only query its own domain's metrics."
            ),
            "module": module,
            "out_of_module_metrics": out,
            "module_metrics": sorted(ctx.catalogue.module_metric_ids(module)),
        }

    def _stale_refusal(stale: dict[str, dict]) -> dict:
        """Structured fail-closed refusal for stale data. The agent must relay
        the refusal, not invent numbers."""
        return {
            "error": "stale_data",
            "policy": "fail_closed",
            "detail": (
                "Data behind one or more requested metrics is older than its "
                "freshness SLA allows; numeric answers are refused until the "
                "pipeline catches up. Tell the user which views are stale and "
                "as-of when data is available — do not estimate values."
            ),
            "stale_views": stale,
        }

    # ---------------- catalogue tools ----------------

    @mcp.tool()
    def catalogue_search_metrics(query: str, module: str | None = None) -> dict:
        """Resolve business language (e.g. 'topline', 'MER') to canonical
        catalogue metric ids. Always call this before metrics_query when the
        user's term hasn't been resolved yet. Returns matches with the view
        and supported dimensions; unknown terms return suggestions only.

        Empty query (or whitespace) lists every queryable metric — this is the
        catalogue bootstrap listing (supported_dimensions included). Prefer
        catalogue_list_metrics / catalogue_bootstrap when warming a cache.

        Pass module=<id> (see modules_list — e.g. webanalytics, commerce,
        attribution) to restrict results to one dashboard module's metrics. If
        this instance is pinned to a module, that scope is always applied."""
        _log_call("catalogue_search_metrics", query=query, module=module)
        effective, refusal = _resolve_module(module)
        if refusal:
            return refusal
        if effective is not None:
            unknown = _unknown_module(effective)
            if unknown:
                return unknown
        return ctx.catalogue.search(query, module=effective).model_dump()

    @mcp.tool()
    def catalogue_list_metrics(module: str | None = None) -> dict:
        """List every queryable catalogue metric with view and supported_dimensions.

        Use this (or catalogue_search_metrics with an empty query) to warm an
        agent catalogue cache. Grain lives on each match's supported_dimensions
        — do not require a view first. Pass module=<id> to scope.

        NOTE: Metrics are per-grain (daily, per product, per customer, per campaign).
        There is no single metric for "growth", "acceleration", "trend", or
        "period-over-period change" — those require 2+ queries + calculation.
        For questions about changes over time, ask for the metric at two periods
        (e.g., "product_net_revenue in Aug" and "product_net_revenue in Sep")
        and describe the delta calculation."""
        _log_call("catalogue_list_metrics", module=module)
        # Optional loop breaker (settings.list_metrics_rate_limit calls / 60 s, shared by all callers);
        # 0 = off.
        limit = ctx.settings.list_metrics_rate_limit
        if limit > 0:
            should_continue, message = ctx.check_tool_call_rate(
                "catalogue_list_metrics", max_calls=limit, window_seconds=60
            )
            if not should_continue:
                return {"error": message, "success": False}
        effective, refusal = _resolve_module(module)
        if refusal:
            return refusal
        if effective is not None:
            unknown = _unknown_module(effective)
            if unknown:
                return unknown
        return ctx.catalogue.list_metrics(module=effective).model_dump()

    @mcp.tool()
    def catalogue_bootstrap(module: str | None = None) -> dict:
        """One-shot catalogue warm: queryable metrics (with supported_dimensions),
        slim dimension index (id, aliases, views, products), and ontology
        grain_defaults. Prefer this over an empty search when the agent cache
        is cold."""
        _log_call("catalogue_bootstrap", module=module)
        effective, refusal = _resolve_module(module)
        if refusal:
            return refusal
        if effective is not None:
            unknown = _unknown_module(effective)
            if unknown:
                return unknown
        return ctx.catalogue.bootstrap(module=effective)

    @mcp.tool()
    def catalogue_get_metric(metric_id: str, module: str | None = None) -> dict:
        """Full catalogue definition for one metric id: formula, cube mapping,
        dimensions/filters, owner, access policy, freshness, caveats, plus an
        ``openmetadata`` block (data product, entity cluster, related metrics).

        Pass a catalogue metric id (e.g. net_sales). Cube
        members from provenance (e.g. commerce.net_sales) are
        accepted and remapped, but NEVER pass cube_mapping.measure into
        metrics_query — always use the returned metric id / query_as.measures.
        """
        _log_call("catalogue_get_metric", metric_id=metric_id, module=module)
        effective, refusal = _resolve_module(module)
        if refusal:
            return refusal
        if effective is not None:
            unknown = _unknown_module(effective)
            if unknown:
                return unknown
        return _metric_definition(metric_id, effective)

    # Keys a fields= projection on catalogue_get_metrics always keeps.
    _ALWAYS_KEPT_FIELDS = ("id", "queryable", "query_as", "resolved_from", "resolution_notice")
    _MAX_BATCH_METRICS = 10

    @mcp.tool()
    def catalogue_get_metrics(
        metric_ids: list[str],
        module: str | None = None,
        fields: list[str] | None = None,
    ) -> dict:
        """Batch form of catalogue_get_metric: full definitions for up to 10
        metric ids in ONE call. Use this whenever a question needs more than
        one metric's dimensions/filters/formula/caveats — do not chain
        catalogue_get_metric, and do not dump the whole catalogue.

        Returns {metrics: {canonical_id: definition}, errors: {id: error}}.
        One unknown or out-of-module id does not fail the batch. Aliases and
        Cube members are remapped (resolved_from is set) and duplicates are
        collapsed.

        Pass fields=[...] to keep only those top-level keys per metric, e.g.
        fields=["supported_dimensions", "supported_filters", "formula", "unit"]
        for query planning. id, queryable and query_as are always kept.
        """
        _log_call("catalogue_get_metrics", metric_ids=metric_ids, module=module, fields=fields)
        effective, refusal = _resolve_module(module)
        if refusal:
            return refusal
        if effective is not None:
            unknown = _unknown_module(effective)
            if unknown:
                return unknown
        ids = list(dict.fromkeys(mid for mid in (metric_ids or []) if mid))
        if not ids:
            return {"error": "metric_ids must contain at least one metric id."}
        if len(ids) > _MAX_BATCH_METRICS:
            return {
                "error": (
                    f"Too many metric ids ({len(ids)}); at most {_MAX_BATCH_METRICS} "
                    "per call. Split the request."
                ),
            }
        metrics: dict[str, dict] = {}
        errors: dict[str, dict] = {}
        warnings: list[str] = []
        for mid in ids:
            out = _metric_definition(mid, effective)
            if "error" in out:
                errors[mid] = out
                continue
            canonical = out["id"]
            if canonical in metrics:
                continue
            out.pop("catalogue_version", None)
            if fields:
                missing = [f for f in fields if f not in out and f not in _ALWAYS_KEPT_FIELDS]
                for f in missing:
                    msg = f"Unknown field '{f}' ignored."
                    if msg not in warnings:
                        warnings.append(msg)
                keep = set(fields) | set(_ALWAYS_KEPT_FIELDS)
                out = {k: v for k, v in out.items() if k in keep}
            metrics[canonical] = out
        result: dict[str, Any] = {
            "metrics": metrics,
            "errors": errors,
            "catalogue_version": ctx.catalogue.version,
        }
        if warnings:
            result["warnings"] = warnings
        return result

    def _metric_definition(metric_id: str, effective: str | None) -> dict:
        """Full definition for one metric id (shared by catalogue_get_metric
        and catalogue_get_metrics). Returns an error dict for unknown or
        out-of-module ids."""
        looked_up = ctx.catalogue.lookup_metric(metric_id)
        if looked_up is None:
            result = ctx.catalogue.search(metric_id)
            return {
                "error": f"Unknown metric '{metric_id}'",
                "suggestions": [s.id for s in result.matches] + result.suggestions,
            }
        m, alias_notice = looked_up
        canonical_id = m.id
        if effective is not None:
            denied = _check_metric_module([canonical_id], effective)
            if denied:
                return denied
        freshness = ctx.catalogue.freshness(m.cube_mapping.view)
        out = {
            **m.model_dump(),
            "freshness": freshness,
            "catalogue_version": ctx.catalogue.version,
            "queryable": m.is_queryable,
            # Agent-facing: use these ids in metrics_query — not cube_mapping.
            "query_as": {"measures": [m.id]} if m.is_queryable else {"measures": []},
        }
        om_block = ctx.catalogue.metric_om_context(canonical_id)
        if om_block:
            out["openmetadata"] = om_block
        if alias_notice:
            out["resolved_from"] = metric_id
            out["resolution_notice"] = alias_notice
        return out

    @mcp.tool()
    def catalogue_list_dimensions(view: str | None = None, query: str | None = None) -> dict:
        """Valid dimensions/filters for a Cube view, or a grain-first search
        by English term when the view is not yet known.

        Pass ``view`` (e.g. commerce_orders) to list that view's dimensions.
        Pass ``query`` without ``view`` for grain-first questions ("channel
        wise", "by city") so you are not stuck needing a view first. Pass both
        to filter one view's dimensions by term. Omit both to list the full
        dimension index (bootstrap).

        Use each dimension's catalogue ``id`` (e.g. shipping_region) in
        metrics_query dimensions/filters — not the views[view] Cube member.
        """
        _log_call("catalogue_list_dimensions", view=view, query=query)
        if view and view not in ctx.catalogue.cat.views:
            return {
                "error": f"Unknown view '{view}'",
                "valid_views": sorted(ctx.catalogue.cat.views),
            }
        return {
            "view": view,
            "query": query,
            "dimensions": [
                d.model_dump() for d in ctx.catalogue.list_dimensions(view=view, query=query)
            ],
            "note": "Pass dimension id (not views[*] Cube members) to metrics_query.",
            "catalogue_version": ctx.catalogue.version,
        }

    @mcp.tool()
    def catalogue_resolve_dimension(text: str) -> dict:
        """Resolve grain language (e.g. 'channel', 'last-touch channel',
        'channel wise report') to catalogue dimension id(s). Returns resolved
        | ambiguous | unknown — never a metric. Ambiguous candidates include
        products, views, value spaces, and metrics whose supported_dimensions
        include the dim. Bare 'channel' is ambiguous (channel vs
        acquisition_channel vs finance_channel); do not silently pick one. Apply
        ontology grain_defaults when no measure is named."""
        _log_call("catalogue_resolve_dimension", text=text)
        return ctx.catalogue.resolve_dimension_term(text).model_dump()

    @mcp.tool()
    def catalogue_resolve_term(text: str, kind: str | None = None) -> dict:
        """Resolve a single business term. Default kind is metric.

        Pass kind=dimension to resolve grain language (same as
        catalogue_resolve_dimension). Returns a typed result: resolved |
        definition_only | ambiguous | unknown. Weak matches are never silently
        resolved. kind=dimension never returns a metric."""
        _log_call("catalogue_resolve_term", text=text, kind=kind)
        return ctx.catalogue.resolve_term(text, kind=kind).model_dump()

    @mcp.tool()
    async def catalogue_resolve_values(text: str, brand_id: str | None = None, axes_only: bool = False) -> dict:
        """Resolve the words of a question to values that exist in the data
        (a source, campaign, product or city name -> the dimension and exact
        values that hold it). Learned from Cube, not
        declared: every categorical dimension's live values over a rolling
        window. Returns, per matched term, the dimensions/views holding it, the
        matching values with volume and match type (exact|token|fuzzy|contains|
        abbreviation), the dimension's top values, and metrics on that view.
        Candidates only — the caller decides which apply. status='warming' while
        the index for this brand is first being built. axes_only=True returns just
        the axes the text's own words set (no value matching)."""
        _log_call("catalogue_resolve_values", text=text, brand_id=brand_id, axes_only=axes_only)
        axes = ctx.catalogue.question_axes(text)  # semantic v2: axes the question's own words set
        if axes_only:
            return {"status": "ok", "terms": [], "unmatched_terms": [], "axes": axes}
        brand = brand_id or ctx.values.brand_in_text(text) or ctx.values.default_brand_id
        snap = await ctx.values.get(brand, wait_s=4.0)
        if snap is None:
            return {"status": "warming", "brand_id": brand, "terms": [], "unmatched_terms": [], "axes": axes}
        # Matching every n-gram against the whole index is CPU work (1-4 s): off the event loop, so concurrent
        # missions' queries are not queued behind it (live 2026-10-08: three at once pushed it past the agent's
        # 6 s budget and a mission lost its named product filter).
        resolved = await asyncio.to_thread(ctx.values.resolve, text, snap)
        return {**resolved, "axes": axes}

    @mcp.tool()
    def catalogue_resolve_concept(text: str, axes: dict | None = None) -> dict:
        """Resolve a business concept + axis selection to exactly ONE metric.

        The deterministic resolution path (prefer over catalogue_search_metrics for
        analytical questions). Give the concept phrase (e.g. "revenue", "orders",
        "ad spend") and optionally an explicit axis selection, e.g.
        axes={"basis":"net","scope":"company","attribution":"channel"}. Unspecified
        axes take their declared default and are reported in defaults_applied —
        disclose them to the user. Axes: basis(net/gross/total), scope(company/
        shopify/product/all_channels), attribution(none/last_touch/channel/platform),
        platform(all/meta/google), grain, plus concept-specific axes.

        Returns one of:
          - resolved_concept: {metric_id, axes, defaults_applied, filter,
            used_fallback, draft, note, disambiguation}. Query metrics_query with
            metric_id (apply `filter`). If draft=true or a note is present, state
            the caveat. If disambiguation is set (e.g. attributed vs P&L revenue),
            surface it when the axis was defaulted.
          - unsupported_concept: {reason, nearest_metrics} — do not substitute a
            metric; tell the user what is unsupported or ask for the missing axis.
          - unknown_concept: {suggestions} — fall back to catalogue_search_metrics.
        """
        _log_call("catalogue_resolve_concept", text=text, axes=axes)
        return ctx.catalogue.resolve_concept(text, axes).model_dump()

    @mcp.tool()
    def catalogue_get_ontology(module: str | None = None) -> dict:
        """Business ontology snapshot: domains, data products, entity clusters
        (related catalogue metrics), grain/date axes, attribution boundary,
        grain-first defaults.

        Pass module=<id> (see modules_list) to scope to one dashboard module's
        domains. If this instance is pinned to a module, that scope is always
        applied. Contains no metric values — Cube/metrics_query executes numbers.
        """
        _log_call("catalogue_get_ontology", module=module)
        effective, refusal = _resolve_module(module)
        if refusal:
            return refusal
        if effective is not None:
            unknown = _unknown_module(effective)
            if unknown:
                return unknown
        return ctx.catalogue.get_ontology(effective)

    @mcp.tool()
    def catalogue_related_metrics(metric_id: str, module: str | None = None) -> dict:
        """Entity-cluster neighbors of a catalogue metric: other catalogue ids
        in the same business object, plus related glossary terms. Use this to
        see which metrics share a grain/object (e.g. orders with returned_orders)
        without treating glossary relatedness as causality.
        """
        _log_call("catalogue_related_metrics", metric_id=metric_id, module=module)
        effective, refusal = _resolve_module(module)
        if refusal:
            return refusal
        if effective is not None:
            unknown = _unknown_module(effective)
            if unknown:
                return unknown
        resolved = ctx.catalogue.resolve_metric_id(metric_id)
        if resolved is None:
            result = ctx.catalogue.search(metric_id)
            return {
                "error": f"Unknown metric '{metric_id}'",
                "suggestions": [s.id for s in result.matches] + result.suggestions,
            }
        canonical_id, alias_notice = resolved
        if effective is not None:
            denied = _check_metric_module([canonical_id], effective)
            if denied:
                return denied
        out = ctx.catalogue.related_metrics(canonical_id)
        if alias_notice:
            out["resolved_from"] = metric_id
            out["resolution_notice"] = alias_notice
        return out

    @mcp.tool()
    def catalogue_resolve_brand(text: str) -> dict:
        """Resolve a brand name/code to brand_id for metrics_query filters.
        Default brand is Tilting Heads (20) when the user does not name one.
        When they say Sniff Theory / Urthend / Mannmore / Billy / etc., resolve
        here and pass filters=[{dimension:'brand_id', operator:'equals',
        values:[brand_id]}]. Never invent a brand_id."""
        _log_call("catalogue_resolve_brand", text=text)
        out = ctx.catalogue.resolve_brand(text).model_dump()
        # A resolved brand that is only partially represented in serve must carry
        # its caveat, or the agent will answer a P&L question for a tenant whose
        # revenue side is not in this warehouse.
        bid = out.get("brand_id")
        if bid:
            b = next((x for x in ctx.catalogue.list_brands(include_test=True) if x.id == bid), None)
            if b is not None and b.scope_note:
                out["scope_note"] = b.scope_note
        return out

    @mcp.tool()
    def catalogue_list_brands() -> dict:
        """List active brands the agent can query (id, name, code, aliases).
        Default brand is Tilting Heads unless the user names another."""
        _log_call("catalogue_list_brands")
        default = ctx.catalogue.default_brand()
        return {
            "default_brand_id": (
                ctx.catalogue.cat.brands.default_brand_id if ctx.catalogue.cat.brands else "20"
            ),
            "default_brand_name": default.name if default else "Tilting Heads",
            "brands": [b.model_dump() for b in ctx.catalogue.list_brands()],
            "catalogue_version": ctx.catalogue.version,
        }

    @mcp.tool()
    def modules_list() -> dict:
        """List dashboard modules (data-access scopes) the caller can target.
        Pass a module id as the `module` argument to metrics_query /
        metrics_drilldown / catalogue_search_metrics to scope a call to that
        module's data — out-of-module metrics are then refused. Each module
        reports its business domains, allowed cube views, and metric count. If
        this instance is pinned to one module, `active_module` names it and that
        module is forced on every call regardless of the argument."""
        _log_call("modules_list")
        return {
            "modules": [m.model_dump() for m in ctx.catalogue.list_modules()],
            "active_module": ctx.settings.module or None,
            "note": (
                "Pass module=<id> to scope a query to a dashboard module. Omit "
                "for unscoped access unless this instance is pinned."
            ),
            "catalogue_version": ctx.catalogue.version,
        }

    # ---------------- metrics tools ----------------

    @mcp.tool()
    async def metrics_query(
        measures: list[str],
        time_range: dict,
        dimensions: list[str] | None = None,
        filters: list[dict] | None = None,
        granularity: str = "none",
        grain: str | None = None,
        compare_period: str | None = None,
        sort: list[dict] | None = None,
        limit: int | None = None,
        module: str | None = None,
        date_axis: str | None = None,
    ) -> dict:
        """THE only path to numeric data. measures = catalogue metric ids
        (from catalogue_search_metrics), not raw cube members. Cube members
        like commerce.net_sales are auto-mapped when possible, but always
        prefer catalogue ids (net_sales, orders). A retired id is rejected with
        its replacement (and any filter to add) named: use that. One id per
        number: a platform / channel / brand slice is a filter or dimension on
        it (Meta ad spend = ad_spend filtered ad_platform equals meta), never a
        separate id. Sales, orders, profit and ROAS are ORDER-date by default;
        the pnl_* ids are the Finance P&L on event date (use only when asked).
        dimensions / filters.dimension / sort.field are also catalogue ids
        (e.g. shipping_region), not view.qualified members. time_range is
        {"preset": "last_30d"} (today|yesterday|last_7d|last_30d|last_90d|
        this_month|last_month) or {"start": "YYYY-MM-DD", "end": "YYYY-MM-DD"}.
        filters entries: {"dimension": <id>, "operator": "gt", "values":
        [...]}. operator is one of equals|notEquals|contains|gt|gte|lt|lte|
        set|notSet (aliases greater_than/less_than are accepted and mapped to
        gt/lt). granularity: hour|day|week|month|none (hour = intraday buckets,
        only on views with a timestamp axis such as commerce_orders for
        orders/total_sales; do NOT hand-roll hourly by pulling raw rows).
        compare_period:
        previous_period|previous_year. sort entries: {"field": <metric_id or
        dimension_id used in this query>, "direction": "asc"|"desc"} — for
        "top N" / "bottom N" questions, sort by the relevant metric desc/asc
        and set limit=N; omit limit for the full result set (no default row
        cap). Without sort, row order is unspecified except when a time
        granularity is set (defaults to ascending by date). Metrics on
        different views are run as parallel single-view queries and returned
        with composed=true and a parts[] array — narrate each part separately
        (do not join across views). Same-view metrics return the usual rows +
        provenance. Top sales by state with order count: measures=[net_sales,
        orders], dimensions=[shipping_region], sort by net_sales desc.
        Quote provenance freshness when presenting numbers. module=<id> (see
        modules_list) scopes this call to one dashboard module and refuses any
        measure outside it; a pinned instance forces its module regardless.
        date_axis (semantic v3 catalogue only): "order_date" (default — the
        orders placed in the period, outcomes as of now) or "event_date" (the
        same metric with cancels / RTO / returns on the day they happen, e.g.
        "returns processed in September"; an Undated member is returned beside
        the dated rows). One axis per query. Cohort-defined metrics (return /
        cancel / RTO rate, repeat rate, LTV, net AOV, allocated product-ad
        metrics) refuse event_date and say what to use. Ads, web and cash
        metrics ignore it and say so. The answer names the axis applied
        (`date_axis`, `date_axis_applied`); state it in the first line."""
        trace_id = _log_call("metrics_query", measures=measures, module=module)
        # `grain` is the natural word an agent reaches for; accept it as an alias so
        # it is never silently dropped (would return the default daily/none bucket).
        if grain is not None and granularity == "none":
            granularity = grain
        denial = _check_metric_scopes(measures)
        if denial:
            logger.warning("metrics_query_denied", trace_id=trace_id, measures=measures)
            return denial
        effective_module, mod_refusal = _resolve_module(module)
        if mod_refusal:
            return mod_refusal
        if effective_module is not None:
            unknown = _unknown_module(effective_module)
            if unknown:
                return unknown
            mod_denial = _check_metric_module(measures, effective_module)
            if mod_denial:
                logger.warning(
                    "metrics_query_module_denied",
                    trace_id=trace_id,
                    measures=measures,
                    module=effective_module,
                )
                return mod_denial
        stale = await ctx.stale_views(measures, filters or [])
        if stale:
            logger.warning("metrics_query_stale_blocked", trace_id=trace_id, stale_views=list(stale))
            return _stale_refusal(stale)
        try:
            request = QueryRequest(
                measures=measures,
                dimensions=dimensions or [],
                filters=[FilterSpec.model_validate(f) for f in (filters or [])],
                time_range=TimeRange.model_validate(time_range),
                granularity=granularity,  # type: ignore[arg-type]
                compare_period=compare_period,  # type: ignore[arg-type]
                sort=[SortSpec.model_validate(s) for s in (sort or [])],
                limit=limit,
                date_axis=date_axis,  # type: ignore[arg-type]
            )
            result = await ctx.planner.run(request)
            await _flag_missing_filter_values(result, request)
            return result
        except PlanError as e:
            return e.to_payload()
        except Exception as e:
            # Cube read-timeouts / asyncio TimeoutError stringify to "" — keep the
            # type + repr fallback so the model (and the UI) get a real message,
            # and log the traceback (not just str) for diagnosis.
            logger.error("metrics_query_failed", trace_id=trace_id, error=repr(e), exc_info=True)
            return {"error": f"{type(e).__name__}: {str(e).strip() or repr(e)}"}

    @mcp.tool()
    async def build_dataset_query(
        action: str = "build",
        measures: list[str] | None = None,
        time_range: dict | None = None,
        dimensions: list[str] | None = None,
        filters: list[dict] | None = None,
        grain: str = "day",
        date_axis: str | None = None,
        include_partial_hour: bool = False,
        name: str | None = None,
        handle: str | None = None,
        columns: list[str] | None = None,
        offset: int = 0,
        limit: int | None = None,
        window: dict | None = None,
        where: list[dict] | None = None,
        save: bool = False,
        module: str | None = None,
    ) -> dict:
        """Build ONE aligned table from several catalogue metrics (ads, sessions, orders,
        returns ...) on a shared time key and shared dimensions, keep it on the server until
        deleted, and page it back for analysis. Use it when an answer needs metrics from
        different sources side by side (spend vs sessions vs orders by hour or day, a diagnosis
        cohort, intraday questions); use metrics_query for a single figure or one-view
        breakdown. action:
        - build (default): measures = catalogue metric ids, time_range as in metrics_query,
          dimensions / filters = catalogue dimension ids, grain = hour | day (IST), optional
          date_axis, include_partial_hour (the current hour is left out by default), name.
          Returns handle, column schema (role, source view, date axis, unit), preview, stats,
          per-source latest complete bucket and freshness, notes and limitations. Dimensions
          must be available on every metric's view, else the build is refused (code
          unalignable). A null cell is missing data (after the source's last bucket, or a
          non-additive measure with no rows); 0 is a real zero. Too many rows is refused (code
          dataset_too_large): narrow the range, use grain day, drop a dimension.
        - get: handle, optional columns, offset, limit (default 1000, max 5000) -> rows, next_offset.
        - slice: handle plus columns / window {"start","end"} on the bucket / where
          [{"column": <dimension>, "values": [...]}]; save=true keeps the result as a new handle.
        - list: your datasets (this brand and module). delete: handle.
        Errors carry a stable code: invalid_spec, unalignable, unknown_handle,
        dataset_too_large, dataset_store_full. Quote the notes, the latest complete bucket and
        the limitations when presenting numbers."""
        trace_id = _log_call("build_dataset_query", action=action, measures=measures, module=module)
        effective_module, mod_refusal = _resolve_module(module)
        if mod_refusal:
            return mod_refusal
        if effective_module is not None:
            unknown = _unknown_module(effective_module)
            if unknown:
                return unknown
        module_key = effective_module or ""
        builder = ctx.dataset_builder
        try:
            if action == "build":
                if not measures or time_range is None:
                    raise DatasetError("invalid_spec", "build needs measures (catalogue metric ids) and time_range.")
                denial = _check_metric_scopes(measures)
                if denial:
                    return denial
                if effective_module is not None:
                    mod_denial = _check_metric_module(measures, effective_module)
                    if mod_denial:
                        return mod_denial
                stale = await ctx.stale_views(measures, filters or [])
                if stale:
                    return _stale_refusal(stale)
                spec = DatasetSpec(
                    measures=measures,
                    dimensions=dimensions or [],
                    filters=[FilterSpec.model_validate(f) for f in (filters or [])],
                    time_range=TimeRange.model_validate(time_range),
                    grain=grain,
                    date_axis=date_axis,
                    include_partial_hour=include_partial_hour,
                )
                return await builder.build(spec, module_key=module_key, name=name)
            if action == "list":
                # like metrics_query: no brand filter means the default brand
                return {"datasets": ctx.datasets.list(brand_key=builder.brand_key(filters), module_key=module_key)}
            # a handle is an unguessable id; a brand filter, when given, must match the brand it was built under
            brand_key = builder.brand_key(filters) if filters else None
            if not handle:
                raise DatasetError("invalid_spec", f"{action} needs a handle (action=list shows them).")
            if action == "delete":
                ctx.datasets.delete(handle, brand_key=brand_key, module_key=module_key)
                return {"deleted": handle}
            ds = ctx.datasets.get(handle, brand_key=brand_key, module_key=module_key)
            if action == "get":
                return get_page(ds, columns=columns, offset=offset, limit=limit)
            if action == "slice":
                rows, schema = slice_rows(ds, columns=columns, window=window, where=where)
                if save:
                    derived = ctx.datasets.save(
                        name=name or (f"{ds.name} (slice)" if ds.name else None),
                        brand_key=ds.brand_key,
                        module_key=ds.module_key,
                        request={**ds.request, "sliced_from": ds.handle, "window": window, "where": where},
                        schema=schema,
                        rows=rows,
                        provenance={**ds.provenance, "sliced_from": ds.handle},
                    )
                    return {**dataset_summary(derived), "query_id": derived.handle, "sliced_from": ds.handle}
                lim = min(max(limit or 1000, 1), 5000)
                return {
                    "query_id": ds.handle,
                    "handle": ds.handle,
                    "row_count": len(rows),
                    "returned": min(len(rows), lim),
                    "columns": schema,
                    "rows": rows[:lim],
                    "provenance": ds.provenance,
                }
            raise DatasetError("invalid_spec", f"Unknown action {action!r}; use build | get | slice | list | delete.")
        except DatasetError as e:
            return e.to_payload()
        except PlanError as e:
            return {**e.to_payload(), "code": "invalid_spec"}
        except Exception as e:
            logger.error("build_dataset_query_failed", trace_id=trace_id, error=repr(e), exc_info=True)
            return {"error": f"{type(e).__name__}: {str(e).strip() or repr(e)}", "code": "internal_error"}

    @mcp.tool()
    async def semantic_sql(
        sql: str, max_rows: int | None = None, brand_id: str | None = None, session_key: str | None = None
    ) -> dict:
        """READ-ONLY ad-hoc analysis via Cube Core's Semantic SQL (Postgres
        protocol). Use when metrics_query cannot express the derivation (e.g.
        multi-level CTEs, cross-view ratios, window functions). Rules:
        single SELECT statement only; no DDL/DML; no dangerous functions; must
        reference governed Cube view members or MEASURE(); rows capped at
        5000 (50k hard max); 30s statement timeout. Prefer metrics_query for
        certified business metrics — numbers from here still route through
        Cube's governed model, never raw ClickHouse. Returns {data, columns,
        row_count, elapsed_ms, query_sha, limited} plus freshness/provenance.
        brand_id scopes EVERY cube/view in the query to that brand (enforced by
        Cube, not by your WHERE clause); omitted -> the default brand. A cube
        without a brand_id member cannot be brand-scoped, so it is not queryable
        here — use the views that carry its attributes as columns. Tables and
        columns are checked against Cube's schema before anything runs; an
        invalid name comes back with that view's columns and the closest
        matches. session_key (the caller's mission id) scopes the rate limit to
        one mission instead of every caller sharing the service token."""
        trace_id = _log_call("semantic_sql", sql_len=len(sql or ""), brand_id=brand_id)
        key = f"semantic_sql:{session_key}" if session_key else "semantic_sql"
        allowed, _ = ctx.check_tool_call_rate(key, max_calls=6, window_seconds=60)
        if not allowed:
            logger.warning("semantic_sql_rate_limited", trace_id=trace_id, session_key=session_key)
            return {
                "error": (
                    "semantic_sql rate limit: more than 6 calls in 60s for this mission. Answer "
                    "from the results you already have, or use metrics_query for certified metrics."
                ),
                "retryable": False,
            }
        try:
            schema = await ctx.sql_schema()
            result = await run_semantic_sql(
                sql, ctx.settings, max_rows=max_rows, brand_id=brand_id, schema=schema
            )
            return {
                "brand_id": str(brand_id or ctx.settings.default_brand_id),
                "data": result.data,
                "columns": result.columns,
                "row_count": result.row_count,
                "elapsed_ms": result.elapsed_ms,
                "query_sha": result.query_sha,
                "limited": result.limited,
                "catalogue_version": ctx.catalogue.version,
            }
        except SqlValidationError as e:
            logger.warning("semantic_sql_rejected", trace_id=trace_id, error=str(e))
            # Correctable: the message names the valid views/columns.
            return {"error": f"validation: {e}", "retryable": True}
        except Exception as e:
            logger.error("semantic_sql_failed", trace_id=trace_id, error=repr(e), exc_info=True)
            return {"error": f"{type(e).__name__}: {str(e).strip() or repr(e)}"}

    @mcp.tool()
    async def metrics_drilldown(
        parent_query_id: str,
        target_dimensions: list[str] | None = None,
        additional_filters: list[dict] | None = None,
        granularity: str | None = None,
        module: str | None = None,
        hierarchy: str | None = None,
        to_level: str | None = None,
    ) -> dict:
        """Drill into a prior metrics_query result: same metrics, time range,
        compare mode and filters, regrouped by target_dimensions. Additional
        filters can only narrow the parent scope, never widen it.
        target_dimensions and additional_filters[].dimension are catalogue
        dimension ids (e.g. shipping_region), not Cube view.member strings.
        For composed multi-view parents, pass a part query_id from
        provenance.part_query_ids — not the parent composition id. module=<id>
        scopes the drilldown to a dashboard module (same rule as metrics_query);
        a pinned instance forces its module regardless.
        Semantic v2: pass hierarchy=<id> (traffic | product | geo | ad | campaign, see
        catalogue_get_ontology) instead of target_dimensions to drill to the next level
        (or to_level=<dimension id>); filter the parent level with additional_filters
        (e.g. platform = meta, then hierarchy=traffic regroups by channel)."""
        trace_id = _log_call("metrics_drilldown", parent_query_id=parent_query_id, module=module)
        effective_module, mod_refusal = _resolve_module(module)
        if mod_refusal:
            return mod_refusal
        if effective_module is not None:
            unknown = _unknown_module(effective_module)
            if unknown:
                return unknown
        stored = ctx.result_store.get(parent_query_id)
        if stored is not None:
            try:
                parent_request = QueryRequest.model_validate_json(stored.request_json)
            except Exception:
                parent_request = None  # malformed/legacy stored request — let drilldown() surface its own error
            if parent_request is not None:
                parent_measures = parent_request.measures
                denial = _check_metric_scopes(parent_measures)
                if denial:
                    logger.warning("metrics_drilldown_denied", trace_id=trace_id, measures=parent_measures)
                    return denial
                if effective_module is not None:
                    mod_denial = _check_metric_module(parent_measures, effective_module)
                    if mod_denial:
                        logger.warning(
                            "metrics_drilldown_module_denied",
                            trace_id=trace_id,
                            measures=parent_measures,
                            module=effective_module,
                        )
                        return mod_denial
                probe_filters = [f.model_dump() for f in parent_request.filters]
                probe_filters.extend(additional_filters or [])
                stale = await ctx.stale_views(parent_measures, probe_filters)
                if stale:
                    logger.warning(
                        "metrics_drilldown_stale_blocked", trace_id=trace_id, stale_views=list(stale)
                    )
                    return _stale_refusal(stale)
        try:
            if hierarchy:
                target_dimensions = ctx.planner.hierarchy_targets(parent_query_id, hierarchy, to_level)
            if not target_dimensions:
                raise PlanError("Pass target_dimensions or hierarchy (semantic v2).")
            result = await ctx.planner.drilldown(
                parent_query_id,
                target_dimensions,
                [FilterSpec.model_validate(f) for f in (additional_filters or [])],
                granularity,
            )
            if hierarchy and isinstance(result, dict):
                result["drilled_to"] = {"hierarchy": hierarchy, "dimensions": list(target_dimensions)}
            return result
        except PlanError as e:
            return e.to_payload()
        except Exception as e:
            # Same as metrics_query: a Cube read-timeout stringifies to "", and an
            # empty "error" is falsy to callers -- the agent read it as success
            # with zero rows. Always return the type plus a non-empty message.
            logger.error("metrics_drilldown_failed", trace_id=trace_id, error=repr(e), exc_info=True)
            return {"error": f"{type(e).__name__}: {str(e).strip() or repr(e)}"}

    @mcp.tool()
    def insights_explain(query_id: str) -> dict:
        """Deterministic explanation of a stored metrics_query result: period
        totals, delta and % change, top movers with contribution %, and simple
        anomaly flags. All math happens here in code — narrate these numbers,
        do not compute your own. A composed multi-view result is explained part by
        part (parts[], one report per part query_id)."""
        _log_call("insights_explain", query_id=query_id)
        stored = ctx.result_store.get(query_id)
        if stored is None:
            return {
                "error": f"Query '{query_id}' not found or expired (results kept ~1h). "
                "Re-run metrics_query first."
            }
        try:
            prov = json.loads(stored.provenance_json)
        except json.JSONDecodeError:
            prov = {}
        if prov.get("composed"):
            # one report per part: each part is a plain result on its own view and grain, never summed across parts
            return {"query_id": query_id, "composed": True,
                    "parts": [insights_explain(pid) for pid in prov.get("part_query_ids") or []],
                    "provenance": prov}
        request = QueryRequest.model_validate_json(stored.request_json)
        metrics = []
        for mid in request.measures:
            resolved = ctx.catalogue.resolve_metric_id(mid)
            canonical = resolved[0] if resolved else mid
            m = ctx.catalogue.get_metric(canonical)
            if m is not None:
                metrics.append(m)
        report = insight_explain(
            current=json.loads(stored.result_json),
            compare=json.loads(stored.compare_result_json) if stored.compare_result_json else None,
            metrics=metrics,
            cube_query=json.loads(stored.cube_query_json),
            top_movers_limit=ctx.settings.top_movers_limit,
            anomaly_sigma=ctx.settings.anomaly_sigma,
            anomaly_min_points=ctx.settings.anomaly_min_points,
        )
        report["provenance"] = json.loads(stored.provenance_json)
        return report

    # ---------------- action tools ----------------

    @mcp.tool()
    def actions_list_available(domain: str | None = None) -> dict:
        """Discover action contracts (payload schema, risk level, required
        scopes) the caller may propose. Writes never execute from this tool."""
        _log_call("actions_list_available", domain=domain)
        return {
            "actions": ctx.broker.list_available(domain, ctx.settings.caller_scopes),
            "flow": "actions_propose -> show preview to user -> user confirms -> actions_commit",
        }

    @mcp.tool()
    async def actions_propose(action_id: str, payload: dict) -> dict:
        """Validate and preview an action WITHOUT executing it. Returns the
        current state, business-rule results, and (if eligible) a single-use
        confirmation token valid ~5 minutes. Show the preview to the user and
        get an explicit yes before calling actions_commit."""
        trace_id = _log_call("actions_propose", action_id=action_id)
        try:
            preview = await ctx.broker.propose(
                action_id, payload, ctx.settings.caller_scopes, ctx.actor
            )
            return preview.model_dump(mode="json")
        except (ValueError, PermissionError) as e:
            return {"error": str(e)}
        except Exception as e:
            logger.error("actions_propose_failed", trace_id=trace_id, error=repr(e), exc_info=True)
            return {"error": f"{type(e).__name__}: {str(e).strip() or repr(e)}"}

    @mcp.tool()
    async def actions_commit(confirmation_token: str) -> dict:
        """Execute a previously proposed action using its confirmation token.
        Only call this after the user explicitly confirmed the preview. The
        token is single-use and expires; idempotent duplicates are rejected."""
        trace_id = _log_call("actions_commit")
        try:
            result = await ctx.broker.commit(confirmation_token, ctx.actor)
            return result.model_dump(mode="json")
        except Exception as e:
            logger.error("actions_commit_failed", trace_id=trace_id, error=repr(e), exc_info=True)
            return {"error": f"{type(e).__name__}: {str(e).strip() or repr(e)}"}

    @mcp.tool()
    def actions_status(action_request_id: str) -> dict:
        """Status and audit trail of a past action request."""
        _log_call("actions_status", action_request_id=action_request_id)
        status = ctx.broker.status(action_request_id)
        return status if status else {"error": f"Unknown action request '{action_request_id}'"}

    # ------- Meta / Google Ads management tools (ads/meta/, ads/google/) -------
    # Third-party platform APIs, not certified Cube serve views — only exposed
    # when settings.ads_tools_enabled is set (default off).

    if settings.ads_tools_enabled:
        register_meta_ads_tools(mcp, ctx)
        register_google_ads_tools(mcp, ctx)

    # ---------------- resources ----------------

    @mcp.resource("catalogue://glossary")
    def glossary_resource() -> str:
        """Browsable business glossary: term -> canonical metric."""
        lines = ["# Seleric Business Glossary", ""]
        for t in ctx.catalogue.cat.glossary:
            target = f" -> `{t.canonical_id}`" if t.canonical_id else ""
            definition = f" — {t.definition.strip()}" if t.definition else ""
            lines.append(f"- **{t.term}**{target}{definition}")
        lines.append(f"\n_catalogue version {ctx.catalogue.version}_")
        return "\n".join(lines)

    @mcp.resource("catalogue://brands")
    def brands_resource() -> str:
        """Brand registry: default Tilting Heads; filter brand_id for others."""
        lines = [
            "# Brands",
            "",
            "Default (when user does not name a brand): **Tilting Heads** (`brand_id=20`).",
            "When the user names another brand, resolve with `catalogue_resolve_brand` "
            "and pass `filters: [{dimension: brand_id, operator: equals, values: [<id>]}]`.",
            "",
        ]
        for b in ctx.catalogue.list_brands():
            aliases = ", ".join(b.aliases[:6]) if b.aliases else "—"
            mark = " ← default" if (
                ctx.catalogue.cat.brands
                and b.id == ctx.catalogue.cat.brands.default_brand_id
            ) else ""
            lines.append(f"- **{b.name}** (`{b.id}`, code `{b.code}`){mark} — aliases: {aliases}")
        lines.append(f"\n_catalogue version {ctx.catalogue.version}_")
        return "\n".join(lines)

    @mcp.resource("catalogue://openmetadata")
    def openmetadata_registry_resource() -> str:
        """OM governance crosswalk: data products, serve FQNs, metric ↔ glossary links."""
        om = ctx.catalogue.cat.openmetadata
        if om is None:
            return "OpenMetadata registry not loaded (missing catalogue/openmetadata/registry.yaml)."
        lines = [
            "# OpenMetadata registry (governance crosswalk)",
            "",
            f"Instance: {om.instance.get('base_url', 'n/a')} ({om.instance.get('version', '')})",
            f"Agent-ready tag: `{om.agent_ready_tag}`",
            "",
            "## Data products",
        ]
        for dp in om.data_products:
            views = ", ".join(f"`{v}`" for v in dp.cube_views)
            lines.append(
                f"- **{dp.name}** ({dp.domain}) — serve `{dp.primary_serve_table}` "
                f"— contract `{dp.contract}` — cube views: {views}"
            )
            if dp.notes:
                lines.append(f"  _{dp.notes.strip()}_")
        lines.append("\n## View → serve table")
        for view_name, link in sorted(om.views.items()):
            lines.append(
                f"- `{view_name}` → `{link.serve_table}` (DP: {link.data_product})"
            )
        lines.append("\n## Metric → OM entity")
        for mid, mlink in sorted(om.metrics.items()):
            gloss = ", ".join(f"`{g}`" for g in mlink.glossary) if mlink.glossary else "—"
            om_entity = mlink.om_name or "(breakdown-only)"
            lines.append(f"- `{mid}` → OM `{om_entity}` — glossary: {gloss}")
        lines.append(f"\n_catalogue version {ctx.catalogue.version}_")
        return "\n".join(lines)

    @mcp.resource("catalogue://contracts")
    def contracts_resource() -> str:
        """Data contract summaries: grain, required columns, DQ tests per certified DP."""
        om = ctx.catalogue.cat.openmetadata
        if om is None or not om.contracts:
            return "Contracts not loaded (missing catalogue/openmetadata/contracts.yaml)."
        lines = ["# Data contracts (agent-certified surfaces)", ""]
        for cid, c in sorted(om.contracts.items()):
            grain = ", ".join(f"`{g}`" for g in c.grain) if c.grain else "—"
            lines.append(f"## {cid}")
            lines.append(f"- Serve: `{c.serve_table}` — DP: **{c.data_product}** ({c.domain})")
            lines.append(f"- Grain: {grain} — time: `{c.time_dimension or 'n/a'}` — currency: {c.currency}")
            if c.required_columns:
                cols = ", ".join(f"`{col}`" for col in c.required_columns)
                lines.append(f"- Required columns: {cols}")
            if c.quality_tests:
                lines.append(f"- DQ tests: {', '.join(c.quality_tests)}")
            if c.attribution_boundary:
                lines.append(f"- Attribution: _{c.attribution_boundary.strip()}_")
            if c.notes:
                lines.append(f"- Notes: _{c.notes.strip()}_")
            lines.append("")
        lines.append(f"_catalogue version {ctx.catalogue.version}_")
        return "\n".join(lines)

    @mcp.resource("catalogue://ontology")
    def ontology_resource() -> str:
        """Business ontology: domains, entity clusters, attribution boundary."""
        om = ctx.catalogue.cat.openmetadata
        if om is None or om.ontology is None:
            return "Ontology not loaded (missing catalogue/openmetadata/ontology.yaml)."
        onto = om.ontology
        lines = ["# Business ontology", ""]
        lines.append("## Domains")
        for domain, spec in sorted(onto.domains.items()):
            gloss = spec.get("om_glossary", "—")
            lines.append(f"- **{domain}** — OM glossary `{gloss}`")
            if spec.get("cube_views"):
                views = ", ".join(f"`{v}`" for v in spec["cube_views"])
                lines.append(f"  Cube views: {views}")
        lines.append("\n## Entity clusters")
        for cluster, spec in sorted(onto.entity_clusters.items()):
            gloss = spec.get("glossary", "—")
            metrics = spec.get("catalogue_metrics", [])
            mlist = ", ".join(f"`{m}`" for m in metrics) if metrics else "—"
            lines.append(f"- **{cluster}** — `{gloss}` — metrics: {mlist}")
        ab = onto.attribution_boundary
        if ab:
            lines.append("\n## Attribution boundary")
            excluded = ab.get("excluded_from_certified", [])
            if excluded:
                lines.append("- Excluded: " + ", ".join(f"`{x}`" for x in excluded))
            if ab.get("agent_policy"):
                lines.append(f"- Policy: _{ab['agent_policy'].strip()}_")
        lines.append(f"\n_catalogue version {ctx.catalogue.version}_")
        return "\n".join(lines)

    @mcp.resource("catalogue://cubes/{view}")
    def cube_view_resource(view: str) -> str:
        """Schema of one serve view: catalogued metrics and dimensions."""
        v = ctx.catalogue.cat.views.get(view)
        if v is None:
            return f"Unknown view '{view}'. Valid: {', '.join(sorted(ctx.catalogue.cat.views))}"
        metrics = [m for m in ctx.catalogue.cat.metrics.values() if m.cube_mapping.view == view]
        lines = [f"# {v.title} ({view})", ""]

        # Provenance first: which governed domain and data product stands behind
        # these numbers, and at what grain. Without it a client cannot tell two
        # similarly-named views apart, or know which one it is allowed to trust.
        om = ctx.catalogue.cat.openmetadata
        domains = (om.ontology.domains if om and om.ontology else None) or {}
        for dom_name, dom in domains.items():
            if view not in (dom.get("cube_views") or []):
                continue
            products = dom.get("data_products") or (
                [dom["data_product"]] if dom.get("data_product") else []
            )
            lines.append(f"- Domain: **{dom_name}** (owner: {dom.get('owner_team', 'unassigned')})")
            # Prefer the exact per-view link over the domain's whole product list:
            # a client needs the one product that certifies THIS view.
            link = (om.views or {}).get(view) if om else None
            if link:
                lines.append(f"- Data product: **{link.data_product}**")
                lines.append(f"- Serve table: `{link.serve_table}`")
                if link.gold_inputs:
                    lines.append(f"- Built from: {', '.join(f'`{g}`' for g in link.gold_inputs)}")
                if link.contract:
                    lines.append(f"- Contract: {link.contract}")
            elif products:
                lines.append(f"- Data products (domain-level): {', '.join(products)}")
            if dom.get("grain"):
                lines.append(f"- Domain grain: {dom['grain']}")
            if dom.get("notes"):
                lines.append(f"- Scope & boundaries: {' '.join(dom['notes'].split())}")
            break
        else:
            lines.append("- Domain: **unassigned** — this view is not mapped to an ontology domain; "
                         "treat its numbers as uncertified.")

        date_dim = v.date_dimension
        lines.append(
            f"- Date axis: `{date_dim}`" if date_dim
            else "- Date axis: none — master data; do NOT apply a time filter, it would drop rows."
        )
        lines.append(f"- Freshness: {v.freshness.expected_cadence} from {v.freshness.source}")

        lines.append("\n## Metrics")
        if not metrics:
            lines.append("_No catalogued metrics map to this view._")
        for m in sorted(metrics, key=lambda x: x.id):
            lines.append(f"- `{m.id}` ({m.aggregation}, {m.unit}) -> {m.cube_mapping.measure}")
            lines.append(f"  - {m.description.strip()}")
            if m.formula and m.formula.human_readable:
                lines.append(f"  - Formula: {' '.join(m.formula.human_readable.split())}")

        lines.append("\n## Dimensions")
        for d in sorted(ctx.catalogue.list_dimensions(view), key=lambda x: x.id):
            head = f"- `{d.id}` -> {d.views[view]}" + (" (time)" if d.is_time else "")
            lines.append(head)
            if d.description:
                lines.append(f"  - {' '.join(d.description.split())}")
            if d.aliases:
                lines.append(f"  - Also called: {', '.join(d.aliases)}")
            if d.allowed_values:
                lines.append(f"  - Values: {', '.join(d.allowed_values)}")

        lines.append("\nPass the catalogue `id` (not the Cube member) to metrics_query.")
        return "\n".join(lines)

    @mcp.resource("docs://data-freshness")
    async def freshness_resource() -> str:
        """Live freshness per view: latest data date + Cube refresh time."""
        return json.dumps(await ctx.freshness_report(), indent=2)

    # ---------------- prompts ----------------

    @mcp.prompt()
    def no_hallucination_guard() -> str:
        """Standing instruction: resolve via catalogue, never invent numbers."""
        return prompt_templates.with_date_axis_guide(
            prompt_templates.NO_HALLUCINATION_GUARD, ctx.catalogue.cat.semantic_version
        )

    @mcp.prompt()
    def explain_metric_change(query_id: str) -> str:
        """Structure a metric-change explanation strictly from insights_explain output."""
        return prompt_templates.EXPLAIN_METRIC_CHANGE.format(query_id=query_id)

    @mcp.prompt()
    def confirm_action(action_request_id: str) -> str:
        """Render an action preview as an explicit user confirmation ask."""
        return prompt_templates.CONFIRM_ACTION.format(action_request_id=action_request_id)

    @mcp.prompt()
    def dashboard_analyst(module: str = "", brand_id: str = "") -> str:
        """System prompt for the dashboard's in-page analyst chat: the standing
        no-hallucination guard + a conversational, proactive BI-analyst persona +
        the current module/brand scope. The dashboard passes the page's module id
        and the caller's brand_id; this is the single place its chat behaviour,
        replies, and thought process are authored."""
        mod = ctx.catalogue.get_module(module) if module else None
        module_label = mod.display_name if mod is not None else (module or "")
        brand_label = ""
        if brand_id:
            resolved = ctx.catalogue.resolve_brand(str(brand_id))
            # ResolvedBrand carries .name; ambiguous/unknown fall back to the id.
            brand_label = getattr(resolved, "name", None) or str(brand_id)
        return prompt_templates.dashboard_analyst_prompt(
            module_label=module_label, brand_label=brand_label,
            semantic_version=ctx.catalogue.cat.semantic_version,
        )

    # stash context for __main__ (drift check at startup, http app wiring)
    mcp._seleric_ctx = ctx  # type: ignore[attr-defined]
    return mcp
