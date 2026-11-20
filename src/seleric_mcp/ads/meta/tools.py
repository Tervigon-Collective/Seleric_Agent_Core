"""ads_meta_* tools (D-239): every vendored pipeboard function, exposed under the
ads_meta_ prefix with Seleric credentials, scopes, annotations and policy.

Reads  -> scope ads:read, token from core.brand_envs (account's brand, else the
          `brand_id` hint, else the default brand), no audit.
Writes -> AdsGateway.write (policy, approval, exactly-once, audit); the vendored
          function only runs inside AdsGateway.execute.
`access_token` is never part of a tool schema.
"""

from __future__ import annotations

import inspect
import json
from typing import Any

from ..brand_envs import BrandEnvs, norm_meta_account
from ..gateway import WriteSpec
from .vendor import TOOLS as VENDOR_TOOLS
from .vendor.api import make_api_request

# Vendored tools never exposed: local-disk writes on the server.
SKIPPED = frozenset({"save_ad_image_locally"})
# Parameters hidden from schemas. adset_budgets would change other entities'
# budgets past the per-entity policy check. shortcut: use update_adset per ad set; add
# per-adset checks if bulk edits are needed.
HIDDEN = {"*": {"access_token"}, "update_campaign": {"adset_budgets"}}

# write tool -> (op, entity_type, target(kwargs) -> (account, entity, parent), created_type)
WRITES: dict[str, tuple] = {
    "create_campaign": ("create", "campaign", lambda k: (k.get("account_id"), None, None), "campaign"),
    "update_campaign": ("update", "campaign", lambda k: (None, k.get("campaign_id"), None), None),
    "create_adset": ("create", "adset", lambda k: (k.get("account_id"), None, k.get("campaign_id")), "adset"),
    "update_adset": ("update", "adset", lambda k: (None, k.get("adset_id"), None), None),
    "create_ad": ("create", "ad", lambda k: (k.get("account_id"), None, k.get("adset_id")), "ad"),
    "update_ad": ("update", "ad", lambda k: (None, k.get("ad_id"), None), None),
    "create_ad_creative": ("create", "creative", lambda k: (k.get("account_id"), None, None), "creative"),
    "update_ad_creative": ("update", "creative", lambda k: (None, k.get("creative_id"), None), None),
    "upload_ad_image": ("upload", "image", lambda k: (k.get("account_id"), None, None), None),
    # shortcut: a budget schedule is checked as a campaign update (owned + approval), not
    # against the cap; map budget_value into the money rules if schedules get used a lot.
    "create_budget_schedule": ("update", "campaign", lambda k: (None, k.get("campaign_id"), None), None),
}
CURRENT_FIELDS = {
    "campaign": "name,status,daily_budget,lifetime_budget,spend_cap,bid_strategy,account_id",
    "adset": "name,status,daily_budget,lifetime_budget,bid_amount,account_id,campaign_id",
    "ad": "name,status,bid_amount,account_id",
    "creative": "name,account_id",
}
_URL_KEYS = frozenset({"link_url", "website_url", "link", "url"})


def _urls(kw: dict) -> list[str]:
    found: list[str] = []

    def walk(v: Any, key: str | None = None) -> None:
        if isinstance(v, dict):
            for k, x in v.items():
                walk(x, k)
        elif isinstance(v, list):
            for x in v:
                walk(x, key)
        elif isinstance(v, str) and key in _URL_KEYS and v.startswith("http"):
            found.append(v)

    walk({k: v for k, v in kw.items() if k != "url_tags"})
    tags = kw.get("url_tags")
    if tags:  # Meta appends url_tags to every landing URL
        found = [u + ("&" if "?" in u else "?") + tags.lstrip("?&") for u in found]
    return found


def normalize(op: str, defaults: dict):
    def f(kw: dict) -> dict:
        merged = {**(defaults if op == "create" else {}), **kw}
        out = {k: merged[k] for k in ("name", "status", "objective", "optimization_goal")
               if merged.get(k) not in (None, "")}
        for k in ("daily_budget", "lifetime_budget", "spend_cap", "bid_amount"):
            if kw.get(k) not in (None, ""):
                out[k] = int(kw[k])
        if kw.get("bid_cap") not in (None, ""):
            out["bid_amount"] = int(kw["bid_cap"])
        urls = _urls(kw)
        if urls:
            out["urls"] = urls
        return out
    return f


def _op_for(op: str, id_key: str):
    def f(kw: dict) -> str:
        changed = {k for k, v in kw.items() if v is not None and k != id_key}
        return "set_status" if op == "update" and changed == {"status"} else op
    return f


def _created_id(result: Any) -> str | None:
    if isinstance(result, dict):
        return result.get("id") or result.get("creative_id") or result.get("image_hash") \
            or result.get("copied_campaign_id") or result.get("copied_adset_id") or result.get("copied_ad_id")
    return None


def _loads(result: Any) -> Any:
    if isinstance(result, str):
        try:
            return json.loads(result)
        except ValueError:
            return result
    return result


class MetaAdapter:
    """Platform adapter for the gateway (Graph reads only; writes go through specs)."""

    def __init__(self, envs: BrandEnvs, default_brand: str):
        self.envs = envs
        self.default_brand = default_brand

    async def _graph(self, path: str, token: str, fields: str) -> dict:
        return await make_api_request(path, token, {"fields": fields})

    async def account_of(self, entity_type: str, entity_id: str) -> str | None:
        # Try each brand's token: the account that owns the entity decides the policy brand.
        for row in await self.envs.rows("meta"):
            if not row.get("access_token"):
                continue
            r = await self._graph(str(entity_id), row["access_token"], "account_id")
            if isinstance(r, dict) and r.get("account_id"):
                return norm_meta_account(r["account_id"])
        return None

    async def brand_of(self, account_id: str | None) -> str | None:
        row = await self.envs.by_account("meta", account_id)
        return row["brand_id"] if row else None

    async def current(self, entity_type: str, entity_id: str, brand_id: str | None) -> dict:
        row = await self.envs.by_brand("meta", brand_id)
        if not row:
            return {}
        r = await self._graph(str(entity_id), row["access_token"], CURRENT_FIELDS.get(entity_type, "name"))
        return {} if not isinstance(r, dict) or "error" in r else r

    async def credentials(self, brand_id: str, account_id: str | None) -> dict:
        row = await self.envs.by_account("meta", account_id) if account_id else None
        row = row or await self.envs.by_brand("meta", brand_id)
        if not row or row["brand_id"] != str(brand_id) or not row.get("access_token"):
            raise PermissionError(f"No active Meta credential for brand {brand_id} in core.brand_envs.")
        return {"access_token": row["access_token"]}

    async def read_token(self, kwargs: dict) -> str:
        account = kwargs.get("account_id")
        if account and account != "me":
            row = await self.envs.by_account("meta", account)
            if not row:
                raise PermissionError(f"{account} is not an active Seleric brand account (core.brand_envs).")
        else:
            row = await self.envs.by_brand("meta", kwargs.get("brand_id") or self.default_brand)
            if not row:
                raise PermissionError(f"No active Meta credential for brand {kwargs.get('brand_id')!r}.")
        return row["access_token"]

    @staticmethod
    def is_error(result: Any) -> str | None:
        result = _loads(result)
        # The vendored wrapper can nest a Graph error as {"data": "<json string>"}.
        while isinstance(result, dict) and set(result) == {"data"} and isinstance(result["data"], str):
            inner = _loads(result["data"])
            if inner is result["data"]:
                break
            result = inner
        if isinstance(result, dict) and result.get("error"):
            e = result["error"]
            return json.dumps(e)[:2000] if not isinstance(e, str) else e
        return None


def vendored_signature(name: str, fn) -> inspect.Signature:
    hidden = HIDDEN["*"] | HIDDEN.get(name, set())
    sig = inspect.signature(fn)
    return sig.replace(parameters=[p for p in sig.parameters.values() if p.name not in hidden])


def write_specs() -> dict[str, WriteSpec]:
    specs = {}
    for name, (op, etype, target, created) in WRITES.items():
        fn = VENDOR_TOOLS[name]
        sig = inspect.signature(fn)
        defaults = {p.name: p.default for p in sig.parameters.values()
                    if p.default is not inspect.Parameter.empty and p.default is not None}
        id_key = next(iter(sig.parameters))
        specs[name] = WriteSpec(
            tool=f"ads_meta_{name}", platform="meta", op=op, entity_type=etype, run=fn,
            normalize=normalize(op, defaults), target=target,
            created_id=_created_id if created else (lambda r: None), created_type=created,
            op_for=_op_for(op, id_key))
    specs["upload_ad_video"] = WriteSpec(
        tool="ads_meta_upload_ad_video", platform="meta", op="upload", entity_type="video", run=upload_ad_video,
        normalize=lambda k: {"name": k["name"]} if k.get("name") else {},
        target=lambda k: (k.get("account_id"), None, None))
    specs["duplicate"] = WriteSpec(
        tool="ads_meta_duplicate", platform="meta", op="duplicate", entity_type="object", run=duplicate,
        target=lambda k: (None, k.get("object_id"), None), created_id=_created_id, created_type="copy")
    return specs


async def duplicate(object_type: str, object_id: str, deep_copy: bool = False,
                    rename_suffix: str = " - copy", access_token: str | None = None) -> str:
    """Duplicate a campaign, ad set or ad with Graph `/{id}/copies`. Copies are
    always created PAUSED. deep_copy also copies children (ad sets / ads)."""
    if object_type not in ("campaign", "adset", "ad"):
        return json.dumps({"error": "object_type must be campaign, adset or ad"})
    params: dict[str, Any] = {"status_option": "PAUSED", "deep_copy": str(bool(deep_copy)).lower(),
                              "rename_options": {"rename_suffix": rename_suffix}}
    r = await make_api_request(f"{object_id}/copies", access_token, params, method="POST")
    return json.dumps(r)


async def report(account_id: str, date_preset: str = "last_7d", level: str = "campaign",
                 limit: int = 20, access_token: str | None = None) -> str:
    """Performance report for an ad account: account totals plus the top
    entities at `level` (campaign / adset / ad) by spend, from Graph Insights
    (live, not the certified Cube numbers)."""
    fields = "spend,impressions,clicks,ctr,cpc,cpm,actions,action_values,purchase_roas"
    total = await make_api_request(f"{account_id}/insights", access_token,
                                   {"date_preset": date_preset, "fields": fields, "level": "account"})
    rows = await make_api_request(f"{account_id}/insights", access_token,
                                  {"date_preset": date_preset, "level": level, "limit": 500,
                                   "fields": f"{level}_id,{level}_name,{fields}"})
    if "error" in total or "error" in rows:
        return json.dumps({"error": total.get("error") or rows.get("error")})
    data = sorted(rows.get("data", []), key=lambda r: float(r.get("spend") or 0), reverse=True)
    return json.dumps({"account_id": account_id, "date_preset": date_preset, "level": level,
                       "totals": (total.get("data") or [{}])[0], "top": data[:limit],
                       "rows_total": len(data), "source": "Meta Graph Insights (live)"})


async def get_ad_previews(creative_id: str, ad_format: str = "MOBILE_FEED_STANDARD",
                          access_token: str | None = None) -> str:
    """Rendered preview (iframe HTML) of an ad creative in a placement, e.g.
    MOBILE_FEED_STANDARD, DESKTOP_FEED_STANDARD, INSTAGRAM_STANDARD, INSTAGRAM_STORY."""
    r = await make_api_request(f"{creative_id}/previews", access_token, {"ad_format": ad_format})
    return json.dumps(r)


async def upload_ad_video(account_id: str, video_url: str, name: str | None = None,
                          access_token: str | None = None) -> str:
    """Upload a video to the ad account's library from a public URL on an
    allow-listed media host (ADS_MEDIA_HOSTS). Returns the video id for creatives."""
    from .vendor.utils import validate_public_url

    validate_public_url(video_url)
    params = {"file_url": video_url}
    if name:
        params["name"] = name
    r = await make_api_request(f"{account_id}/advideos", access_token, params, method="POST")
    return json.dumps(r)


READ_EXTRAS = {"report": report, "get_ad_previews": get_ad_previews}
