"""/ads/admin (D-239): the page approval emails link to, for named approvers.

- Sign-in with a personal ads key (ads_api_keys, role admin). The key is kept in
  an HttpOnly, Secure, SameSite=Strict cookie scoped to /ads/admin.
- GET pages never change anything (mail scanners open links). Approve, reject,
  switch and policy changes are POSTs that need the cookie and a same-origin
  Origin/Referer, and run the same AdsGateway / store code as the MCP tools.
"""

from __future__ import annotations

import html
import json
from typing import Any
from urllib.parse import urlsplit

import yaml
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from .gateway import ADMIN, Caller

COOKIE = "seleric_ads_key"
BASE = "/ads/admin"
CSS = """body{font:15px/1.5 system-ui,sans-serif;max-width:980px;margin:0 auto;padding:16px;color:#1b1f24;background:#fff}
@media (prefers-color-scheme:dark){body{color:#e6e6e6;background:#16181c}a{color:#8ab4ff}table td,table th{border-color:#333}}
table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #ddd;padding:6px;text-align:left;vertical-align:top}
pre{white-space:pre-wrap;word-break:break-word;font-size:13px}textarea{width:100%;min-height:360px;font:13px monospace}
button{padding:6px 14px;margin-right:8px}.ok{color:#137333}.bad{color:#c5221f}"""


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        f"<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<meta name=robots content=noindex><title>{html.escape(title)}</title><style>{CSS}</style>"
        f"<body><p><a href='{BASE}'>Seleric ads admin</a></p><h1>{html.escape(title)}</h1>{body}</body></html>",
        status_code=status, headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                                     "Referrer-Policy": "same-origin"})


def _e(v: Any) -> str:
    return html.escape(v if isinstance(v, str) else json.dumps(v, indent=1, default=str))


def mount_ads_admin(app: Any, ads: Any) -> None:
    store, gw = ads.store, ads.gateway

    def caller(request: Request) -> Caller | None:
        row = store.lookup_key(request.cookies.get(COOKIE) or "")
        if row is None:
            return None
        scopes = frozenset(x for x in row["scopes"].split(",") if x)
        return Caller(row["name"], row["role"], scopes, row.get("email")) if ADMIN in scopes else None

    def same_origin(request: Request) -> bool:
        src = request.headers.get("origin") or request.headers.get("referer") or ""
        return bool(src) and urlsplit(src).netloc == request.headers.get("host")

    def login_form(msg: str = "", status: int = 200, next_url: str = BASE) -> HTMLResponse:
        return _page("Sign in", (f"<p class=bad>{_e(msg)}</p>" if msg else "") +
                     f"<form method=post action='{BASE}/login'><input type=hidden name=next value='{_e(next_url)}'>"
                     "<p>Your personal ads key (sk_ads_..., role admin):</p>"
                     "<input type=password name=key autocomplete=off size=60 required> <button>Sign in</button></form>",
                     status)

    async def guarded_post(request: Request):
        if not same_origin(request):
            return None, _page("Refused", "<p class=bad>Cross-site request refused.</p>", 403)
        c = caller(request)
        if c is None:
            return None, login_form("Sign in again.", 401)
        return c, None

    async def login(request: Request) -> Response:
        if not same_origin(request):
            return _page("Refused", "<p class=bad>Cross-site request refused.</p>", 403)
        form = await request.form()
        key = str(form.get("key") or "")
        row = store.lookup_key(key)
        if row is None or ADMIN not in row["scopes"].split(","):
            gw.audit.write("ads.admin.login_failed", "anonymous", {})
            return login_form("Unknown key, or not an admin key.", 401)
        nxt = str(form.get("next") or BASE)
        resp = RedirectResponse(nxt if nxt.startswith(BASE) else BASE, status_code=303)
        resp.set_cookie(COOKIE, key, httponly=True, secure=True, samesite="strict", path=BASE, max_age=8 * 3600)
        return resp

    async def logout(request: Request) -> Response:
        resp = RedirectResponse(BASE, status_code=303)
        resp.delete_cookie(COOKIE, path=BASE)
        return resp

    async def home(request: Request) -> Response:
        c = caller(request)
        if c is None:
            return login_form(next_url=BASE)
        store.expire_pending()
        rows = store.list_actions(None, None, 100)
        trs = "".join(
            f"<tr><td><a href='{BASE}/actions/{_e(r['action_id'])}'>{_e(r['action_id'])}</a></td><td>{_e(r['status'])}</td>"
            f"<td>{_e(r['tool'])}</td><td>{_e(r['brand_id'])}</td><td>{_e(r['requester'])}</td><td>{_e(r['created_at'])}</td></tr>"
            for r in rows)
        sw = store.switches()
        switches = "".join(
            f"<form method=post action='{BASE}/switches' style='display:inline'><input type=hidden name=key value='{k}'>"
            f"<input type=hidden name=on value='{0 if sw.get(k) else 1}'><button>{k}: {'ON' if sw.get(k) else 'off'}"
            f" → turn {'off' if sw.get(k) else 'on'}</button></form>" for k in ("kill", "dry_run"))
        cur = store.current_policy() or {}
        return _page("Ads actions", f"<p>Signed in as {_e(c.id)} ({_e(c.email or 'no email')}). "
                     f"<form method=post action='{BASE}/logout' style='display:inline'><button>Sign out</button></form></p>"
                     f"<p>Switches (DB): {switches} Env kill: {gw.kill_env}. Other freezes: {_e({k: v for k, v in sw.items() if k.startswith('freeze:')})}</p>"
                     f"<p>Policy v{_e(cur.get('version'))} by {_e(cur.get('author'))} · <a href='{BASE}/policy'>view / edit</a></p>"
                     "<table><tr><th>Action</th><th>Status</th><th>Tool</th><th>Brand</th><th>Requester</th><th>Created</th></tr>"
                     f"{trs}</table>")

    async def action(request: Request) -> Response:
        aid = request.path_params["action_id"]
        c = caller(request)
        if c is None:
            return login_form(next_url=f"{BASE}/actions/{aid}")
        a = gw.get(aid, c)
        if a is None:
            return _page("Not found", "<p>No such action.</p>", 404)
        buttons = ""
        if a["status"] == "pending" and a["mode"] == "human":
            buttons = (f"<form method=post action='{BASE}/actions/{_e(aid)}/decide'>"
                       "<p><input name=note placeholder='note (optional)' size=60></p>"
                       "<button name=decision value=approve>Approve and run now</button>"
                       "<button name=decision value=reject>Reject</button></form>")
        fields = ["status", "tool", "brand_id", "account_id", "entity_id", "parent_id", "requester", "requester_role",
                  "approver", "decision_note", "created_at", "expires_at", "decided_at", "executed_at", "error"]
        rows = "".join(f"<tr><th>{f}</th><td>{_e(a.get(f))}</td></tr>" for f in fields)
        return _page(f"Action {aid}", f"<table>{rows}</table><h2>Change</h2><pre>{_e(a.get('payload'))}</pre>"
                     f"<h2>Arguments</h2><pre>{_e(a.get('kwargs'))}</pre><h2>Policy verdict</h2><pre>{_e(a.get('verdict'))}</pre>"
                     f"{buttons}" + (f"<h2>Result</h2><pre>{_e(a.get('result'))}</pre>" if a.get("result") else ""))

    async def decide(request: Request) -> Response:
        c, refused = await guarded_post(request)
        if refused:
            return refused
        aid = request.path_params["action_id"]
        form = await request.form()
        decision = form.get("decision")
        if decision not in ("approve", "reject"):
            return _page("Error", "<p class=bad>decision must be approve or reject</p>", 400)
        out = await gw.decide(aid, c, decision == "approve", str(form.get("note") or ""))
        cls = "ok" if out.get("status") in ("executed", "rejected") else "bad"
        return _page(f"Action {aid}: {out.get('status')}",
                     f"<p class={cls}>{_e(out.get('status'))}</p><pre>{_e(out)}</pre>"
                     f"<p><a href='{BASE}/actions/{_e(aid)}'>Back to the action</a></p>")

    async def switches(request: Request) -> Response:
        c, refused = await guarded_post(request)
        if refused:
            return refused
        form = await request.form()
        key = str(form.get("key"))
        if key not in ("kill", "dry_run"):
            return _page("Error", "<p class=bad>unknown switch</p>", 400)
        on = form.get("on") == "1"
        store.set_switch(key, on, c.email or c.id)
        gw.audit.write("ads.switch", c.email or c.id, {"key": key, "on": on, "via": "admin_page"})
        return RedirectResponse(BASE, status_code=303)

    async def policy(request: Request) -> Response:
        c = caller(request)
        if c is None:
            return login_form(next_url=f"{BASE}/policy")
        msg = ""
        if request.method == "POST":
            c, refused = await guarded_post(request)
            if refused:
                return refused
            from .tools import validate_policy

            form = await request.form()
            try:
                doc = yaml.safe_load(str(form.get("policy") or ""))
                errors = validate_policy(doc)
            except yaml.YAMLError as exc:
                errors = [f"not YAML: {exc}"]
            if errors:
                msg = "<p class=bad>Not saved:</p><pre>" + _e("\n".join(errors)) + "</pre>"
            else:
                v = store.save_policy(doc, c.email or c.id, str(form.get("note") or "admin page"))
                gw.audit.write("ads.policy.set", c.email or c.id, {"version": v, "via": "admin_page"})
                msg = f"<p class=ok>Saved as version {v}.</p>"
        doc = gw.policy()
        hist = "".join(f"<li>v{h['version']} · {_e(h['author'])} · {_e(h['note'])} · {_e(h['created_at'])}</li>"
                       for h in store.policy_history(20))
        return _page("Ads policy", msg + f"<form method=post action='{BASE}/policy'>"
                     f"<textarea name=policy>{_e(yaml.safe_dump(doc, sort_keys=False))}</textarea>"
                     "<p><input name=note placeholder='what changed' size=60> <button>Save new version</button></p></form>"
                     f"<h2>History</h2><ul>{hist}</ul>")

    for r in (Route(BASE, home, methods=["GET"]), Route(f"{BASE}/login", login, methods=["POST"]),
              Route(f"{BASE}/logout", logout, methods=["POST"]),
              Route(f"{BASE}/actions/{{action_id}}", action, methods=["GET"]),
              Route(f"{BASE}/actions/{{action_id}}/decide", decide, methods=["POST"]),
              Route(f"{BASE}/switches", switches, methods=["POST"]),
              Route(f"{BASE}/policy", policy, methods=["GET", "POST"])):
        app.router.routes.append(r)
