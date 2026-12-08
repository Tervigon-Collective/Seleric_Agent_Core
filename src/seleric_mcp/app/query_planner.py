"""Query planner: validated catalogue metric ids -> Cube JSON -> executed
result + provenance. Owns date-preset resolution (IST), comparison-period
derivation, multi-view composition (parallel single-view queries, never a
cross-view SQL join), and the anti-pattern guards ported from
cube_mcp/mcp_serve/server.js.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from ..catalogue_service.loader import CubeMapping, DimensionDef, MetricDef
from ..catalogue_service.service import CatalogueService
from ..dataset_contracts import load_dataset_contracts, get_contract_for_view, get_binding_grain
from ..semantic_layer.cube_client import CubeClient, CubeRefused
from .models import FilterSpec, PlanError, QueryRequest, SortSpec, TimeRange
from .provenance import build_provenance
from .result_store import ResultStore, StoredResult


def _is_number(value: str) -> bool:
    try:
        float(str(value).replace(",", ""))
    except ValueError:
        return False
    return True

IST = ZoneInfo("Asia/Kolkata")

# Granularities finer than a day require an intraday timestamp axis; the view's
# default date_dimension is a DATE column and bucketing it by hour collapses
# every row to midnight.
SUBDAILY_GRANULARITIES = {"hour"}

# Semantic v3 (L-01): dimensions whose values come from order attribution. A slice by one of them is only as good as
# the attribution coverage of the period, so the answer carries the coverage next to the numbers.
ATTRIBUTION_DIMS = {
    "platform", "channel", "sub_channel", "finance_channel", "campaign_id", "campaign_name", "adset_id", "adset_name",
    "ad_id", "ad_name", "acquisition_platform", "acquisition_channel", "acquisition_campaign",
}
ATTRIBUTION_VIEWS = {"commerce", "finance", "product_profit", "product_ads"}

# P&L-shaped measures must come from canonical_pnl (guard ported from server.js
# validatePnlQuery): if a metric's id looks like P&L but maps elsewhere, the
# catalogue is wrong — enforced at load; here we guard breakdown views.
BREAKDOWN_VIEWS = {"meta_ad_breakdown_performance"}


def _ist_today() -> date:
    from datetime import datetime

    return datetime.now(IST).date()


def resolve_time_range(tr: TimeRange, today: date | None = None) -> tuple[date, date]:
    """Presets exclude the partial current day except 'today' itself."""
    t = today or _ist_today()
    if tr.preset is None:
        return tr.start, tr.end  # validated non-None by the model
    match tr.preset:
        case "today":
            return t, t
        case "yesterday":
            return t - timedelta(days=1), t - timedelta(days=1)
        case "last_7d":
            return t - timedelta(days=7), t - timedelta(days=1)
        case "last_30d":
            return t - timedelta(days=30), t - timedelta(days=1)
        case "last_90d":
            return t - timedelta(days=90), t - timedelta(days=1)
        case "this_month":
            start = t.replace(day=1)
            end = t - timedelta(days=1)
            return start, max(start, end)
        case "last_month":
            first_this = t.replace(day=1)
            last_prev = first_this - timedelta(days=1)
            return last_prev.replace(day=1), last_prev
    raise PlanError(f"Unknown time preset: {tr.preset}")


def derive_compare_range(start: date, end: date, mode: str) -> tuple[date, date]:
    if mode == "previous_period":
        if start.day == 1 and (end + timedelta(days=1)).day == 1:  # whole calendar months: the same number of months before
            months = (end.year - start.year) * 12 + end.month - start.month + 1
            y, m = divmod(start.year * 12 + start.month - 1 - months, 12)
            return date(y, m + 1, 1), start - timedelta(days=1)
        span = (end - start).days + 1
        return start - timedelta(days=span), end - timedelta(days=span)
    if mode == "previous_year":
        try:
            return start.replace(year=start.year - 1), end.replace(year=end.year - 1)
        except ValueError:  # Feb 29
            return start - timedelta(days=365), end - timedelta(days=365)
    raise PlanError(f"Unknown compare_period: {mode}")


def partial_compare_window(
    datetime_dimension: str | None,
    metrics: list,
    current: tuple[date, date],
    compare: tuple[date, date],
    now: datetime,
) -> tuple[str, list[str]] | None:
    """(time dimension, [from, to]) that cuts the comparison window at the same time of day as the partial current one.

    A window that reaches today covers only the hours elapsed, so comparing it with the whole previous day reads as a
    fall. Applies to views with an intraday timestamp and metrics on the view's own clock or its order-placement date
    (a switchable metric on its default order_date axis); anything else (the event-date axis, a view with no timestamp)
    keeps the whole-day window."""
    if not datetime_dimension or current[1] < now.date():
        return None
    if any(m.cube_mapping.time_dimension is not None or m.date_axis not in ("native", "switchable", "placement_only") for m in metrics):
        return None
    fmt = "%Y-%m-%dT%H:%M:%S.000"
    cut = now - (current[0] - compare[0])
    return datetime_dimension, [datetime.combine(compare[0], time.min).strftime(fmt), cut.strftime(fmt)]


def _sql_literal(text: str) -> str:
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _inline_params(sql: str, params: list) -> str:
    """Cube SQL uses positional ``?`` placeholders; inline the params in order (the literals
    do not change normalizedQueryHash, which is what the ClickHouse trace keys on)."""
    out: list[str] = []
    it = iter(params)
    quoted = False
    i = 0
    while i < len(sql):
        ch = sql[i]
        if quoted:
            out.append(ch)
            if ch == "\\" and i + 1 < len(sql):  # backslash escape inside a literal
                out.append(sql[i + 1])
                i += 1
            elif ch == "'":
                if i + 1 < len(sql) and sql[i + 1] == "'":  # '' escape
                    out.append("'")
                    i += 1
                else:
                    quoted = False
        elif ch == "'":
            quoted = True
            out.append(ch)
        elif ch == "?":
            out.append(_sql_literal(str(next(it, ""))))
        else:
            out.append(ch)
        i += 1
    return "".join(out)


class QueryPlanner:
    def __init__(
        self,
        catalogue: CatalogueService,
        cube: CubeClient,
        store: ResultStore,
        default_brand_id: str | None = None,
        default_date_axis: str = "order_date",
    ):
        self.catalogue = catalogue
        self.cube = cube
        self.store = store
        # When set, queries without an explicit brand_id filter are scoped to
        # this brand on views that expose a brand_id dimension (single-tenant
        # deployments must not silently aggregate other/test brands).
        self.default_brand_id = default_brand_id
        # Axis used when the request names none (D-282 order_date default; D-44 event_date still supported). Cohort-only metrics always fall back to order_date.
        self.default_date_axis = default_date_axis if default_date_axis in ("order_date", "event_date") else "order_date"
        # Dataset contracts for grain/policy enforcement (SEM-16)
        self.dataset_contracts = load_dataset_contracts()

    def _effective_time_dimension(self, m: MetricDef) -> str | None:
        """Fully-qualified time dimension date-range filters apply to for this
        metric: the metric's own cube_mapping.time_dimension (event-axis
        metrics) or the view's default date_dimension."""
        if m.cube_mapping.time_dimension:
            return m.cube_mapping.time_dimension
        view = m.cube_mapping.view
        view_def = self.catalogue.cat.views.get(view)
        if view_def is not None and view_def.date_dimension:
            return f"{view}.{view_def.date_dimension}"
        return None

    def _time_dimension_for(self, m: MetricDef, granularity: str) -> str | None:
        """Time axis for this metric, honouring sub-daily granularity.

        Day/week/month/none use the metric's normal axis (event or placement
        date). Sub-daily granularity (hour) needs a real timestamp column — the
        default date_dimension is a DATE, so an hourly bucket on it would place
        every order at midnight. Only views that declare a ``datetime_dimension``
        can answer hourly; otherwise fail loudly rather than return a silently
        wrong all-midnight result."""
        if granularity not in SUBDAILY_GRANULARITIES:
            return self._effective_time_dimension(m)
        view = m.cube_mapping.view
        view_def = self.catalogue.cat.views.get(view)
        if m.cube_mapping.time_dimension is None and view_def and view_def.datetime_dimension:
            return f"{view}.{view_def.datetime_dimension}"
        if view_def and view_def.datetime_dimension:  # the view has hours; this metric is bound to a date axis of its own
            raise PlanError(
                f"Granularity '{granularity}' is not available for metric '{m.id}' on this date axis (it is bound to a "
                f"date, not a timestamp). Use date_axis=order_date (hours of order placement), or granularity 'day'."
            )
        alts = self._intraday_alternatives(m)
        hint = (
            f" Metrics of the same unit and aggregation that have hours: {', '.join(alts)}. They read other views, so "
            "name that source in the answer; their totals can differ from this metric's."
            if alts else " Use granularity 'day'."
        )
        raise PlanError(
            f"Granularity '{granularity}' is not available for metric '{m.id}' "
            f"(view '{view}' has no intraday timestamp axis).{hint}"
        )

    def _intraday_alternatives(self, m: MetricDef, limit: int = 3) -> list[str]:
        """Queryable metrics on a view with an intraday timestamp that measure the same kind of quantity as ``m``
        (same unit and aggregation), ranked by the catalogue's own search over ``m``'s display name."""
        views = self.catalogue.cat.views
        metrics = self.catalogue.cat.metrics
        found = []
        for match in self.catalogue.search(m.display_name).matches:
            alt = metrics.get(match.id)
            view_def = views.get(alt.cube_mapping.view) if alt else None
            if (alt and alt.id != m.id and alt.unit == m.unit and alt.aggregation == m.aggregation
                    and alt.cube_mapping.time_dimension is None and view_def and view_def.datetime_dimension):
                found.append(f"{alt.id} (view {alt.cube_mapping.view})")
        return found[:limit]

    # ---------- validation ----------

    def _resolve_metrics(
        self, metric_ids: list[str]
    ) -> tuple[list[MetricDef], list[str], list[FilterSpec]]:
        """Resolve catalogue ids (or Cube measure members) to MetricDefs.

        Returns ``(metrics, warnings, term_filters)``. Cube-qualified members from
        provenance (e.g. ``sales_all_channels.total_sales``) are mapped to catalogue
        ids with a warning so mistaken agent calls still succeed. Semantic v2: a
        retired v1 id is REJECTED naming its replacement (hard cut), and a natural
        term may resolve to a metric plus filters (``term_filters``).
        """
        metrics: list[MetricDef] = []
        warnings: list[str] = []
        term_filters: list[FilterSpec] = []
        v2 = self.catalogue.is_v2
        for mid in metric_ids:
            if v2:
                retired_msg = self.catalogue.retired_message(mid)
                if retired_msg:
                    d = self.catalogue.retired_metric(mid)
                    raise PlanError(retired_msg, suggestions=[d.new] if d else [])
            alias = self.catalogue.metric_alias(mid)
            if alias is not None:
                # Semantic v3: an alias id answers through its base metric (event-date family: on event_date).
                if alias.refused:
                    raise PlanError(alias.refused, suggestions=[alias.metric])
                base = self.catalogue.get_metric(alias.metric)
                if base is None or not base.is_queryable:
                    raise PlanError(f"Metric '{mid}' cannot be answered: base metric '{alias.metric}' is not queryable.")
                on = f" on date_axis={alias.date_axis}" if alias.date_axis else ""
                warnings.append(f"'{mid}' is an id of '{alias.metric}'{on} (semantic v3: one metric, the date axis is a parameter).")
                metrics.append(base.model_copy(update={"requested_date_axis": alias.date_axis, "requested_as": mid}))
                continue
            resolved = self.catalogue.resolve_metric_id(mid)
            if resolved is None:
                # Fall back to concept/glossary/alias resolution so natural names the
                # operator actually types ("net sales", "ad spend") resolve instead of
                # hard-failing. Only deterministic (unambiguous) hits are auto-applied;
                # the resolution is disclosed as a warning. Ambiguous/unknown still fail.
                term = self.catalogue.resolve_term(mid)
                target = getattr(term, "metric_id", None)
                if (
                    target
                    and target in self.catalogue.cat.metrics
                    and self.catalogue.cat.metrics[target].is_queryable
                    and not (v2 and getattr(term, "auto_resolved", False))
                ):
                    via = getattr(term, "matched_via", "term resolution")
                    flt = dict(getattr(term, "filter", None) or {})
                    shown = f" with {', '.join(f'{k} = {v}' for k, v in flt.items())}" if flt else ""
                    warnings.append(f"'{mid}' resolved to metric '{target}'{shown} via {via}.")
                    tm = self.catalogue.get_metric(target)
                    if self.catalogue.is_v3 and getattr(term, "date_axis", None) == "event_date":
                        tm = tm.model_copy(update={"requested_date_axis": "event_date"})
                    metrics.append(tm)
                    term_filters.extend(
                        FilterSpec(dimension=k, operator="equals", values=[v]) for k, v in flt.items()
                    )
                    continue
                reason = getattr(term, "reason", None)
                if v2 and reason:
                    raise PlanError(
                        f"Metric '{mid}' cannot be answered: {reason}",
                        suggestions=list(getattr(term, "suggestions", []) or []),
                    )
                result = self.catalogue.search(mid)
                hints = [s.id for s in result.matches] + result.suggestions
                m = self.catalogue.get_metric(mid)
                reason = "unknown" if m is None else f"status={m.status}"
                raise PlanError(
                    f"Metric '{mid}' is not an approved catalogue metric ({reason}). "
                    "Use catalogue_search_metrics to find valid ids "
                    "(not Cube members like view.measure).",
                    suggestions=hints,
                )
            canonical_id, warn = resolved
            if warn:
                warnings.append(warn)
            m = self.catalogue.get_metric(canonical_id)
            assert m is not None  # resolve_metric_id only returns queryable ids
            metrics.append(m)
        return metrics, warnings, term_filters

    # ---------- semantic v3: the date axis (D-28, D-31, D-34, D-36) ----------

    def _apply_date_axis(
        self, metrics: list[MetricDef], request: QueryRequest
    ) -> tuple[list[MetricDef], QueryRequest, list[str]]:
        """One date axis per query. order_date (default) leaves every metric on its view's order date; event_date
        moves switchable / placement-only metrics to the view's event_date; cohort-only metrics REFUSE event_date
        (with the catalogue's pointer); native metrics (ads, web, cash) ignore it and say so. An event-date alias
        id (pnl_net_profit) asks for event_date by itself; mixing it with an explicit order_date, or with a plain
        switchable metric and no explicit axis, is refused instead of silently answering two questions."""
        asked = request.date_axis
        alias_axes = {m.requested_date_axis for m in metrics if m.requested_date_axis}
        for m in metrics:
            if m.requested_date_axis and asked and m.requested_date_axis != asked:
                raise PlanError(
                    f"'{m.requested_as or m.id}' is the {m.requested_date_axis} id of '{m.id}', but date_axis={asked} "
                    f"was requested. One date axis per query (D-28): ask the two questions separately.",
                    suggestions=[m.id],
                )
        plain = [m for m in metrics if m.date_axis == "switchable" and not m.requested_date_axis]
        default = self.default_date_axis
        defaulted_note: list[str] = []
        cohort = [m for m in metrics if m.date_axis == "cohort_only"]
        if default == "event_date" and asked is None and not alias_axes and cohort:
            default = "order_date"  # a cohort measure has no event-date meaning: answer the whole query on order_date
            defaulted_note.append(f"'{cohort[0].id}' is a cohort measure (no event-date meaning), so this query is on order_date.")
        if default == "event_date" and asked is None and not alias_axes and request.granularity in SUBDAILY_GRANULARITIES:
            default = "order_date"  # the event date is a DATE: hour buckets exist only on the order timestamp
            defaulted_note.append("hourly buckets need the order timestamp, so this query is on order_date (orders placed in each hour).")
        if "event_date" in alias_axes and plain and asked is None and default != "event_date":
            raise PlanError(
                f"'{plain[0].id}' (order-date by default) and the event-date id "
                f"'{next(m.requested_as or m.id for m in metrics if m.requested_date_axis)}' are in one query. "
                "One date axis per query (D-28): pass date_axis explicitly, or ask them separately.",
                suggestions=["date_axis=order_date", "date_axis=event_date"],
            )
        eff = asked or ("event_date" if "event_date" in alias_axes else default)
        notes: list[str] = list(defaulted_note)
        if eff == "event_date" and asked is None and not alias_axes:
            notes.append("date_axis defaulted to event_date (owner decision D-44); pass date_axis=order_date for the orders-placed view.")
        out: list[MetricDef] = []
        for m in metrics:
            if m.date_axis is None:
                out.append(m)
                continue
            if m.date_axis == "cohort_only" and eff == "event_date":
                raise PlanError(
                    m.date_axis_refusal or f"'{m.id}' has no event-date meaning; use date_axis=order_date.",
                    suggestions=["date_axis=order_date"],
                )
            if m.date_axis in ("switchable", "placement_only") and eff == "event_date" and m.date_axis_dimensions:
                m = m.model_copy(update={"cube_mapping": m.cube_mapping.model_copy(
                    update={"time_dimension": m.date_axis_dimensions["event_date"]})})
            if m.date_axis == "native" and (asked or m.requested_date_axis):
                notes.append(f"'{m.id}' is on its own clock (ads, web, cash): date_axis={eff} does not change it (D-36).")
            if eff == "event_date" and m.ratio_contract:
                notes.append(f"'{m.id}' on event_date: numerator and denominator share the event clock; "
                             "NULL when event-axis net sales are not positive (D-31).")
            out.append(m)
        if eff == "event_date":
            notes.insert(0, "date_axis=event_date: cancelled / RTO / returned amounts and what derives from them sit on the "
                            "day they were booked (the decision date, not a courier date, D-29); placement amounts and "
                            "costs stay on the order date (D-37). Outcomes with no date are shown separately as Undated (D-32).")
        return out, request.model_copy(update={"date_axis": eff}), notes

    # ---------- semantic v3: platform-native dimensions and coverage caveats ----------

    def _apply_dimension_scope(
        self, metrics: list[MetricDef], request: QueryRequest
    ) -> tuple[dict[str, list[FilterSpec]], list[str]]:
        """A Google-only breakdown (device, network) scopes the query to Google unless the caller already pinned
        ad_platform (a conflicting pin is refused); dimensions with a coverage caveat (Performance Max has no ad
        level, unknown campaign members) disclose it. Returns (forced filters per metric id, warnings)."""
        forced: dict[str, list[FilterSpec]] = {}
        warnings: list[str] = []
        asked = [self.catalogue.resolve_dimension(d) for d in [*request.dimensions, *(f.dimension for f in request.filters)]]
        for dim in {d.id: d for d in asked if d is not None}.values():
            for m in metrics:
                view = m.cube_mapping.view
                if view not in dim.views:
                    continue
                for did, allowed in dim.valid_for.items():
                    given = [f for f in request.filters if self.catalogue.resolve_dimension_id(f.dimension) == did]
                    for f in given:
                        bad = [v for v in f.values if str(v).lower() not in {a.lower() for a in allowed}]
                        if bad and f.operator == "equals":
                            raise PlanError(f"Dimension '{dim.id}' exists for {did} = {', '.join(allowed)} only "
                                            f"(asked: {', '.join(map(str, bad))}). {dim.description}".strip())
                    if not given and self.catalogue.cat.dimensions.get(did) is not None \
                            and view in self.catalogue.cat.dimensions[did].views:
                        forced.setdefault(m.id, []).append(FilterSpec(dimension=did, operator="equals", values=list(allowed)))
                        warnings.append(f"'{dim.id}' exists for {did} = {', '.join(allowed)} only; '{m.id}' is scoped to it.")
            if dim.coverage_note:
                warnings.append(f"{dim.id}: {dim.coverage_note}")
        return forced, list(dict.fromkeys(warnings))

    # ---------- semantic v2: unsupported values, valid_for, bindings ----------

    def _check_unsupported_values(self, filters: list[FilterSpec]) -> None:
        """A dimension value the agent surface does not support yet is rejected with its reason — never answered as an empty / wrong slice."""
        for f in filters:
            dim = self.catalogue.cat.dimensions.get(f.dimension)
            if dim is None or not dim.unsupported_values:
                continue
            lowered = {k.lower(): v for k, v in dim.unsupported_values.items()}
            for v in f.values:
                if str(v).lower() in lowered and f.operator in ("equals", "contains", "startsWith"):
                    raise PlanError(f"{f.dimension} = {v} is not supported: {lowered[str(v).lower()]}")

    def _apply_v2_rules(
        self, metrics: list[MetricDef], request: QueryRequest
    ) -> tuple[list[MetricDef], dict[str, list[FilterSpec]], list[str]]:
        """valid_for (reject out-of-range filters; scope an unfiltered metric to its allowed
        values in its OWN query part) and bindings (hour → hourly fact, breakdown dimension →
        breakdown fact). Returns (metrics, forced filters per metric id, warnings)."""
        out: list[MetricDef] = []
        forced: dict[str, list[FilterSpec]] = {}
        warnings: list[str] = []
        asked = set()
        for d in [*request.dimensions, *(f.dimension for f in request.filters)]:
            dim = self.catalogue.resolve_dimension(d)
            asked.add(dim.id if dim is not None else d)
        for m in metrics:
            for did, allowed in m.valid_for.items():
                allowed_l = {a.lower() for a in allowed}
                given = [f for f in request.filters if f.dimension == did]
                for f in given:
                    bad = [v for v in f.values if str(v).lower() not in allowed_l]
                    if bad and f.operator == "equals":
                        raise PlanError(
                            f"Metric '{m.id}' is only valid for {did} = {', '.join(allowed)} "
                            f"(asked: {', '.join(map(str, bad))}). {m.valid_for_reason or ''}".strip()
                        )
                if not given:
                    forced.setdefault(m.id, []).append(
                        FilterSpec(dimension=did, operator="equals", values=list(allowed))
                    )
                    warnings.append(
                        f"'{m.id}' is valid only for {did} = {', '.join(allowed)}; scoped to it "
                        f"(other metrics in this request are not). {m.valid_for_reason or ''}".strip()
                    )
            for b in m.bindings:
                if request.granularity in b.granularities or (asked & set(b.dimensions)):
                    # SEM-16: Enforce dataset contract grain and policies
                    contracts = get_contract_for_view(b.view, self.dataset_contracts)
                    for c in contracts:
                        if c.certification_status == "certified":
                            # Validate grain: requested dimensions should be compatible
                            for d in request.dimensions:
                                if d not in c.declared_keys and d != "brand_id":
                                    warnings.append(
                                        f"Dimension '{d}' not in certified grain of {c.name} ({b.view}; "
                                        f"grain: {c.declared_keys}). Results may not align with {c.name}'s declared grain."
                                    )
                            # Validate date policy alignment
                            if request.granularity not in SUBDAILY_GRANULARITIES:
                                expected = c.date_policy_default
                                actual = b.time_dimension or (b.view + "." + expected.split(".")[-1])
                                if expected and expected not in actual:
                                    warnings.append(
                                        f"{c.name} date policy expects '{c.date_policy_meaning}' ({expected}); "
                                        f"binding uses time dimension '{actual}'."
                                    )
                        elif c.certification_status == "partial":
                            warnings.append(
                                f"Binding '{b.name}' (view {b.view}) is covered by {c.name} with status "
                                f"'{c.certification_status}': grain uniqueness not verified. "
                                f"Use with caution — results may contain duplicate rows."
                            )
                    bound = m.model_copy(deep=True)
                    bound.cube_mapping = CubeMapping(
                        view=b.view, measure=b.measure, time_dimension=b.time_dimension
                    )
                    dims = [d.id for d in self.catalogue.cat.dimensions.values() if b.view in d.views]
                    bound.supported_dimensions = dims
                    bound.supported_filters = list(dims)
                    warnings.append(f"'{m.id}' served from its '{b.name}' binding (view {b.view})."
                                    + (f" {b.note}" if b.note else ""))
                    if b.slice_dimension:
                        pinned, note = self._pick_slice(m.id, b, asked, request)
                        if pinned:
                            forced.setdefault(m.id, []).append(
                                FilterSpec(dimension=b.slice_dimension, operator="equals", values=[pinned])
                            )
                        if note:
                            warnings.append(note)
                    m = bound
                    break
            out.append(m)
        return out, forced, warnings

    def _pick_slice(self, metric_id: str, b, asked: set[str], request: QueryRequest) -> tuple[str | None, str | None]:
        """A sliced binding repeats the full total once per slice (Meta breakdown_type), so the
        query must pin exactly one: the slice every requested breakdown dimension lives in.
        Returns (slice to force or None, warning)."""
        sd = b.slice_dimension
        if sd in request.dimensions:
            return None, (f"Grouped by {sd}: each {sd} row is the SAME total cut a different way — "
                          f"never sum across {sd} rows.")
        wanted = sorted(d for d in asked if d in b.slices)
        cands: list[str] | None = None
        for d in wanted:
            if not b.slices[d]:
                raise PlanError(f"'{metric_id}' by '{d}' is not available: the source does not report "
                                f"{metric_id} for that breakdown (view {b.view}).",
                                suggestions=[x for x, s in b.slices.items() if s and x != d])
            cands = list(b.slices[d]) if cands is None else [s for s in cands if s in b.slices[d]]
        explicit = [f for f in request.filters if f.dimension == sd]
        if explicit:
            f = explicit[0]
            if f.operator != "equals" or len(f.values) != 1:
                raise PlanError(f"Filter {sd} to exactly one value (equals): each {sd} is a full copy of "
                                f"the same total, so several would double-count.")
            if f.values[0] not in {x for v in b.slices.values() for x in v}:
                raise PlanError(f"'{metric_id}' is not reported for {sd} = {f.values[0]} (view {b.view}).")
            if cands is not None and f.values[0] not in cands:
                raise PlanError(f"{', '.join(wanted)} is not in {sd} = {f.values[0]} "
                                f"(it is in: {', '.join(cands) or 'none'}).", suggestions=cands or [])
            return None, None
        if not cands:
            raise PlanError(
                f"{' and '.join(wanted)} come from different {sd}s (each a full copy of the same delivery), "
                f"so they cannot be combined in one query — run one query per breakdown."
            )
        return cands[0], f"Pinned {sd} = {cands[0]} (the {sd} that carries {', '.join(wanted)}; " \
                         f"each {sd} repeats the full total)."

    def _metrics_supporting_dimension(
        self, dimension_id: str, *, exclude: str | None = None
    ) -> list[str]:
        return self.catalogue.metrics_supporting_dimension(dimension_id, exclude=exclude)

    def _conformed_sibling(
        self, dim: DimensionDef, view: str, values: list[str] | None = None,
        metrics: list[MetricDef] | None = None,
    ) -> DimensionDef | None:
        """The member of *dim*'s conformed family (catalogue ``family``: platform / channel / campaign) that
        *view* carries and every metric supports, whose declared values cover *values* — so "ad_platform =
        meta" on a view that slices by finance_channel is answered there instead of refused. None when the
        dimension has no family, the view has no sibling, or no sibling can hold the values."""
        if not dim.family:
            return None
        siblings = sorted(
            (d for d in self.catalogue.cat.dimensions.values()
             if d.family == dim.family and d.id != dim.id and view in d.views
             and all(d.id in m.supported_dimensions for m in metrics or [])),
            key=lambda d: d.family_rank,
        )
        for sib in siblings:
            if not values or sib.allowed_values is None:
                return sib
            allowed = {v.lower() for v in sib.allowed_values}
            if all(str(v).lower() in allowed for v in values):
                return sib
        return None

    def _validate_dimensions(
        self, metrics: list[MetricDef], dimension_ids: list[str], warnings: list[str] | None = None
    ) -> list[str]:
        """Returns qualified cube dimension members. A dimension the view lacks is answered by its conformed
        sibling when the view has one (recorded in *warnings*)."""
        view = metrics[0].cube_mapping.view
        qualified: list[str] = []
        for did in dimension_ids:
            dim = self.catalogue.resolve_dimension(did)
            if dim is None:
                raise PlanError(
                    f"Unknown dimension '{did}'.",
                    suggestions=[d.id for d in self.catalogue.list_dimensions(view)],
                )
            if any(dim.id not in m.supported_dimensions for m in metrics):
                sib = self._conformed_sibling(dim, view, metrics=metrics)
                if sib is not None:
                    if warnings is not None:
                        warnings.append(f"Breakdown '{dim.id}' answered by its conformed sibling '{sib.id}' "
                                        f"(view '{view}' has no {dim.id}).")
                    dim = sib
            canonical = dim.id
            for m in metrics:
                if canonical in m.excluded_dimensions:
                    # Same reasoned refusal as the filter path (D-45), not the generic "not supported" message.
                    twin = self.catalogue.get_metric(f"platform_reported_{m.id}")
                    raise PlanError(f"Metric '{m.id}' cannot be sliced by '{canonical}': {m.excluded_dimensions[canonical]}",
                                    suggestions=[twin.id] if twin is not None and canonical in twin.supported_dimensions
                                    else self.catalogue.grain_twins(m.id))
                if canonical not in m.supported_dimensions:
                    alts = self._metrics_supporting_dimension(canonical, exclude=m.id)
                    hint = (
                        f" Metrics that support '{canonical}': {', '.join(alts)}."
                        if alts
                        else ""
                    )
                    twin = self.catalogue.get_metric(f"platform_reported_{m.id}")
                    if twin is not None and twin.hidden_by_default and canonical in twin.supported_dimensions:
                        # D-13r: the website figure has no audience / placement slice; the platform twin does. Never
                        # swapped in silently — name it so the answer says "as the ad platform reports it".
                        hint += (f" The ad platform's own figure, '{twin.id}', can be sliced by '{canonical}' "
                                 f"(diagnostic, not the website {m.id}).")
                        alts = [twin.id, *alts]
                    raise PlanError(
                        f"Dimension '{did}' (→ {canonical}) is not supported by metric '{m.id}'. "
                        f"Supported: {', '.join(m.supported_dimensions) or '(none)'}.{hint}",
                        suggestions=alts,
                    )
            if view not in dim.views:
                alts = self._metrics_supporting_dimension(canonical)
                raise PlanError(
                    f"Dimension '{canonical}' has no mapping on view '{view}'.",
                    suggestions=alts,
                )
            qualified.append(dim.views[view])
        return qualified

    def _resolve_filter_values(self, dim: DimensionDef, f: FilterSpec) -> tuple[list[str], list[str]]:
        """Case/typo-correct filter values against a dimension's declared
        allowed_values (small, stable enums only — see DimensionDef; most
        dimensions have none and pass through unchanged). Returns
        (resolved_values, warnings). Never invents a value: an exact match
        passes through silently, a case-insensitive match is corrected and
        recorded as a warning, anything else is a hard PlanError with the real
        value set as suggestions — never a silent zero-row query."""
        if dim.allowed_values is None or f.operator not in ("equals", "notEquals"):
            return f.values, []
        lower_map = {v.lower(): v for v in dim.allowed_values}
        resolved: list[str] = []
        warnings: list[str] = []
        for v in f.values:
            if v in dim.allowed_values:
                resolved.append(v)
            elif v.lower() in lower_map:
                corrected = lower_map[v.lower()]
                warnings.append(f"Filter value '{v}' on '{dim.id}' case-corrected to '{corrected}'.")
                resolved.append(corrected)
            else:
                raise PlanError(
                    f"Value '{v}' is not a known value for dimension '{dim.id}'. "
                    f"Known values: {', '.join(dim.allowed_values)}.",
                    suggestions=dim.allowed_values,
                )
        return resolved, warnings

    def _expand_declared_channel(
        self, view: str, dim: DimensionDef, f: FilterSpec, values: list[str]
    ) -> tuple[list[str], str | None]:
        """Widen a canonical channel to the raw tokens a view actually stores.

        ``catalogue/dimensions/channel_map.yaml`` declares which source tokens
        ARE a canonical channel — "google" covers google_pmax, google_search and
        google_shopping — and calls itself the only place a channel is declared.
        The ``channel`` dimension separately records that its value space differs
        by view: the P&L views store the canonical, while session_funnel,
        funnel_daily and web_events store the fine tokens. Nothing read either
        fact, so filtering a session view for "google" matched no row and the
        answer reported the conversion rate as unavailable while the data was
        there under three other names.

        Widening is safe on a view that stores the canonical itself, because a
        canonical is a member of its own match list. The catch-all entry is
        skipped: it exists to keep unmapped sources from being dropped, not to
        make every channel match everything.
        """
        if f.operator not in ("equals", "notEquals") or not values:
            return values, None
        entries = getattr(self.catalogue.cat, "channel_map", None) or []
        by_canonical = {
            e.canonical: [m for m in (e.matches or []) if m and m != "*"]
            for e in entries
            if getattr(e, "canonical", None) and "*" not in (e.matches or [])
        }
        widened: list[str] = []
        expanded: list[str] = []
        for v in values:
            members = by_canonical.get(v)
            if not members:
                widened.append(v)
                continue
            members = [v, *[m for m in members if m != v]]
            widened.extend(m for m in members if m not in widened)
            expanded.append(v)
        if not expanded:
            return values, None
        return widened, (
            f"Filter value(s) {', '.join(expanded)} on '{dim.id}' widened to the "
            f"members declared in channel_map ({', '.join(widened)}), because "
            f"view '{view}' may store the fine channel tokens rather than the canonical."
        )

    def _validate_filters(self, view: str, filters: list[FilterSpec]) -> tuple[list[dict], list[str]]:
        cube_filters: list[dict] = []
        warnings: list[str] = []
        for f in filters:
            dim = self.catalogue.resolve_dimension(f.dimension)
            if dim is not None and view not in dim.views:
                sib = self._conformed_sibling(dim, view, f.values if f.operator in ("equals", "notEquals") else None)
                if sib is not None:
                    warnings.append(f"Filter '{dim.id}' answered by its conformed sibling '{sib.id}' "
                                    f"(view '{view}' has no {dim.id}).")
                    dim = sib
            if dim is None:
                measure = self._measure_filter(view, f)
                if measure is not None:
                    cube_filters.append(measure)
                    continue
            if dim is None or view not in dim.views:
                valid = [d.id for d in self.catalogue.list_dimensions(view)]
                raise PlanError(
                    f"Filter dimension '{f.dimension}' is not valid on view '{view}'.",
                    suggestions=valid,
                )
            if f.operator not in ("set", "notSet") and not f.values:
                raise PlanError(f"Filter on '{f.dimension}' requires values.")
            values, value_warnings = self._resolve_filter_values(dim, f)
            warnings.extend(value_warnings)
            values, alias_warning = self._expand_declared_channel(view, dim, f, values)
            if alias_warning:
                warnings.append(alias_warning)
            # Serve geo columns are upperUTF8-normalized across commerce /
            # all-channels / attribution / refunds. Uppercase filter values so
            # "Maharashtra" matches MAHARASHTRA and does not silently return 0.
            if (
                dim.id in {
                    "shipping_country",
                    "shipping_region",
                    "shipping_city",
                    "shipping_state_code",
                }
                and f.operator in ("equals", "notEquals", "contains")
                and values
            ):
                normalized: list[str] = []
                for v in values:
                    up = v.upper()
                    if up != v:
                        warnings.append(
                            f"Filter value '{v}' on '{dim.id}' uppercased to '{up}' "
                            "(shipping geo is stored uppercased)."
                        )
                    normalized.append(up)
                values = normalized
            if dim.id == "brand_id" and f.operator in ("equals", "notEquals") and values:
                resolved_brands: list[str] = []
                for v in values:
                    try:
                        bid, warn = self.catalogue.resolve_brand_filter_value(v)
                    except ValueError as exc:
                        raise PlanError(str(exc)) from exc
                    resolved_brands.append(bid)
                    if warn:
                        warnings.append(warn)
                values = resolved_brands
            entry: dict = {"member": dim.views[view], "operator": f.operator}
            if values:
                entry["values"] = values
            cube_filters.append(entry)
        self._guard_breakdown(view, filters)
        return cube_filters, warnings

    _MEASURE_FILTER_OPERATORS = ("equals", "notEquals", "gt", "gte", "lt", "lte", "set", "notSet")

    def _measure_filter(self, view: str, f: FilterSpec) -> dict | None:
        """A filter on a metric of the query's view filters the aggregated value (Cube measure filter, i.e.
        HAVING): "campaigns with ad_spend gt 10000". None when the field is not a metric of this view."""
        m = self.catalogue.cat.metrics.get(f.dimension)
        if m is None or m.cube_mapping.view != view:
            return None
        if f.operator not in self._MEASURE_FILTER_OPERATORS:
            raise PlanError(
                f"Filter on metric '{m.id}' takes a comparison ({', '.join(self._MEASURE_FILTER_OPERATORS)}), "
                f"not '{f.operator}'."
            )
        if f.operator not in ("set", "notSet"):
            bad = [v for v in f.values if not _is_number(v)]
            if bad or not f.values:
                raise PlanError(f"Filter on metric '{m.id}' needs numeric values, got {f.values}.")
        entry: dict = {"member": m.cube_mapping.measure, "operator": f.operator}
        if f.values:
            entry["values"] = [str(v).replace(",", "") for v in f.values]
        return entry

    def _validate_sort(self, metrics: list[MetricDef], view: str, sort: list[SortSpec]) -> dict[str, str]:
        """Returns an ordered Cube 'order' dict. A sort field must be one of
        the requested metric ids (or their Cube measure / ratio-component
        members) or a dimension already valid on this view — never an
        invented field, matching requirement 9."""
        order: dict[str, str] = {}
        metric_by_id = {m.id: m for m in metrics}
        allowed_members: dict[str, str] = {}
        for m in metrics:
            allowed_members[m.cube_mapping.measure] = m.cube_mapping.measure
            if m.cube_mapping.measure_pct:
                allowed_members[m.cube_mapping.measure_pct] = m.cube_mapping.measure_pct
            if m.aggregation == "ratio" and m.ratio_components:
                for comp in (m.ratio_components.numerator, m.ratio_components.denominator):
                    allowed_members[comp] = comp
        for s in sort:
            if s.field in metric_by_id:
                member = metric_by_id[s.field].cube_mapping.measure
            elif s.field in allowed_members:
                member = allowed_members[s.field]
            else:
                resolved = self.catalogue.resolve_metric_id(s.field)
                if resolved is not None and resolved[0] in metric_by_id:
                    member = metric_by_id[resolved[0]].cube_mapping.measure
                else:
                    dim = self.catalogue.resolve_dimension(s.field)
                    if dim is None or view not in dim.views:
                        raise PlanError(
                            f"Cannot sort by '{s.field}': not one of the requested measures "
                            f"({', '.join(metric_by_id)}) and not a valid dimension on view "
                            f"'{view}'."
                        )
                    member = dim.views[view]
            order[member] = s.direction
        return order

    def _guard_breakdown(self, view: str, filters: list[FilterSpec]) -> None:
        """Ported from server.js validateBreakdownQuery: breakdown views repeat
        the same spend once per breakdown_type slice; exactly one equals-filter
        on breakdown_type is mandatory or results multi-count ~8x."""
        if view not in BREAKDOWN_VIEWS:
            return
        bt = [
            f
            for f in filters
            if self.catalogue.resolve_dimension_id(f.dimension) == "breakdown_type"
            and f.operator == "equals"
            and len(f.values) == 1
        ]
        if len(bt) != 1:
            raise PlanError(
                f"View '{view}' requires exactly one equals-filter on breakdown_type "
                "(each type is a separate slice of the same spend; summing across "
                "types multi-counts ~8x). For total Meta spend use meta_spend."
            )

    @staticmethod
    def _alias_metric_ids(rows: list[dict], metrics: list[MetricDef]) -> list[dict]:
        """Copy Cube measure values onto catalogue metric id keys.

        Keeps original Cube member keys (insight_engine / drilldown still use
        them) and adds ``metric.id`` so narrators can find aliases like
        ``total_operating_cost`` even when the Cube member is shared.
        """
        if not rows:
            return rows
        aliased: list[dict] = []
        for row in rows:
            out = dict(row)
            for m in metrics:
                if m.cube_mapping.measure in row:
                    out[m.id] = row[m.cube_mapping.measure]
                    if m.requested_as and m.requested_as != m.id:
                        out[m.requested_as] = row[m.cube_mapping.measure]  # the id the caller asked for (alias)
                if m.cube_mapping.measure_pct and m.cube_mapping.measure_pct in row:
                    out[f"{m.id}_pct"] = row[m.cube_mapping.measure_pct]
            aliased.append(out)
        return aliased

    def _present_rows(
        self, rows: list[dict] | None, metrics: list[MetricDef], view: str
    ) -> list[dict] | None:
        """Project stored rows (which carry raw Cube member keys) to a clean,
        client-facing shape: measure members are dropped (their catalogue id alias
        already carries the value) and dimension members are renamed to the
        catalogue dimension id, so no ``view.member`` name leaks to the caller."""
        if not rows:
            return rows
        drop: set[str] = set()
        for m in metrics:
            drop.add(m.cube_mapping.measure)
            if m.cube_mapping.measure_pct:
                drop.add(m.cube_mapping.measure_pct)
            for member in self._resolve_ratio_component_members(m):
                drop.add(member)
        rename: dict[str, str] = {}
        for d in self.catalogue.cat.dimensions.values():
            member = d.views.get(view)
            if member:
                rename[member] = d.id
        out: list[dict] = []
        for row in rows:
            clean: dict = {}
            for k, v in row.items():
                if k in drop:
                    continue
                key = rename.get(k) or (k.split(".", 1)[-1] if "." in k else k)
                clean[key] = v
            out.append(clean)
        return out

    # ---------- ratio components (SEM-14) ----------

    def _resolve_ratio_component_members(self, m: MetricDef) -> list[str]:
        """Resolve a ratio metric's numerator/denominator to fully-qualified Cube
        measures on the metric's *active* view (its home view or the binding the
        planner selected for this request). The catalogue stores ratio components
        as catalogue metric ids (semantic v2); legacy v1 definitions store already
        qualified members, which we pass through. A component with no measure on
        the active view is a plan error, never a silently invalid Cube member."""
        if not (m.aggregation == "ratio" and m.ratio_components):
            return []
        # A genuinely broken catalogue (component id resolves to nothing) is a plan
        # error; a component that exists but is not served from this view is a
        # cross-view ratio, whose value Cube computes authoritatively — no components.
        for comp_id in (m.ratio_components.numerator, m.ratio_components.denominator):
            if comp_id not in self.catalogue.cat.metrics and "." not in comp_id:
                raise PlanError(f"ratio component '{comp_id}' not found in catalogue")
        return list(m.ratio_component_members.get(m.cube_mapping.view, []))

    # ---------- cube query build ----------

    def _build_cube_query(
        self,
        metrics: list[MetricDef],
        qualified_dims: list[str],
        cube_filters: list[dict],
        date_range: tuple[date, date],
        granularity: str,
        limit: int | None,
        sort_order: dict[str, str] | None = None,
        time_dimension: str | None = None,
        date_window: list[str] | None = None,
    ) -> dict:
        view = metrics[0].cube_mapping.view
        measures: list[str] = []
        for m in metrics:
            measures.append(m.cube_mapping.measure)
            if m.cube_mapping.measure_pct:
                measures.append(m.cube_mapping.measure_pct)
            for member in self._resolve_ratio_component_members(m):
                if member not in measures:
                    measures.append(member)

        view_def = self.catalogue.cat.views[view]
        query: dict = {
            "measures": measures,
            "timezone": "Asia/Kolkata",
        }
        if limit is not None:
            query["limit"] = limit
        if qualified_dims:
            query["dimensions"] = qualified_dims
        if cube_filters:
            query["filters"] = cube_filters

        date_dim = time_dimension or (
            f"{view}.{view_def.date_dimension}" if view_def.date_dimension else None
        )
        if date_dim:
            td: dict = {
                "dimension": date_dim,
                "dateRange": date_window or [date_range[0].isoformat(), date_range[1].isoformat()],
            }
            if granularity != "none":
                td["granularity"] = granularity
                query["order"] = {date_dim: "asc"}
            query["timeDimensions"] = [td]
        elif granularity != "none":
            raise PlanError(
                f"View '{view}' has no time axis; granularity must be 'none' "
                "(time_range is ignored for this view)."
            )
        # Explicit sort (e.g. top-N: sort by a requested measure desc) always
        # wins over the default date-ascending order set above.
        if sort_order:
            query["order"] = sort_order
        return query

    # ---------- execution ----------

    async def _run_single_view(
        self,
        request: QueryRequest,
        metrics: list[MetricDef],
        parent_query_id: str | None = None,
    ) -> dict:
        """Execute one Cube load (plus optional compare) for metrics on a single view."""
        view = metrics[0].cube_mapping.view
        # Normalize measure refs on the request so sort fields that still use
        # Cube members (or mixed catalogue/Cube ids) resolve cleanly.
        request = request.model_copy(update={"measures": [m.id for m in metrics]})
        for f in request.filters:
            fid = self.catalogue.resolve_dimension_id(f.dimension)
            for m in metrics:
                if fid in m.excluded_dimensions:
                    raise PlanError(f"Metric '{m.id}' cannot be filtered by '{fid}': {m.excluded_dimensions[fid]}",
                                    suggestions=self.catalogue.grain_twins(m.id))
        dimension_warnings: list[str] = []
        if self.catalogue.is_v3 and "report_date" in request.dimensions:
            # v2 ids sliced by `report_date` on the P&L (Finance's event-date clock) or the unit-economics day: a v3
            # P&L view has one time dimension per axis, so `report_date` reads as the axis this query runs on. A
            # cohort-only or native metric has no axis switch: it reads as the view's own day (order_date).
            rd = self.catalogue.cat.dimensions.get("report_date")
            if rd is not None and view not in rd.views:
                day = None
                if request.date_axis and any(m.date_axis_dimensions for m in metrics):
                    day = request.date_axis
                else:
                    od = self.catalogue.cat.dimensions.get("order_date")
                    day = "order_date" if od is not None and view in od.views else None
                if day:
                    request = request.model_copy(update={"dimensions": [
                        day if d == "report_date" else d for d in request.dimensions]})
                    dimension_warnings.append(f"'report_date' read as {day}, the date of this query.")
        qualified_dims = self._validate_dimensions(metrics, request.dimensions, dimension_warnings)
        cube_filters, filter_warnings = self._validate_filters(view, request.filters)
        filter_warnings = [*dimension_warnings, *filter_warnings]
        sort_order = self._validate_sort(metrics, view, request.sort)
        current_range = resolve_time_range(request.time_range)
        time_dimension = self._time_dimension_for(metrics[0], request.granularity)

        # Default brand scope: without an explicit brand filter, aggregates on
        # brand-scoped views would silently mix other/test brands' rows.
        has_brand_filter = any(
            self.catalogue.resolve_dimension_id(f.dimension) == "brand_id"
            for f in request.filters
        )
        if self.default_brand_id and not has_brand_filter:
            brand_dim = self.catalogue.cat.dimensions.get("brand_id")
            member = brand_dim.views.get(view) if brand_dim else None
            if member:
                cube_filters = [
                    *cube_filters,
                    {"member": member, "operator": "equals", "values": [self.default_brand_id]},
                ]
                filter_warnings = [
                    *filter_warnings,
                    f"No brand filter given — scoped to default brand_id={self.default_brand_id}.",
                ]

        cube_query = self._build_cube_query(
            metrics, qualified_dims, cube_filters, current_range, request.granularity,
            request.limit, sort_order=sort_order, time_dimension=time_dimension,
        )

        compare_range = None
        cutoff = None
        if request.compare_period:
            compare_range = derive_compare_range(*current_range, request.compare_period)
            view_def = self.catalogue.cat.views.get(view)
            now = datetime.now(IST).replace(tzinfo=None, microsecond=0)
            cutoff = partial_compare_window(
                view_def.datetime_dimension and f"{view}.{view_def.datetime_dimension}",
                metrics, current_range, compare_range, now,
            )
            compare_query = self._build_cube_query(
                metrics, qualified_dims, cube_filters, compare_range,
                request.granularity, request.limit, sort_order=sort_order,
                time_dimension=cutoff[0] if cutoff else time_dimension,
                date_window=cutoff[1] if cutoff else None,
            )
            if cutoff:
                filter_warnings = [
                    *filter_warnings,
                    f"Today runs to {now:%H:%M} IST: the comparison window was cut at the same time of day "
                    f"({cutoff[1][0][:16]} to {cutoff[1][1][:16]}), so both sides cover the same hours.",
                ]
        # Semantic-v2 lineage (the Cube-generated SQL) needs only the query, not its
        # result: fetch it alongside the load instead of after it.
        lineage = (
            asyncio.ensure_future(self._semantic_provenance(metrics, cube_query))
            if self.catalogue.is_v2
            else None
        )
        try:
            if request.compare_period:
                current_res, compare_res = await asyncio.gather(
                    self.cube.load(cube_query), self.cube.load(compare_query)
                )
            else:
                current_res = await self.cube.load(cube_query)
                compare_res = None
        except BaseException as exc:
            if lineage is not None:
                lineage.cancel()
            if isinstance(exc, CubeRefused):  # a deliberate Cube v3 refusal is an answer, not a failure
                raise PlanError(exc.reason) from None
            raise

        undated = None
        if self.catalogue.is_v3 and request.date_axis == "event_date":
            undated = await self._load_undated(view, metrics, qualified_dims, cube_filters)
        coverage = None
        if self.catalogue.is_v3:
            coverage = await self._attribution_coverage(request, view, current_range)
        query_id = "q_" + uuid.uuid4().hex[:12]
        currencies = sorted({m.currency_default for m in metrics if m.currency_default})
        currency: str | list[str] | None
        if not currencies:
            currency = None
        elif len(currencies) == 1:
            currency = currencies[0]
        else:
            currency = currencies  # mixed-currency metrics in one query — report all, drop none
        provenance = build_provenance(
            query_id=query_id,
            parent_query_id=parent_query_id,
            metric_ids=[m.id for m in metrics],
            view=view,
            cube_query=cube_query,
            filters_applied=[f.model_dump() for f in request.filters],
            time_range=current_range,
            time_preset=request.time_range.preset,
            compare_range=compare_range,
            compare_mode=request.compare_period,
            row_count=len(current_res.data),
            row_limit=request.limit,
            freshness=self.catalogue.freshness(view),
            cube_last_refresh=current_res.last_refresh_time,
            catalogue_version=self.catalogue.version,
            warnings=filter_warnings,
            currency=currency,
        )

        if cutoff:
            provenance["compare_cutoff"] = {"from": cutoff[1][0], "to": cutoff[1][1]}
        if lineage is not None:
            provenance["semantic"] = await lineage

        # Expose catalogue metric ids as row keys (in addition to Cube member
        # names) so aliases like total_operating_cost → net_cogs SQL still
        # surface a column the host can narrate as "Total Operating Cost".
        rows = self._alias_metric_ids(current_res.data, metrics)
        compare_rows = (
            self._alias_metric_ids(compare_res.data, metrics) if compare_res else None
        )

        part_request = request.model_copy(update={"measures": [m.id for m in metrics]})
        self.store.save(
            StoredResult(
                query_id=query_id,
                parent_query_id=parent_query_id,
                request_json=part_request.model_dump_json(),
                cube_query_json=json.dumps(cube_query),
                result_json=json.dumps(rows),
                compare_result_json=json.dumps(compare_rows) if compare_rows else None,
                provenance_json=json.dumps(provenance),
            )
        )

        # Stored rows keep Cube member keys (drilldown / insight_engine read them),
        # but the tool response must not leak internal names — project to catalogue
        # ids for the client. See _present_rows.
        out_rows = self._present_rows(rows, metrics, view)
        out_compare = (
            self._present_rows(compare_rows, metrics, view) if compare_rows is not None else None
        )
        columns = sorted({k for row in out_rows for k in row})
        result = {
            "query_id": query_id,
            "columns": columns,
            "rows": out_rows,
            "compare_rows": out_compare,
            "warnings": filter_warnings,
            "provenance": provenance,
        }
        if self.catalogue.is_v3 and request.date_axis:
            result["date_axis"] = request.date_axis
            result["date_axis_applied"] = {m.requested_as or m.id: self._axis_applied(m, request.date_axis) for m in metrics}
            if undated is not None:
                result["undated"] = undated
        if coverage is not None:
            result["attribution_coverage"] = coverage
        return result

    async def _attribution_coverage(self, request: QueryRequest, view: str, window: tuple[date, date]) -> dict | None:
        """L-01: a slice by channel / campaign / ad leans on order attribution. Multi-touch credit exists only from
        2026-06-01 and ~8 % of later orders lack it; the rest use the last-touch fallback (D-06a). Report, for the
        same brand and period, the share of sale orders credited under the default model (last_non_direct)."""
        if view not in ATTRIBUTION_VIEWS:
            return None
        asked = {self.catalogue.resolve_dimension_id(d) or d for d in [*request.dimensions, *(f.dimension for f in request.filters)]}
        if not asked & ATTRIBUTION_DIMS:
            return None
        dim = self.catalogue.cat.dimensions.get("attribution_model_used")
        brand = self.catalogue.cat.dimensions.get("brand_id")
        if dim is None or "commerce" not in dim.views or brand is None or "commerce" not in brand.views:
            return None
        brands = next((f.values for f in request.filters if self.catalogue.resolve_dimension_id(f.dimension) == "brand_id"
                       and f.operator == "equals"), None) or ([self.default_brand_id] if self.default_brand_id else None)
        query: dict = {
            "measures": ["commerce.orders"],
            "dimensions": [dim.views["commerce"]],
            "timezone": "Asia/Kolkata",
            "timeDimensions": [{"dimension": "commerce.order_date", "dateRange": [window[0].isoformat(), window[1].isoformat()]}],
        }
        if brands:
            query["filters"] = [{"member": brand.views["commerce"], "operator": "equals", "values": list(brands)}]
        try:
            res = await self.cube.load(query)
        except Exception:  # coverage is a disclosure; it must never fail the answer
            return None
        by_model: dict[str, float] = {}
        for row in res.data:
            by_model[str(row.get(dim.views["commerce"]) or "no_model_data")] = float(row.get("commerce.orders") or 0)
        total = sum(by_model.values())
        if not total:
            return None
        # the default model is stored as last_non_direct_v1; last_touch_fallback / no_model_data are the gaps
        credited = sum(v for k, v in by_model.items() if k.startswith("last_non_direct"))
        return {
            "default_model": "last_non_direct",
            "coverage_pct": round(100 * credited / total, 1),
            "orders_by_model_used": {k: int(v) for k, v in sorted(by_model.items())},
            "scope": "sale orders of the brand placed in the same period (all channels)",
            "note": ("Multi-touch attribution exists only from 2026-06-01 and ~8% of later orders lack it; orders without "
                     "credit fall back to last touch (D-06a). Other models show no_model_data outside their coverage (L-01)."),
        }

    @staticmethod
    def _axis_applied(m: MetricDef, axis: str) -> str:
        if m.date_axis == "native":
            return "native (own clock; date_axis ignored)"
        if m.date_axis == "placement_only":
            return f"{axis} (identical on both axes: booked at placement)"
        return axis

    async def _load_undated(
        self, view: str, metrics: list[MetricDef], qualified_dims: list[str], cube_filters: list[dict]
    ) -> dict | None:
        """D-32: an event_date answer always shows the Undated member next to the dated periods — outcomes (cancel /
        RTO / return) with no outcome date, over ALL history, never lost to the date range. The ranged rows are
        'dated only'; dated + Undated reconcile to the order_date total of the same query."""
        flag = f"{view}.is_undated"
        dim = self.catalogue.cat.dimensions.get("is_undated")
        if dim is None or view not in dim.views:
            return None
        switchable = [m for m in metrics if m.date_axis == "switchable"]
        if not switchable:
            return None
        members: list[str] = []
        for m in switchable:
            members.append(m.cube_mapping.measure)
            for member in self._resolve_ratio_component_members(m):
                if member not in members:
                    members.append(member)
        query: dict = {
            "measures": members,
            "timezone": "Asia/Kolkata",
            "filters": [*cube_filters, {"member": flag, "operator": "equals", "values": ["true"]}],
        }
        dims = [d for d in qualified_dims if d != flag]
        if dims:
            query["dimensions"] = dims
        res = await self.cube.load(query)
        rows = self._present_rows(self._alias_metric_ids(res.data, switchable), switchable, view) or []
        return {
            "label": "Undated",
            "note": ("Outcomes (cancelled / RTO / returned) with no outcome date, over all history (D-32). The dated "
                     "rows are 'dated only'; dated + Undated reconcile to the order_date total."),
            "rows": rows,
        }

    async def _semantic_provenance(self, metrics: list[MetricDef], cube_query: dict) -> dict:
        """Semantic v2 lineage: metric versions + members (and binding), the Cube-generated SQL
        with its serve objects, and a ready-to-run ClickHouse lookup of the execution
        (normalizedQueryHash, doc/semantic_v2/PHASE0.md)."""
        entries = []
        for m in metrics:
            home = self.catalogue.get_metric(m.id)
            e = {"id": m.id, "version": m.version, "member": m.cube_mapping.measure,
                 "view": m.cube_mapping.view}
            if home is not None and home.cube_mapping.view != m.cube_mapping.view:
                e["binding"] = next((b.name for b in home.bindings if b.view == m.cube_mapping.view), None)
            entries.append(e)
        info: dict = {
            "semantic_version": self.catalogue.cat.semantic_version,
            "metrics": entries,
            "catalogue_sha": os.getenv("SELERIC_CATALOGUE_SHA") or None,
        }
        try:
            res = await self.cube.sql(cube_query)
            sql = _inline_params(res.get("sql") or "", res.get("params") or [])
            info["cube_sql"] = sql
            info["serve_objects"] = sorted(set(re.findall(r"serve\.`?(\w+)`?", sql)))
            info["clickhouse_trace"] = {
                "method": "normalizedQueryHash of the Cube SQL + ' \\nFORMAT JSON' (doc/semantic_v2/PHASE0.md)",
                "lookup_sql": (
                    "SELECT query_id, event_time, read_rows, query_duration_ms FROM system.query_log "
                    "WHERE type = 'QueryFinish' AND normalized_query_hash = normalizedQueryHash("
                    + _sql_literal(sql + " \nFORMAT JSON") + ") ORDER BY event_time DESC LIMIT 1"
                ),
            }
        except Exception as exc:  # provenance must never fail the answer
            info["cube_sql_error"] = str(exc)[:200]
        return info

    async def run(self, request: QueryRequest, parent_query_id: str | None = None) -> dict:
        """Run a metrics query. Metrics on different Cube views are executed as
        parallel single-view queries (no cross-view SQL join) and returned as
        ``composed`` parts — each part has its own rows + provenance.
        """
        metrics, alias_warnings, term_filters = self._resolve_metrics(request.measures)
        # Prefer catalogue ids on the stored request (even when the caller
        # passed Cube members for measures, dimensions, or filters).
        canon_dims: list[str] = []
        for d in request.dimensions:
            dim = self.catalogue.resolve_dimension(d)
            canon_dims.append(dim.id if dim is not None else d)
        canon_filters: list[FilterSpec] = []
        for f in request.filters:
            dim_id = self.catalogue.resolve_dimension_id(f.dimension) or f.dimension
            canon_filters.append(f.model_copy(update={"dimension": dim_id}))
        for tf in term_filters:
            if not any(f.dimension == tf.dimension for f in canon_filters):
                canon_filters.append(tf)
        request = request.model_copy(
            update={
                "measures": [m.id for m in metrics],
                "dimensions": canon_dims,
                "filters": canon_filters,
            }
        )
        forced: dict[str, list[FilterSpec]] = {}
        if self.catalogue.is_v3:
            metrics, request, axis_notes = self._apply_date_axis(metrics, request)
            alias_warnings = [*alias_warnings, *axis_notes]
        if self.catalogue.is_v2:
            self._check_unsupported_values(request.filters)
            metrics, forced, v2_warnings = self._apply_v2_rules(metrics, request)
            alias_warnings = [*alias_warnings, *v2_warnings]
            if self.catalogue.is_v3:
                scoped, scope_warnings = self._apply_dimension_scope(metrics, request)
                for mid, extra in scoped.items():
                    forced.setdefault(mid, []).extend(f for f in extra if f not in forced.get(mid, []))
                alias_warnings = [*alias_warnings, *scope_warnings]

        def _with_forced(req: QueryRequest, ms: list[MetricDef]) -> QueryRequest:
            extra = forced.get(ms[0].id, [])
            return req.model_copy(update={"filters": [*req.filters, *extra]}) if extra else req
        # Group by (view, effective time dimension): metrics on different views
        # can never share a Cube query, and metrics on the SAME view but a
        # different time axis (placement order_date vs event event_date) must
        # not share one date-range filter — mixing them silently answers a
        # different question (e.g. "June-placed orders that ever returned"
        # instead of "returns that happened in June").
        by_view: dict[tuple, list[MetricDef]] = {}
        for m in metrics:
            scope = tuple(sorted((f.dimension, tuple(f.values)) for f in forced.get(m.id, [])))
            key = (m.cube_mapping.view, self._effective_time_dimension(m), scope)
            by_view.setdefault(key, []).append(m)

        if len(by_view) == 1:
            out = await self._run_single_view(_with_forced(request, metrics), metrics, parent_query_id)
            if alias_warnings:
                out["warnings"] = [*alias_warnings, *(out.get("warnings") or [])]
            return out

        # Composition: one Cube query per (view, time axis), never a cross join.
        # Dimensions/filters must be valid on every participating view (validated
        # inside each _run_single_view); grain-unsafe mixes stay separate parts.
        # When sort targets a metric on only one view, apply it only to that
        # part; other parts keep unsorted order (do not fail the whole query).
        parent_id = "q_" + uuid.uuid4().hex[:12]

        async def _part(ms: list[MetricDef]) -> dict:
            part_ids = {m.id for m in ms}
            part_members = {m.cube_mapping.measure for m in ms}
            part_sort = []
            for s in request.sort:
                resolved = self.catalogue.resolve_metric_id(s.field)
                if resolved and resolved[0] in part_ids:
                    part_sort.append(s.model_copy(update={"field": resolved[0]}))
                elif s.field in part_ids or s.field in part_members:
                    part_sort.append(s)
                else:
                    dim = self.catalogue.resolve_dimension(s.field)
                    if dim is not None and ms[0].cube_mapping.view in dim.views:
                        part_sort.append(s)
            part_req = request.model_copy(
                update={"measures": [m.id for m in ms], "sort": part_sort}
            )
            return await self._run_single_view(_with_forced(part_req, ms), ms, parent_query_id=parent_id)

        parts = await asyncio.gather(
            *[_part(ms) for _, ms in sorted(by_view.items(), key=lambda kv: repr(kv[0]))]
        )
        part_list = list(parts)
        views = [p["provenance"]["cube_view"] for p in part_list]
        composition = "multi_view" if len(set(views)) > 1 else "multi_time_axis"
        all_metric_ids = [mid for p in part_list for mid in p["provenance"]["metric_ids"]]
        # Parent store entry so drilldown can reject with a clear message.
        self.store.save(
            StoredResult(
                query_id=parent_id,
                parent_query_id=parent_query_id,
                request_json=request.model_dump_json(),
                cube_query_json=json.dumps({"composed": True, "views": views}),
                result_json=json.dumps([{"query_id": p["query_id"]} for p in part_list]),
                compare_result_json=None,
                provenance_json=json.dumps(
                    {
                        "query_id": parent_id,
                        "composed": True,
                        "composition": composition,
                        "metric_ids": all_metric_ids,
                        "cube_views": views,
                        "part_query_ids": [p["query_id"] for p in part_list],
                        "catalogue_version": self.catalogue.version,
                    }
                ),
            )
        )
        composed_warnings = [
            *alias_warnings,
            "Metrics spanned multiple Cube views or time axes (e.g. "
            "placement order_date vs event event_date); ran one query per "
            "group. Narrate each part with its own provenance — do not "
            "join or sum rows across parts (grains/axes may differ).",
        ]
        return {
            "query_id": parent_id,
            "composed": True,
            "composition": composition,
            "parts": part_list,
            "warnings": composed_warnings,
            "provenance": {
                "query_id": parent_id,
                "parent_query_id": parent_query_id,
                "composed": True,
                "composition": composition,
                "metric_ids": all_metric_ids,
                "cube_views": views,
                "part_query_ids": [p["query_id"] for p in part_list],
                "catalogue_version": self.catalogue.version,
            },
        }

    def hierarchy_targets(
        self, parent_query_id: str, hierarchy: str, to_level: str | None = None
    ) -> list[str]:
        """Semantic v2 drill: the parent's dimensions with the hierarchy's current level replaced by
        the next one (or ``to_level``). Validated against the hierarchy's views."""
        h = self.catalogue.cat.hierarchies.get(hierarchy)
        if h is None:
            raise PlanError(f"Unknown hierarchy '{hierarchy}'.", suggestions=sorted(self.catalogue.cat.hierarchies))
        stored = self.store.get(parent_query_id)
        if stored is None:
            raise PlanError(f"Query '{parent_query_id}' not found or expired; re-run metrics_query.")
        parent = QueryRequest.model_validate_json(stored.request_json)
        views = {
            (self.catalogue.get_metric(mid).cube_mapping.view if self.catalogue.get_metric(mid) else None)
            for mid in parent.measures
        }
        if not views <= set(h.views):
            # Name the hierarchy that does cover these views: the agent asked for 'campaign'
            # on ad spend (paid_media), where the campaign levels live under 'ad' (live
            # 2026-10-04 MS3-c3099ecf87), and the bare refusal sent it off to guess.
            covering = sorted(name for name, other in self.catalogue.cat.hierarchies.items() if views <= set(other.views))
            raise PlanError(
                f"Hierarchy '{hierarchy}' ({' → '.join(h.levels)}) is not available on view(s) "
                f"{', '.join(sorted(v for v in views if v))}; it covers {', '.join(h.views)}."
                + (f" Use hierarchy {' or '.join(repr(c) for c in covering)} for this metric." if covering else ""),
                suggestions=covering,
            )
        if to_level and to_level != "next":
            if to_level not in h.levels:
                raise PlanError(f"'{to_level}' is not a level of '{hierarchy}': {', '.join(h.levels)}.")
            target = to_level
        else:
            # the current level is the finest one the parent groups by OR pins with an equals filter
            # (orders where platform = meta, drilled -> channel)
            pinned = {f.dimension for f in parent.filters if f.operator == "equals" and len(f.values) == 1}
            current = [lvl for lvl in h.levels if lvl in parent.dimensions or lvl in pinned]
            idx = h.levels.index(current[-1]) + 1 if current else 0
            if idx >= len(h.levels):
                raise PlanError(f"Already at the finest level of '{hierarchy}' ({h.levels[-1]}).")
            target = h.levels[idx]
        return [d for d in parent.dimensions if d not in h.levels] + [target]

    async def drilldown(
        self,
        parent_query_id: str,
        target_dimensions: list[str],
        additional_filters: list[FilterSpec],
        granularity: str | None = None,
    ) -> dict:
        stored = self.store.get(parent_query_id)
        if stored is None:
            raise PlanError(
                f"Query '{parent_query_id}' not found or expired (results are kept ~1h). "
                "Re-run metrics_query and drill down from the fresh query_id."
            )
        try:
            prov = json.loads(stored.provenance_json)
        except json.JSONDecodeError:
            prov = {}
        if prov.get("composed"):
            raise PlanError(
                f"Query '{parent_query_id}' is a multi-view composition. "
                "Call metrics_drilldown on a part query_id instead: "
                + ", ".join(prov.get("part_query_ids") or [])
            )
        parent = QueryRequest.model_validate_json(stored.request_json)
        # Child inherits time range, compare mode, and ALL parent filters; it may
        # only narrow (union of filters), never widen.
        child = QueryRequest(
            measures=parent.measures,
            dimensions=target_dimensions,
            filters=[*parent.filters, *additional_filters],
            time_range=parent.time_range,
            granularity=granularity if granularity is not None else parent.granularity,
            compare_period=parent.compare_period,
            sort=parent.sort,
            limit=parent.limit,
            date_axis=parent.date_axis,
        )
        return await self.run(child, parent_query_id=parent_query_id)
