"""Registration of the Meta Ads MVP tool surface (blueprint §17).

`register_meta_ads_tools(mcp, ctx)` defines every Meta tool as an `@mcp.tool()`
closure over the shared `AppContext`, exactly like the tools in
`gateway/server.py`. Reads use `execute_read`; writes use `execute_write`, which
applies scope / guardrails (ads/meta/policy.py) / two-step approval /
kill-switch / idempotency / validate_only / audit uniformly. Every write needs a
confirmation_token minted by its own preview call.

Credentials are resolved per call from Postgres ``core.brand_envs`` via
``ctx.meta_creds`` — the caller selects a tenant with ``account_id`` (act_ form)
or ``brand_id``. The resolved access token + api_version are threaded into each
Graph API call; tokens are never part of the idempotency payload or logs.
"""

# NOTE: no `from __future__ import annotations` here — this module defines
# @mcp.tool() functions and FastMCP 1.12 crashes on stringified annotations
# (see the same note atop gateway/server.py). Python 3.12 evaluates the
# `str | None` / `list[str]` hints below fine without it.

import base64
import binascii
import json
import time
from typing import TYPE_CHECKING

import httpx
import pydantic
import structlog

from ...gateway.auth import request_scopes
from ...observability.logging import log_call
from .. import envelope as env
from . import policy
from . import schemas as S
from .insights import run_meta_insights

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP

    from ...gateway.server import AppContext

logger = structlog.get_logger()

_ACCOUNT_FIELDS = "id,account_id,name,account_status,currency,timezone_name,amount_spent,balance"
_CAMPAIGN_FIELDS = (
    "id,name,status,objective,buying_type,daily_budget,lifetime_budget,"
    "bid_strategy,special_ad_categories,created_time,updated_time,effective_status,"
    "start_time,stop_time,adlabels"
)
_ADSET_FIELDS = (
    "id,name,status,campaign_id,billing_event,optimization_goal,daily_budget,"
    "lifetime_budget,bid_strategy,bid_amount,targeting,start_time,end_time,effective_status,"
    "promoted_object,attribution_spec,learning_stage_info,existing_customer_budget_percentage,created_time"
)
_AD_FIELDS = (
    "id,name,status,effective_status,adset_id,campaign_id,created_time,"
    "updated_time,ad_review_feedback,issues_info,"
    "creative{id,object_story_spec{page_id,link_data{link,caption,name,message,image_hash,call_to_action}},"
    "asset_feed_spec}"
)
# Default metrics for meta_insights_live (Graph Insights API names).
_LIVE_INSIGHT_FIELDS = (
    "spend", "impressions", "reach", "frequency", "clicks", "inline_link_clicks", "ctr",
    "cpc", "cpm", "actions", "action_values", "purchase_roas",
)
_HOURLY_BREAKDOWN = "hourly_stats_aggregated_by_advertiser_time_zone"
# Live state read before every write (preview + guardrails).
_LIVE_FIELDS = "id,name,status,daily_budget,lifetime_budget"
_AD_LIVE_FIELDS = "id,name,status"


def _validation_error(operation: str, exc: pydantic.ValidationError) -> dict:
    return env.error(
        operation,
        code="INVALID_ARGUMENT",
        message="Payload validation failed.",
        details={"errors": exc.errors(include_url=False)},
    )


def register_meta_ads_tools(mcp: "FastMCP", ctx: "AppContext") -> None:
    def _list_result(operation: str, page: dict) -> dict:
        return {
            "success": True,
            "platform": "meta",
            "operation": operation,
            "data": page["data"],
            "paging": {"after": page["after"], "has_next": page["has_next"]},
        }

    async def _cred(account_id=None, brand_id=None, company_id=None):
        """Resolve a tenant credential from core.brand_envs (raises MetaApiError,
        which the read/write wrappers turn into a normalised error envelope)."""
        return await ctx.meta_creds.resolve(
            account_id=account_id, brand_id=brand_id, company_id=company_id
        )

    def _prepare(*, account_id=None, brand_id=None, entity_id=None, parent_id=None,
                 live_fields=_LIVE_FIELDS):
        """Pre-approval checks, run on the preview and again on the token call:
        brand allow list, created-only rule on the target (or the parent of a
        create), then the target's live state (None for a create)."""
        async def prepare():
            cred = await _cred(account_id=account_id, brand_id=brand_id)
            policy.check_brand(cred.brand_id, ctx.settings.meta_write_brands)
            target = entity_id or parent_id
            if target:
                policy.require_owned(ctx.meta_owned, target, ctx.settings.meta_write_targets)
            if entity_id is None:
                return None
            return await ctx.meta_ads.get(
                entity_id, {"fields": live_fields},
                access_token=cred.access_token, api_version=cred.api_version,
            )
        return prepare

    def _write(tool, operation, payload, action, *, confirmation_token, idempotency_key,
               validate_only, account_id=None, brand_id=None, entity_id=None,
               parent_id=None, live_fields=_LIVE_FIELDS):
        return env.execute_write(
            ctx, tool, operation, payload=payload, idempotency_key=idempotency_key,
            validate_only=validate_only, account_id=account_id,
            confirmation_token=confirmation_token,
            approval_scope={"brand_id": brand_id},
            prepare=_prepare(account_id=account_id, brand_id=brand_id, entity_id=entity_id,
                             parent_id=parent_id, live_fields=live_fields),
            action=action,
        )

    async def _ensure_campaign_label(
        account_id: str, campaign_id: str, label_name: str, *,
        access_token: str, api_version: str,
    ) -> dict:
        """Find or create a Meta Ad Label by name and attach it to the campaign."""
        label_id = None
        page = await ctx.meta_ads.get(
            f"{account_id}/adlabels",
            {"fields": "id,name", "limit": 500},
            access_token=access_token, api_version=api_version,
        )
        for row in page.get("data") or []:
            if row.get("name") == label_name:
                label_id = row.get("id")
                break
        if not label_id:
            created = await ctx.meta_ads.post(
                f"{account_id}/adlabels", {"name": label_name},
                access_token=access_token, api_version=api_version,
            )
            label_id = created.get("id")
        if label_id:
            await ctx.meta_ads.post(
                campaign_id, {"adlabels": [{"id": label_id}]},
                access_token=access_token, api_version=api_version,
            )
        return {"id": label_id, "name": label_name}

    # ------------------------------------------------------------------ accounts

    async def _discover_pages(account_id: str, *, access_token: str, api_version: str) -> list[dict]:
        """Pipeboard-style Page discovery + hydrate (incl. linked IG)."""
        from .client import MetaApiError

        page_ids: set[str] = set()

        async def _try(path: str, params: dict, pick) -> None:
            try:
                data = await ctx.meta_ads.get(
                    path, params, access_token=access_token, api_version=api_version,
                )
            except MetaApiError:
                return
            for item in data.get("data") or ([] if "id" not in data else [data]):
                pid = pick(item)
                if pid:
                    page_ids.add(str(pid))

        await _try("me/accounts", {"fields": "id,name", "limit": 100}, lambda p: p.get("id"))
        await _try(
            f"{account_id}/client_pages", {"fields": "id,name", "limit": 100},
            lambda p: p.get("id"),
        )
        await _try(
            f"{account_id}/adcreatives", {"fields": "object_story_spec", "limit": 100},
            lambda c: (c.get("object_story_spec") or {}).get("page_id"),
        )
        await _try(
            f"{account_id}/ads",
            {"fields": "creative{object_story_spec{page_id}},tracking_specs", "limit": 100},
            lambda a: (a.get("creative") or {}).get("object_story_spec", {}).get("page_id"),
        )
        try:
            ads = await ctx.meta_ads.get(
                f"{account_id}/ads", {"fields": "tracking_specs", "limit": 100},
                access_token=access_token, api_version=api_version,
            )
            for ad in ads.get("data") or []:
                for spec in ad.get("tracking_specs") or []:
                    if isinstance(spec, dict):
                        for pid in spec.get("page") or []:
                            page_ids.add(str(pid))
        except MetaApiError:
            pass
        await _try(
            f"{account_id}/promoted_objects", {"fields": "page_id", "limit": 100},
            lambda o: o.get("page_id"),
        )

        pages: list[dict] = []
        for pid in sorted(page_ids):
            try:
                pages.append(await ctx.meta_ads.get(
                    pid,
                    {"fields": "id,name,username,category,fan_count,link,instagram_business_account"},
                    access_token=access_token, api_version=api_version,
                ))
            except MetaApiError as exc:
                pages.append({"id": pid, "error": exc.message})
        return pages

    def _pages_and_instagram(pages: list[dict]) -> tuple[list[dict], list[dict]]:
        ig: list[dict] = []
        seen: set[str] = set()
        for page in pages:
            iba = page.get("instagram_business_account") or {}
            ig_id = iba.get("id") if isinstance(iba, dict) else None
            if ig_id and ig_id not in seen:
                seen.add(ig_id)
                ig.append({
                    "id": ig_id,
                    "username": iba.get("username"),
                    "name": iba.get("name"),
                    "page_id": page.get("id"),
                    "page_name": page.get("name"),
                })
        return pages, ig

    @mcp.tool()
    async def meta_accounts_list(
        brand_id: str | None = None, account_id: str | None = None,
        limit: int = 100, after: str | None = None,
    ) -> dict:
        """meta.accounts.list — the brand's active Seleric ad account (the one in
        core.brand_envs); other accounts the token can see are left out.
        Also returns `pages` and `instagram_accounts` for that account (Page ID /
        Instagram ID — do not ask Business Settings). Read-only."""
        log_call("meta_accounts_list", brand_id=brand_id)

        async def action() -> dict:
            cred = await _cred(account_id=account_id, brand_id=brand_id)
            page = await ctx.meta_ads.paginate(
                "me/adaccounts", {"fields": _ACCOUNT_FIELDS},
                access_token=cred.access_token, api_version=cred.api_version,
                limit=limit, after=after,
            )
            page["data"] = [a for a in page["data"] if a.get("account_id") == cred.ad_account_id.removeprefix("act_")]
            act = cred.ad_account_id if cred.ad_account_id.startswith("act_") else f"act_{cred.ad_account_id}"
            pages = await _discover_pages(
                act, access_token=cred.access_token, api_version=cred.api_version,
            )
            pages, ig = _pages_and_instagram(pages)
            out = _list_result("accounts.list", page)
            out["pages"] = pages
            out["instagram_accounts"] = ig
            return out

        return await env.execute_read(
            ctx, "meta_accounts_list", "accounts.list", account_id=account_id, action=action
        )

    @mcp.tool()
    async def meta_accounts_get(account_id: str) -> dict:
        """meta.accounts.get — one ad account's details (GET /{account_id}) plus
        linked Facebook `pages` and `instagram_accounts` (Page ID / Instagram ID
        for creatives). account_id is the act_ form. Read-only."""
        log_call("meta_accounts_get", account_id=account_id)

        async def action() -> dict:
            cred = await _cred(account_id=account_id)
            data = await ctx.meta_ads.get(
                account_id, {"fields": _ACCOUNT_FIELDS},
                access_token=cred.access_token, api_version=cred.api_version,
            )
            pages = await _discover_pages(
                account_id, access_token=cred.access_token, api_version=cred.api_version,
            )
            pages, ig = _pages_and_instagram(pages)
            return {
                "success": True, "platform": "meta", "operation": "accounts.get",
                "entity": data, "pages": pages, "instagram_accounts": ig,
            }

        return await env.execute_read(
            ctx, "meta_accounts_get", "accounts.get", account_id=account_id, action=action
        )

    @mcp.tool()
    async def meta_account_pages(account_id: str) -> dict:
        """meta.account_pages — Facebook Pages usable for ads on this account
        (Pipeboard-style). Returns page id + linked instagram_business_account.
        Use page id as page_id on meta_creatives_create_*. NEVER ask the user
        for Business Settings — call this (or meta_accounts_get) instead. Read-only."""
        log_call("meta_account_pages", account_id=account_id)

        async def action() -> dict:
            cred = await _cred(account_id=account_id)
            pages = await _discover_pages(
                account_id, access_token=cred.access_token, api_version=cred.api_version,
            )
            return {
                "success": True,
                "platform": "meta",
                "operation": "accounts.pages",
                "data": pages,
                "total_pages_found": len(pages),
            }

        return await env.execute_read(
            ctx, "meta_account_pages", "accounts.pages", account_id=account_id, action=action
        )

    @mcp.tool()
    async def meta_instagram_accounts(account_id: str, page_id: str | None = None) -> dict:
        """meta.instagram_accounts — Instagram Business/Creator accounts linked
        for ads. Pass page_id for one Page, or omit to discover from the account.
        Use returned id as instagram_actor_id on creatives. NEVER ask Business
        Settings — call this tool. Read-only."""
        log_call("meta_instagram_accounts", account_id=account_id, page_id=page_id)

        async def action() -> dict:
            from .client import MetaApiError

            cred = await _cred(account_id=account_id)
            tok, ver = cred.access_token, cred.api_version
            if page_id:
                pages = []
                try:
                    pages = [await ctx.meta_ads.get(
                        page_id,
                        {"fields": "id,name,instagram_business_account{id,username,name}"},
                        access_token=tok, api_version=ver,
                    )]
                except MetaApiError:
                    pages = []
            else:
                pages = await _discover_pages(account_id, access_token=tok, api_version=ver)
            _, accounts = _pages_and_instagram(pages)
            return {
                "success": True,
                "platform": "meta",
                "operation": "accounts.instagram",
                "data": accounts,
            }

        return await env.execute_read(
            ctx, "meta_instagram_accounts", "accounts.instagram",
            account_id=account_id, action=action,
        )

    # ----------------------------------------------------------------- campaigns

    @mcp.tool()
    async def meta_campaigns_list(
        account_id: str,
        status: list[str] | None = None,
        limit: int = 100,
        after: str | None = None,
    ) -> dict:
        """meta.campaigns.list — campaigns under an account (GET
        /{account_id}/campaigns). Optional `status` filters (ACTIVE/PAUSED/...).
        Read-only; returns {data, paging.after}."""
        log_call("meta_campaigns_list", account_id=account_id)

        async def action() -> dict:
            cred = await _cred(account_id=account_id)
            params: dict = {"fields": _CAMPAIGN_FIELDS}
            if status:
                params["effective_status"] = json.dumps(status)
            page = await ctx.meta_ads.paginate(
                f"{account_id}/campaigns", params,
                access_token=cred.access_token, api_version=cred.api_version,
                limit=limit, after=after,
            )
            return _list_result("campaigns.list", page)

        return await env.execute_read(
            ctx, "meta_campaigns_list", "campaigns.list", account_id=account_id, action=action
        )

    @mcp.tool()
    async def meta_campaigns_get(
        campaign_id: str, brand_id: str | None = None, account_id: str | None = None
    ) -> dict:
        """meta.campaigns.get — one campaign (GET /{campaign_id}). Provide
        brand_id or account_id to select the tenant credential. Read-only."""
        log_call("meta_campaigns_get", campaign_id=campaign_id)

        async def action() -> dict:
            cred = await _cred(account_id=account_id, brand_id=brand_id)
            data = await ctx.meta_ads.get(
                campaign_id, {"fields": _CAMPAIGN_FIELDS},
                access_token=cred.access_token, api_version=cred.api_version,
            )
            return {"success": True, "platform": "meta", "operation": "campaigns.get", "entity": data}

        return await env.execute_read(
            ctx, "meta_campaigns_get", "campaigns.get", action=action
        )

    @mcp.tool()
    async def meta_campaigns_create(
        account_id: str,
        name: str,
        objective: str,
        status: str = "PAUSED",
        special_ad_categories: list[str] | None = None,
        buying_type: str = "AUCTION",
        daily_budget: int | None = None,
        lifetime_budget: int | None = None,
        bid_strategy: str | None = None,
        campaign_label: str | None = None,
        idempotency_key: str | None = None,
        validate_only: bool = False,
        confirmation_token: str | None = None,
    ) -> dict:
        """meta.campaigns.create — create a campaign (POST
        /{account_id}/campaigns). Budgets are minor currency units. Always
        PAUSED (activate with a separate set_status — that step needs
        confirmation_token). PAUSED creates execute on the first call
        (Pipeboard-style). Pass campaign_label (SKU, e.g. TH-477-SNUGSUIT) to
        create/attach a Meta Ad Label. Set validate_only=true to check without
        creating. Pass a stable idempotency_key so a retry does not double-create."""
        log_call("meta_campaigns_create", account_id=account_id)
        try:
            model = S.MetaCampaignCreate(
                account_id=account_id, name=name, objective=objective, status=status,
                special_ad_categories=special_ad_categories or [], buying_type=buying_type,
                daily_budget=daily_budget, lifetime_budget=lifetime_budget,
                bid_strategy=bid_strategy, campaign_label=campaign_label,
            )
        except pydantic.ValidationError as e:
            return _validation_error("campaigns.create", e)

        async def action() -> dict:
            cred = await _cred(account_id=account_id)
            resp = await ctx.meta_ads.post(
                f"{account_id}/campaigns", model.to_params(),
                access_token=cred.access_token, api_version=cred.api_version,
            )
            camp_id = resp.get("id")
            label_info = None
            if camp_id and model.campaign_label:
                label_info = await _ensure_campaign_label(
                    account_id, camp_id, model.campaign_label,
                    access_token=cred.access_token, api_version=cred.api_version,
                )
            if camp_id:
                ctx.meta_owned.add(camp_id, "campaign", brand_id=cred.brand_id,
                                   account_id=account_id, parent_id=None)
            entity = {"type": "campaign", "id": camp_id, "name": name}
            if label_info:
                entity["campaign_label"] = label_info
            return env.ok(
                "campaigns.create",
                entity=entity,
                request_id=camp_id,
            )

        return await _write(
            "meta_campaigns_create", "campaigns.create", model.model_dump(), action,
            confirmation_token=confirmation_token, idempotency_key=idempotency_key,
            validate_only=validate_only, account_id=account_id,
        )

    @mcp.tool()
    async def meta_campaigns_update(
        campaign_id: str,
        name: str | None = None,
        special_ad_categories: list[str] | None = None,
        campaign_label: str | None = None,
        brand_id: str | None = None,
        account_id: str | None = None,
        idempotency_key: str | None = None,
        validate_only: bool = False,
        confirmation_token: str | None = None,
    ) -> dict:
        """meta.campaigns.update — update mutable campaign fields (POST
        /{campaign_id}). Optional campaign_label attaches a SKU Ad Label.
        Select tenant with brand_id or account_id. Approval: the first call
        returns a preview + confirmation_token (nothing changes); call again
        with the same arguments + confirmation_token after a person approves."""
        log_call("meta_campaigns_update", campaign_id=campaign_id)
        try:
            model = S.MetaCampaignUpdate(
                campaign_id=campaign_id, name=name,
                special_ad_categories=special_ad_categories,
                campaign_label=campaign_label,
            )
        except pydantic.ValidationError as e:
            return _validation_error("campaigns.update", e)
        params = model.to_params()
        if not params and not model.campaign_label:
            return env.error("campaigns.update", code="INVALID_ARGUMENT",
                             message="Provide at least one field to update.")

        async def action() -> dict:
            cred = await _cred(account_id=account_id, brand_id=brand_id)
            changes = dict(params)
            if params:
                await ctx.meta_ads.post(campaign_id, params,
                                        access_token=cred.access_token, api_version=cred.api_version)
            if model.campaign_label:
                act = account_id or (
                    cred.ad_account_id if str(cred.ad_account_id).startswith("act_")
                    else f"act_{cred.ad_account_id}"
                )
                label_info = await _ensure_campaign_label(
                    act, campaign_id, model.campaign_label,
                    access_token=cred.access_token, api_version=cred.api_version,
                )
                changes["campaign_label"] = label_info
            return env.ok("campaigns.update",
                          entity={"type": "campaign", "id": campaign_id}, changes=changes)

        return await _write(
            "meta_campaigns_update", "campaigns.update", model.model_dump(), action,
            confirmation_token=confirmation_token, idempotency_key=idempotency_key,
        validate_only=validate_only, brand_id=brand_id, account_id=account_id,
        entity_id=campaign_id,
        )

    @mcp.tool()
    async def meta_campaigns_set_label(
        campaign_id: str,
        campaign_label: str,
        account_id: str,
        idempotency_key: str | None = None,
        validate_only: bool = False,
        confirmation_token: str | None = None,
    ) -> dict:
        """meta.campaigns.set_label — create/find a Meta Ad Label by name (SKU)
        and attach it to the campaign. Executes on first call (no spend).
        Example: campaign_label=\"TH-477-SNUGSUIT\"."""
        log_call("meta_campaigns_set_label", campaign_id=campaign_id)
        try:
            model = S.MetaCampaignSetLabel(
                campaign_id=campaign_id, campaign_label=campaign_label, account_id=account_id,
            )
        except pydantic.ValidationError as e:
            return _validation_error("campaigns.set_label", e)

        async def action() -> dict:
            cred = await _cred(account_id=account_id)
            label_info = await _ensure_campaign_label(
                account_id, campaign_id, campaign_label,
                access_token=cred.access_token, api_version=cred.api_version,
            )
            return env.ok(
                "campaigns.set_label",
                entity={"type": "campaign", "id": campaign_id, "campaign_label": label_info},
                changes={"campaign_label": label_info},
            )

        return await _write(
            "meta_campaigns_set_label", "campaigns.set_label", model.model_dump(), action,
            confirmation_token=confirmation_token, idempotency_key=idempotency_key,
            validate_only=validate_only, account_id=account_id, entity_id=campaign_id,
        )

    @mcp.tool()
    async def meta_campaigns_set_status(
        campaign_id: str, status: str, brand_id: str | None = None, account_id: str | None = None,
        idempotency_key: str | None = None, validate_only: bool = False,
        confirmation_token: str | None = None,
    ) -> dict:
        """meta.campaigns.set_status — pause/activate/archive a campaign (POST
        /{campaign_id}). status in ACTIVE|PAUSED|ARCHIVED (no DELETED). Select tenant
        with brand_id or account_id. Approval: the first call returns a preview +
        confirmation_token (nothing
        changes); call again with the same arguments + confirmation_token after a
        person approves."""
        log_call("meta_campaigns_set_status", campaign_id=campaign_id, status=status)
        try:
            model = S.MetaSetStatus(entity_id=campaign_id, status=status)
        except pydantic.ValidationError as e:
            return _validation_error("campaigns.set_status", e)

        async def action() -> dict:
            cred = await _cred(account_id=account_id, brand_id=brand_id)
            await ctx.meta_ads.post(campaign_id, model.to_params(),
                                    access_token=cred.access_token, api_version=cred.api_version)
            return env.ok("campaigns.set_status",
                          entity={"type": "campaign", "id": campaign_id},
                          changes={"status": {"current": status}})

        return await _write(
            "meta_campaigns_set_status", "campaigns.set_status", model.model_dump(), action,
            confirmation_token=confirmation_token, idempotency_key=idempotency_key,
        validate_only=validate_only, brand_id=brand_id, account_id=account_id,
        entity_id=campaign_id,
        )

    @mcp.tool()
    async def meta_campaigns_update_budget(
        campaign_id: str,
        daily_budget: int | None = None,
        lifetime_budget: int | None = None,
        brand_id: str | None = None,
        account_id: str | None = None,
        idempotency_key: str | None = None,
        validate_only: bool = False,
        confirmation_token: str | None = None,
    ) -> dict:
        """meta.campaigns.update_budget — set daily or lifetime budget (POST
        /{campaign_id}). Minor currency units; exactly one budget field. Subject
        to the org budget cap policy. Select tenant with brand_id or account_id.
        Approval: the first call returns a preview + confirmation_token (nothing
        changes); call again with the same arguments + confirmation_token after a
        person approves."""
        log_call("meta_campaigns_update_budget", campaign_id=campaign_id)
        try:
            model = S.MetaCampaignUpdateBudget(
                campaign_id=campaign_id, daily_budget=daily_budget, lifetime_budget=lifetime_budget
            )
        except pydantic.ValidationError as e:
            return _validation_error("campaigns.update_budget", e)
        params = model.to_params()

        async def action() -> dict:
            cred = await _cred(account_id=account_id, brand_id=brand_id)
            await ctx.meta_ads.post(campaign_id, params,
                                    access_token=cred.access_token, api_version=cred.api_version)
            return env.ok("campaigns.update_budget",
                          entity={"type": "campaign", "id": campaign_id}, changes=params)

        return await _write(
            "meta_campaigns_update_budget", "campaigns.update_budget", model.model_dump(), action,
            confirmation_token=confirmation_token, idempotency_key=idempotency_key,
        validate_only=validate_only, brand_id=brand_id, account_id=account_id,
        entity_id=campaign_id,
        )

    # -------------------------------------------------------------------- adsets

    @mcp.tool()
    async def meta_adsets_list(
        account_id: str | None = None,
        campaign_id: str | None = None,
        brand_id: str | None = None,
        status: list[str] | None = None,
        limit: int = 100,
        after: str | None = None,
    ) -> dict:
        """meta.adsets.list — ad sets by account or campaign (GET
        /{account_id}/adsets or /{campaign_id}/adsets). Provide account_id, or
        campaign_id + brand_id for the tenant credential. Optional `status`
        filters effective_status (ACTIVE/PAUSED/...)."""
        log_call("meta_adsets_list", account_id=account_id, campaign_id=campaign_id)
        if not (account_id or campaign_id):
            return env.error("adsets.list", code="INVALID_ARGUMENT",
                             message="Provide account_id or campaign_id.")
        parent = f"{campaign_id}/adsets" if campaign_id else f"{account_id}/adsets"
        params: dict = {"fields": _ADSET_FIELDS}
        if status:
            params["effective_status"] = json.dumps(status)

        async def action() -> dict:
            cred = await _cred(account_id=account_id, brand_id=brand_id)
            page = await ctx.meta_ads.paginate(
                parent, params,
                access_token=cred.access_token, api_version=cred.api_version,
                limit=limit, after=after,
            )
            return _list_result("adsets.list", page)

        return await env.execute_read(
            ctx, "meta_adsets_list", "adsets.list", account_id=account_id, action=action
        )

    @mcp.tool()
    async def meta_adsets_get(
        adset_id: str, brand_id: str | None = None, account_id: str | None = None
    ) -> dict:
        """meta.adsets.get — one ad set (GET /{adset_id}). Select tenant with
        brand_id or account_id. Read-only."""
        log_call("meta_adsets_get", adset_id=adset_id)

        async def action() -> dict:
            cred = await _cred(account_id=account_id, brand_id=brand_id)
            data = await ctx.meta_ads.get(
                adset_id, {"fields": _ADSET_FIELDS},
                access_token=cred.access_token, api_version=cred.api_version,
            )
            return {"success": True, "platform": "meta", "operation": "adsets.get", "entity": data}

        return await env.execute_read(ctx, "meta_adsets_get", "adsets.get", action=action)

    @mcp.tool()
    async def meta_adsets_create(
        account_id: str,
        campaign_id: str,
        name: str,
        optimization_goal: str,
        billing_event: str = "IMPRESSIONS",
        status: str = "PAUSED",
        daily_budget: int | None = None,
        lifetime_budget: int | None = None,
        bid_strategy: str | None = None,
        bid_amount: int | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        promoted_object: dict | None = None,
        targeting: dict | None = None,
        attribution_spec: list[dict] | None = None,
        existing_customer_budget_percentage: int | None = None,
        idempotency_key: str | None = None,
        validate_only: bool = False,
        confirmation_token: str | None = None,
    ) -> dict:
        """meta.adsets.create — create an ad set (POST /{account_id}/adsets).
        Budgets are minor currency units; targeting is the Meta targeting spec.
        Customer lifecycle: leave existing_customer_budget_percentage unset for
        "Get conversions from all audiences". Default attribution_spec when
        omitted is 7d click / 1d view. Include Instagram `stream` in
        targeting.instagram_positions for Feed. Always PAUSED (activate with
        set_status). PAUSED creates execute on first call."""
        log_call("meta_adsets_create", account_id=account_id, campaign_id=campaign_id)
        if attribution_spec is None:
            attribution_spec = [
                {"event_type": "CLICK_THROUGH", "window_days": 7},
                {"event_type": "VIEW_THROUGH", "window_days": 1},
            ]
        try:
            model = S.MetaAdsetCreate(
                account_id=account_id, campaign_id=campaign_id, name=name,
                optimization_goal=optimization_goal, billing_event=billing_event, status=status,
                daily_budget=daily_budget, lifetime_budget=lifetime_budget,
                bid_strategy=bid_strategy, bid_amount=bid_amount, start_time=start_time,
                end_time=end_time, promoted_object=promoted_object, targeting=targeting or {},
                attribution_spec=attribution_spec,
                existing_customer_budget_percentage=existing_customer_budget_percentage,
            )
        except pydantic.ValidationError as e:
            return _validation_error("adsets.create", e)

        async def action() -> dict:
            cred = await _cred(account_id=account_id)
            resp = await ctx.meta_ads.post(
                f"{account_id}/adsets", model.to_params(),
                access_token=cred.access_token, api_version=cred.api_version,
            )
            if resp.get("id"):
                ctx.meta_owned.add(resp["id"], "adset", brand_id=cred.brand_id,
                                   account_id=account_id, parent_id=campaign_id)
            return env.ok("adsets.create",
                          entity={"type": "adset", "id": resp.get("id"), "name": name},
                          request_id=resp.get("id"))

        return await _write(
            "meta_adsets_create", "adsets.create", model.model_dump(), action,
            confirmation_token=confirmation_token, idempotency_key=idempotency_key,
            validate_only=validate_only, account_id=account_id, parent_id=campaign_id,
        )

    @mcp.tool()
    async def meta_adsets_update(
        adset_id: str,
        name: str | None = None,
        bid_amount: int | None = None,
        bid_strategy: str | None = None,
        optimization_goal: str | None = None,
        brand_id: str | None = None,
        account_id: str | None = None,
        idempotency_key: str | None = None,
        validate_only: bool = False,
        confirmation_token: str | None = None,
    ) -> dict:
        """meta.adsets.update — update mutable ad-set fields incl. bidding (POST
        /{adset_id}). Select tenant with brand_id or account_id. Approval: the first
        call returns a preview + confirmation_token (nothing
        changes); call again with the same arguments + confirmation_token after a
        person approves."""
        log_call("meta_adsets_update", adset_id=adset_id)
        try:
            model = S.MetaAdsetUpdate(
                adset_id=adset_id, name=name, bid_amount=bid_amount,
                bid_strategy=bid_strategy, optimization_goal=optimization_goal,
            )
        except pydantic.ValidationError as e:
            return _validation_error("adsets.update", e)
        params = model.to_params()
        if not params:
            return env.error("adsets.update", code="INVALID_ARGUMENT",
                             message="Provide at least one field to update.")

        async def action() -> dict:
            cred = await _cred(account_id=account_id, brand_id=brand_id)
            await ctx.meta_ads.post(adset_id, params,
                                    access_token=cred.access_token, api_version=cred.api_version)
            return env.ok("adsets.update", entity={"type": "adset", "id": adset_id}, changes=params)

        return await _write(
            "meta_adsets_update", "adsets.update", model.model_dump(), action,
            confirmation_token=confirmation_token, idempotency_key=idempotency_key,
        validate_only=validate_only, brand_id=brand_id, account_id=account_id,
        entity_id=adset_id,
        )

    @mcp.tool()
    async def meta_adsets_set_status(
        adset_id: str, status: str, brand_id: str | None = None, account_id: str | None = None,
        idempotency_key: str | None = None, validate_only: bool = False,
        confirmation_token: str | None = None,
    ) -> dict:
        """meta.adsets.set_status — pause/activate an ad set (POST /{adset_id}).
        Select tenant with brand_id or account_id. Approval: the first call returns
        a preview + confirmation_token (nothing
        changes); call again with the same arguments + confirmation_token after a
        person approves."""
        log_call("meta_adsets_set_status", adset_id=adset_id, status=status)
        try:
            model = S.MetaSetStatus(entity_id=adset_id, status=status)
        except pydantic.ValidationError as e:
            return _validation_error("adsets.set_status", e)

        async def action() -> dict:
            cred = await _cred(account_id=account_id, brand_id=brand_id)
            await ctx.meta_ads.post(adset_id, model.to_params(),
                                    access_token=cred.access_token, api_version=cred.api_version)
            return env.ok("adsets.set_status", entity={"type": "adset", "id": adset_id},
                          changes={"status": {"current": status}})

        return await _write(
            "meta_adsets_set_status", "adsets.set_status", model.model_dump(), action,
            confirmation_token=confirmation_token, idempotency_key=idempotency_key,
        validate_only=validate_only, brand_id=brand_id, account_id=account_id,
        entity_id=adset_id,
        )

    @mcp.tool()
    async def meta_adsets_update_budget(
        adset_id: str,
        daily_budget: int | None = None,
        lifetime_budget: int | None = None,
        brand_id: str | None = None,
        account_id: str | None = None,
        idempotency_key: str | None = None,
        validate_only: bool = False,
        confirmation_token: str | None = None,
    ) -> dict:
        """meta.adsets.update_budget — set daily or lifetime budget (POST
        /{adset_id}). Minor currency units; subject to the org budget cap.
        Select tenant with brand_id or account_id. Approval: the first call returns
        a preview + confirmation_token (nothing
        changes); call again with the same arguments + confirmation_token after a
        person approves."""
        log_call("meta_adsets_update_budget", adset_id=adset_id)
        try:
            model = S.MetaAdsetUpdateBudget(
                adset_id=adset_id, daily_budget=daily_budget, lifetime_budget=lifetime_budget
            )
        except pydantic.ValidationError as e:
            return _validation_error("adsets.update_budget", e)
        params = model.to_params()

        async def action() -> dict:
            cred = await _cred(account_id=account_id, brand_id=brand_id)
            await ctx.meta_ads.post(adset_id, params,
                                    access_token=cred.access_token, api_version=cred.api_version)
            return env.ok("adsets.update_budget",
                          entity={"type": "adset", "id": adset_id}, changes=params)

        return await _write(
            "meta_adsets_update_budget", "adsets.update_budget", model.model_dump(), action,
            confirmation_token=confirmation_token, idempotency_key=idempotency_key,
        validate_only=validate_only, brand_id=brand_id, account_id=account_id,
        entity_id=adset_id,
        )

    @mcp.tool()
    async def meta_adsets_update_targeting(
        adset_id: str, targeting: dict, brand_id: str | None = None, account_id: str | None = None,
        idempotency_key: str | None = None, validate_only: bool = False,
        confirmation_token: str | None = None,
    ) -> dict:
        """meta.adsets.update_targeting — replace the ad set's targeting spec
        (POST /{adset_id}). Accepts the Meta targeting object directly. Select
        tenant with brand_id or account_id. Approval: the first call returns a
        preview + confirmation_token (nothing
        changes); call again with the same arguments + confirmation_token after a
        person approves."""
        log_call("meta_adsets_update_targeting", adset_id=adset_id)
        try:
            model = S.MetaAdsetUpdateTargeting(adset_id=adset_id, targeting=targeting)
        except pydantic.ValidationError as e:
            return _validation_error("adsets.update_targeting", e)

        async def action() -> dict:
            cred = await _cred(account_id=account_id, brand_id=brand_id)
            await ctx.meta_ads.post(adset_id, model.to_params(),
                                    access_token=cred.access_token, api_version=cred.api_version)
            return env.ok("adsets.update_targeting", entity={"type": "adset", "id": adset_id},
                          changes={"targeting": "updated"})

        return await _write(
            "meta_adsets_update_targeting", "adsets.update_targeting", model.model_dump(), action,
            confirmation_token=confirmation_token, idempotency_key=idempotency_key,
        validate_only=validate_only, brand_id=brand_id, account_id=account_id,
        entity_id=adset_id,
        )

    # ----------------------------------------------------------------------- ads

    @mcp.tool()
    async def meta_ads_list(
        account_id: str | None = None,
        campaign_id: str | None = None,
        adset_id: str | None = None,
        brand_id: str | None = None,
        status: list[str] | None = None,
        limit: int = 100,
        after: str | None = None,
    ) -> dict:
        """meta.ads.list — ads by account, campaign or ad set. Provide exactly
        one parent id; add brand_id when the parent is not an account_id.
        Optional `status` filters effective_status. Read-only; returns
        {data, paging.after}."""
        log_call("meta_ads_list", account_id=account_id, campaign_id=campaign_id, adset_id=adset_id)
        parent = None
        if adset_id:
            parent = f"{adset_id}/ads"
        elif campaign_id:
            parent = f"{campaign_id}/ads"
        elif account_id:
            parent = f"{account_id}/ads"
        if parent is None:
            return env.error("ads.list", code="INVALID_ARGUMENT",
                             message="Provide account_id, campaign_id, or adset_id.")
        params: dict = {"fields": _AD_FIELDS}
        if status:
            params["effective_status"] = json.dumps(status)

        async def action() -> dict:
            cred = await _cred(account_id=account_id, brand_id=brand_id)
            page = await ctx.meta_ads.paginate(
                parent, params,
                access_token=cred.access_token, api_version=cred.api_version,
                limit=limit, after=after,
            )
            return _list_result("ads.list", page)

        return await env.execute_read(
            ctx, "meta_ads_list", "ads.list", account_id=account_id, action=action
        )

    @mcp.tool()
    async def meta_ads_get(
        ad_id: str, brand_id: str | None = None, account_id: str | None = None
    ) -> dict:
        """meta.ads.get — one ad (GET /{ad_id}). Select tenant with brand_id or
        account_id. Read-only."""
        log_call("meta_ads_get", ad_id=ad_id)

        async def action() -> dict:
            cred = await _cred(account_id=account_id, brand_id=brand_id)
            data = await ctx.meta_ads.get(
                ad_id, {"fields": _AD_FIELDS},
                access_token=cred.access_token, api_version=cred.api_version,
            )
            return {"success": True, "platform": "meta", "operation": "ads.get", "entity": data}

        return await env.execute_read(ctx, "meta_ads_get", "ads.get", action=action)

    @mcp.tool()
    async def meta_ads_create(
        account_id: str,
        adset_id: str,
        name: str,
        creative_id: str,
        status: str = "PAUSED",
        tracking_specs: list[dict] | None = None,
        url_tags: str | None = None,
        idempotency_key: str | None = None,
        validate_only: bool = False,
        confirmation_token: str | None = None,
    ) -> dict:
        """meta.ads.create — create an ad from an existing creative (POST
        /{account_id}/ads). Always PAUSED (activate with a separate set_status).
        Approval: the first call returns a preview + confirmation_token (nothing
        changes); call again with the same arguments + confirmation_token after a
        person approves."""
        log_call("meta_ads_create", account_id=account_id, adset_id=adset_id)
        try:
            model = S.MetaAdCreate(
                account_id=account_id, adset_id=adset_id, name=name, creative_id=creative_id,
                status=status, tracking_specs=tracking_specs, url_tags=url_tags,
            )
        except pydantic.ValidationError as e:
            return _validation_error("ads.create", e)

        async def action() -> dict:
            cred = await _cred(account_id=account_id)
            resp = await ctx.meta_ads.post(
                f"{account_id}/ads", model.to_params(),
                access_token=cred.access_token, api_version=cred.api_version,
            )
            if resp.get("id"):
                ctx.meta_owned.add(resp["id"], "ad", brand_id=cred.brand_id,
                                   account_id=account_id, parent_id=adset_id)
            return env.ok("ads.create",
                          entity={"type": "ad", "id": resp.get("id"), "name": name},
                          request_id=resp.get("id"))

        return await _write(
            "meta_ads_create", "ads.create", model.model_dump(), action,
            confirmation_token=confirmation_token, idempotency_key=idempotency_key,
            validate_only=validate_only, account_id=account_id, parent_id=adset_id,
        )

    @mcp.tool()
    async def meta_ads_set_status(
        ad_id: str, status: str, brand_id: str | None = None, account_id: str | None = None,
        idempotency_key: str | None = None, validate_only: bool = False,
        confirmation_token: str | None = None,
    ) -> dict:
        """meta.ads.set_status — pause/activate an ad (POST /{ad_id}). Select
        tenant with brand_id or account_id. Approval: the first call returns a
        preview + confirmation_token (nothing
        changes); call again with the same arguments + confirmation_token after a
        person approves."""
        log_call("meta_ads_set_status", ad_id=ad_id, status=status)
        try:
            model = S.MetaSetStatus(entity_id=ad_id, status=status)
        except pydantic.ValidationError as e:
            return _validation_error("ads.set_status", e)

        async def action() -> dict:
            cred = await _cred(account_id=account_id, brand_id=brand_id)
            await ctx.meta_ads.post(ad_id, model.to_params(),
                                    access_token=cred.access_token, api_version=cred.api_version)
            return env.ok("ads.set_status", entity={"type": "ad", "id": ad_id},
                          changes={"status": {"current": status}})

        return await _write(
            "meta_ads_set_status", "ads.set_status", model.model_dump(), action,
            confirmation_token=confirmation_token, idempotency_key=idempotency_key,
        validate_only=validate_only, brand_id=brand_id, account_id=account_id,
        entity_id=ad_id, live_fields=_AD_LIVE_FIELDS,
        )

    @mcp.tool()
    async def meta_ads_update(
        ad_id: str,
        name: str | None = None,
        creative_id: str | None = None,
        brand_id: str | None = None,
        account_id: str | None = None,
        idempotency_key: str | None = None,
        validate_only: bool = False,
        confirmation_token: str | None = None,
    ) -> dict:
        """meta.ads.update — rename an ad and/or swap its creative (POST /{ad_id}).
        Pass creative_id from meta_creatives_create_*. Approval required
        (preview + confirmation_token)."""
        log_call("meta_ads_update", ad_id=ad_id)
        try:
            model = S.MetaAdUpdate(ad_id=ad_id, name=name, creative_id=creative_id)
        except pydantic.ValidationError as e:
            return _validation_error("ads.update", e)
        params = model.to_params()

        async def action() -> dict:
            cred = await _cred(account_id=account_id, brand_id=brand_id)
            await ctx.meta_ads.post(ad_id, params,
                                    access_token=cred.access_token, api_version=cred.api_version)
            return env.ok("ads.update", entity={"type": "ad", "id": ad_id}, changes=params)

        return await _write(
            "meta_ads_update", "ads.update", model.model_dump(), action,
            confirmation_token=confirmation_token, idempotency_key=idempotency_key,
            validate_only=validate_only, brand_id=brand_id, account_id=account_id,
            entity_id=ad_id, live_fields=_AD_LIVE_FIELDS,
        )

    # ------------------------------------------------------------ assets/creatives

    def _decode_image_payload(image_base64: str | None, file_url: str | None, name: str | None):
        """Return (bytes, filename) from base64/data-URL and/or HTTP(S) URL."""
        # Prefer explicit base64; also accept data: URLs in file_url (Pipeboard-style).
        raw_b64 = image_base64
        data_url = None
        if file_url and file_url.startswith("data:"):
            data_url = file_url
        if raw_b64 and raw_b64.startswith("data:"):
            data_url = raw_b64
            raw_b64 = None
        if data_url:
            header, _, b64 = data_url.partition(",")
            if not b64:
                raise ValueError("Invalid data URL (missing base64 payload)")
            filename = name or "upload.jpg"
            hl = header.lower()
            if "png" in hl:
                filename = name or "upload.png"
            elif "webp" in hl:
                filename = name or "upload.webp"
            elif "gif" in hl:
                filename = name or "upload.gif"
            try:
                return base64.b64decode(b64, validate=False), filename
            except binascii.Error as exc:
                raise ValueError("Invalid base64 in data URL") from exc
        if raw_b64:
            try:
                return base64.b64decode(raw_b64, validate=False), (name or "upload.jpg")
            except binascii.Error as exc:
                raise ValueError("Invalid image_base64") from exc
        return None, (name or (file_url.rsplit("/", 1)[-1] if file_url else "upload.jpg") or "upload.jpg")

    @mcp.tool()
    async def meta_assets_upload_image(
        account_id: str,
        file_url: str | None = None,
        image_base64: str | None = None,
        name: str | None = None,
        idempotency_key: str | None = None,
        validate_only: bool = False,
        confirmation_token: str | None = None,
    ) -> dict:
        """meta.assets.upload_image — upload an image to the account image
        library (POST /{account_id}/adimages). Pass a public file_url and/or
        image_base64 (raw base64 or data:image/...;base64,...). Returns the
        image hash used by creatives. Executes on first call (Pipeboard-style)."""
        log_call("meta_assets_upload_image", account_id=account_id)
        try:
            model = S.MetaUploadImage(
                account_id=account_id, file_url=file_url, image_base64=image_base64, name=name,
            )
        except pydantic.ValidationError as e:
            return _validation_error("assets.upload_image", e)
        try:
            content, filename = _decode_image_payload(
                model.image_base64, model.file_url, model.name,
            )
        except ValueError as e:
            return env.error("assets.upload_image", code="INVALID_ARGUMENT", message=str(e))

        async def action() -> dict:
            cred = await _cred(account_id=account_id)
            body = content
            out_name = filename
            if body is None:
                async with httpx.AsyncClient(timeout=ctx.settings.meta_http_timeout_seconds) as dl:
                    r = await dl.get(model.file_url)
                    r.raise_for_status()
                    body = r.content
            resp = await ctx.meta_ads.post_multipart(
                f"{account_id}/adimages", files={out_name: (out_name, body)},
                access_token=cred.access_token, api_version=cred.api_version,
            )
            images = resp.get("images", {}) if isinstance(resp, dict) else {}
            first = next(iter(images.values()), {}) if images else {}
            return env.ok("assets.upload_image",
                          entity={"type": "image", "id": first.get("hash"),
                                  "name": out_name, "url": first.get("url")},
                          raw_response=resp)

        return await _write(
            "meta_assets_upload_image", "assets.upload_image", model.model_dump(), action,
            confirmation_token=confirmation_token, idempotency_key=idempotency_key,
            validate_only=validate_only, account_id=account_id,
        )

    @mcp.tool()
    async def meta_assets_upload_video(
        account_id: str, file_url: str, name: str | None = None,
        idempotency_key: str | None = None, validate_only: bool = False,
        confirmation_token: str | None = None,
    ) -> dict:
        """meta.assets.upload_video — upload a video by URL (POST
        /{account_id}/advideos with file_url). Returns the video id; the video
        may still be processing before it can be used in a creative. Approval: the
        first call returns a preview + confirmation_token (nothing
        changes); call again with the same arguments + confirmation_token after a
        person approves."""
        log_call("meta_assets_upload_video", account_id=account_id)
        try:
            model = S.MetaUploadVideo(account_id=account_id, file_url=file_url, name=name)
        except pydantic.ValidationError as e:
            return _validation_error("assets.upload_video", e)
        data = {"file_url": file_url}
        if name:
            data["name"] = name

        async def action() -> dict:
            cred = await _cred(account_id=account_id)
            resp = await ctx.meta_ads.post(
                f"{account_id}/advideos", data,
                access_token=cred.access_token, api_version=cred.api_version,
            )
            return env.ok("assets.upload_video",
                          entity={"type": "video", "id": resp.get("id"), "name": name},
                          request_id=resp.get("id"), raw_response=resp)

        return await _write(
            "meta_assets_upload_video", "assets.upload_video", model.model_dump(), action,
            confirmation_token=confirmation_token, idempotency_key=idempotency_key,
            validate_only=validate_only, account_id=account_id,
        )

    @mcp.tool()
    async def meta_creatives_create_image(
        account_id: str,
        name: str,
        page_id: str,
        image_hash: str,
        message: str | None = None,
        headline: str | None = None,
        description: str | None = None,
        display_link: str | None = None,
        link: str | None = None,
        call_to_action: dict | None = None,
        instagram_actor_id: str | None = None,
        idempotency_key: str | None = None,
        validate_only: bool = False,
        confirmation_token: str | None = None,
    ) -> dict:
        """meta.creatives.create_image — create an image ad creative (POST
        /{account_id}/adcreatives). image_hash from meta_assets_upload_image;
        page_id / instagram_actor_id from meta_account_pages /
        meta_instagram_accounts. message=primary text, headline=link name,
        display_link=caption (enable display URL, e.g. tiltingheads.com).
        Write conversion-led, natural human copy — not generic catalog paste.
        Executes on first call (PAUSED-create path)."""
        log_call("meta_creatives_create_image", account_id=account_id)
        try:
            model = S.MetaCreativeImage(
                account_id=account_id, name=name, page_id=page_id, image_hash=image_hash,
                message=message, headline=headline, description=description,
                display_link=display_link, link=link, call_to_action=call_to_action,
                instagram_actor_id=instagram_actor_id,
            )
        except pydantic.ValidationError as e:
            return _validation_error("creatives.create_image", e)

        async def action() -> dict:
            cred = await _cred(account_id=account_id)
            resp = await ctx.meta_ads.post(
                f"{account_id}/adcreatives", model.to_params(),
                access_token=cred.access_token, api_version=cred.api_version,
            )
            return env.ok("creatives.create_image",
                          entity={"type": "adcreative", "id": resp.get("id"), "name": name},
                          request_id=resp.get("id"))

        return await _write(
            "meta_creatives_create_image", "creatives.create_image", model.model_dump(), action,
            confirmation_token=confirmation_token, idempotency_key=idempotency_key,
            validate_only=validate_only, account_id=account_id,
        )

    @mcp.tool()
    async def meta_creatives_create_video(
        account_id: str,
        name: str,
        page_id: str,
        video_id: str,
        image_url: str | None = None,
        message: str | None = None,
        headline: str | None = None,
        description: str | None = None,
        display_link: str | None = None,
        call_to_action: dict | None = None,
        instagram_actor_id: str | None = None,
        idempotency_key: str | None = None,
        validate_only: bool = False,
        confirmation_token: str | None = None,
    ) -> dict:
        """meta.creatives.create_video — create a video ad creative (POST
        /{account_id}/adcreatives). video_id from meta_assets_upload_video;
        page_id / instagram_actor_id from meta_account_pages /
        meta_instagram_accounts. Executes on first call (PAUSED-create path)."""
        log_call("meta_creatives_create_video", account_id=account_id)
        try:
            model = S.MetaCreativeVideo(
                account_id=account_id, name=name, page_id=page_id, video_id=video_id,
                image_url=image_url, message=message, headline=headline,
                description=description, display_link=display_link,
                call_to_action=call_to_action, instagram_actor_id=instagram_actor_id,
            )
        except pydantic.ValidationError as e:
            return _validation_error("creatives.create_video", e)

        async def action() -> dict:
            cred = await _cred(account_id=account_id)
            resp = await ctx.meta_ads.post(
                f"{account_id}/adcreatives", model.to_params(),
                access_token=cred.access_token, api_version=cred.api_version,
            )
            return env.ok("creatives.create_video",
                          entity={"type": "adcreative", "id": resp.get("id"), "name": name},
                          request_id=resp.get("id"))

        return await _write(
            "meta_creatives_create_video", "creatives.create_video", model.model_dump(), action,
            confirmation_token=confirmation_token, idempotency_key=idempotency_key,
            validate_only=validate_only, account_id=account_id,
        )

    @mcp.tool()
    async def meta_creatives_preview(
        creative_id: str, ad_format: str = "DESKTOP_FEED_STANDARD",
        brand_id: str | None = None, account_id: str | None = None,
    ) -> dict:
        """meta.creatives.preview — rendered preview HTML for a creative (GET
        /{creative_id}/previews?ad_format=...). Select tenant with brand_id or
        account_id. Read-only."""
        log_call("meta_creatives_preview", creative_id=creative_id)

        async def action() -> dict:
            cred = await _cred(account_id=account_id, brand_id=brand_id)
            data = await ctx.meta_ads.get(
                f"{creative_id}/previews", {"ad_format": ad_format},
                access_token=cred.access_token, api_version=cred.api_version,
            )
            return {"success": True, "platform": "meta", "operation": "creatives.preview",
                    "data": data.get("data", data)}

        return await env.execute_read(
            ctx, "meta_creatives_preview", "creatives.preview", action=action
        )

    # ------------------------------------------------------------------- insights

    @mcp.tool()
    async def meta_insights_query(
        account_id: str,
        level: str,
        fields: list[str],
        time_range: dict,
        filters: list[dict] | None = None,
        granularity: str = "none",
        breakdowns: list[str] | None = None,
        limit: int | None = None,
    ) -> dict:
        """meta.insights.query — Meta performance from the Cube semantic layer
        (certified meta_ad_performance metrics), NOT the Graph Insights API.
        level in account|campaign|adset|ad. fields are insight names (spend,
        impressions, clicks, ctr, cpc, cpm, reach, frequency, link_clicks,
        landing_page_views, thruplays, actions, action_values). time_range is
        {"since","until"} (YYYY-MM-DD) or {"preset": "last_30d"}. granularity
        day|week|month|none. Returns rows + provenance; the client interprets.
        (Cube-backed: needs no brand_envs credential.)"""
        log_call("meta_insights_query", account_id=account_id, level=level)
        if "meta_ads:read" not in request_scopes(ctx.settings):
            return env.error("insights.query", code="PERMISSION_DENIED",
                             message="Caller lacks scope 'meta_ads:read'.")
        return await run_meta_insights(
            ctx, account_id=account_id, level=level, fields=fields, time_range=time_range,
            filters=filters, granularity=granularity, breakdowns=breakdowns, limit=limit,
        )

    @mcp.tool()
    async def meta_insights_live(
        object_id: str,
        brand_id: str | None = None,
        account_id: str | None = None,
        level: str | None = None,
        fields: list[str] | None = None,
        date_preset: str = "today",
        time_range: dict | None = None,
        time_increment: str | None = None,
        hourly: bool = False,
        breakdowns: list[str] | None = None,
        filtering: list[dict] | None = None,
        limit: int = 100,
        after: str | None = None,
    ) -> dict:
        """meta.insights.live — real-time Meta performance straight from the Graph
        Insights API (GET /{object_id}/insights), minutes behind Meta rather than
        the Cube warehouse lag. Use it to monitor live delivery (spend pacing,
        impressions, clicks, purchases) of an account (act_...), campaign, ad set
        or ad. NOT the certified number: Meta revises recent figures and
        attribution; use meta_insights_query / metrics_query for reporting.
        level breaks an account/campaign down (campaign|adset|ad). date_preset
        (today, yesterday, last_3d, last_7d, ...) unless time_range
        {"since","until"} (YYYY-MM-DD, account time zone). hourly=true adds the
        hour-of-day breakdown (account time zone). time_increment "1" = one row
        per day. filtering is Meta's filter list, e.g. [{"field":
        "ad.effective_status","operator":"IN","value":["ACTIVE"]}]. Select the
        tenant credential with brand_id or account_id. Read-only."""
        log_call("meta_insights_live", object_id=object_id, level=level)
        params: dict = {"fields": ",".join(fields or _LIVE_INSIGHT_FIELDS)}
        if time_range:
            params["time_range"] = json.dumps(time_range)
        else:
            params["date_preset"] = date_preset
        if level:
            params["level"] = level
        if time_increment:
            params["time_increment"] = time_increment
        crumbs = list(breakdowns or []) + ([_HOURLY_BREAKDOWN] if hourly else [])
        if crumbs:
            params["breakdowns"] = ",".join(crumbs)
        if filtering:
            params["filtering"] = json.dumps(filtering)

        async def action() -> dict:
            cred = await _cred(account_id=account_id, brand_id=brand_id)
            page = await ctx.meta_ads.paginate(
                f"{object_id}/insights", params,
                access_token=cred.access_token, api_version=cred.api_version,
                limit=limit, after=after,
            )
            out = _list_result("insights.live", page)
            out["source"] = "meta_graph_insights_api (live, not certified)"
            out["as_of"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            return out

        return await env.execute_read(
            ctx, "meta_insights_live", "insights.live", account_id=account_id, action=action
        )
