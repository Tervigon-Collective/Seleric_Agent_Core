---
name: seleric-ads
description: Read and manage Meta (Facebook/Instagram) and Google Ads for Seleric brands through the Seleric MCP server. Use when the user asks about ad campaigns, ad sets, ads, keywords, budgets, audiences, ad performance, or wants to create, pause, duplicate or change ads on Meta or Google.
---

Tools are grouped by prefix:
- `ads_meta_*` (Meta Graph API) and `ads_google_*` (Google Ads API v25) read and change the ad platforms. Meta also covers audiences (custom, lookalike, customer lists hashed on the server), pixels and custom conversions, automated rules (created DISABLED), catalogs and product sets, lead forms, and bulk updates (`ads_meta_bulk_update`, `ads_meta_bulk_create_ads`: one governed action per item). Reading leads needs an admin key.
- `ads_policy_*` show the rules. `ads_actions_*` track your write requests. `ads_approvals_decide` is for named approvers.

Reads
1. Find the account first: `ads_meta_get_ad_accounts` or `ads_google_accounts_list`. Only Seleric brand accounts are visible.
2. For performance, use `ads_meta_report` / `ads_meta_get_insights` or `ads_google_report` / `ads_google_query` (GAQL).
   These are live platform numbers. Seleric's certified business numbers (net sales, profit) come from `metrics_query`, not from these.
3. Money units: Meta budgets are in the account currency's minor units (paise for INR: 50000 = ₹500). Google amounts are in micros (₹500 = 500000000).

Writes (every create, update, upload or duplicate)
1. Before any write, call `ads_policy_simulate` with the tool name and arguments, and fix whatever it says would be refused.
   For example, names must start with the brand prefix (`SEL-`), new items must be PAUSED, landing URLs must be on allowed domains and carry the required UTMs, and budgets have caps.
2. Call the write tool. The result has a `status`:
   - `refused`: show the user the `reasons`. Do not retry the same call.
   - `pending` with `approval: token`: show the preview, ask the user to confirm, then call `ads_actions_confirm` with `action_id` and `confirmation_token`.
   - `pending` with `approval: human`: tell the user the action is waiting for a named approver, who approves on the Seleric ads admin page. Check it later with `ads_actions_get`.
   - `executed`: report the new ids.
3. Never say something changed on Meta or Google unless the status is `executed`.
4. New campaigns are always PAUSED. Turning one on is a separate, approved update.
5. Children of a campaign can only be created under entities that Seleric itself created.

Access
- Write access needs a Seleric ads key with the operator role. Ask a Seleric admin for one, and add it under Manage MCP servers → Advanced as `Authorization: Bearer <key>`.
- OAuth sign-in gives read-only access until an admin grants your client a role.
- If a tool fails with "lacks scope", explain this to the user. Do not try to work around it.
