"""Meta tools beyond the vendored open-source set (D-239, owner 2026-11-20):
audiences + pixels + custom conversions, ad rules, catalogs + product sets +
products, lead forms + leads. Built on the vendored Graph request function, so
every write passes the write guard and runs only inside an approved action.

Entities that live outside an ad account (catalogs, products, pages, forms)
take the brand's `account_id`; each write checks on Meta that the target
belongs to that account's business / pages before it sends anything.
"""


import hashlib
import json
from typing import Any, Optional

from ..gateway import WriteSpec
from .vendor.api import make_api_request

AUDIENCE_FIELDS = ("id,name,subtype,description,approximate_count_lower_bound,approximate_count_upper_bound,"
                   "operation_status,delivery_status,retention_days,time_created")
RULE_STATUS = {"DISABLED": "PAUSED", "ENABLED": "ACTIVE", "DELETED": "DELETED"}  # rule status -> policy status


def _j(r: Any) -> str:
    return json.dumps(r)


def _err(msg: str) -> str:
    return _j({"error": msg})


async def _business_of(obj_id: str, token: str, field: str = "business") -> str | None:
    r = await make_api_request(obj_id, token, {"fields": field})
    b = r.get(field) if isinstance(r, dict) else None
    return b.get("id") if isinstance(b, dict) else None


async def _catalog_in_account(account_id: str, catalog_id: str, token: str) -> str | None:
    """None when the catalog belongs to the ad account's business, else an error message."""
    acct_biz = await _business_of(account_id, token)
    cat_biz = await _business_of(catalog_id, token)
    if not acct_biz or acct_biz != cat_biz:
        return f"Catalog {catalog_id} does not belong to the business of {account_id}."
    return None


async def _page_token(account_id: str, page_id: str, token: str) -> tuple[str | None, str | None]:
    pages = await make_api_request(f"{account_id}/promote_pages", token, {"fields": "id", "limit": 200})
    if str(page_id) not in {p.get("id") for p in (pages.get("data") or [])}:
        return None, f"Page {page_id} is not a page of {account_id}."
    r = await make_api_request(str(page_id), token, {"fields": "access_token"})
    return (r.get("access_token"), None) if r.get("access_token") else (None, "No page token for this page.")


def _is_sha256(v: str) -> bool:
    return len(v) == 64 and all(c in "0123456789abcdef" for c in v)


def _hash(schema: str, values: list[str]) -> list[str]:
    out = []
    for v in values:
        v = str(v).strip().lower()
        if _is_sha256(v):  # hashed already (at request time, so plain text is never stored)
            out.append(v)
            continue
        if schema == "PHONE":
            v = "".join(c for c in v if c.isdigit())
        if v:
            out.append(hashlib.sha256(v.encode()).hexdigest())
    return out


# ---------------- reads ----------------

async def get_custom_audiences(account_id: str, limit: int = 100, access_token: Optional[str] = None) -> str:
    """Custom and lookalike audiences of an ad account with size and status."""
    return _j(await make_api_request(f"{account_id}/customaudiences", access_token,
                                     {"fields": AUDIENCE_FIELDS, "limit": min(limit, 500)}))


async def get_pixels(account_id: str, access_token: Optional[str] = None) -> str:
    """Meta pixels (datasets) of an ad account with last fire time."""
    return _j(await make_api_request(f"{account_id}/adspixels", access_token,
                                     {"fields": "id,name,last_fired_time,is_unavailable,creation_time"}))


async def get_custom_conversions(account_id: str, access_token: Optional[str] = None) -> str:
    """Custom conversions of an ad account (rule, event type, pixel)."""
    return _j(await make_api_request(f"{account_id}/customconversions", access_token,
                                     {"fields": "id,name,custom_event_type,rule,pixel,is_archived,default_conversion_value"}))


async def get_ad_rules(account_id: str, access_token: Optional[str] = None) -> str:
    """Automated ad rules of an ad account (evaluation, execution, schedule, status)."""
    return _j(await make_api_request(f"{account_id}/adrules_library", access_token,
                                     {"fields": "id,name,status,evaluation_spec,execution_spec,schedule_spec,created_time"}))


async def list_catalogs(account_id: str, access_token: Optional[str] = None) -> str:
    """Product catalogs owned by the ad account's business."""
    biz = await _business_of(account_id, access_token)
    if not biz:
        return _err(f"{account_id} has no business, so no catalogs.")
    return _j(await make_api_request(f"{biz}/owned_product_catalogs", access_token,
                                     {"fields": "id,name,product_count,vertical"}))


async def list_product_sets(catalog_id: str, brand_id: Optional[str] = None,
                            access_token: Optional[str] = None) -> str:
    """Product sets of a catalog (id, name, filter, product count)."""
    return _j(await make_api_request(f"{catalog_id}/product_sets", access_token,
                                     {"fields": "id,name,filter,product_count"}))


async def list_catalog_products(catalog_id: str, limit: int = 50, brand_id: Optional[str] = None,
                                access_token: Optional[str] = None) -> str:
    """Products in a catalog (retailer id, name, price, availability, url, image)."""
    return _j(await make_api_request(f"{catalog_id}/products", access_token, {
        "fields": "id,retailer_id,name,price,availability,url,image_url", "limit": min(limit, 500)}))


async def get_lead_gen_forms(account_id: str, page_id: str, access_token: Optional[str] = None) -> str:
    """Lead forms of one of the ad account's pages."""
    page_token, err = await _page_token(account_id, page_id, access_token)
    if err:
        return _err(err)
    return _j(await make_api_request(f"{page_id}/leadgen_forms", page_token,
                                     {"fields": "id,name,status,locale,leads_count,created_time"}))


async def get_leads(account_id: str, page_id: str, form_id: str, limit: int = 50,
                    access_token: Optional[str] = None) -> str:
    """Leads submitted on a lead form (personal data: needs ads:admin)."""
    page_token, err = await _page_token(account_id, page_id, access_token)
    if err:
        return _err(err)
    forms = await make_api_request(f"{page_id}/leadgen_forms", page_token, {"fields": "id", "limit": 500})
    if str(form_id) not in {f.get("id") for f in (forms.get("data") or [])}:
        return _err(f"Form {form_id} is not on page {page_id}.")
    return _j(await make_api_request(f"{form_id}/leads", page_token,
                                     {"fields": "id,created_time,field_data,ad_id,campaign_id", "limit": min(limit, 500)}))


READS = {f.__name__: f for f in (get_custom_audiences, get_pixels, get_custom_conversions, get_ad_rules,
                                 list_catalogs, list_product_sets, list_catalog_products, get_lead_gen_forms,
                                 get_leads)}
ADMIN_READS = frozenset({"get_leads"})  # personal data


# ---------------- writes ----------------

async def create_custom_audience(account_id: str, name: str, subtype: str = "CUSTOM",
                                 description: Optional[str] = None, rule: Optional[dict] = None,
                                 retention_days: Optional[int] = None, prefill: Optional[bool] = None,
                                 access_token: Optional[str] = None) -> str:
    """Create a custom audience. subtype CUSTOM (customer list: add people with
    ads_meta_add_users_to_audience) or WEBSITE / ENGAGEMENT with a `rule`."""
    p: dict = {"name": name, "subtype": subtype}
    if subtype == "CUSTOM":
        p["customer_file_source"] = "USER_PROVIDED_ONLY"
    for k, v in (("description", description), ("rule", rule), ("retention_days", retention_days),
                 ("prefill", prefill)):
        if v is not None:
            p[k] = v
    return _j(await make_api_request(f"{account_id}/customaudiences", access_token, p, method="POST"))


async def create_lookalike_audience(account_id: str, name: str, origin_audience_id: str, country: str = "IN",
                                    ratio: float = 0.01, access_token: Optional[str] = None) -> str:
    """Create a lookalike audience (ratio 0.01-0.20 of the country's population)
    from a source audience in the same account."""
    if not 0.01 <= float(ratio) <= 0.20:
        return _err("ratio must be between 0.01 and 0.20")
    origin = await make_api_request(origin_audience_id, access_token, {"fields": "account_id"})
    if f"act_{origin.get('account_id')}" != account_id:
        return _err(f"Source audience {origin_audience_id} is not in {account_id}.")
    return _j(await make_api_request(f"{account_id}/customaudiences", access_token, {
        "name": name, "subtype": "LOOKALIKE", "origin_audience_id": origin_audience_id,
        "lookalike_spec": {"type": "similarity", "country": country, "ratio": float(ratio)}}, method="POST"))


async def update_custom_audience(audience_id: str, name: Optional[str] = None, description: Optional[str] = None,
                                 retention_days: Optional[int] = None, access_token: Optional[str] = None) -> str:
    """Rename or change the description / retention of a custom audience."""
    p = {k: v for k, v in (("name", name), ("description", description), ("retention_days", retention_days))
         if v is not None}
    return _j(await make_api_request(audience_id, access_token, p, method="POST"))


async def _audience_users(audience_id: str, schema: str, values: list[str], token: str, method: str) -> str:
    if schema not in ("EMAIL", "PHONE"):
        return _err("schema must be EMAIL or PHONE")
    hashed = _hash(schema, values)
    if not hashed:
        return _err("no values")
    payload = {"schema": f"{schema}_SHA256", "data": hashed}
    return _j(await make_api_request(f"{audience_id}/users", token, {"payload": payload}, method=method))


async def add_users_to_audience(audience_id: str, schema: str, values: list[str],
                                access_token: Optional[str] = None) -> str:
    """Add people to a customer-list audience. schema EMAIL or PHONE; values are
    plain text and are normalised + SHA-256 hashed on the server before sending."""
    return await _audience_users(audience_id, schema, values, access_token, "POST")


async def remove_users_from_audience(audience_id: str, schema: str, values: list[str],
                                     access_token: Optional[str] = None) -> str:
    """Remove people from a customer-list audience (hashed like add)."""
    return await _audience_users(audience_id, schema, values, access_token, "DELETE")


async def delete_custom_audience(audience_id: str, access_token: Optional[str] = None) -> str:
    """Delete a custom audience (forbidden by the default policy)."""
    return _j(await make_api_request(audience_id, access_token, {}, method="DELETE"))


async def create_custom_conversion(account_id: str, name: str, pixel_id: str, rule: dict,
                                   custom_event_type: str = "PURCHASE",
                                   default_conversion_value: Optional[float] = None,
                                   access_token: Optional[str] = None) -> str:
    """Create a custom conversion on one of the account's pixels. rule example:
    {"and": [{"url": {"i_contains": "thank-you"}}]}."""
    pixels = await make_api_request(f"{account_id}/adspixels", access_token, {"fields": "id"})
    if str(pixel_id) not in {p.get("id") for p in (pixels.get("data") or [])}:
        return _err(f"Pixel {pixel_id} is not a pixel of {account_id}.")
    p: dict = {"name": name, "event_source_id": pixel_id, "rule": rule, "custom_event_type": custom_event_type}
    if default_conversion_value is not None:
        p["default_conversion_value"] = default_conversion_value
    return _j(await make_api_request(f"{account_id}/customconversions", access_token, p, method="POST"))


async def create_ad_rule(account_id: str, name: str, evaluation_spec: dict, execution_spec: dict,
                         schedule_spec: Optional[dict] = None, status: str = "DISABLED",
                         access_token: Optional[str] = None) -> str:
    """Create an automated rule (Meta runs it on its own schedule). Created
    DISABLED; turning it on is a separate, approved ads_meta_update_ad_rule."""
    p: dict = {"name": name, "evaluation_spec": evaluation_spec, "execution_spec": execution_spec,
               "status": status}
    if schedule_spec:
        p["schedule_spec"] = schedule_spec
    return _j(await make_api_request(f"{account_id}/adrules_library", access_token, p, method="POST"))


async def update_ad_rule(rule_id: str, name: Optional[str] = None, status: Optional[str] = None,
                         evaluation_spec: Optional[dict] = None, execution_spec: Optional[dict] = None,
                         schedule_spec: Optional[dict] = None, access_token: Optional[str] = None) -> str:
    """Change an automated rule; status ENABLED | DISABLED."""
    p = {k: v for k, v in (("name", name), ("status", status), ("evaluation_spec", evaluation_spec),
                           ("execution_spec", execution_spec), ("schedule_spec", schedule_spec)) if v is not None}
    return _j(await make_api_request(rule_id, access_token, p, method="POST"))


async def delete_ad_rule(rule_id: str, access_token: Optional[str] = None) -> str:
    """Delete an automated rule (forbidden by the default policy)."""
    return _j(await make_api_request(rule_id, access_token, {}, method="DELETE"))


async def create_product_set(account_id: str, catalog_id: str, name: str, filter: Optional[dict] = None,
                             access_token: Optional[str] = None) -> str:
    """Create a product set in a catalog of the account's business. filter
    example: {"retailer_id": {"is_any": ["SKU1", "SKU2"]}}."""
    err = await _catalog_in_account(account_id, catalog_id, access_token)
    if err:
        return _err(err)
    p: dict = {"name": name}
    if filter:
        p["filter"] = filter
    return _j(await make_api_request(f"{catalog_id}/product_sets", access_token, p, method="POST"))


async def add_catalog_product(account_id: str, catalog_id: str, retailer_id: str, title: str, price: str,
                              currency: str, url: str, image_url: str, availability: str = "in stock",
                              description: Optional[str] = None, brand: Optional[str] = None,
                              access_token: Optional[str] = None) -> str:
    """Add a product to a catalog of the account's business. price as a string
    in major units ("499.00"), url = product page on an allowed domain."""
    err = await _catalog_in_account(account_id, catalog_id, access_token)
    if err:
        return _err(err)
    p = {"retailer_id": retailer_id, "name": title, "price": price, "currency": currency, "url": url,
         "image_url": image_url, "availability": availability, "description": description or title}
    if brand:
        p["brand"] = brand
    return _j(await make_api_request(f"{catalog_id}/products", access_token, p, method="POST"))


async def update_catalog_product(account_id: str, catalog_id: str, product_id: str, title: Optional[str] = None,
                                 price: Optional[str] = None, availability: Optional[str] = None,
                                 url: Optional[str] = None, image_url: Optional[str] = None,
                                 access_token: Optional[str] = None) -> str:
    """Change a catalog product (title, price, availability, url, image)."""
    err = await _catalog_in_account(account_id, catalog_id, access_token)
    if err:
        return _err(err)
    prod = await make_api_request(product_id, access_token, {"fields": "product_catalog"})
    if (prod.get("product_catalog") or {}).get("id") != str(catalog_id):
        return _err(f"Product {product_id} is not in catalog {catalog_id}.")
    p = {k: v for k, v in (("name", title), ("price", price), ("availability", availability), ("url", url),
                           ("image_url", image_url)) if v is not None}
    return _j(await make_api_request(product_id, access_token, p, method="POST"))


async def create_lead_gen_form(account_id: str, page_id: str, name: str, questions: list[dict],
                               privacy_policy_url: str, follow_up_action_url: str, locale: str = "en_US",
                               access_token: Optional[str] = None) -> str:
    """Create a lead form on one of the account's pages. questions example:
    [{"type": "FULL_NAME"}, {"type": "EMAIL"}, {"type": "PHONE"}]."""
    page_token, err = await _page_token(account_id, page_id, access_token)
    if err:
        return _err(err)
    p = {"name": name, "questions": questions, "locale": locale,
         "privacy_policy": {"url": privacy_policy_url}, "follow_up_action_url": follow_up_action_url}
    return _j(await make_api_request(f"{page_id}/leadgen_forms", page_token, p, method="POST"))


# ---------------- request-time checks (before the action is stored) ----------------

RULE_ACTIONS = frozenset({"PAUSE", "NOTIFICATION"})
RULE_SCOPE_FIELDS = frozenset({"campaign.id", "adset.id", "ad.id"})


def _rule_problems(kw: dict, is_owned) -> list[str]:
    """A Meta rule runs on its own, outside the gateway, so it may only pause or
    notify, and only on entities Seleric created (else it could raise budgets
    or unpause anything in the account without an approval)."""
    why = []
    ex = kw.get("execution_spec")
    if ex is not None and (not isinstance(ex, dict) or ex.get("execution_type") not in RULE_ACTIONS):
        why.append(f"Ad rules may only use execution_type {sorted(RULE_ACTIONS)}.")
    ev = kw.get("evaluation_spec")
    if ev is not None:
        filters = ev.get("filters") if isinstance(ev, dict) else None
        scope = [f for f in filters or [] if isinstance(f, dict) and f.get("field") in RULE_SCOPE_FIELDS]
        if not scope:
            why.append("evaluation_spec needs a filter on campaign.id / adset.id / ad.id with operator IN.")
        for f in scope:
            ids = f.get("value") if isinstance(f.get("value"), list) else []
            if f.get("operator") != "IN" or not ids:
                why.append(f"Filter on {f.get('field')} must use operator IN with a list of ids.")
            not_ours = [str(i) for i in ids if not is_owned(str(i))]
            if not_ours:
                why.append(f"Rule targets entities Seleric did not create: {', '.join(not_ours)}.")
    return why


def prepare(name: str, kw: dict, is_owned) -> tuple[dict, list[str]]:
    """(kwargs to store, refusal reasons) for a write request, before it is stored."""
    if name in ("add_users_to_audience", "remove_users_from_audience"):
        schema = str(kw.get("schema") or "").upper()
        return {**kw, "schema": schema, "values": _hash(schema, list(kw.get("values") or []))}, []
    if name in ("create_ad_rule", "update_ad_rule"):
        return kw, _rule_problems(kw, is_owned)
    return kw, []


def _norm(name_key: str | None = "name", url_keys: tuple = (), status_map: dict | None = None,
          domain_keys: tuple = ()):
    def f(kw: dict) -> dict:
        out: dict = {}
        if name_key and kw.get(name_key):
            out["name"] = kw[name_key]
        if kw.get("status"):
            s = str(kw["status"]).upper()
            out["status"] = (status_map or {}).get(s, s)
        urls = [kw[k] for k in url_keys if kw.get(k)]
        if urls:
            out["urls"] = urls
        domain_urls = [kw[k] for k in domain_keys if kw.get(k)]
        if domain_urls:
            out["domain_urls"] = domain_urls
        return out
    return f


def _acct(k):
    return k.get("account_id")


# name -> (fn, op, entity_type, target, created_type, normalize, account_from_kwargs)
_SPECS = {
    "create_custom_audience": (create_custom_audience, "create", "audience", lambda k: (_acct(k), None, None),
                               "audience", _norm(), False),
    "create_lookalike_audience": (create_lookalike_audience, "create", "audience",
                                  lambda k: (_acct(k), None, None), "audience", _norm(), False),
    "update_custom_audience": (update_custom_audience, "update", "audience",
                               lambda k: (None, k.get("audience_id"), None), None, _norm(), False),
    "add_users_to_audience": (add_users_to_audience, "update", "audience",
                              lambda k: (None, k.get("audience_id"), None), None, _norm(None), False),
    "remove_users_from_audience": (remove_users_from_audience, "update", "audience",
                                   lambda k: (None, k.get("audience_id"), None), None, _norm(None), False),
    "delete_custom_audience": (delete_custom_audience, "delete", "audience",
                               lambda k: (None, k.get("audience_id"), None), None, _norm(None), False),
    "create_custom_conversion": (create_custom_conversion, "create", "custom_conversion",
                                 lambda k: (_acct(k), None, None), "custom_conversion", _norm(), False),
    "create_ad_rule": (create_ad_rule, "create", "ad_rule", lambda k: (_acct(k), None, None), "ad_rule",
                       _norm(status_map=RULE_STATUS), False),
    "update_ad_rule": (update_ad_rule, "update", "ad_rule", lambda k: (None, k.get("rule_id"), None), None,
                       _norm(status_map=RULE_STATUS), False),
    "delete_ad_rule": (delete_ad_rule, "delete", "ad_rule", lambda k: (None, k.get("rule_id"), None), None,
                       _norm(None), False),
    "create_product_set": (create_product_set, "create", "product_set", lambda k: (_acct(k), None, None),
                           "product_set", _norm(), False),
    "add_catalog_product": (add_catalog_product, "create", "product", lambda k: (_acct(k), None, None),
                            "product", _norm(None, domain_keys=("url", "image_url")), False),
    "update_catalog_product": (update_catalog_product, "update", "product",
                               lambda k: (_acct(k), k.get("product_id"), None), None,
                               _norm(None, domain_keys=("url", "image_url")), True),
    "create_lead_gen_form": (create_lead_gen_form, "create", "lead_form", lambda k: (_acct(k), None, None),
                             "lead_form", _norm("name", ("follow_up_action_url",), domain_keys=("privacy_policy_url",)), False),
}


def write_specs(created_id) -> dict[str, WriteSpec]:
    from .tools import _op_for

    return {name: WriteSpec(tool=f"ads_meta_{name}", platform="meta", op=op, entity_type=etype, run=fn,
                            normalize=norm, target=target,
                            created_id=created_id if created else (lambda r: None), created_type=created,
                            op_for=_op_for(op, next(iter(__import__("inspect").signature(fn).parameters))),
                            account_from_kwargs=trust)
            for name, (fn, op, etype, target, created, norm, trust) in _SPECS.items()}
