"""ads_google_* tools (D-239): Google Ads API v25 reads + GAQL, budget / campaign,
ad group / ad / keyword writes, assets and targeting, all governed by the same
policy, approval and write guard as Meta.

Ids are resource names (customers/<cid>/campaigns/<id>), so the policy brand
always comes from the customer id in core.brand_envs. Money: Google micros ->
policy minor units (micros // 10_000, 2-decimal currencies such as INR).
"""


import base64
from typing import Any, Optional

from ..brand_envs import BrandEnvs, norm_google_customer
from ..gateway import WriteSpec
from . import sdk

PLATFORM = "google-ads"  # core.brand_envs platform
MICROS_PER_MINOR = 10_000  # shortcut: assumes a 2-decimal currency; read customer.currency_code for JPY-like ones
DATE_RANGES = frozenset({"TODAY", "YESTERDAY", "LAST_7_DAYS", "LAST_14_DAYS", "LAST_30_DAYS", "THIS_MONTH",
                         "LAST_MONTH", "THIS_WEEK_SUN_TODAY", "LAST_WEEK_SUN_SAT"})
KINDS = {"budget": "campaignBudgets", "campaign": "campaigns", "ad_group": "adGroups", "ad": "adGroupAds",
         "keyword": "adGroupCriteria", "asset": "assets"}


# ---------------- helpers ----------------

def cid(value: Any) -> str:
    c = norm_google_customer(str(value or ""))
    if not c or not c.isdigit():
        raise ValueError(f"customer_id must be digits (got {value!r}).")
    return c


def resource(value: str, kind: str) -> str:
    """Validated resource name (also what keeps GAQL filters injection-free)."""
    parts = str(value or "").split("/")
    ok = (len(parts) == 4 and parts[0] == "customers" and parts[1].isdigit() and parts[2] == KINDS[kind]
          and all(p.isdigit() for p in parts[3].split("~")))
    if not ok:
        raise ValueError(f"{value!r} is not a {kind} resource name (customers/<id>/{KINDS[kind]}/<id>).")
    return value


def customer_of(resource_name: str | None) -> str | None:
    parts = str(resource_name or "").split("/")
    return parts[1] if len(parts) >= 2 and parts[0] == "customers" and parts[1].isdigit() else None


def _mask(fields: list[str]) -> str:
    return ",".join("".join(w if i == 0 else w.capitalize() for i, w in enumerate(f.split("_"))) for f in fields)


def _update(op_key: str, res: str, fields: dict) -> dict:
    fields = {k: v for k, v in fields.items() if v is not None}
    if not fields:
        raise ValueError("Nothing to update.")
    if str(fields.get("status", "")).upper() == "REMOVED":  # Google only removes via a remove operation
        if len(fields) > 1:
            raise ValueError("status REMOVED cannot be combined with other changes.")
        return {op_key: {"remove": res}}
    return {op_key: {"update": {"resource_name": res, **fields}, "update_mask": _mask(list(fields))}}


def normalize(kw: dict) -> dict:
    out: dict = {}
    if kw.get("name"):
        out["name"] = kw["name"]
    status = kw.get("status")
    if status:
        out["status"] = "DELETED" if str(status).upper() == "REMOVED" else str(status).upper()
    if kw.get("amount_micros") is not None:
        out["daily_budget"] = int(kw["amount_micros"]) // MICROS_PER_MINOR
    if kw.get("cpc_bid_micros") is not None:
        out["bid_amount"] = int(kw["cpc_bid_micros"]) // MICROS_PER_MINOR
    urls = list(kw.get("final_urls") or [])
    suffix = (kw.get("final_url_suffix") or "").lstrip("?&")
    if suffix:
        urls = [u + ("&" if "?" in u else "?") + suffix for u in urls]
    if urls:
        out["urls"] = urls
    return out


# ---------------- writes (run only inside AdsGateway.execute) ----------------

async def budget_create(customer_id: str, name: str, amount_micros: int, delivery_method: str = "STANDARD",
                        google_config: Optional[dict] = None) -> dict:
    """Create a daily campaign budget (amount in micros: ₹500 = 500000000)."""
    return await sdk.mutate(google_config, cid(customer_id), [{"campaign_budget_operation": {"create": {
        "name": name, "amount_micros": int(amount_micros), "delivery_method": delivery_method,
        "explicitly_shared": False}}}])


async def budget_update(customer_id: str, budget_resource: str, amount_micros: Optional[int] = None,
                        name: Optional[str] = None, google_config: Optional[dict] = None) -> dict:
    """Change a campaign budget's daily amount (micros) or name."""
    return await sdk.mutate(google_config, cid(customer_id), [_update(
        "campaign_budget_operation", resource(budget_resource, "budget"),
        {"amount_micros": None if amount_micros is None else int(amount_micros), "name": name})])


_BIDDING = {"MANUAL_CPC": {"manual_cpc": {}}, "MAXIMIZE_CLICKS": {"target_spend": {}},
            "MAXIMIZE_CONVERSIONS": {"maximize_conversions": {}}}


async def campaign_create(customer_id: str, name: str, budget_resource: str,
                          advertising_channel_type: str = "SEARCH", bidding_strategy: str = "MANUAL_CPC",
                          status: str = "PAUSED", target_google_search: bool = True,
                          target_search_network: bool = False, target_content_network: bool = False,
                          start_date_time: Optional[str] = None, end_date_time: Optional[str] = None,
                          final_url_suffix: Optional[str] = None,
                          google_config: Optional[dict] = None) -> dict:
    """Create a campaign on a budget you created. bidding_strategy: MANUAL_CPC |
    MAXIMIZE_CLICKS | MAXIMIZE_CONVERSIONS. Dates 'yyyy-MM-dd HH:mm:ss'. Declares
    no EU political advertising."""
    if bidding_strategy not in _BIDDING:
        raise ValueError(f"bidding_strategy must be one of {sorted(_BIDDING)}")
    body = {"name": name, "campaign_budget": resource(budget_resource, "budget"),
            "advertising_channel_type": advertising_channel_type, "status": status,
            "network_settings": {"target_google_search": target_google_search,
                                 "target_search_network": target_search_network,
                                 "target_content_network": target_content_network,
                                 "target_partner_search_network": False},
            "contains_eu_political_advertising": "DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING",
            **_BIDDING[bidding_strategy]}
    for k, v in (("start_date_time", start_date_time), ("end_date_time", end_date_time),
                 ("final_url_suffix", final_url_suffix)):
        if v:
            body[k] = v
    return await sdk.mutate(google_config, cid(customer_id), [{"campaign_operation": {"create": body}}])


async def campaign_update(customer_id: str, campaign_resource: str, name: Optional[str] = None,
                          status: Optional[str] = None, final_url_suffix: Optional[str] = None,
                          end_date_time: Optional[str] = None, google_config: Optional[dict] = None) -> dict:
    """Rename, pause/enable (status) or change the URL suffix / end of a campaign."""
    return await sdk.mutate(google_config, cid(customer_id), [_update(
        "campaign_operation", resource(campaign_resource, "campaign"),
        {"name": name, "status": status, "final_url_suffix": final_url_suffix, "end_date_time": end_date_time})])


async def ad_group_create(customer_id: str, campaign_resource: str, name: str,
                          cpc_bid_micros: Optional[int] = None, status: str = "PAUSED",
                          type: str = "SEARCH_STANDARD", google_config: Optional[dict] = None) -> dict:
    """Create an ad group in a campaign you created."""
    body = {"name": name, "campaign": resource(campaign_resource, "campaign"), "status": status, "type": type}
    if cpc_bid_micros is not None:
        body["cpc_bid_micros"] = int(cpc_bid_micros)
    return await sdk.mutate(google_config, cid(customer_id), [{"ad_group_operation": {"create": body}}])


async def ad_group_update(customer_id: str, ad_group_resource: str, name: Optional[str] = None,
                          status: Optional[str] = None, cpc_bid_micros: Optional[int] = None,
                          google_config: Optional[dict] = None) -> dict:
    """Rename, pause/enable or change the default CPC bid of an ad group."""
    return await sdk.mutate(google_config, cid(customer_id), [_update(
        "ad_group_operation", resource(ad_group_resource, "ad_group"),
        {"name": name, "status": status, "cpc_bid_micros": None if cpc_bid_micros is None else int(cpc_bid_micros)})])


async def responsive_search_ad_create(customer_id: str, ad_group_resource: str, headlines: list[str],
                                      descriptions: list[str], final_urls: list[str], path1: Optional[str] = None,
                                      path2: Optional[str] = None, status: str = "PAUSED",
                                      google_config: Optional[dict] = None) -> dict:
    """Create a responsive search ad (3-15 headlines <= 30 chars, 2-4
    descriptions <= 90 chars) in an ad group you created."""
    rsa: dict = {"headlines": [{"text": h} for h in headlines], "descriptions": [{"text": d} for d in descriptions]}
    if path1:
        rsa["path1"] = path1
    if path2:
        rsa["path2"] = path2
    return await sdk.mutate(google_config, cid(customer_id), [{"ad_group_ad_operation": {"create": {
        "ad_group": resource(ad_group_resource, "ad_group"), "status": status,
        "ad": {"final_urls": final_urls, "responsive_search_ad": rsa}}}}])


async def ad_update(customer_id: str, ad_group_ad_resource: str, status: str,
                    google_config: Optional[dict] = None) -> dict:
    """Pause or enable an ad (ENABLED | PAUSED)."""
    return await sdk.mutate(google_config, cid(customer_id), [_update(
        "ad_group_ad_operation", resource(ad_group_ad_resource, "ad"), {"status": status})])


async def keywords_add(customer_id: str, ad_group_resource: str, keywords: list[dict],
                       cpc_bid_micros: Optional[int] = None, status: str = "PAUSED", negative: bool = False,
                       google_config: Optional[dict] = None) -> dict:
    """Add keywords to an ad group you created. keywords: [{"text": "dog bed",
    "match_type": "PHRASE"|"EXACT"|"BROAD"}]. negative=true adds ad-group negatives."""
    ag = resource(ad_group_resource, "ad_group")
    ops = []
    for k in keywords:
        body: dict = {"ad_group": ag, "keyword": {"text": k["text"], "match_type": k.get("match_type", "PHRASE")}}
        if negative:
            body["negative"] = True
        else:
            body["status"] = status
            if cpc_bid_micros is not None:
                body["cpc_bid_micros"] = int(cpc_bid_micros)
        ops.append({"ad_group_criterion_operation": {"create": body}})
    return await sdk.mutate(google_config, cid(customer_id), ops)


async def keyword_update(customer_id: str, criterion_resource: str, status: Optional[str] = None,
                         cpc_bid_micros: Optional[int] = None, google_config: Optional[dict] = None) -> dict:
    """Pause/enable a keyword or change its CPC bid."""
    return await sdk.mutate(google_config, cid(customer_id), [_update(
        "ad_group_criterion_operation", resource(criterion_resource, "keyword"),
        {"status": status, "cpc_bid_micros": None if cpc_bid_micros is None else int(cpc_bid_micros)})])


async def campaign_criteria_add(customer_id: str, campaign_resource: str,
                                geo_target_ids: Optional[list[str]] = None,
                                language_ids: Optional[list[str]] = None,
                                negative_keywords: Optional[list[dict]] = None, negative_geo: bool = False,
                                google_config: Optional[dict] = None) -> dict:
    """Targeting on a campaign you created: locations (geo target constant ids,
    e.g. 2356 = India; negative_geo excludes them), languages (1000 = English) and
    campaign negative keywords [{"text", "match_type"}]."""
    camp = resource(campaign_resource, "campaign")
    ops = []
    for g in geo_target_ids or []:
        ops.append({"campaign_criterion_operation": {"create": {
            "campaign": camp, "negative": negative_geo, "location": {"geo_target_constant": f"geoTargetConstants/{int(g)}"}}}})
    for lang in language_ids or []:
        ops.append({"campaign_criterion_operation": {"create": {
            "campaign": camp, "language": {"language_constant": f"languageConstants/{int(lang)}"}}}})
    for k in negative_keywords or []:
        ops.append({"campaign_criterion_operation": {"create": {
            "campaign": camp, "negative": True,
            "keyword": {"text": k["text"], "match_type": k.get("match_type", "PHRASE")}}}})
    if not ops:
        raise ValueError("Give geo_target_ids, language_ids or negative_keywords.")
    return await sdk.mutate(google_config, cid(customer_id), ops)


async def sitelink_asset_create(customer_id: str, link_text: str, final_urls: list[str],
                                description1: Optional[str] = None, description2: Optional[str] = None,
                                name: Optional[str] = None, google_config: Optional[dict] = None) -> dict:
    """Create a sitelink asset (link it to a campaign with ads_google_campaign_asset_link)."""
    sl = {"link_text": link_text}
    if description1:
        sl["description1"] = description1
    if description2:
        sl["description2"] = description2
    body = {"final_urls": final_urls, "sitelink_asset": sl}
    if name:
        body["name"] = name
    return await sdk.mutate(google_config, cid(customer_id), [{"asset_operation": {"create": body}}])


async def image_asset_create(customer_id: str, name: str, image_url: str,
                             google_config: Optional[dict] = None) -> dict:
    """Create an image asset from a public image URL on an allow-listed media host (ADS_MEDIA_HOSTS)."""
    from ..meta.vendor.utils import download_image, validate_public_url

    validate_public_url(image_url)
    data = await download_image(image_url)
    if not data:
        return {"error": {"message": f"Could not download {image_url}."}}
    return await sdk.mutate(google_config, cid(customer_id), [{"asset_operation": {"create": {
        "name": name, "type": "IMAGE", "image_asset": {"data": base64.b64encode(data).decode()}}}}])


async def campaign_asset_link(customer_id: str, campaign_resource: str, asset_resource: str,
                              field_type: str = "SITELINK", google_config: Optional[dict] = None) -> dict:
    """Attach an asset to a campaign you created (field_type SITELINK | CALLOUT | ...)."""
    return await sdk.mutate(google_config, cid(customer_id), [{"campaign_asset_operation": {"create": {
        "campaign": resource(campaign_resource, "campaign"), "asset": resource(asset_resource, "asset"),
        "field_type": field_type}}}])


def _acct(k):
    return cid(k.get("customer_id"))


# tool -> (fn, op, entity_type, target(kwargs) -> (account, entity, parent), created_type, entity kwarg)
WRITES: dict[str, tuple] = {
    "budget_create": (budget_create, "create", "budget", lambda k: (_acct(k), None, None), "budget", None),
    "budget_update": (budget_update, "update", "budget", lambda k: (_acct(k), k.get("budget_resource"), None), None,
                      "budget_resource"),
    "campaign_create": (campaign_create, "create", "campaign",
                        lambda k: (_acct(k), None, k.get("budget_resource")), "campaign", None),
    "campaign_update": (campaign_update, "update", "campaign",
                        lambda k: (_acct(k), k.get("campaign_resource"), None), None, "campaign_resource"),
    "ad_group_create": (ad_group_create, "create", "ad_group",
                        lambda k: (_acct(k), None, k.get("campaign_resource")), "ad_group", None),
    "ad_group_update": (ad_group_update, "update", "ad_group",
                        lambda k: (_acct(k), k.get("ad_group_resource"), None), None, "ad_group_resource"),
    "responsive_search_ad_create": (responsive_search_ad_create, "create", "ad",
                                    lambda k: (_acct(k), None, k.get("ad_group_resource")), "ad", None),
    "ad_update": (ad_update, "update", "ad", lambda k: (_acct(k), k.get("ad_group_ad_resource"), None), None,
                  "ad_group_ad_resource"),
    "keywords_add": (keywords_add, "create", "keyword",
                     lambda k: (_acct(k), None, k.get("ad_group_resource")), "keyword", None),
    "keyword_update": (keyword_update, "update", "keyword",
                       lambda k: (_acct(k), k.get("criterion_resource"), None), None, "criterion_resource"),
    "campaign_criteria_add": (campaign_criteria_add, "create", "criterion",
                              lambda k: (_acct(k), None, k.get("campaign_resource")), "criterion", None),
    "sitelink_asset_create": (sitelink_asset_create, "create", "asset", lambda k: (_acct(k), None, None), "asset",
                              None),
    "image_asset_create": (image_asset_create, "upload", "asset", lambda k: (_acct(k), None, None), "asset", None),
    "campaign_asset_link": (campaign_asset_link, "create", "campaign_asset",
                            lambda k: (_acct(k), None, k.get("campaign_resource")), "campaign_asset", None),
}


def _op_for(op: str, entity_key: str | None):
    def f(kw: dict) -> str:
        changed = {k for k, v in kw.items() if v is not None and k not in (entity_key, "customer_id")}
        if op == "update" and str(kw.get("status") or "").upper() == "REMOVED":
            return "delete"
        return "set_status" if op == "update" and changed == {"status"} else op
    return f


def write_specs() -> dict[str, WriteSpec]:
    return {name: WriteSpec(tool=f"ads_google_{name}", platform="google", op=op, entity_type=etype, run=fn,
                            normalize=normalize, target=target,
                            created_id=sdk.first_resource if created else (lambda r: None),
                            created_type=created, op_for=_op_for(op, key))
            for name, (fn, op, etype, target, created, key) in WRITES.items()}


# ---------------- adapter ----------------

_CURRENT = {
    "budget": ("campaign_budget", "campaign_budget.name, campaign_budget.status, campaign_budget.amount_micros"),
    "campaign": ("campaign", "campaign.name, campaign.status"),
    "ad_group": ("ad_group", "ad_group.name, ad_group.status, ad_group.cpc_bid_micros"),
    "ad": ("ad_group_ad", "ad_group_ad.status"),
    "keyword": ("ad_group_criterion", "ad_group_criterion.status, ad_group_criterion.cpc_bid_micros"),
}


class GoogleAdapter:
    def __init__(self, envs: BrandEnvs, settings):
        self.envs = envs
        self.settings = settings

    async def account_of(self, entity_type: str, entity_id: str) -> str | None:
        return customer_of(entity_id)

    async def brand_of(self, account_id: str | None) -> str | None:
        row = await self.envs.by_account(PLATFORM, account_id)
        return row["brand_id"] if row else None

    async def config(self, customer_id: str) -> dict:
        row = await self.envs.by_account(PLATFORM, customer_id)
        if not row:
            raise PermissionError(f"{customer_id} is not an active Seleric brand Google Ads account (core.brand_envs).")
        return sdk.client_config(row, self.settings)

    async def current(self, entity_type: str, entity_id: str, brand_id: str | None) -> dict:
        if entity_type not in _CURRENT:
            return {}
        table, fields = _CURRENT[entity_type]
        res = resource(entity_id, entity_type)
        customer = customer_of(res)
        out = await sdk.search(await self.config(customer), customer,
                               f"SELECT {fields} FROM {table} WHERE {table}.resource_name = '{res}'", 1)
        rows = out.get("rows") or []
        if not rows:
            return {}
        r = rows[0].get(table, {})
        cur = {"name": r.get("name"), "status": r.get("status")}
        if r.get("amount_micros") is not None:
            cur["daily_budget"] = int(r["amount_micros"]) // MICROS_PER_MINOR
        if r.get("cpc_bid_micros") is not None:
            cur["bid_amount"] = int(r["cpc_bid_micros"]) // MICROS_PER_MINOR
        return cur

    async def credentials(self, brand_id: str, account_id: str | None) -> dict:
        row = await self.envs.by_account(PLATFORM, account_id)
        if not row or row["brand_id"] != str(brand_id):
            raise PermissionError(f"No active Google Ads credential for brand {brand_id} / {account_id}.")
        return {"google_config": sdk.client_config(row, self.settings)}

    @staticmethod
    def is_error(result: Any) -> str | None:
        if isinstance(result, dict) and result.get("error"):
            return str(result["error"].get("message") if isinstance(result["error"], dict) else result["error"])
        return None


# ---------------- reads ----------------

def _filter(field: str, value: str | None, kind: str) -> str:
    return f" AND {field} = '{resource(value, kind)}'" if value else ""


def read_tools(adapter: GoogleAdapter) -> dict:
    async def q(customer_id: str, query: str, limit: int) -> dict:
        c = cid(customer_id)
        return await sdk.search(await adapter.config(c), c, query, min(int(limit), 10_000))

    async def accounts_list() -> dict:
        """Seleric brands' Google Ads accounts (core.brand_envs) with name, currency and time zone."""
        out = []
        for row in await adapter.envs.rows(PLATFORM):
            c = row["account_id"]
            info = await sdk.search(sdk.client_config(row, adapter.settings), c,
                                    "SELECT customer.descriptive_name, customer.currency_code, customer.time_zone,"
                                    " customer.manager FROM customer LIMIT 1", 1)
            out.append({"customer_id": c, "brand_id": row["brand_id"],
                        **((info.get("rows") or [{}])[0].get("customer", {}) if "error" not in info
                           else {"error": info["error"]})})
        return {"accounts": out}

    async def query(customer_id: str, query: str, limit: int = 500) -> dict:
        """Run a read-only GAQL query (GoogleAdsService.SearchStream) on a brand account.
        Example: SELECT campaign.name, metrics.cost_micros FROM campaign WHERE
        segments.date DURING LAST_7_DAYS. Money fields are micros."""
        return await q(customer_id, query, limit)

    async def campaigns_list(customer_id: str, include_removed: bool = False, limit: int = 200) -> dict:
        """Campaigns with status, channel, budget and bidding type."""
        where = "" if include_removed else " WHERE campaign.status != 'REMOVED'"
        return await q(customer_id, "SELECT campaign.resource_name, campaign.id, campaign.name, campaign.status,"
                       " campaign.advertising_channel_type, campaign.bidding_strategy_type, campaign.campaign_budget,"
                       " campaign.start_date_time, campaign.end_date_time, campaign_budget.amount_micros"
                       f" FROM campaign{where} ORDER BY campaign.id DESC LIMIT {int(limit)}", limit)

    async def ad_groups_list(customer_id: str, campaign_resource: Optional[str] = None, limit: int = 200) -> dict:
        """Ad groups (optionally of one campaign) with status and CPC bid."""
        return await q(customer_id, "SELECT ad_group.resource_name, ad_group.name, ad_group.status, ad_group.type,"
                       " ad_group.cpc_bid_micros, campaign.resource_name FROM ad_group WHERE ad_group.status != 'REMOVED'"
                       + _filter("campaign.resource_name", campaign_resource, "campaign")
                       + f" LIMIT {int(limit)}", limit)

    async def ads_list(customer_id: str, ad_group_resource: Optional[str] = None, limit: int = 200) -> dict:
        """Ads (optionally of one ad group) with status, type, final URLs and policy approval."""
        return await q(customer_id, "SELECT ad_group_ad.resource_name, ad_group_ad.status, ad_group_ad.ad.type,"
                       " ad_group_ad.ad.final_urls, ad_group_ad.policy_summary.approval_status, ad_group.resource_name"
                       " FROM ad_group_ad WHERE ad_group_ad.status != 'REMOVED'"
                       + _filter("ad_group.resource_name", ad_group_resource, "ad_group")
                       + f" LIMIT {int(limit)}", limit)

    async def keywords_list(customer_id: str, ad_group_resource: Optional[str] = None, limit: int = 500) -> dict:
        """Keywords (optionally of one ad group) with match type, status and bid."""
        return await q(customer_id, "SELECT ad_group_criterion.resource_name, ad_group_criterion.keyword.text,"
                       " ad_group_criterion.keyword.match_type, ad_group_criterion.status, ad_group_criterion.negative,"
                       " ad_group_criterion.cpc_bid_micros, ad_group.resource_name FROM ad_group_criterion"
                       " WHERE ad_group_criterion.type = 'KEYWORD' AND ad_group_criterion.status != 'REMOVED'"
                       + _filter("ad_group.resource_name", ad_group_resource, "ad_group")
                       + f" LIMIT {int(limit)}", limit)

    async def budgets_list(customer_id: str, limit: int = 200) -> dict:
        """Campaign budgets with daily amount (micros) and status."""
        return await q(customer_id, "SELECT campaign_budget.resource_name, campaign_budget.name,"
                       " campaign_budget.amount_micros, campaign_budget.status, campaign_budget.explicitly_shared"
                       f" FROM campaign_budget WHERE campaign_budget.status != 'REMOVED' LIMIT {int(limit)}", limit)

    async def assets_list(customer_id: str, asset_type: Optional[str] = None, limit: int = 200) -> dict:
        """Assets (images, sitelinks, text, ...) in the account."""
        where = ""
        if asset_type:
            if not asset_type.replace("_", "").isalpha():
                raise ValueError("asset_type must be an AssetType name such as IMAGE or SITELINK")
            where = f" WHERE asset.type = '{asset_type.upper()}'"
        return await q(customer_id, "SELECT asset.resource_name, asset.name, asset.type, asset.final_urls"
                       f" FROM asset{where} LIMIT {int(limit)}", limit)

    async def report(customer_id: str, date_range: str = "LAST_7_DAYS", level: str = "campaign",
                     limit: int = 20) -> dict:
        """Performance by campaign | ad_group | keyword for a date range (LAST_7_DAYS,
        LAST_30_DAYS, YESTERDAY, ...): cost (micros), impressions, clicks, conversions,
        conversion value; top rows by cost. Live Google numbers, not the certified Cube ones."""
        if date_range not in DATE_RANGES:
            raise ValueError(f"date_range must be one of {sorted(DATE_RANGES)}")
        table, name = {"campaign": ("campaign", "campaign.name"), "ad_group": ("ad_group", "ad_group.name"),
                       "keyword": ("keyword_view", "ad_group_criterion.keyword.text")}[level]
        return await q(customer_id, f"SELECT {table if table != 'keyword_view' else 'ad_group_criterion'}.resource_name,"
                       f" {name}, metrics.cost_micros, metrics.impressions, metrics.clicks, metrics.conversions,"
                       f" metrics.conversions_value FROM {table} WHERE segments.date DURING {date_range}"
                       f" ORDER BY metrics.cost_micros DESC LIMIT {int(limit)}", limit)

    async def keyword_ideas(customer_id: str, keywords: Optional[list[str]] = None, url: Optional[str] = None,
                            geo_target_ids: Optional[list[str]] = None, language_id: str = "1000",
                            limit: int = 50) -> dict:
        """Keyword Planner ideas with monthly searches, competition and top-of-page
        bids (micros). Seed with keywords and/or a URL. Default India (2356), English (1000)."""
        if not keywords and not url:
            raise ValueError("Give keywords or url.")
        c = cid(customer_id)
        return await sdk.keyword_ideas(await adapter.config(c), c, keywords or [], url,
                                       [str(int(g)) for g in (geo_target_ids or ["2356"])], str(int(language_id)),
                                       min(int(limit), 500))

    async def geo_targets_suggest(customer_id: str, query: str, country_code: str = "IN",
                                  locale: str = "en") -> dict:
        """Find geo target constant ids for a place name (for campaign targeting)."""
        c = cid(customer_id)
        return await sdk.geo_suggest(await adapter.config(c), query, country_code, locale)

    return {f.__name__: f for f in (accounts_list, query, campaigns_list, ad_groups_list, ads_list, keywords_list,
                                    budgets_list, assets_list, report, keyword_ideas, geo_targets_suggest)}
