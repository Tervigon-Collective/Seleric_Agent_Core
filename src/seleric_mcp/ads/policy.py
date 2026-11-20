"""Ads policy engine (D-239): pure evaluation of one ads action against the
effective rules for brand x caller role. No I/O here; the gateway fills
``Context`` from the store and the live entity.

Every rule is checked and every violation reported (deny wins). An allowed
write also carries its approval mode (auto | token | human) and approvers.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from importlib import resources
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import yaml

WRITE_OPS = frozenset({"create", "update", "set_status", "delete", "duplicate", "upload"})
BUDGET_KINDS = ("daily_budget", "lifetime_budget", "spend_cap")  # spend_cap uses the lifetime cap


@dataclass
class Action:
    platform: str  # meta | google
    op: str  # read | create | update | set_status | delete | duplicate | upload
    entity_type: str  # account, campaign, adset, ad, creative, image, video, budget, ...
    brand_id: str | None
    account_id: str | None = None
    entity_id: str | None = None
    # Normalised fields the rules read: name, status, objective, optimization_goal,
    # daily_budget / lifetime_budget / bid_amount (minor units), urls (list).
    payload: dict = field(default_factory=dict)
    current: dict | None = None  # live entity for updates, None for creates


@dataclass
class Context:
    role: str
    owned: bool | None  # target (or parent, for a child create) created by Seleric; None = n/a
    writes_last_hour: int
    last_budget_change_at: datetime | None
    budget_increase_today_minor: int
    now: datetime


@dataclass
class Verdict:
    allowed: bool
    approval: str  # auto | token | human
    reasons: list[str]
    approvers: list[str]
    rules: dict

    def as_dict(self) -> dict:
        return {"allowed": self.allowed, "approval": self.approval,
                "reasons": self.reasons, "approvers": self.approvers}


def load_seed() -> dict:
    text = resources.files(__package__).joinpath("policy_seed.yaml").read_text()
    return yaml.safe_load(text)


def _merge(base: dict, over: dict | None) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def effective_rules(doc: dict, brand_id: str | None, role: str) -> dict:
    defaults = doc.get("defaults") or {}
    brand = (doc.get("brands") or {}).get(str(brand_id)) or {}
    rules = _merge(copy.deepcopy(defaults.get("rules") or {}), brand.get("rules"))
    rules = _merge(rules, (defaults.get("roles") or {}).get(role))
    return _merge(rules, (brand.get("roles") or {}).get(role))


def _in_quiet_hours(q: dict | None, now: datetime) -> bool:
    if not q:
        return False
    local = now.astimezone(ZoneInfo(q.get("tz") or "UTC")).time()
    start, end = time.fromisoformat(q["start"]), time.fromisoformat(q["end"])
    return start <= local < end if start <= end else (local >= start or local < end)


def _host_allowed(host: str, domains: list[str]) -> bool:
    host = host.lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in (d.lower() for d in domains))


def _check_budget(a: Action, r: dict, c: Context, why: list[str]) -> None:
    b = r.get("budget") or {}
    daily_max = int(b.get("daily_max_minor") or 0)
    lifetime = daily_max * int(b.get("lifetime_multiple") or 0)
    caps = {"daily_budget": daily_max, "lifetime_budget": lifetime, "spend_cap": lifetime}
    for kind in BUDGET_KINDS:
        new = a.payload.get(kind)
        if new is None:
            continue
        new = int(new)
        increase = new
        if a.op != "create":
            live = (a.current or {}).get(kind)
            if live in (None, "", "0", 0):
                why.append(f"Live {kind} is unknown or unset, so the change cannot be checked.")
                continue
            live = int(live)
            if new <= live:
                continue  # a cut (or no change) is always allowed
            increase = new - live
            max_pct = int(b.get("max_raise_pct") or 0)
            if new * 100 > live * (100 + max_pct):
                why.append(f"{kind} {new} raises live {live} by more than {max_pct} % "
                           f"(max {live * (100 + max_pct) // 100}).")
            cool = int(b.get("cooldown_minutes") or 0)
            if cool and c.last_budget_change_at and c.now - c.last_budget_change_at < timedelta(minutes=cool):
                why.append(f"Budget changed less than {cool} min ago on this entity (cooldown).")
        if caps[kind] <= 0:
            why.append(f"No {kind} cap is set for this brand, so budgets are refused.")
        elif new > caps[kind]:
            why.append(f"{kind} {new} exceeds the policy cap {caps[kind]}.")
        day_max = int(b.get("max_daily_increase_minor") or 0)
        if day_max and c.budget_increase_today_minor + increase > day_max:
            why.append(f"Budget increases today on this account would exceed {day_max}.")


def evaluate(doc: dict, a: Action, c: Context) -> Verdict:
    r = effective_rules(doc, a.brand_id, c.role)
    if a.op == "read":
        return Verdict(True, "auto", [], [], r)
    why: list[str] = []
    p = a.payload
    if a.op not in WRITE_OPS:
        why.append(f"Unknown operation {a.op!r}.")
    if a.brand_id is None:
        why.append("The brand of the target could not be determined.")
    if not r.get("writes_enabled"):
        why.append(f"Ads writes are not enabled for brand {a.brand_id!r} / role {c.role!r}.")
    if a.platform not in (r.get("platforms") or []):
        why.append(f"Platform {a.platform!r} is not allowed.")
    if a.op in (r.get("ops_forbidden") or []):
        why.append(f"Operation {a.op!r} is forbidden by policy.")
    status = p.get("status")
    if status and status in (r.get("forbidden_statuses") or []):
        why.append(f"Status {status} is forbidden by policy.")
    if a.op == "create" and status and status not in (r.get("create_statuses") or []):
        why.append(f"New entities must be created as {'/'.join(r.get('create_statuses') or [])}, not {status}.")
    if r.get("targets") != "all" and c.owned is False:
        why.append("Target (or its parent) was not created by Seleric; existing entities are read-only "
                   "(targets=created_only).")
    for key, rule in (("objective", "objectives_allowed"), ("optimization_goal", "optimization_goals_allowed")):
        allowed = r.get(rule) or []
        if p.get(key) and allowed and p[key] not in allowed:
            why.append(f"{key} {p[key]} is not in {rule} {allowed}.")
    _check_budget(a, r, c, why)
    bid_max = int(r.get("bid_max_minor") or 0)
    if bid_max and p.get("bid_amount") is not None and int(p["bid_amount"]) > bid_max:
        why.append(f"bid_amount {p['bid_amount']} exceeds the bid cap {bid_max}.")
    per_hour = int((r.get("rate") or {}).get("writes_per_hour_per_caller") or 0)
    if per_hour and c.writes_last_hour >= per_hour:
        why.append(f"Rate limit: {per_hour} writes per hour per caller.")
    if _in_quiet_hours(r.get("quiet_hours"), c.now):
        why.append("Writes are paused during quiet hours.")
    content = r.get("content") or {}
    prefix = content.get("name_prefix") or ""
    if prefix and p.get("name") is not None and not str(p["name"]).startswith(prefix):
        why.append(f"Name must start with {prefix!r}.")
    domains, utms = content.get("landing_domains") or [], content.get("required_utm") or []
    for url in p.get("urls") or []:
        parts = urlsplit(url)
        if domains and (parts.scheme != "https" or not _host_allowed(parts.hostname or "", domains)):
            why.append(f"Landing URL {url} is not https on an allowed domain {domains}.")
        missing = [u for u in utms if u not in parse_qs(parts.query)]
        if missing:
            why.append(f"Landing URL {url} is missing {', '.join(missing)}.")
    for url in p.get("domain_urls") or []:  # e.g. catalog product pages: domain rule only, no UTMs
        parts = urlsplit(url)
        if domains and (parts.scheme != "https" or not _host_allowed(parts.hostname or "", domains)):
            why.append(f"URL {url} is not https on an allowed domain {domains}.")
    appr = r.get("approval") or {}
    mode = (appr.get("ops") or {}).get(a.op) or appr.get("default") or "human"
    if mode not in ("auto", "token", "human"):
        mode = "human"
    return Verdict(not why, mode, why, list(r.get("approvers") or []), r)
