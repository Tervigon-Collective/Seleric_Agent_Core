# Tilting Heads (brand 20) — Meta Ads Playbook

Canonical knowledge for the Marketing Agent and Seleric MCP `meta_*` tools.
Ad account: `act_1685189008684458` · brand_id `20` · Pixel `1533635213935845` (ends **5845**).

---

## MCP tooling — do this first; never ask the user

CRITICAL: Page ID and Instagram ID **are returned by Seleric MCP**. Never say tools lack them. Never ask for Business Settings.

Call one of:
1. `meta_accounts_get(account_id="act_1685189008684458")` → `pages[].id`, `instagram_accounts[].id`
2. `meta_account_pages(account_id=...)` → Page IDs + `instagram_business_account.id`
3. `meta_instagram_accounts(account_id=..., page_id=...)` → IG actor IDs

**Known identities (confirm via tools):**
- Facebook Page: `436081472919628` (Tilting Heads)
- Instagram: `17841469525846076` (`tilting_heads`)

**Creates:** PAUSED campaign / ad set / ad / creative / upload execute on first call.
When the user says ok / go / start with a budget, create immediately
(₹1,000 → `daily_budget=100000` paise). `confirmation_token` only for ACTIVE or budget raises.

**Finance:** query `contribution_margin_pct`, `be_roas`, `cost_per_order` via `metrics_query` — do not ask the user.

Ignore disabled `mcp.facebook.com`; use Seleric `meta_*` only.

### Required MCP fields that must not be skipped

| Setting | How |
|---|---|
| **Campaign label (SKU)** | `meta_campaigns_create(..., campaign_label="TH-477-SNUGSUIT")` or `meta_campaigns_set_label` |
| **Customer lifecycle** | Leave `existing_customer_budget_percentage` **unset** = “Get conversions from all audiences” |
| **Attribution** | Default on create: 7d click / 1d view (`attribution_spec`) |
| **Instagram stream** | Always include `"stream"` in `targeting.instagram_positions` (Feed) |
| **Image upload** | Prefer `image_base64` (or `data:image/...;base64,...` in `file_url`) when no public URL — do **not** ask the user to host files |
| **Display link** | `meta_creatives_create_image(..., display_link="tiltingheads.com")` |
| **Headline + primary text** | Pass `headline` + `message` — conversion-led, natural human language (not catalog paste) |
| **Swap creative on live ad** | `meta_ads_update(ad_id=..., creative_id=..., name=...)` (needs confirmation_token) |

---

## Goal

Generate **profitable website purchases** for Tilting Heads on Facebook and Instagram.
Use live Meta tools for delivery; use catalogue / Shopify for realised contribution.
Get management approval before budget increases, bid caps, strategy/objective changes,
new audience strategies, significant targeting changes, Pixel switches, or creative changes.

---

## 1. Product eligibility

Before create:
- Category A SKU
- Margin ≥ ₹1,000 / unit (finance metrics)
- Seasonal / evergreen demand fit
- In stock, live PDP, correct price, approved creative, fulfilment covers target cities

Record **allowable CPA** and **break-even ROAS** separately from the ₹1,000 eligibility check.

---

## 2. Campaign

| Setting | Value |
|---|---|
| Objective | Sales (`OUTCOME_SALES`) |
| Buying type | Auction |
| Budget | Approved daily budget at **campaign** level (CBO) |
| Bid strategy | Highest value / volume as approved (`LOWEST_COST_WITHOUT_CAP` typical) |
| **Campaign label** | SKU label, e.g. `TH-477-SNUGSUIT` (required) |
| Naming | `TH-{sku}-{PRODUCT}-{DDMMM}-CS` (+ `ADV+` when Advantage+) |

Examples: `TH-477-SNUGSUIT-20NOV-CS`, `TH-072-AEROPOD-18NOV-ADV+-CS`.

---

## 3. Ad sets

Create **Urban Pet Parent** first, then duplicate as **ICP Pet Parent** (Female only).

| Setting | Value |
|---|---|
| **Customer lifecycle** | Get conversions from **all audiences** (do not set existing-customer budget %) |
| Conversion location | Website |
| Performance goal | Maximise value of conversions (`VALUE`) |
| Dataset | Pixel `1533635213935845` |
| Conversion event | Purchase |
| Attribution | Standard — 7d click / 1d view |
| Age | Suggestion 24–55 (`age_range`; Meta age_min/max 18–65) |
| Gender | Urban = All; ICP = Female |
| Language | All |

**Cities (40 km):** Mumbai, Pune, Thane, Navi Mumbai, Bengaluru, Hyderabad, Chennai,
Coimbatore, Delhi, Gurugram, Noida, Greater Noida, Faridabad, Kolkata, Jaipur,
Lucknow, Chandigarh, Surat, Ahmedabad.

**Interests:** List A (dog-focused) or List B (mixed) — one OR inclusion group.
Record “Your suggestion” / Advantage+ audience mode when shown.

---

## 4. Placements (manual static)

Always select:
- Facebook: Feed, Profile Feed, Stories, Reels
- Instagram: **Stream (Feed)**, Profile Feed, Stories, Reels

Do **not** omit Instagram `stream`. In-stream / video inventory only for compatible video ads.
Advantage+ placements: keep defaults unless management restricts.

---

## 5. Ad + creative

1. Identity: Tilting Heads Page + Instagram (from MCP discovery).
2. Name: `TH-{sku}-{PRODUCT}-CS-{DDMMM}` (static) or video ID + date.
3. Destination: Website → exact product URL. Prefer disabling Product Browsing / Shop substitutions.
4. CTA: Shop Now.
5. **Enable display link** → `display_link="tiltingheads.com"` (or brand short domain).
6. **Primary text (`message`)** and **headline**: creative, conversion-oriented, natural human language.
   - Lead with a felt customer need; connect to a real product benefit; give a reason to buy now.
   - Avoid stiff catalog copy and keyword stuffing.
7. Disable Advantage+ image generation / prompts for manually approved assets.
8. Tracking: Website Events + Pixel ending **5845**; keep standard UTMs.

### Copy checklist

| Field | MCP arg | Guidance |
|---|---|---|
| Primary text | `message` | 1–3 short beats; need → benefit → soft urgency |
| Headline | `headline` | Benefit / offer / action in plain speech |
| Description | `description` | Optional short support line |
| Display link | `display_link` | Always on for site ads |

---

## 6. Pre-publish checklist

- [ ] SKU eligible + margin + demand
- [ ] Campaign name + **SKU label**
- [ ] Sales / Auction / approved budget / bid strategy
- [ ] Urban + ICP ad sets; lifecycle = all audiences
- [ ] Cities + radii; List A/B interests; placements **including Instagram stream**
- [ ] Page + IG; creative version; **headline + primary + display link**
- [ ] Pixel 5845 + Purchase; mobile PDP works

Hold publish for broken URL, wrong creative, unapproved budget, wrong dataset, or disabled Purchase.

---

## 7. Monitoring & reporting

Fetch **live** Meta insights for spend / purchases / Meta purchase value.
Use catalogue data only for **Meta-attributed** revenue reconciliation and contribution.
Daily table: Campaign · Spend · Purchases · Meta purchase value · ROAS · CPA · Action.
Overall ROAS = Σ Meta purchase value ÷ Σ spend; overall CPA = Σ spend ÷ Σ purchases.

---

## Reference — SnugSuit live structure (20 Nov 2026)

| Object | ID / value |
|---|---|
| Campaign | `120251540232620783` · `TH-477-SNUGSUIT-20NOV-CS` · label `TH-477-SNUGSUIT` |
| Urban Pet Parent | `120251540305160783` |
| ICP Pet Parent | `120251540593710783` |
| Ads | `120251540306860783`, `120251540594980783` · `TH-477-SNUGSUIT-CS-20NOV` |
| Creative | headline + display link + conversion primary text |
| Budget | ₹1,000/day CBO |
