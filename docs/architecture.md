# Seleric Agent Core — MCP & Project Architecture

**Repo:** `Seleric_Agent_Core` (`seleric-mcp`)  
**Role:** Model-agnostic MCP gateway over the Seleric Cube semantic layer (ClickHouse gold via serve), with a governed metric catalogue, deterministic insights, and approval-gated ads writes.

This document describes how the MCP server, catalogue, Cube, and surrounding systems fit together. Business metric definitions and semantic decisions live in [`doc/semantic/`](../doc/semantic/) and [`doc/Seleric_Enterprise_Data_Model.md`](../doc/Seleric_Enterprise_Data_Model.md). OpenMetadata’s sidecar role is in [`openmetadata_mcp.md`](./openmetadata_mcp.md).

---

## 1. What this project is

`seleric-mcp` is the **only numeric surface** IDE agents (Cursor, Claude Code), ChatGPT custom MCP, and the Seleric Agent are allowed to use for commerce / ads / P&L questions.

| Layer | Responsibility |
|-------|----------------|
| **MCP gateway** | Tool schemas, auth, rate limits, freshness fail-closed, write approval |
| **Catalogue** | Metric ids, dimensions, aliases, modules, ontology — YAML under `catalogue/` |
| **Query planner + insight engine** | Catalogue id → Cube JSON → provenanced rows; deltas / movers in code |
| **Cube v3** | Semantic SQL over `serve.*` (model in mage-ai, process in this compose) |
| **ClickHouse gold / serve** | Authoritative warehouse tables (outside this repo) |

The LLM **resolves language → catalogue ids** and **narrates** results. It does **not** invent SQL, Cube members, or derived math.

---

## 2. System context

```text
┌──────────────────────────────────────────────────────────────────────────┐
│  Clients                                                                 │
│  Cursor / Claude Code (stdio or HTTPS) · ChatGPT OAuth · Seleric Agent   │
└───────────────────────────────┬──────────────────────────────────────────┘
                                │  MCP (tools / resources / prompts)
                                ▼
┌──────────────────────────────────────────────────────────────────────────┐
│  seleric-mcp  (this repo)                          :8765 / mcp.seleric.com│
│  gateway → catalogue_service → query_planner → insight_engine            │
│            ads/meta · ads/google (optional, WRITE_ENABLED)               │
└───────────────┬───────────────────────────────┬──────────────────────────┘
                │ Cube REST / SQL API           │ Graph / Google Ads APIs
                ▼                               ▼
┌───────────────────────────┐     ┌────────────────────────────────────────┐
│  Cube v3  (:4003 host)    │     │  Meta Marketing API · Google Ads API   │
│  model: mage-ai-v3        │     │  (credentials via core.brand_envs)     │
│  cubestore-v3             │     └────────────────────────────────────────┘
└─────────────┬─────────────┘
              │ SELECT serve.* only (cube_serve)
              ▼
┌───────────────────────────┐     ┌────────────────────────────────────────┐
│  ClickHouse (tunnel)      │     │  OpenMetadata (optional sidecar)       │
│  gold → serve marts       │     │  owners, lineage, contracts — not nums │
└───────────────────────────┘     └────────────────────────────────────────┘
```

**Boundary (numbers vs metadata):**

| Concern | System |
|---------|--------|
| Metric values, filters, time series | Cube → Seleric MCP |
| Owners, tier, glossary, lineage, DQ | OpenMetadata MCP |
| Ads mutations | Seleric MCP `meta_*` / `google_*` (two-step approval) |

Never compute business metrics from OpenMetadata.

---

## 3. Design invariants

1. **Cube is the only source of numeric truth.** Agents call `metrics_query` / `insights_explain` / `build_dataset_query` / `semantic_sql` with **catalogue metric ids** (or governed SQL over Cube views) — not raw warehouse SQL, freeform formulas, or invented Cube members.
2. **All derived math is deterministic code** (`app/insight_engine.py`): deltas, % change, top movers, anomaly flags. Ratios (ROAS, MER, AOV, …) are recomputed from catalogued components, never summed.
3. **Every data response carries provenance**: Cube query, time ranges, freshness, catalogue version, `query_id`.
4. **Writes cannot execute without a single-use confirmation token** (HMAC, ~5 min, bound to tool + args), plus `WRITE_ENABLED`, brand/budget policy, and a 24h idempotency window.
5. **One number = one metric id.** Channel, platform, campaign, brand, and paid scope are **filters / dimensions** on that id — not parallel `_meta_` / `_all_channels` metric variants.
6. **Fail closed on stale data** when a view is older than its freshness SLA — refuse numbers rather than estimate.

---

## 4. Repository layout

```text
Seleric_Agent_Core/
├── src/seleric_mcp/          # Python package (MCP server)
│   ├── __main__.py           # CLI: stdio | http
│   ├── config.py             # config.yaml + .env → Settings
│   ├── gateway/              # FastMCP surface, auth, OAuth, analyst routes
│   ├── catalogue_service/    # Load / resolve / validate catalogue YAML
│   ├── app/                  # QueryPlanner, insight engine, datasets, provenance
│   ├── semantic_layer/       # CubeClient, semantic_sql
│   ├── ads/                  # Meta + Google tools, approval, idempotency
│   ├── storage/              # SQLite (results, datasets, approvals, audit)
│   ├── llm/                  # Optional agent-core / routing helpers
│   └── observability/        # Audit + structured logging
├── catalogue/                # Served metric registry (source of truth for agents)
│   ├── metrics/*.yaml
│   ├── dimensions/ concepts/ glossary/
│   ├── views.yaml modules.yaml brands.yaml …
│   └── openmetadata/         # Crosswalk to OM (not query execution)
├── catalogue_src/            # Hand-authored inputs (datasets, policy, priors)
├── cube/                     # Stub — real Cube model lives in mage-ai
├── scripts/                  # Gates, certification, chat clients, validators
├── doc/                      # Semantic plan, decisions, EDM, dataset docs
├── docs/                     # Operator-facing docs (this file, OM MCP)
├── deploy/nginx/             # mcp.seleric.com + OAuth well-known
├── docker-compose.yml        # cube-v3 + cubestore-v3 + mcp
├── config.yaml               # Non-secret defaults
└── .mcp.json                 # Local / remote MCP client wiring
```

**Related repos (not in this tree):**

| Repo / path | Role |
|-------------|------|
| `mage-ai` / `mage-ai-v3` `infra/cube/` | Cube `model_v3`, `cube_v3.js`, serve login env |
| mage-ai serve / gold pipelines | ClickHouse `serve.*` facts and marts |
| OpenMetadata + `mage-ai/openmetadata/` | Governance apply / JWT |
| Seleric Agent / Base_Agent | Downstream agent that consumes this MCP |

---

## 5. Python package architecture

### 5.1 Wiring (`AppContext`)

`gateway/server.py` builds one `AppContext` shared by every tool:

| Component | Purpose |
|-----------|---------|
| `CatalogueService` | Resolve metrics, dimensions, brands, modules, ontology |
| `CubeClient` | HTTP load / meta against Cube |
| `QueryPlanner` | Request validation → Cube JSON → execute → store result |
| `ResultStore` | TTL-cached query results keyed by `query_id` |
| `DatasetBuilder` / `DatasetStore` | Multi-metric aligned tables (`build_dataset_query`) |
| `ValueIndex` | Live distinct values for filter resolution |
| `AuditLog` | Tool / write audit trail |
| Meta / Google clients + `ActionStore` | Ads reads/writes + approval tokens |
| `Database` (SQLite) | Results, datasets, pending actions, owned entities, idempotency |

### 5.2 Request path (analytics)

```text
catalogue_search_metrics / resolve_* 
        → metrics_query(measures=[catalogue_ids], …)
                → scopes + module checks
                → freshness gate (fail closed)
                → QueryPlanner.run
                        → map ids → Cube view.measure (+ bindings)
                        → resolve date axis / brand default / filters
                        → CubeClient.load (parallel per view if composed)
                        → provenance + ResultStore
                → rows + provenance (+ optional compare_period)
        → insights_explain(query_id)   # deterministic deltas / movers
```

Compositions across views are **parallel single-view Cube queries**, never a cross-view SQL join in the planner. `build_dataset_query` is the place that aligns multiple parts onto a shared time spine.

### 5.3 Catalogue load

`catalogue_service/loader.py` loads YAML into typed models (`MetricDef`, views, dimensions, aliases, deprecations). `catalogue_version` is a content hash stamped on responses. Startup can run `validate_against_cube` (drift check) unless skipped.

Hand-authored enrichment lives in `catalogue_src/` (datasets, agent policy axes, causal priors, objectives). Certification / gates live under `scripts/` (`catalogue_gates.py`, `certify_*.py`, `validate_catalogue.py`).

---

## 6. MCP surface

Transport is identical for **stdio** (local IDE) and **streamable HTTP** (remote). Entry: `uv run seleric-mcp --transport stdio|http`.

### 6.1 Catalogue tools

| Tool | Role |
|------|------|
| `catalogue_search_metrics` | Business language → metric ids (+ view, supported_dimensions) |
| `catalogue_list_metrics` / `catalogue_bootstrap` | Warm agent cache |
| `catalogue_get_metric` / `catalogue_get_metrics` | Definition, formula, caveats, OM block |
| `catalogue_list_dimensions` / `catalogue_resolve_dimension` | Grain / filter ids |
| `catalogue_resolve_term` | Metric or dimension term |
| `catalogue_resolve_values` | Phrase → live dimension values |
| `catalogue_resolve_concept` | Concept + axes → one metric |
| `catalogue_get_ontology` / `catalogue_get_objectives` | Domains, grain defaults, goals |
| `catalogue_related_metrics` | Same entity cluster |
| `catalogue_resolve_brand` / `catalogue_list_brands` | Multi-brand filter |
| `modules_list` | Domain modules (`commerce`, `paidmedia`, …) |

### 6.2 Query & insight tools

| Tool | Role |
|------|------|
| `metrics_query` | Primary aggregates / breakdowns / compare |
| `metrics_drilldown` | Follow-on slice of a prior `query_id` |
| `insights_explain` | Deterministic contribution / change explanation |
| `build_dataset_query` | Multi-metric aligned dataset (build / get / slice / list / delete) |
| `semantic_sql` | Governed SQL against Cube SQL API (view/column allowlist) |

### 6.3 Ads tools (when enabled)

Feature-gated (`SELERIC_MCP_ADS_TOOLS` / scopes in `config.yaml`).

- **Meta:** accounts, campaigns, ad sets, ads, targeting, budgets, creatives, uploads, insights, status — writes are **preview → confirmation_token → execute**.
- **Google:** accessible accounts, GAQL, campaigns, budgets, status — same approval pattern where mutating.

Guardrails (Meta): brand allowlist (`META_WRITE_BRANDS`), daily budget cap, max raise %, `created_only` vs `all` targets, creates always `PAUSED`, no `DELETED`. OAuth JWT callers are read-only for writes.

### 6.4 Resources & prompts

**Resources:** `catalogue://glossary`, `catalogue://brands`, `catalogue://cubes/{view}`, `catalogue://openmetadata`, `catalogue://contracts`, `catalogue://ontology`, `docs://data-freshness`.

**Prompts:** `no_hallucination_guard`, `explain_metric_change`, `confirm_action`, plus related templates in `gateway/prompts.py`.

---

## 7. Catalogue model (agent contract)

- **Semantic version 3** (`catalogue/catalogue.yaml`) on Cube v3.
- **~346** metric YAML files under `catalogue/metrics/`.
- **Modules** (`catalogue/modules.yaml`) scope views for pin-able MCP instances (`gateway.module` / `SELERIC_MCP_MODULE`): e.g. Funnel, Commerce, Product, Paid Media, Attribution, Customer, Finance, Operations.
- **Default brand:** Tilting Heads (`brand_id` `20`) when no brand filter is passed.
- **Date axis:** order-date cohort by default; event-date / `pnl_*` aliases for finance books when explicitly requested (see semantic decisions D-28+).
- **Retired ids** are rejected with the replacement id and any required filters named in the error.

Edit flow: change YAML → `scripts/validate_catalogue.py` / `catalogue_gates.py` → pytest → deploy (compose remounts `catalogue/` read-only).

---

## 8. Runtime & deployment

### 8.1 Compose stack (`docker-compose.yml`)

| Service | Host binding | Notes |
|---------|--------------|-------|
| `cube-v3` | `127.0.0.1:4003` → 4000 | Image `cubejs/cube`; model from `mage-ai-v3` worktree; no pre-aggregations (D-42) |
| `cubestore-v3` | internal | Query queue / cache |
| `mcp` | `127.0.0.1:8765` | `CUBE_API_URL=http://cube-v3:4000`; catalogue volume RO |

Public URL: **`https://mcp.seleric.com/mcp`** (nginx in `deploy/nginx/`).

### 8.2 Auth modes

| Client | Auth |
|--------|------|
| Local stdio | Unauthenticated process (trusted machine) |
| Cursor / Agent HTTP | `Authorization: Bearer <MCP_SERVICE_TOKEN>` |
| ChatGPT custom MCP | OAuth 2.1 (`MCP_OAUTH_ENABLED`, signing key, public base URL); password = service token or `MCP_OAUTH_PASSWORD` |

Scopes in `config.yaml` (`metrics:read`, `meta_ads:*`, `google_ads:*`). Metric-level `access_policy.scopes` are enforced; role lists are informational until per-user identity exists.

### 8.3 Config load order

1. `config.yaml` (non-secrets)  
2. `.env` then `.env.local` (secrets + overrides)  
3. Process env  

Behavioral tunables (resolve thresholds, TTLs, dataset caps, Cube timeout, etc.) are centralized in `Settings` — nothing sensitive is returned in tool payloads.

---

## 9. Safety & operations

| Control | Mechanism |
|---------|-----------|
| Catalogue drift | Startup / CI `validate_against_cube` |
| Stale views | Freshness report + fail-closed refusal |
| Write kill switch | `WRITE_ENABLED` / `gateway.write_enabled` |
| Write confirmation | HMAC token from preview; single-use; short TTL |
| Idempotency | ~24h window on ads ops |
| Tool spam | Per-tool rate window in `AppContext` |
| Module pin | Instance locked to one domain module |
| Audit | SQLite audit + ads operation log |

Useful commands:

```bash
uv sync
uv run pytest -m "not live"
uv run python scripts/smoke_cube.py
uv run python scripts/validate_catalogue.py
uv run python scripts/catalogue_gates.py --live
docker compose up -d
uv run seleric-mcp --transport http --port 8765
```

---

## 10. How agents should use the MCP

1. Resolve terms with catalogue tools (`search` / `resolve_*` / `bootstrap`) — do not invent Cube members.  
2. Query with catalogue metric ids only; put channel / platform / brand in filters.  
3. Prefer `insights_explain` over hand-calculated deltas.  
4. State period, brand, and date basis (order vs event) in the answer.  
5. Treat OpenMetadata as trust / ownership context only.  
6. For Meta/Google mutations: always complete the two-step approval path; never assume a preview executed.

---

## 11. Related documentation

| Doc | Contents |
|-----|----------|
| [`README.md`](../README.md) | Quick start, MCP surface summary, Meta write path |
| [`docs/openmetadata_mcp.md`](./openmetadata_mcp.md) | OM boundary, certified data products, JWT setup |
| [`doc/semantic/PLAN.md`](../doc/semantic/PLAN.md) | Serve v3 / Cube v3 rebuild plan |
| [`doc/semantic/DECISIONS.md`](../doc/semantic/DECISIONS.md) | Numbered business / technical decisions |
| [`doc/semantic/PROGRESS.md`](../doc/semantic/PROGRESS.md) | Phase status |
| [`doc/Seleric_Enterprise_Data_Model.md`](../doc/Seleric_Enterprise_Data_Model.md) | Enterprise data model |
| [`doc/build_dataset_query.md`](../doc/build_dataset_query.md) | Aligned multi-metric datasets + hourly IST notes |
| [`cube/README.md`](../cube/README.md) | Where the Cube model actually lives |
| [`scripts/agent_policy.md`](../scripts/agent_policy.md) | Chat-agent working policy text |

---

*Generated for Seleric Agent Core operators and agent authors. Prefer updating this file when the MCP tool surface, compose topology, or catalogue contract changes.*
