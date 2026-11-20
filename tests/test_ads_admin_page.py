"""/ads/admin: GET never changes anything; approve only on a same-origin POST
with an admin key cookie; runs the gateway's own checks."""

from starlette.applications import Starlette
from starlette.testclient import TestClient

from seleric_mcp.ads.admin_page import mount_ads_admin
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).parent))
from test_ads_tools_e2e import CAMPAIGN, env  # noqa: F401,E402  (fixture)


async def test_admin_page_flow(env):  # noqa: F811
    call, graph, ads = env
    r = await call("ads_meta_create_campaign", **CAMPAIGN)
    aid = r["action_id"]
    boss = ads.store.mint_key("parveen", "admin", ["ads:read", "ads:write", "ads:admin"], "parveen@tervigon.com")
    op = ads.store.mint_key("agent", "operator", ["ads:read", "ads:write"])
    app = Starlette()
    mount_ads_admin(app, ads)
    c = TestClient(app, base_url="https://testserver")
    same = {"origin": "https://testserver"}
    assert "Sign in" in c.get(f"/ads/admin/actions/{aid}").text
    assert c.post("/ads/admin/login", data={"key": op}, headers=same).status_code == 401
    assert c.post("/ads/admin/login", data={"key": boss}, headers={"origin": "https://evil.com"}).status_code == 403
    c.post("/ads/admin/login", data={"key": boss}, headers=same, follow_redirects=False)
    page = c.get(f"/ads/admin/actions/{aid}")
    assert "Approve and run now" in page.text and ads.store.get_action(aid)["status"] == "pending"
    assert c.post(f"/ads/admin/actions/{aid}/decide", data={"decision": "approve"},
                  headers={"origin": "https://evil.com"}).status_code == 403
    assert graph.writes() == []
    done = c.post(f"/ads/admin/actions/{aid}/decide", data={"decision": "approve"}, headers=same)
    assert "executed" in done.text and len(graph.writes()) == 1
    assert "Ads actions" in c.get("/ads/admin").text and "Ads policy" in c.get("/ads/admin/policy").text
