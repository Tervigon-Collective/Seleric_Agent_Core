"""Google Ads API calls (google-ads SDK, gRPC) for ads v2 (D-239).

Every call builds a per-brand client from core.brand_envs (platform
'google-ads': refresh_token + extra_data developer_token / client_id /
client_secret / login_customer_id, env GOOGLE_ADS_* as fallback) and runs the
blocking SDK in a thread. Every mutate passes the shared write guard first, so
it only runs inside an approved AdsGateway.execute (dry-run: captured, not sent).
"""

from __future__ import annotations

import asyncio
from typing import Any

from google.protobuf.json_format import MessageToDict, ParseDict

from .. import guard

API_VERSION = "v25"


def client_config(row: dict, settings) -> dict:
    extra = row.get("extra_data") or {}
    if isinstance(extra, str):  # text column in some rows
        import json

        extra = json.loads(extra or "{}")
    cfg = {
        "developer_token": extra.get("developer_token") or settings.google_developer_token,
        "client_id": extra.get("client_id") or settings.google_client_id,
        "client_secret": extra.get("client_secret") or settings.google_client_secret,
        "refresh_token": row.get("refresh_token"),
        "use_proto_plus": True,
    }
    login = str(extra.get("login_customer_id") or settings.google_login_customer_id or "").replace("-", "")
    if login:
        cfg["login_customer_id"] = login
    missing = [k for k in ("developer_token", "client_id", "client_secret", "refresh_token") if not cfg[k]]
    if missing:
        raise PermissionError(f"Google Ads credential incomplete in core.brand_envs: {', '.join(missing)}.")
    return cfg


def _client(cfg: dict):
    from google.ads.googleads.client import GoogleAdsClient

    return GoogleAdsClient.load_from_dict(cfg, version=API_VERSION)


def _error(exc: Exception) -> dict:
    failure = getattr(exc, "failure", None)
    errors = []
    for e in getattr(failure, "errors", []) or []:
        errors.append({"message": e.message, "code": str(e.error_code).strip()})
    return {"error": {"message": errors[0]["message"] if errors else str(exc)[:500], "errors": errors,
                      "request_id": getattr(exc, "request_id", None)}}


async def _run(fn):
    from google.ads.googleads.errors import GoogleAdsException

    def wrapped():
        try:
            return fn()
        except GoogleAdsException as exc:
            return _error(exc)

    return await asyncio.to_thread(wrapped)


async def search(cfg: dict, customer_id: str, query: str, limit: int = 1000) -> dict:
    def go():
        svc = _client(cfg).get_service("GoogleAdsService")
        rows = []
        for batch in svc.search_stream(customer_id=customer_id, query=query):
            for row in batch.results:
                rows.append(MessageToDict(row._pb, preserving_proto_field_name=True))
                if len(rows) >= limit:
                    return {"rows": rows, "truncated": True}
        return {"rows": rows, "truncated": False}

    return await _run(go)


def build_operations(ops: list[dict]):
    """MutateOperation protos from dicts; raises on an unknown field or enum
    (so a bad operation fails before any network call)."""
    from google.ads.googleads.v25.services.types.google_ads_service import MutateOperation

    out = []
    for op in ops:
        m = MutateOperation()
        ParseDict(op, m._pb)
        out.append(m)
    return out


async def mutate(cfg: dict, customer_id: str, ops: list[dict]) -> dict:
    built = build_operations(ops)
    stub = guard.check("POST", f"googleads/{API_VERSION}/customers/{customer_id}:mutate", {"operations": ops})
    if stub is not None:
        return stub

    def go():
        svc = _client(cfg).get_service("GoogleAdsService")
        resp = svc.mutate(customer_id=customer_id, mutate_operations=built)
        return MessageToDict(resp._pb, preserving_proto_field_name=True)

    return await _run(go)


async def accessible(cfg: dict) -> list[str]:
    def go():
        return list(_client(cfg).get_service("CustomerService").list_accessible_customers().resource_names)

    return await _run(go)


async def keyword_ideas(cfg: dict, customer_id: str, keywords: list[str], url: str | None,
                        geo_ids: list[str], language_id: str, limit: int) -> dict:
    def go():
        client = _client(cfg)
        svc = client.get_service("KeywordPlanIdeaService")
        req = client.get_type("GenerateKeywordIdeasRequest")
        req.customer_id = customer_id
        req.language = f"languageConstants/{language_id}"
        req.geo_target_constants.extend(f"geoTargetConstants/{g}" for g in geo_ids)
        if keywords and url:
            req.keyword_and_url_seed.url = url
            req.keyword_and_url_seed.keywords.extend(keywords)
        elif keywords:
            req.keyword_seed.keywords.extend(keywords)
        else:
            req.url_seed.url = url
        rows = []
        for idea in svc.generate_keyword_ideas(request=req):
            m = idea.keyword_idea_metrics
            rows.append({"text": idea.text, "avg_monthly_searches": m.avg_monthly_searches,
                         "competition": m.competition.name, "low_top_of_page_bid_micros": m.low_top_of_page_bid_micros,
                         "high_top_of_page_bid_micros": m.high_top_of_page_bid_micros})
            if len(rows) >= limit:
                break
        return {"ideas": rows}

    return await _run(go)


async def geo_suggest(cfg: dict, query: str, country_code: str, locale: str) -> dict:
    def go():
        client = _client(cfg)
        svc = client.get_service("GeoTargetConstantService")
        req = client.get_type("SuggestGeoTargetConstantsRequest")
        req.locale = locale
        req.country_code = country_code
        req.location_names.names.append(query)
        resp = svc.suggest_geo_target_constants(request=req)
        return {"suggestions": [
            {"id": s.geo_target_constant.id, "name": s.geo_target_constant.name,
             "canonical_name": s.geo_target_constant.canonical_name,
             "target_type": s.geo_target_constant.target_type, "reach": s.reach}
            for s in resp.geo_target_constant_suggestions]}

    return await _run(go)


def first_resource(result: Any) -> list[str]:
    """Resource names created by a mutate response (every *_result.resource_name)."""
    names = []
    for r in (result or {}).get("mutate_operation_responses", []) if isinstance(result, dict) else []:
        for v in r.values():
            if isinstance(v, dict) and v.get("resource_name"):
                names.append(v["resource_name"])
    return names
