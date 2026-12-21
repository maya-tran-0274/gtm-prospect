# GTM Prospecting Agent — System Architecture

Derived from [spec.md](spec.md). Scope: the PoC pipeline (spec §6), designed so it scales to 100 accounts and can be reused for other KYB clients by changing configuration only.

---

## 1. Design principles

| Principle | Consequence |
| --- | --- |
| **Code orchestrates, LLM judges** | A deterministic Python pipeline drives every step. The LLM is called at fixed points for extraction, query generation, page triage and qualification. It never picks its own tools or loops, so runs are reproducible, budgetable and auditable. |
| **LLM extracts, Python scores** | The LLM returns per-criterion match values with evidence. Python computes the weighted score, tier and rejection. Weights stay in config, not in prompts. |
| **Local state is the source of truth** | Every stage writes to a local run store. Google Sheets is a downstream *sink*, so a Sheets outage never loses data (spec §18.1). |
| **Confidentiality boundary is enforced in code** | Only the approved ICP crosses into anything that leaves the machine (search engine, websites). A guard checks every outbound query (spec §18.2). |
| **No claim without a quote** | Each enriched attribute carries a source URL and a verbatim snippet. The snippet is checked against the fetched page text. Unsupported attributes become `unknown`. |
| **Human gates are hard gates** | Discovery refuses to start without an approved ICP. Nothing is marked ready for outreach without sales review. |

---

## 2. High-level view

```
                    ┌─────────────────────── CONFIDENTIAL ZONE (local) ───────────────────────┐
 KYB report ──────► │ [1] Ingest & Profile ──► client_profile.json (public + confidential)    │
 (PDF/DOCX/TXT)     │            │                                                            │
                    │            ▼                                                            │
                    │ [2] ICP Builder ──► icp.draft.yaml ──► HUMAN APPROVAL ──► icp.approved  │
                    └────────────────────────────────────────────────────┬───────────────────┘
                                                                         │ only public ICP fields
                    ┌────────────────────────── PUBLIC ZONE ─────────────▼───────────────────┐
                    │ [3] Query Generator ──► QueryGuard ──► queries                          │
                    │            ▲                                │                           │
                    │            │ coverage feedback              ▼                           │
                    │            │                 [4] Discovery (Search API | Claude | Gemini)│
                    │            │                     → candidate triage → domain dedup     │
                    │            │                                │                           │
                    │            │                                ▼                           │
                    │            │                 [5] Enrichment (Playwright | LLM fetch      │
                    │            │                     → text extraction → LLM evidence)      │
                    │            │                                │                           │
                    │            │                                ▼                           │
                    │            └──────────────── [6] Qualification (LLM match + Python score)│
                    │                                             │                           │
                    │                                             ▼                           │
                    │                               [7] Entity dedup / resolution             │
                    └─────────────────────────────────────────────┬───────────────────────────┘
                                                                  ▼
                                 Run Store (SQLite + content cache) ──► [8] Sheets Exporter (outbox)
                                                                  │
                                                                  ▼
                                              Google Sheet ──► Sales review (Sales_Review_Status)
```

Shared services used by all stages: **LLM Gateway**, **Budget Manager**, **Run Store**, **Config/Prompt Registry**, **Logger**.

---

## 3. Components

### 3.1 Pipeline stages

| # | Module | Input → Output | LLM? | Notes |
| --- | --- | --- | --- | --- |
| 1 | `ingest` | KYB file → `ClientProfile` | Yes (extraction) | Parse text with `pypdf`/`pdfplumber` or `python-docx`. If text yield is below a threshold, flag for manual review or approved OCR. The LLM fills a schema with two partitions: `public_attributes` and `confidential_attributes`. It also lists `missing_fields`. |
| 2 | `icp` | `ClientProfile.public_attributes` + optional DL requirements → `ICP` draft | Yes | Never sees the confidential partition. Output: mandatory, preferred, exclusion and unknown criteria (spec FR-02). |
| — | `approve` (CLI) | Draft ICP → approved ICP | No | Analyst edits YAML, runs `gtm approve`. Stores approver, timestamp and a SHA-256 of the ICP. Later stages verify the hash. |
| 3 | `queries` | Approved ICP + coverage stats → `SearchQuery[]` | Yes | Varies by commodity, geography, business model, size and activity (FR-03). Later rounds receive "which dimensions are under-filled" as feedback. |
| — | `guard` | Query → allow/deny | No | Denylist built from the confidential partition (names, figures, counterparties, IDs). Uses exact and fuzzy matching. Denied queries are logged, never sent. |
| 4 | `discovery` | Query → `Candidate[]` | Yes (triage, optionally search) | A `DiscoveryProvider` adapter (see §3.3): **Gemini Google Search grounding by default**, or a search API or Claude web search. The LLM classifies each result as `company_site`, `directory`, `article` or `other`. Directories and articles are *mined* for company names, then resolved to official domains, but are never records themselves (FR-04). Domains are deduplicated on arrival. |
| 5 | `enrich` | Candidate → `Evidence` | Yes | A `PageFetcher` adapter (see §3.3) gets home, About, Products/Services and Contact pages (≤5 pages, found via nav-link heuristics): Playwright by default, or LLM-side fetching through Claude web fetch or Gemini URL context. Text is extracted with `trafilatura`. The extraction LLM (Anthropic or Gemini) returns the FR-05 fields, each as `{value, snippet, url}` or `unknown`. |
| 6 | `qualify` | Evidence + ICP → `Qualification` | Yes (match) + Python (score) | See §5. |
| 7 | `dedup` | All qualified → canonical accounts | Partly | See §6. |
| 8 | `export` | Run Store → Google Sheet | No | See §7. |

### 3.2 Shared services

| Service | Responsibility |
| --- | --- |
| **LLM Gateway** (`llm/`) | One `LLMClient` interface (`complete_structured(prompt, schema) → model`) with two backends: **Anthropic** (official `anthropic` SDK; `messages.parse` with Pydantic models) and **Gemini** (official `google-genai` SDK; `response_schema` with Pydantic models). Each stage picks its provider and model in config. The gateway also handles retry on schema-validation failure (max 2, with the validation error fed back), prompt caching where the provider supports it, refusals and safety blocks, and token and cost accounting per provider. |
| **Budget Manager** | Hard caps per run: search calls, LLM input/output tokens, pages fetched, wall-clock time. Every stage asks before spending. When a cap is hit, the run stops cleanly and writes a shortfall report (spec §18.1). |
| **Run Store** (`store/`) | SQLite per run: queries, search results, candidates, pages, evidence, scores, dedup links and the export outbox. A content-addressed cache holds fetched page text, so re-scoring never re-crawls. |
| **Config / Prompt Registry** | `config/run.yaml` (target count, budgets, weights, tier thresholds, providers, models) and `prompts/*.md` (versioned). A hash of the config, prompts and ICP is stamped on every run and every Sheets row. |
| **Logger** | Structured JSON logs. A run summary is written to `Run_Log`. |

### 3.3 Provider adapters for discovery and enrichment

Discovery and enrichment can each run on a plain search API with Playwright, or on an LLM that searches and fetches the web itself. Every provider is used through an API key read from the environment, and any of them can be swapped by changing config, without code changes.

**Discovery: `DiscoveryProvider.search(query) → SearchHit[]`**

| Provider | How it works | Key |
| --- | --- | --- |
| `gemini_grounded_search` (**default**) | Gemini with the `google_search` grounding tool. Results come from the grounding metadata (`groundingChunks` for URLs, `webSearchQueries` for what was actually searched). | `GEMINI_API_KEY` |
| `search_api` (first fallback) | Brave, Tavily or SerpAPI returns ranked results. The LLM only does triage. | `BRAVE_API_KEY` / `TAVILY_API_KEY` / `SERPAPI_API_KEY` |
| `anthropic_web_search` (second fallback) | Claude with the server-side `web_search` tool. It gets one guarded query per call and returns results with URLs and citations. | `ANTHROPIC_API_KEY` |

Points to handle in the default Gemini provider:

- **Resolve redirect URLs.** Grounding source URLs are Google redirect links, not company URLs. The adapter follows each one (HTTP `HEAD`/`GET`, no rendering) to get the real final URL and domain before deduplication. URLs that don't resolve are dropped.
- **Ask for a candidate list in the prompt.** Grounding returns only the sources Gemini cited, not a full results page. The prompt asks Gemini to list every company it found for the query, with the company's website if known. Both the listed names and the cited source URLs become candidates.
- **Rotate queries if yield is low.** Grounded answers return fewer URLs per call than a results page. If yield drops below a threshold (e.g. fewer than 3 new domains per query), the next round of queries is made more specific (by country or commodity) rather than repeating broad queries.
- **Check Google's terms.** Review Google's terms of use for grounded results before storing them, or showing them in Sheets.

**Enrichment: `PageFetcher.fetch(url) → PageSnapshot`**

| Provider | How it works | Key |
| --- | --- | --- |
| `playwright` (default) | Local headless browser. Handles JavaScript-heavy sites, and gives full control over robots.txt and rate limits. | none |
| `anthropic_web_fetch` | Claude's server-side `web_fetch` tool. The page content comes back in the response and is saved to the content cache. | `ANTHROPIC_API_KEY` |
| `gemini_url_context` | Gemini's `url_context` tool reads the page and answers directly. The page text is **not** returned, so a lightweight local `httpx` fetch is also made to keep a copy for the evidence check. | `GEMINI_API_KEY` |

The extraction step (page text → FR-05 fields) is a separate, tool-free `LLMClient` call. It can use either provider whatever the fetcher is.

**Rules that apply to every provider**

1. **QueryGuard still runs first.** Each LLM search call gets exactly one guarded query and an instruction to search only that query. The queries the provider *actually* ran (Claude's `server_tool_use` input, Gemini's `webSearchQueries`) are checked again after the call. A mismatch is logged, and the results are dropped if the executed query fails the guard.
2. **Calls that use web tools only ever see the approved ICP.** Confidential data is never in their prompt, so the model cannot leak it into a query.
3. **No local copy means no verified claim.** The evidence check (§5) needs the page text on disk. Claims from a provider that returned no page text stay `unverified` until a local fetch confirms them.
4. **Structured output comes from a second call.** Searching or fetching and producing the schema are kept as two separate calls: (a) a call with the web tool that collects results, then (b) a tool-free call that turns them into the schema. This works the same way on both providers, including models where Gemini cannot combine grounding with a response schema.
5. **Robots.txt is checked before any URL is fetched**, including fetches done by a provider, and those calls are limited to the candidate's own domain (`allowed_domains` for Claude, the URL list for Gemini).
6. **Provider usage counts against the budget.** Web search and fetch tool calls are priced per use on top of tokens, and the Budget Manager meters them per provider.

Example `config/run.yaml` excerpt:

```yaml
providers:
  discovery: gemini_grounded_search   # search_api | anthropic_web_search | gemini_grounded_search
  fetcher: playwright                 # playwright | anthropic_web_fetch | gemini_url_context
  fallback_order: [search_api, anthropic_web_search]   # used when the primary provider fails
llm:
  triage:        {provider: anthropic, model: claude-opus-5-5, effort: low}
  extraction:    {provider: gemini,    model: <gemini-model-id>}
  qualification: {provider: anthropic, model: claude-opus-5-5, effort: high}
```

Run the same golden set (§13) on each combination before choosing one. Results from different providers are not interchangeable without that comparison.

---

## 4. Orchestration loop (reaching N accounts)

```
load approved ICP (verify hash) ──► init budgets
while qualified_count < target and budget remains:
    queries   = generate_queries(icp, coverage, already_used)   # batch of ~10
    for q in guard.filter(queries):
        results    = search(q)                                  # cached per query
        candidates = triage(results) - seen_domains
        for c in candidates (bounded concurrency):
            evidence = enrich(c)            # skip on timeout after retries
            qual     = qualify(evidence, icp)
            store(qual)
    resolve_entities()                       # FR-07
    coverage = stats by geography/commodity/model
export()                                     # also retried at the end
write shortfall report if qualified_count < target
```

- **Resumable:** every unit of work is keyed by `(run_id, stage, input_hash)`. `gtm run --resume <run_id>` skips completed units.
- **Concurrency:** `asyncio` with per-domain rate limits (1 req/s/domain) and a global Playwright browser pool (e.g. 4 contexts).
- **Stopping rule:** stop at `target` Tier A+B accounts. Tier C accounts are kept but don't count, unless config says otherwise.

---

## 5. Qualification and scoring

The LLM returns one record per criterion. It never returns a total.

```json
{ "criterion": "commodity_portfolio",
  "match": 0.5,              // one of 0, 0.5, 1, or null (= unknown)
  "rationale": "Trades refined metals; client trades metals and agri.",
  "evidence": [{"url": "...", "snippet": "..."}] }
```

Python then:

1. **Mandatory gate:** any mandatory criterion with `match == 0` → `Rejected`, with the reason. Any mandatory criterion that is `unknown` → `Needs_Verification` (not counted toward the target).
2. **Score:** `Σ wᵢ·mᵢ × 100`, with `unknown` counted as 0 (spec: unknown ≠ match). Also compute **coverage** = the share of weight that was known. Example: score 72 with coverage 60% means the account may be under-scored.
3. **Tier:** A ≥80, B 60–79, C <60 (thresholds from config).
4. **Evidence check:** each snippet must appear (after whitespace normalization) in the cached page text for its URL. Failing claims are downgraded to `unknown` and the score is recomputed. `Verification_Status` becomes `verified`, `partially_verified` or `unverified`.
5. **Hard rules in code:** a name containing "Trading" alone never satisfies `physical_commodity_trading`. A business model of `securities` or `crypto` only → exclusion.

Weights, thresholds and the match scale live in `config/run.yaml`. Changing them re-scores from the store with **no** new LLM or web calls (`gtm rescore <run_id>`).

---

## 6. Deduplication and entity resolution (FR-07)

| Layer | Method |
| --- | --- |
| Domain | `tldextract` registered domain, lower-cased, `www.` and country redirects followed (final URL after Playwright navigation). |
| Name | Normalize: strip legal suffixes (Pte Ltd, LLC, FZE, GmbH…), punctuation and case. Fuzzy match with `rapidfuzz` (token-set ≥ 92) within the same country. |
| Aliases | "formerly / trading as / a member of" phrases extracted during enrichment. |
| Group | `parent_company` field from enrichment. Subsidiaries are linked to the parent and kept separate only if they have their own domain *and* a distinct commercial activity or region. Otherwise they are merged under the parent. |

Merges keep the higher-scoring record and union its evidence. Merge decisions are stored as `dedup_links` for audit.

---

## 7. Google Sheets integration (FR-08)

- **One Google Sheet per run, Drive API only.** The exporter builds an .xlsx workbook with all tabs and uploads it to the Drive folder `GOOGLE_DRIVE_FOLDER_ID` in a single multipart call that converts it to a Google Sheet. The Sheets API is not needed, and the file is created complete or not at all.
- **Auth:** the user's OAuth token (`GOOGLE_OAUTH_TOKEN_FILE`, Drive scope). It is refreshed automatically and saved back to the same file.
- **Name:** `GTM Prospects - <client alias> - <run_id>`. The sheet's id and URL are saved in the run store. `gtm export <run>` does not upload a second copy unless `--force` is given.
- **Tabs:** `ICP_Profile`, `Raw_Prospects`, `Qualified_Prospects` (including `Needs verification` rows), `Rejected_Prospects`, `Run_Log`.
- **Local copies always:** CSV files and the .xlsx are written to `runs/<id>/export/` before the upload. A failed upload leaves them in place and can be retried with `gtm export <run>`.
- **Sales review** happens in the run's own sheet. Because each run is a separate file, a later run never overwrites sales edits.

---

## 8. Data model (Pydantic, abbreviated)

```
ClientProfile    public_attributes{industry, business_model, commodities[], regions[], size_band, cross_border}
                 confidential_attributes{...}   # never leaves the confidential zone
                 missing_fields[]
ICP              industry[], mandatory[], preferred[], exclusion[], unknown[], target_count, approval{by, at, hash}
SearchQuery      id, text, dimensions{commodity, geo, model, size}, round
Candidate        domain, name_guess, source_query_id, source_url, triage_label
PageSnapshot     url, final_url, fetched_at, robots_allowed, text_hash
Evidence         candidate_id, fields{name, hq, industry, business_model, commodities, markets,
                 size, revenue, cross_border, kyb_relevance, parent_company, aliases}
                 each field = {value | "unknown", snippet, url}
Qualification    criteria[{criterion, match, rationale, evidence[]}], score, coverage,
                 tier, status{qualified|rejected|needs_verification}, rejection_reason
Account          prospect_id, canonical candidate, merged_ids[], verification_status
```

Each `Account` maps 1:1 onto the `Qualified_Prospects` columns in spec §3.1.

---

## 9. Security and compliance

| Concern | Control |
| --- | --- |
| Confidential data in search | Zone separation (§2) plus QueryGuard denylist. The ICP builder only receives the public partition. Unit tests seed confidential terms and assert they are blocked. |
| KYB report sent to the LLM provider | Ingestion necessarily sends the report to the Claude API. Confirm with the data owner that this is approved, and check the organization's data-retention settings. Option: redact account numbers and IDs with regex *before* the LLM call. |
| Report at rest | `data/input/` and `runs/` are git-ignored. Optionally encrypt the run store at rest. Delete the raw report after profile approval if policy requires. |
| Credentials | `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, the search API key and the Google OAuth token file are loaded from environment variables or a secrets manager. They are never written to logs or the store. Only the keys for providers enabled in config are required. |
| Data sent to LLM providers | Discovery and enrichment calls carry only ICP fields and public web content, whatever the provider. Only the ingest and ICP stages see the KYB report, and they should stay on the one provider approved for client data. |
| Prompt injection from websites | Page text is wrapped in delimited `<untrusted_page>` blocks. The enrichment and qualification calls have **no tools**. Output must match the schema, and claims must pass the snippet check. |
| Website access | Respect `robots.txt` (`urllib.robotparser`), send an honest User-Agent, follow per-domain rate limits, and never log in, solve CAPTCHAs or bypass paywalls. Blocked sites are recorded as `skipped_access_restricted`. |
| Personal data | Collect only company-level facts. Strip named individuals' emails and phone numbers from the Contact page before storing. |
| Outreach | None. The system has no email or CRM write paths. |

---

## 10. Technology choices

| Concern | Choice | Why |
| --- | --- | --- |
| Language/runtime | Python 3.12, `asyncio`, `uv` | Spec requirement; async for crawling. |
| LLM | `anthropic` SDK and `google-genai` SDK behind the LLM Gateway. Default: `claude-opus-5-5` for every stage, with `effort` set per stage (`low` for result triage, `medium` for extraction and queries, `high` for qualification). Gemini is selectable per stage. | One model by default keeps prompt cache reuse simple. Switch a stage to another provider or a cheaper model only if the golden set shows equal quality. |
| Bulk LLM work | Batch APIs of either provider (optional, for qualification at 100+ scale) | Lower cost when latency doesn't matter. |
| Search | `DiscoveryProvider` interface: **Gemini Google Search grounding (default)**, with fallbacks to a search API (Brave / Tavily / SerpAPI) and Claude `web_search` (§3.3) | All of them are wrapped by QueryGuard before and after the call. |
| Crawling | `PageFetcher` interface: Playwright (Chromium, headless) by default, or Claude `web_fetch` / Gemini `url_context`; `trafilatura` for text extraction | Playwright handles JavaScript-heavy sites and keeps robots.txt and rate limits in our control. LLM fetchers need no browser. |
| Storage | SQLite + filesystem cache | Zero-ops, portable, enough for thousands of records. |
| Matching | `tldextract`, `rapidfuzz` | Domain and name normalization. |
| Sheets | `openpyxl` workbook + Drive API upload with conversion (OAuth user token); one Google Sheet per run | Only the Drive API is needed. Files are owned by the user, and each run is a self-contained deliverable for review. |
| Retry | `tenacity` (exponential backoff + jitter) for search, Sheets and page fetches; SDK built-in retries for the LLM | Spec §18.1. |
| CLI | `typer` | `gtm ingest / icp / approve / run / rescore / export / report`. |

---

## 11. Repository layout

```
gtm-agent/
├── pyproject.toml
├── config/
│   ├── run.yaml               # targets, budgets, weights, tiers, models, providers
│   └── clients/<client>.yaml  # per-client overrides (reuse methodology)
├── prompts/                   # versioned prompt templates
│   ├── profile_extraction.md
│   ├── icp_builder.md
│   ├── query_generator.md
│   ├── result_triage.md
│   ├── enrichment.md
│   └── qualification.md       # spec §3 system prompt
├── src/gtm/
│   ├── cli.py
│   ├── pipeline.py            # orchestration loop (§4)
│   ├── models.py              # Pydantic schemas (§8)
│   ├── ingest/  icp/  queries/  discovery/  enrich/  qualify/  dedup/  export/
│   ├── guard.py               # QueryGuard
│   ├── llm/{gateway,anthropic_client,gemini_client}.py
│   ├── search/{base,brave,tavily,anthropic_web_search,gemini_grounding}.py
│   ├── crawl/{base,playwright_fetcher,anthropic_web_fetch,gemini_url_context,robots,extract}.py
│   ├── store/{db,cache}.py
│   └── budget.py
├── tests/                     # unit + golden-set evals
├── data/input/                # git-ignored
└── runs/<run_id>/             # git-ignored: store.sqlite, pages/, export/, report.md
```

---

## 12. Error handling map (spec §18.1)

| Error | Where | Behavior |
| --- | --- | --- |
| PDF extraction failure / low text yield | `ingest` | Stop with a `MANUAL_REVIEW` status; OCR only if enabled in config. |
| Search API unavailable | `search` adapter | `tenacity` backoff (5 tries); then switch to the next provider in `fallback_order`; if all fail, mark the query `failed` and continue. |
| LLM web tool error | `search` / `crawl` adapter | These errors come back inside a successful response (e.g. `max_uses_exceeded`, fetch failed), so the adapter inspects the result blocks or grounding metadata and treats them like a provider failure. |
| Website timeout / 4xx / 5xx | `crawl` | Retry twice; then the candidate is `skipped_unreachable` (kept in `Raw_Prospects`). |
| robots.txt disallow | `crawl` | `skipped_access_restricted`; no retry. |
| LLM invalid JSON / schema | `llm.gateway` | Re-ask with the validation error (×2); then the unit fails and is logged. |
| LLM refusal | `llm.gateway` | Record `refused`, skip the unit, surface it in the run report. |
| Duplicate company | `discovery` / `dedup` | Skip at domain level; merge at entity level. |
| Google Sheet upload failure | `export` | CSV and .xlsx stay in `runs/<id>/export/`; retry with `gtm export <run>`. |
| Budget exhausted | `budget` | Graceful stop and a shortfall report: how many accounts, which dimensions fell short, suggested next queries. |

---

## 13. Evaluation and methodology reuse

The spec's key deliverable is a **validated, reusable methodology**. The architecture supports it in three ways:

- **Golden set:** 30–50 hand-labelled companies (true traders, brokers, producers, securities-only firms, shell "Trading" names). CI runs enrichment and qualification against the golden set and reports precision of `Rejected`, tier agreement and evidence-check pass rate. Any prompt or model change must hold these numbers.
- **Per-client config:** a new KYB client means a new report, a new ICP approval and an optional `config/clients/<client>.yaml`. No code changes.
- **Run report** (`runs/<id>/report.md`): queries used, yield per query, funnel counts (discovered → enriched → qualified → deduped), tier distribution, cost, and shortfall reasons. This is the artifact the analyst uses to refine the methodology.

---

## 14. Delivery phases

| Phase | Scope | Exit criterion |
| --- | --- | --- |
| **P0 — PoC (spec §6)** | Hand-written approved ICP JSON → 10 queries → Gemini Google Search → Playwright → qualify 10 → Sheets. Includes the store, guard, evidence check and scoring. | 10 rows in Sheets, each with verifiable evidence. |
| **P1 — Front end of the pipeline** | `ingest` + `icp` + the `approve` gate. | The analyst approves an LLM-drafted ICP from a real KYB report. |
| **P2 — Scale to 100** | Coverage-feedback loop, entity dedup, budget manager, resume, outbox. | 100 qualified accounts, or a shortfall report, inside budget. |
| **P3 — Hardening** | Golden-set evals in CI, batch API, rescore, per-client configs. | A second KYB client runs with config-only changes. |
