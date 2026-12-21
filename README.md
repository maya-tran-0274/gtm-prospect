# GTM Prospecting Agent — P0 PoC

This is the first pipeline from [spec.md](spec.md) §6. The design is in [ARCHITECTURE.md](ARCHITECTURE.md).

```
approved ICP → 10 search queries (Claude) → QueryGuard → Gemini Google Search grounding
→ triage (Claude) → Playwright crawl → enrichment (Claude) → evidence check
→ qualification (Claude) + Python scoring → CSV + Google Sheets
```

## Setup

```bash
uv sync
uv run playwright install chromium
cp config/.env.example config/.env        # then fill in the keys below
cp config/confidential_terms.example.txt config/confidential_terms.txt
```

| Variable | Needed for |
| --- | --- |
| `ANTHROPIC_API_KEY` | Query generation, triage, enrichment, qualification. Alternatively, run `ant auth login` instead of setting a key. |
| `GEMINI_API_KEY` | Discovery with Google Search grounding |
| `GOOGLE_OAUTH_TOKEN_FILE`, `GOOGLE_DRIVE_FOLDER_ID` | Google Sheet export (optional; CSV and .xlsx are always written). Each run uploads a new Google Sheet to that Drive folder. The token is an OAuth authorized-user JSON with the Drive scope; the Sheets API is not needed. |

Each stage's provider and model is set in [config/run.yaml](config/run.yaml).

## Run

```bash
cp config/icp.example.json data/input/icp.json     # edit to match the client
uv run gtm approve data/input/icp.json --by "<reviewer>"
uv run gtm run --icp data/input/icp.json
uv run gtm export runs/<run_id>                   # retry a failed upload (--force to upload another copy)
uv run gtm run --icp data/input/icp.json --resume runs/<run_id>
```

Each run writes the following to `runs/<run_id>/`:

- `store.sqlite`: queries, search results, candidates, prospects and events;
- `pages/`: the cached page text used for evidence checks;
- `export/*.csv`;
- `report.md`.

## Guarantees enforced in code

- **Approved ICP only.** Discovery refuses an ICP that hasn't been approved, or that was edited after approval.
- **No confidential terms in searches.** Search queries are checked against `config/confidential_terms.txt`, both before they are sent and against the queries Gemini actually ran.
- **Quotes are checked.** Every claim needs a verbatim quote that is found in the cached page text. Claims without one become `unknown`, and unknown counts as 0 in the score (spec FR-06).
- **Mandatory criteria and exclusions.** A mandatory criterion that is proven to fail, or an exclusion that is proven to apply, means `Rejected`. A mandatory criterion that can't be verified means `Needs verification`. A company name such as "… Trading" is never accepted as evidence.
- **Polite crawling.** The crawler respects robots.txt, uses an honest User-Agent and waits between requests to each domain. Email addresses and phone numbers are removed before page text is stored.
- **One Google Sheet per run.** Each run uploads its own Google Sheet to the Drive folder in a single Drive call. Re-exporting a run does not create a duplicate unless `--force` is given.

## Tests

```bash
uv run pytest
```

The tests run offline and cover:

- the guard, the ICP approval gate and domain normalization;
- page selection, evidence checking, the scoring formula and tiers, and the rejection rules;
- one company assessed end to end with a fake LLM, including a retry after invalid JSON.
