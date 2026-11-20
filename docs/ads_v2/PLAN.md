# Ads v2 — Meta + Google ads tools with policy management (D-239)

Branch `ads-v2`, worktree `~/work/ads_v2`, base origin/main c0a2da9 (2026-11-20).
Interview 2026-11-20 (owner). Every answer below is the owner's pick unless marked *(my default)*.

## Decisions

| # | Topic | Decision |
|---|-------|----------|
| 1 | Source | Vendor pipeboard-co/meta-ads-mcp code (BSL 1.1, commit 63d0e5e) under `ads/meta/vendor/` with its LICENSE shown. Owner accepts the BSL "hosted/embedded competing offer" restriction. |
| 2 | Clean slate | Remove ALL current Meta **and** Google ads code: 28 `meta_*` + 7 `google_*` tools, `ads/approval.py`, `ads/meta/*`, `ads/google/*`, `envelope.py`, `idempotency.py`, `confirm_action` prompt, `meta_owned_entities`. |
| 3 | Default policy | Seed D-238 rules: daily cap ₹1,000, lifetime ₹30,000, raise ≤ +10 %, cuts always allowed, create always PAUSED, created-only, brand 20 writes. |
| 4 | Brands | Reads for every brand with an active account in `core.brand_envs`; writes only where that brand's policy allows. |
| 5 | Google | Rebuild in this project (no pipeboard source): reads + GAQL, campaign/budget writes, ad group/ad/keyword writes, assets + targeting (incl. PMax asset groups). |
| 6 | Meta features | All pipeboard groups: core CRUD, targeting research, Ads Library + page search, duplication + reports (pipeboard sends these to its paid hosted service → rebuilt on Graph `/copies` and our own insights-based report). Pipeboard login/auth tools dropped (creds come from brand_envs). |
| 7 | Delete/archive | Ordinary actions; each brand's policy allows or forbids them (seed: see row 27). |
| 8 | Graph version | v24.0 (config-overridable). v21.0 is removed by Meta 2027-01-21. |
| 9 | Separation | Same `/mcp` endpoint; tools `ads_meta_*`, `ads_google_*`, `ads_policy_*`, `ads_approvals_*`; own scopes `ads:read`, `ads:write`, `ads:admin`; own flag `SELERIC_MCP_ADS_V2=true`. |
| 10 | Callers | Seleric_Agent, Claude Code/Desktop, other in-house agents, ChatGPT/third-party OAuth clients, **Rakazo**. |
| 11 | Identity | Per-agent API keys (named, role + scopes, stored hashed, revocable); OAuth callers = OAuth client + user email. Shared `MCP_SERVICE_TOKEN` stays, read-only for ads. |
| 12 | Policy key | brand × caller role (viewer / operator / admin). |
| 13 | Approval | Policy picks per action: `auto`, `token` (caller confirms its own preview), `human` (named approver approves; caller polls). Seed: reads auto, every write human. Requester can never approve own action. |
| 14 | Policy surfaces | MCP admin tools + small admin page served by Seleric MCP (`/ads/admin`) + email with signed, expiring approve/reject links + git YAML. DB is truth; YAML seeds on first boot and can be re-imported; export tool writes YAML for a PR. |
| 15 | Policy edits | Admins edit freely; every version kept with diff + author. |
| 16 | Rule types | Money (daily/lifetime cap, max raise %, max daily total change per account, bid cap); Scope (accounts, created-only vs all, objectives/optimization goals, status transitions incl. delete/archive); Rate/time (writes/hour/caller, quiet hours, cooldown per entity); Content (naming pattern, landing domain allow list, required UTMs, special ad categories). |
| 17 | Approvers | Named list per brand; brand 20 seed = parveen@tervigon.com. |
| 18 | Notify | Email via existing SMTP (same as monitoring alerts). |
| 19 | Safety | Global write kill switch (env + admin tool), per-brand/per-platform freeze, dry-run mode. |
| 20 | Audit | Writes + verdicts only: caller, brand, params, verdict, approver, platform response. Reads not logged. |
| 21 | Rakazo | Public `https://mcp.seleric.com/mcp` + per-agent key `rakazo` (operator) as bearer; every tool carries `readOnlyHint`/`destructiveHint`; Rakazo plugin (plugin.json + mcp.json + SKILL.md) in repo. |
| 22 | Credentials | Keep `core.brand_envs` (Meta system-user token, Google refresh token). |
| 23 | Seeds | Landing domain `tiltingheads.com` (+subdomains); 30 writes/h/caller, no quiet hours, 1 h cooldown between budget changes on one entity; names start `SEL-`; ad URLs need utm_source/utm_medium/utm_campaign; media URL fetch only from allow-listed hosts, private IPs blocked. |
| 24 | Base | origin/main + live diff reconciled. Checked 2026-11-20: the only live-only code is Meta ads code (deleted here) incl. a teammate's edit letting PAUSED creates skip approval; catalogue untracked files equal main. → base origin/main. |
| 25 | Cut-over | Hard cut in one image; Seleric_Agent contract test/prompts updated on a branch; rollback image kept; deploy only when owner says. |
| 26 | Done | Tests green on branch; run on a local port with real brand_envs creds; one real PAUSED `SEL-TEST-` campaign on brand 20 (act_1685189008684458) with owner OK right before the write; archived after; no prod deploy. Warn team first (2026-11-18 test was removed by a teammate mid-test). |

### My defaults (review 2026-11-20; owner may change)

| # | Topic | Default |
|---|-------|---------|
| 27 | Archive seed | Seed forbids **DELETED/DELETE** only; **ARCHIVED** allowed with human approval (D-238 banned DELETED only; the done-test archives its campaign). |
| 28 | No caller tokens | Vendored tools' `access_token` parameter is stripped from every exposed schema; a call that supplies it is refused. Token always comes from brand_envs. |
| 29 | Server-derived brand | For id-only writes, GET the entity's `account_id` first → brand_envs → brand → policy. Caller-supplied brand/account never picks the policy. |
| 30 | Email links | GET shows a confirm page after OAuth login; only POST approves; approver email must be in the brand's list. (Link scanners must not approve.) |
| 31 | Exactly once | Execute moves the action `approved→executing` with an atomic conditional UPDATE; policy, kill switch and freeze re-checked at execution on fresh live state; pending actions expire after 24 h. |
| 32 | OAuth role | OAuth callers default to `viewer` (no writes) until an admin maps their email to a role. First admin key minted by CLI inside the container, not via MCP. |
| 33 | Versions | Meta version from config (v24.0) overrides brand_envs `extra_data.api_version`. Google Ads API **v25** (installed google-ads 31.2.0 supports v21–v25; v21 sunset ~Aug 2026, v22 ~Oct 2026). |
| 34 | Phase order | Live Meta create test right after Phases 1–3 (before Google/admin page/Rakazo). Owner approves it themselves via the admin tool, not my key. |

## Design

```
MCP request ─► auth middleware ─► caller {id, kind, role, scopes}
                                     │
   ads_meta_* (vendored pipeboard fn) / ads_google_* tool
                                     │
             ads.gateway.run(action)  ◄── action descriptor (platform, op, entity, money/status/url fields)
        ┌────────────┴────────────┐
      read: scope ads:read      write: scope ads:write
      → creds(brand_envs)        → kill switch / freeze
      → call                     → policy.evaluate(brand, role, action) → deny | auto | token | human
                                 → audit row (verdict)
                                 → auto: execute;  token: preview+token;  human: pending + email
                                 → execute inside `write_permit` ContextVar → platform call → audit
```

- **Write guard at HTTP layer:** vendored `make_api_request` refuses any non-GET unless a `write_permit` ContextVar for that action id is set. A vendored tool missing a descriptor can never write.
- **Store:** SQLite tables in the existing `storage/db.py`: `ads_api_keys`, `ads_policies` (versions), `ads_actions` (pending/approved/executed, kwargs JSON), `ads_audit`, `ads_owned_entities`, `ads_switches`.
- **Policy doc** (YAML/JSON, versioned): `defaults` + `brands.<id>` + `roles.<role>` overrides; rules evaluated in order, deny wins; `ads_policy_simulate` = dry evaluate.
- **Annotations:** reads `readOnlyHint=true`; writes `readOnlyHint=false`, `destructiveHint` true for status/delete/budget.

## Phases (TDD: red test first each step, Graph/Google mocked at HTTP)
1. Foundation: caller identity + API keys, policy engine + seed YAML, actions/approvals, audit, switches, dry-run, write guard.
2. Meta: vendor pipeboard (+ its tests, NOTICE listing our changes), strip auth/hosted pieces and every outbound HTTP path except the guarded `make_api_request`, register an explicit tool set as `ads_meta_*` with descriptors regardless of pipeboard env flags; duplication on `/copies`; report tool.
3. Remove old Meta/Google code + `confirm_action`; Seleric_Agent contract test branch.
4. **Live run** on a local port with real creds: PAUSED `SEL-TEST-` campaign on brand 20 (owner approves), then archive.
5. Google rebuild (google-ads 31.2.0, API v25).
6. Admin page `/ads/admin` + email approve links.
7. Rakazo plugin + skill; connect check.

Baseline before change: 8 failed / 446 passed (live Cube 403 ×4, dependency json, inventory gate, 2 hourly routing).
