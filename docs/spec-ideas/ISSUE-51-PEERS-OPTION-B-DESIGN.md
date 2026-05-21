# Issue #51: 06_peers Option B Design — Real Peer Financial Data

**Branch:** `rahul/issue51-peers-option-b`  
**GitHub Issue:** https://github.com/rahul18cracker/common-investor/issues/51  
**Status:** Ready for Implementation

---

## Problem Statement

`06_peers` has a 0% pass rate across all 25 pilot tickers. Root cause is a structural
mismatch: the LLM evaluator demands verified peer financial data (ROIC, margin, management
scores), but the builder only has world knowledge — no peer quantitative data is available
in the agent-bundle. Every output is correctly penalised by the evaluator's `evidence_quality`
criterion regardless of how well-structured the output is.

Option A (lower the evaluator bar) was rejected: it permanently weakens the rigor of peer
analysis, letting unverifiable peer claims through without any grounding. Option B (pull
real peer financials) fixes the structural mismatch and makes `06_peers` the most
grounded sprint in the harness.

---

## The Deeper Problem: "Best in a Bad Neighbourhood"

Beyond fixing pass rate, there is a harder analytical problem. If a company is the best
performer in a structurally mediocre industry, naive within-industry peer comparison makes
it look exceptional. Example: SBUX vs. MCD, YUM, QSR. SBUX wins on every metric. But
the correct question is whether SBUX is a genuinely excellent business in absolute terms,
or just the best house on a mediocre street.

This is the survivorship bias problem: LLM-generated peer candidates are almost always
currently-successful public companies. Failed or exited competitors are invisible. The
peer group is systematically biased upward, compressing the quality distribution.

Fixing this requires two things:
1. Real peer financial data (Step 1 core)
2. An explicit quality tier structure in `03_industry` peer candidates + an `absolute_positioning`
   signal in `06_peers` that feeds a deterministic discount in `08_thesis` (Step 2)

---

## Chosen Approach: Two-Step with No Cutting Corners

**Decision:** Two-step sequencing. The full one-shot outcome (tiers + absolute_positioning
+ thesis discount) is the end goal — nothing is permanently deferred. The split exists only
to validate Step 1 in production before committing to the breaking `03_industry` schema
change in Step 2.

- **Step 1 (Waves 1–3):** Real peer data in 06_peers. Fixes 0% pass rate. No schema
  changes to 03_industry. Expected outcome: 06_peers pass rate 60%+.
- **Step 2 (Wave 4):** Quality tiers, `absolute_positioning`, thesis discount. Closes
  the "best in bad neighbourhood" problem permanently. Breaking schema change to
  `03_industry.peer_candidates` only after Step 1 is verified in production.

---

## Decisions (All Closed)

| # | Question | Decision | Rationale |
|---|----------|----------|-----------|
| 1 | One-Shot vs. Two-Step? | **Two-step, full outcome** | Validate Step 1 pass rates before committing to breaking 03_industry schema change. Both steps ship; no corners cut. |
| 2 | 404 on ticker resolution? | **Fail loudly** | Corpus is pre-seeded and controlled. A 404 means a company is missing from the Excel sheet, not a resolution failure. Emit structured error listing missing tickers. No EDGAR fallback in primary path. |
| 3 | Pre-warm scope? | **Auto-ingest** | `harness pre-warm --ticker AAPL` resolves peer tickers AND calls `POST /company/{ticker}/ingest` for each uningested peer. 6–8 min is acceptable for a deliberate analysis setup step. |
| 4 | Peer bundle scope? | **Trimmed** | Full bundle (~50KB × 5 = 250KB) wastes context budget and buries numbers. Trimmed bundle (~12KB × 5 = 60KB) includes exactly what the evaluator checks. Schema defined below. |
| 5 | Minimum peer coverage? | **All 5 required; abort + auto-trigger if missing** | Partial peer comparison (e.g. 2 real + 3 LLM-hallucinated) is worse than a clean failure — it passes the sprint with fake rigour. If <5 peers have real bundle data, abort, emit structured error with missing ticker list, orchestrator auto-triggers ingest for missing peers, then re-queues 06_peers. |

---

## Peer Bundle Trim Schema

The trimmed peer bundle passed into the `06_peers` builder context contains exactly these
fields per peer. Everything else (timeseries rows, four_ms, valuation, full coverage series)
is excluded.

```json
{
  "ticker": "MCD",
  "company_info": {
    "name": "McDonald's Corporation",
    "industry_category": "quick_service_restaurant",
    "sic_code": "5812"
  },
  "metrics": {
    "roic_avg": 18.4,
    "roic_persistence_0_to_5": 4,
    "rev_cagr_5y": 3.1,
    "eps_cagr_5y": 8.2,
    "gross_margin_latest": 56.3,
    "operating_margin_latest": 44.1,
    "fcf_margin_latest": 22.7,
    "debt_equity_latest": 3.8
  },
  "quality_scores": {
    "gross_margin_trend": "stable",
    "roic_persistence": 4
  },
  "industry": {
    "verdict": "neutral",
    "sic_description": "Eating Places"
  }
}
```

**Rationale:** These 8 metrics are exactly what the `06_peers` evaluator checks under
`evidence_quality` and what the grounding checks verify (ROIC, margins, management proxy
via FCF margin, leverage via D/E). The trim is stable — adding new evaluator criteria
requires a deliberate trim schema update, not silent context bloat.

---

## Sub-Problems Reference

### Peer Ticker Resolution

`03_industry` outputs peer names as strings: `["McDonald's", "Yum Brands", "Restaurant Brands"]`.
The agent-bundle endpoint requires tickers: `MCD`, `YUM`, `QSR`.

**Chosen mechanism:** LLM-assisted resolution (haiku). One API call (~$0.0002), works for
the S&P 500 / well-known public company universe. Input: list of company names. Output:
`{name: ticker}` dict. Resolution source recorded in sprint trace for auditability.

**Failure handling (controlled corpus):** If a resolved ticker returns 404 from the
agent-bundle endpoint, the corpus is missing that company. Emit a structured error:
```
PeerDataUnavailable: ticker MCD not found in database.
Add MCD to the ingestion corpus and run: harness pre-warm --ticker SBUX
```
Do not silently skip. Do not fall back to EDGAR in the primary path. Abort the sprint.

### Peer Data Availability

**Decision:** Pre-warm auto-ingest + hard minimum of 5 ingested peers.

The `peer_prewarm` trigger mode in the batch ingestion pipeline (see
`BATCH-INGESTION-PIPELINE-DESIGN.md`) handles the ingestion. The harness pre-warm CLI
command calls it. A 404 during a harness run is a corpus gap, not a graceful-degradation
scenario.

### Peer Count and Tier Distribution

**Count:** 5 peers per company.
- 2 industry leaders (best-in-class margins, ROIC, pricing power)
- 2 average peers (mid-tier, viable but not exceptional)
- 1 laggard (margin pressure, high debt, cyclical exposure, still publicly listed)

The laggard requirement directly breaks survivorship bias. An LLM left free will never
pick a structurally challenged peer. Explicit tier requirements force the comparison.

**Tier classification source:**
- Step 1: user-curated Excel sheet (2 leader / 2 average / 1 laggard columns per subject)
- Step 2: DB-ranking — query same-SIC companies in own DB; rank by composite score
  (ROIC persistence + gross_margin_latest + rev_cagr_5y); assign tiers deterministically

---

## Concrete File Changes

### Step 1 (Waves 1–3) — All Required

| File | Change | Risk |
|------|--------|------|
| `Makefile` | Add `db-backup` target: pg_dump to `~/.common-investor/backups/ci_db_$(date).sql.gz` | Low |
| `harness/ticker_resolver.py` | **New.** Haiku call: company names → ticker dict. Records resolution source (`llm_world_knowledge`). Raises `TickerResolutionError` on 404. | Low — isolated |
| `harness/data_fetcher.py` | Add `fetch_peer_bundles(peer_names) -> dict[str, TrimmedBundle | None]`. Calls ticker_resolver then fetch_agent_bundle per ticker. Returns trimmed bundle per peer. Raises `PeerDataUnavailable` if any ticker 404s. | Low — additive |
| `harness/orchestrator.py` | Before running 06_peers: call `fetch_peer_bundles` on `prior_outputs["03_industry"]["peer_candidates"]`. If `PeerDataUnavailable` raised: emit structured abort, auto-trigger `POST /company/{ticker}/ingest` for missing tickers, re-queue sprint. Pass `peer_bundles` into `run_sprint`. | Medium — logic change |
| `harness/builder.py` | Include `peer_bundles` in `build_static_prefix()` under `<peer_financial_data>` XML tag when non-empty. Each peer rendered as labelled JSON block. | Low — additive |
| `harness/contracts/06_peers.json` | Update `framework_focus` to instruct builder to use peer bundle data. Add per-peer grounding checks against trimmed bundle data (ROIC ±1, margins ±2). Update `evidence_quality` LLM criterion to require bundle-grounded values. | Low |
| `harness/grounding.py` | Add `_check_peer_bundle_score()` dispatch handler. Verifies each peer's score against its trimmed bundle within tolerance. Only fires for peers where bundle is present. | Low — additive |
| `harness/tests/test_ticker_resolver.py` | **New.** Unit tests: known companies resolve correctly, unknown returns error, resolution source recorded. | Low |
| `harness/tests/test_data_fetcher.py` | Extend existing. Tests: peer bundle fetch happy path, 404 raises PeerDataUnavailable, trimmed schema matches spec. | Low |
| `harness/tests/test_grounding.py` | Extend existing. Tests: peer bundle score check passes within tolerance, fails outside tolerance, skips when no bundle. | Low |

### Step 2 (Wave 4) — After Step 1 Verified in Production

| File | Change | Risk |
|------|--------|------|
| `harness/contracts/03_industry.json` | `peer_candidates` type changes `array[string]` → `array[object]` with `name`, `tier`, `rationale`. `framework_focus` updated. New grounding check: ≥1 leader, ≥2 average, ≥1 laggard. | **High — breaking schema change** |
| `harness/contracts/06_peers.json` | Add `absolute_positioning` required field (`above_leader` / `at_leader` / `between_leader_and_average` / `below_average`). Add grounding check: `absolute_positioning` consistent with subject scores vs. leader-tier peer bundle data. | Medium |
| `harness/contracts/08_thesis.json` | Add cross-signal rule in `framework_focus`: when `absolute_positioning` ≤ `between_leader_and_average` AND `03_industry.verdict` ≤ `neutral`, cap `industry_structure` quality_score component at 6/10 and document in `quality_score_breakdown`. Apply 5–10 point total reduction. | Medium |
| `harness/grounding.py` | Handler for `absolute_positioning_consistency`. Handler for `03_industry` tier count validation. | Low — additive |
| `harness/db_tier_classifier.py` | **New.** Query DB for same-SIC companies. Rank by composite (ROIC persistence × 0.4 + gross_margin × 0.35 + rev_cagr_5y × 0.25). Assign leader (top 20%) / average (mid 60%) / laggard (bottom 20%). Fallback to LLM classification if <3 ingested same-SIC peers. | Medium |
| `harness/tests/` | Update `03_industry` tests for new schema. Add `06_peers` tests for `absolute_positioning`. Add `08_thesis` tests for discount rule. Add `db_tier_classifier` tests. | Medium |

---

## Decision Log

| Date | Decision | Rationale |
|------|----------|-----------|
| 2026-05-20 | Option A rejected | Permanently weakens evaluator rigor |
| 2026-05-20 | Option B selected | Reuses existing infrastructure, fixes structural mismatch |
| 2026-05-20 | Two-step with full outcome | Validate Step 1 before breaking 03_industry schema; full one-shot end state unchanged |
| 2026-05-20 | Peer count: 5 (2 leader / 2 average / 1 laggard) | Balances tier coverage with ingestion overhead; breaks survivorship bias |
| 2026-05-20 | LLM ticker resolution (haiku) | Zero new HTTP deps, adequate for S&P 500 universe |
| 2026-05-20 | Tavily deferred | LLM world knowledge sufficient for well-known companies; tracked in GitHub issue #53 |
| 2026-05-20 | Trimmed peer bundle | ~12KB×5=60KB vs ~50KB×5=250KB; evaluator only needs 8 metrics + company_info + industry |
| 2026-05-20 | Hard minimum 5 peers; abort + auto-trigger | Partial comparison worse than clean failure; corpus is controlled and pre-seeded |
| 2026-05-20 | Pre-warm auto-ingest | `harness pre-warm` resolves AND ingests; 6–8 min acceptable for deliberate setup |
| 2026-05-20 | 404 = corpus gap, fail loudly | Controlled corpus: 404 means company missing from Excel sheet, not resolution ambiguity |
| 2026-05-20 | DB-persisted job state | Queryable, resumable, no artifact storage overhead |
| 2026-05-20 | pg_dump backup (`make db-backup`) | Immediate; S3 automation deferred to issue #54 |
| 2026-05-20 | User owns corpus curation | Excel sheet ~90 companies, 15 categories, 2/2/1 tier distribution per subject |

---

## Sub-task Decomposition

| Sub-task | Estimate | Dependencies | Wave |
|----------|----------|--------------|------|
| `make db-backup` Makefile target | 0.5 day | None | 1A |
| ST-1: SEC Item 1 competitor name extractor | 1 day | None | 1A |
| ST-2: LLM ticker resolver | 1 day | None | 1A |
| ST-3: Batch ingestion pipeline | 3–4 days | User Excel sheet for corpus run; impl can start now | 1B |
| ST-4: Peer bundle fetching + orchestrator wiring | 2 days | ST-1, ST-2 | 2 |
| ST-5: DB-ranking tier classifier | 1 day | ST-3 corpus ingested | 3 |
| ST-6: 06_peers contract + grounding updates | 1 day | ST-4, ST-5 | 3 |
| ST-7: 03_industry schema + absolute_positioning + thesis discount | 3 days | ST-6 verified in prod | 4 |

**Critical path:** ST-3 corpus ingestion (human) → ST-5 → ST-6 → ST-7  
**Parallel path:** ST-1 + ST-2 → ST-4 → ST-6

---

## Implementation Handoff Guide

This section is written for a new Claude Code session picking up implementation. Each wave
maps to one git worktree and one Claude session. The 3-agent pattern (implementor →
critique → verifier) is **mandatory** for every worktree before merging.

### 3-Agent Pattern (Required for Every Worktree)

After each worktree's implementation is complete:

1. **Critique sub-agent** — launch a separate Agent with:
   - This design doc (`ISSUE-51-PEERS-OPTION-B-DESIGN.md`)
   - The batch pipeline design doc if relevant (`BATCH-INGESTION-PIPELINE-DESIGN.md`)
   - The actual implementation files
   - Prompt: *"You are a senior engineer reviewing this implementation against its spec. Check for: (1) spec drift — does the code match the design exactly? (2) missing edge cases — what inputs break this? (3) test coverage gaps — what paths have no test? (4) contract correctness — do JSON contracts match the schema definitions? Return structured findings with severity (blocker / warning / suggestion)."*

2. **Verifier sub-agent** — launch a separate Agent with:
   - The test files for this worktree
   - Prompt: *"Run the test suite for [specific test files listed below]. Report pass/fail per test. Verify acceptance criteria below are met. If any criterion fails, list the exact failing assertion and suggest the minimal fix."*

3. **Resolve all blockers** before merging the worktree branch to `rahul/issue51-peers-option-b`.

---

### Wave 1A — `make db-backup` + ST-1 (Item 1 Extractor) + ST-2 (Ticker Resolver)

**Setup:**
```bash
git worktree add ../common-investor-wave1a rahul/wave1a-ticker-resolver
cd ../common-investor-wave1a
```

**Context files to read before starting:**
- `backend/app/nlp/fourm/sec_item1.py` — existing Item 1 extractor; competitor names come from the `Competition` or `Competitive` subsection of Item 1 text
- `backend/app/nlp/research_agent/harness/data_fetcher.py` — existing fetch_agent_bundle; ticker_resolver will be called from here
- `backend/app/nlp/research_agent/harness/orchestrator.py` — where peer_bundles will eventually be injected (Wave 2)
- `docs/spec-ideas/ISSUE-51-PEERS-OPTION-B-DESIGN.md` — this doc

**Implementation tasks (in order):**

1. **`make db-backup` target** — add to `backend/Makefile`:
   ```makefile
   db-backup:
       mkdir -p ~/.common-investor/backups
       docker compose exec -T postgres pg_dump -U ci ci_db | gzip > \
           ~/.common-investor/backups/ci_db_$(shell date +%Y%m%d_%H%M%S).sql.gz
       @echo "Backup written to ~/.common-investor/backups/"
   ```

2. **ST-1: SEC Item 1 competitor extractor** — new function
   `extract_competitor_names(item1_text: str) -> list[str]` in
   `backend/app/nlp/fourm/sec_item1.py`.
   - Look for subsection headers: `Competition`, `Competitive Landscape`,
     `Competitive Environment`, `Our Competitors`
   - Extract company names from that subsection (up to the next section header)
   - Return list of raw names (e.g. `["McDonald's", "Yum Brands", "Restaurant Brands International"]`)
   - Returns empty list if no competition section found (not an error)

3. **ST-2: LLM ticker resolver** — new file
   `backend/app/nlp/research_agent/harness/ticker_resolver.py`:
   - `resolve_tickers(company_names: list[str]) -> dict[str, str]`
   - Single haiku call with prompt: *"Return the primary NYSE/NASDAQ ticker symbol for each company. Output JSON only: {\"Company Name\": \"TICKER\"}. If a company is not publicly listed on NYSE/NASDAQ, omit it."*
   - Records `resolution_source: "llm_world_knowledge"` in returned metadata
   - Does NOT catch 404s — that is the caller's responsibility (data_fetcher)
   - Unit: `backend/app/nlp/research_agent/harness/tests/test_ticker_resolver.py`
     - Test: known S&P 500 companies resolve correctly (mock haiku response)
     - Test: non-public company omitted from result
     - Test: resolution_source recorded

**Acceptance criteria:**
- `make db-backup` creates a `.sql.gz` file in `~/.common-investor/backups/`
- `extract_competitor_names` returns a non-empty list for a sample Item 1 text containing "Competition" subsection; returns `[]` for text with no such section
- `resolve_tickers` returns correct ticker dict when haiku response is mocked; records resolution_source
- All new tests pass: `pytest harness/tests/test_ticker_resolver.py -v`
- No regressions: `pytest harness/tests/ -v` still green

**Critique sub-agent prompt addition:** *"Pay special attention to: does ticker_resolver correctly handle the case where haiku returns an unknown ticker for an obscure company name? Does it avoid calling the agent-bundle endpoint (that is the data_fetcher's job, not the resolver's)?"*

**Verifier sub-agent files:** `harness/tests/test_ticker_resolver.py`, `harness/tests/test_nlp_fourm_comprehensive.py` (run to check no regressions on Item 1 extraction)

**Merge target:** `rahul/issue51-peers-option-b`

---

### Wave 1B — ST-3: Batch Ingestion Pipeline

**Setup:**
```bash
git worktree add ../common-investor-wave1b rahul/wave1b-batch-pipeline
cd ../common-investor-wave1b
```

**Context files to read before starting:**
- `docs/spec-ideas/BATCH-INGESTION-PIPELINE-DESIGN.md` — **primary spec for this wave; read fully before writing a single line**
- `backend/app/workers/tasks.py` — existing Celery tasks; new ingestion tasks go here
- `backend/app/api/v1/routes.py` — existing API routes; 9 new ingestion endpoints go here
- `backend/alembic/versions/` — existing migrations; new migration goes here
- `backend/app/db/models.py` — existing SQLAlchemy models; new tables go here
- `backend/app/db/session.py` — `execute(sql, **params)` pattern used throughout; use this, not ORM queries

**Implementation tasks (in order):**

1. **Alembic migration** — new file `alembic/versions/0004_batch_ingestion_tables.py`:
   - Table `ingestion_job`: UUID PK, trigger_mode (mass_ingest/quarterly_refresh/peer_prewarm), status (pending/running/completed/failed/partial), total_tickers, completed_count, failed_count, llm_cost_usd, sec_calls_made, created_at, updated_at, parent_job_id (FK self-ref)
   - Table `ingestion_job_item`: UUID PK, job_id FK, ticker, status (pending/running/completed/failed/skipped), sec_calls_made, retry_count, error_message, error_code, failure_step, started_at, completed_at
   - Column addition: `company.last_ingested_at TIMESTAMP WITH TIME ZONE`

2. **SQLAlchemy models** — add `IngestionJob` and `IngestionJobItem` models to `app/db/models.py`

3. **Celery tasks** — add to `app/workers/tasks.py`:
   - `run_mass_ingest(tickers: list[str], job_id: str)` — ingest all tickers from user corpus
   - `run_quarterly_refresh(job_id: str)` — re-ingest all companies where `last_ingested_at < NOW() - INTERVAL '90 days'`
   - `run_peer_prewarm(subject_ticker: str, peer_tickers: list[str], job_id: str)` — ingest each uningested peer; calls existing `POST /company/{ticker}/ingest` logic
   - EDGAR rate limiting: 100ms sleep between SEC API calls within a task
   - Each task: update job_item status to `running` before call, `completed`/`failed` after; update parent job counts atomically

4. **9 new API endpoints** in `app/api/v1/routes.py`:
   ```
   POST   /api/v1/ingestion/jobs                     — create job (trigger_mode + ticker list)
   GET    /api/v1/ingestion/jobs                     — list all jobs (paginated)
   GET    /api/v1/ingestion/jobs/{job_id}            — job status + counts
   GET    /api/v1/ingestion/jobs/{job_id}/items      — per-ticker status for a job
   POST   /api/v1/ingestion/jobs/{job_id}/cancel     — cancel pending job
   POST   /api/v1/ingestion/jobs/{job_id}/retry      — re-queue failed items only
   GET    /api/v1/ingestion/jobs/{job_id}/cost       — LLM cost + SEC call totals
   GET    /api/v1/ingestion/corpus                   — list all ingested tickers + last_ingested_at
   POST   /api/v1/ingestion/prewarm                  — convenience: resolve peers + trigger prewarm job for subject_ticker
   ```

5. **Tests** — `backend/tests/test_batch_ingestion.py` (new):
   - Job creation sets status=pending and correct trigger_mode
   - Mass ingest: all tickers create job_items; completed items update parent counts
   - Quarterly refresh: only stale companies included
   - Peer prewarm: calls ingest only for uningested peers; skips already-ingested
   - Retry: only re-queues failed items, not completed ones
   - EDGAR rate limiting: verify 100ms gap enforced between calls
   - Job cancel: pending items → skipped; running items → allowed to complete

**Acceptance criteria:**
- `alembic upgrade head` creates new tables without error
- All 9 endpoints return correct status codes in integration tests
- Quarterly refresh only selects companies with `last_ingested_at < NOW() - 90 days`
- Peer prewarm skips already-ingested tickers (idempotent)
- No regressions: `pytest tests/ -v` still green

**Critique sub-agent prompt addition:** *"Check the migration carefully: does it handle the self-referential FK on ingestion_job.parent_job_id correctly for SQLite test environments? Does the retry endpoint correctly filter to failed items only — not pending or completed? Does rate limiting apply per-task, not per-job (each task sleeps between its own SEC calls)?"*

**Verifier sub-agent files:** `tests/test_batch_ingestion.py`, `alembic/versions/0004_batch_ingestion_tables.py`

**Merge target:** `rahul/issue51-peers-option-b`

---

### Wave 2 — ST-4: Peer Bundle Fetching + Orchestrator Wiring

**Prerequisite:** Wave 1A merged. `ticker_resolver.py` and `extract_competitor_names` must exist.

**Setup:**
```bash
# Create from the updated issue51 branch (which has Wave 1A merged)
git worktree add ../common-investor-wave2 rahul/wave2-peer-bundle-fetching
cd ../common-investor-wave2
```

**Context files to read before starting:**
- `harness/ticker_resolver.py` — from Wave 1A
- `harness/data_fetcher.py` — existing `fetch_agent_bundle`; add `fetch_peer_bundles` here
- `harness/orchestrator.py` — where peer_bundles injection goes
- `harness/builder.py` — `build_static_prefix()` where peer data enters context
- `harness/contracts/06_peers.json` — contract being upgraded
- `docs/spec-ideas/ISSUE-51-PEERS-OPTION-B-DESIGN.md` — trim schema definition above

**Implementation tasks (in order):**

1. **`fetch_peer_bundles` in `data_fetcher.py`:**
   ```python
   def fetch_peer_bundles(peer_names: list[str]) -> dict[str, TrimmedBundle]:
   ```
   - Calls `resolve_tickers(peer_names)` to get name→ticker dict
   - For each ticker: calls `fetch_agent_bundle(ticker)`
   - On 404: raises `PeerDataUnavailable(ticker=ticker, message="...")`
   - Trims each bundle to the schema defined in this doc (8 metrics + company_info + industry)
   - Returns `{peer_name: trimmed_bundle}` dict

2. **Orchestrator wiring in `orchestrator.py`:**
   - Before running sprint `06_peers`: read `prior_outputs["03_industry"]["peer_candidates"]`
   - Call `fetch_peer_bundles(peer_candidates)`
   - If `PeerDataUnavailable` raised:
     - Log structured error: `{"missing_tickers": [...], "action": "auto_trigger_ingest"}`
     - Call `POST /api/v1/ingestion/prewarm` for subject ticker (triggers peer ingestion)
     - Raise `SprintAborted(sprint="06_peers", reason="peer_data_unavailable", missing=missing_tickers)`
     - Orchestrator catches `SprintAborted` and records it in the run output with clear message
   - Pass `peer_bundles` into `run_sprint("06_peers", ..., peer_bundles=peer_bundles)`
   - `run_sprint` signature: add `peer_bundles: dict | None = None` (backward compatible)

3. **Builder update in `builder.py`:**
   - In `build_static_prefix()`: when `peer_bundles` is non-empty, append XML block:
     ```xml
     <peer_financial_data>
     For each peer, trimmed bundle rendered as:
     <peer ticker="MCD" name="McDonald's Corporation">
     {json of trimmed bundle}
     </peer>
     </peer_financial_data>
     ```

4. **06_peers.json contract update:**
   - `framework_focus`: add instruction *"Use the peer financial data in <peer_financial_data> tags. For each peer's ROIC, margin, and growth scores, you MUST reference the actual values from the peer bundle, not world knowledge."*
   - `evidence_quality` LLM criterion: update to *"PASS if peer scores reference specific numeric values that match the peer_financial_data bundles within ±2 points. FAIL if peer scores are asserted without reference to the provided bundle data."*
   - Add grounding checks per peer: `peer_bundle_roic_check`, `peer_bundle_margin_check`

5. **`grounding.py` — `_check_peer_bundle_score` handler:**
   - Dispatch on check ids `peer_bundle_roic_check`, `peer_bundle_margin_check`
   - Extract relevant peer from `peer_bundles` context
   - Compare builder's claimed score against bundle value within ±1 (ROIC) and ±2 (margins)
   - Skip silently if no bundle for that peer

6. **Tests:**
   - `test_data_fetcher.py`: fetch_peer_bundles happy path, 404 raises PeerDataUnavailable, trimmed schema matches spec, resolution_source recorded
   - `test_orchestrator_peer_wiring.py` (new): 06_peers gets peer_bundles injected, SprintAborted raised on missing data, auto-trigger called
   - `test_grounding.py`: extend with peer bundle score check within/outside tolerance

**Acceptance criteria:**
- `fetch_peer_bundles` returns trimmed bundles matching the schema exactly (spot-check all 10 fields)
- Orchestrator injects peer_bundles into run_sprint for 06_peers only (other sprints unaffected)
- SprintAborted raised and auto-trigger called when any peer 404s
- Grounding check fires for peers with bundle data; silent skip for peers without
- No regressions across full test suite

**Critique sub-agent prompt addition:** *"Verify the orchestrator backward compatibility: does run_sprint for all other sprints (01–05, 07, 08) still work with peer_bundles=None? Does the trim function discard all non-listed fields — not just rename them? Does the XML tag structure in build_static_prefix close correctly?"*

**Merge target:** `rahul/issue51-peers-option-b`

---

### Human Gate — Corpus Ingestion

After Wave 2 is merged, the implementor pauses for human action:

1. User provides Excel sheet (~90 companies, 15 categories, 2 leader / 2 average / 1 laggard per category)
2. Run `make db-backup` before ingesting
3. POST to `POST /api/v1/ingestion/jobs` with `trigger_mode: "mass_ingest"` and full ticker list
4. Monitor via `GET /api/v1/ingestion/jobs/{job_id}` until `status: "completed"`
5. Verify coverage: `GET /api/v1/ingestion/corpus` shows all expected tickers with `last_ingested_at`

Wave 3 cannot start until corpus is ingested and verified.

---

### Wave 3 — ST-5 (DB Tier Classifier) + ST-6 (06_peers Contract Final)

**Prerequisite:** Wave 2 merged + corpus ingested.

**Setup:**
```bash
git worktree add ../common-investor-wave3 rahul/wave3-tier-classification
cd ../common-investor-wave3
```

**Context files to read before starting:**
- `harness/data_fetcher.py` — from Wave 2
- `harness/contracts/06_peers.json` — from Wave 2
- `harness/grounding.py` — from Wave 2
- `backend/app/db/session.py` — `execute(sql, **params)` pattern
- `backend/app/core/industry.py` — SIC-to-category mapping; db_tier_classifier queries by SIC

**Implementation tasks (in order):**

1. **ST-5: `db_tier_classifier.py`** — new file at `harness/db_tier_classifier.py`:
   ```python
   def classify_peers(subject_ticker: str, candidate_tickers: list[str]) -> dict[str, Tier]:
   ```
   - Query DB: for each candidate ticker, fetch `roic_persistence_0_to_5`, `gross_margin_latest`, `rev_cagr_5y`
   - Composite score = `roic_persistence × 0.4 + gross_margin × 0.35 + rev_cagr_5y × 0.25`
   - Rank candidates: top 2 → `leader`, middle 2 → `average`, bottom 1 → `laggard`
   - Fallback: if DB has <3 companies with data, use LLM classification with haiku
     (prompt: *"Classify these companies as leader/average/laggard in their industry based on publicly known financial performance: ..."*)
   - Return `{ticker: "leader"|"average"|"laggard"}` dict

2. **ST-6: 06_peers contract grounding finalization:**
   - Add grounding check `peer_tier_distribution_check`: verify output contains ≥1 leader comparison, ≥1 laggard comparison
   - Add grounding check `absolute_positioning_present`: verify `absolute_positioning` field exists in output (Step 1 pre-wires the field; Step 2 makes it deterministic — but capturing it now avoids a contract change in Wave 4)
   - Update `framework_focus` with tier context: *"The peer_financial_data bundles include tier classifications (leader/average/laggard). Use these tiers explicitly in your comparative analysis."*

3. **Pass tier data from orchestrator into peer_bundles:**
   - Orchestrator calls `classify_peers` after resolving tickers
   - Adds `tier` field to each trimmed bundle before passing to builder
   - Builder renders tier in the `<peer>` XML tag: `<peer ticker="MCD" tier="leader">`

4. **Tests — `test_db_tier_classifier.py`** (new):
   - Happy path: 5 peers ranked correctly by composite score
   - Tie-breaking: deterministic (sort by ticker alphabetically as tiebreaker)
   - LLM fallback triggered when <3 DB entries
   - Composite score uses correct weights (0.4 / 0.35 / 0.25)

**Acceptance criteria:**
- `classify_peers` returns correct tier dict for a seeded test dataset
- LLM fallback fires when DB has <3 same-SIC companies with data
- 06_peers grounding checks for tier distribution fire correctly
- Full harness run on 3 test tickers with seeded corpus: 06_peers pass rate > 60%

**Critique sub-agent prompt addition:** *"Verify the tier assignment is deterministic (same input always produces same output). Check that the LLM fallback result is also persisted/logged so it's auditable. Verify the composite formula uses exact weights from the spec — not approximate."*

**Verifier sub-agent:** Run `pytest harness/tests/ -v` and report pass/fail on all test_db_tier_classifier and test_grounding cases.

**Merge target:** `rahul/issue51-peers-option-b`

---

### Wave 4 — ST-7: One-Shot Completion (03_industry Schema + absolute_positioning + Thesis Discount)

**Prerequisite:** Wave 3 merged AND Step 1 verified in production (06_peers pass rate confirmed ≥60% on live harness run).

**Setup:**
```bash
git worktree add ../common-investor-wave4 rahul/wave4-oneshot-completion
cd ../common-investor-wave4
```

**Context files to read before starting:**
- `harness/contracts/03_industry.json` — **schema change here is breaking; read fully**
- `harness/contracts/06_peers.json` — adding absolute_positioning as required
- `harness/contracts/08_thesis.json` — adding discount rule
- `harness/grounding.py` — adding two new handlers
- `harness/tests/test_contracts.py` — must update 03_industry schema tests
- All prior Wave files as context

**Implementation tasks (in order):**

1. **03_industry.json schema change:**
   - `peer_candidates` type: `array[string]` → `array[object]`
   - Object schema: `{name: string, tier: "leader"|"average"|"laggard", rationale: string}`
   - `framework_focus` addition: *"You MUST classify each peer as leader, average, or laggard. Include: 2 leaders (best margins/ROIC/pricing power), 2 average (mid-tier, similar model), 1 laggard (structurally challenged, still publicly listed, not bankrupt)."*
   - New grounding check `peer_tier_distribution`: verify ≥1 leader, ≥2 average, ≥1 laggard in output

2. **06_peers.json — `absolute_positioning` as required field:**
   - Add to `required_fields`: `absolute_positioning`
   - Type: enum `["above_leader", "at_leader", "between_leader_and_average", "below_average"]`
   - New grounding check `absolute_positioning_consistency`: if subject's ROIC > leader-tier peer ROIC by >3 points, `absolute_positioning` must be `at_leader` or `above_leader`

3. **08_thesis.json — deterministic discount rule:**
   - Add to `framework_focus`: *"DETERMINISTIC RULE: If `06_peers.absolute_positioning` is `between_leader_and_average` or `below_average` AND `03_industry.verdict` is `neutral` or `poor`, then: cap `industry_structure` component at 6/10 in quality_score_breakdown; document this in quality_score_breakdown.industry_structure_note; apply a total quality_score reduction of 5–10 points proportional to how far below leader the subject sits."*

4. **grounding.py — two new handlers:**
   - `_check_peer_tier_distribution`: counts leader/average/laggard in `03_industry.peer_candidates`; fails if distribution violates spec
   - `_check_absolute_positioning_consistency`: cross-checks `absolute_positioning` against subject vs. leader-tier peer ROIC from trimmed bundles

5. **Update existing tests for 03_industry schema change:**
   - All tests that create `peer_candidates` as `["CompanyA", "CompanyB"]` must become `[{name: "CompanyA", tier: "leader", rationale: "..."}, ...]`
   - Schema validation tests updated
   - Add `absolute_positioning` to 06_peers test fixtures
   - Add thesis discount tests: subject below_average + neutral industry → quality_score reduced

**Acceptance criteria:**
- `03_industry` grounding check rejects output missing a laggard peer
- `06_peers` grounding check rejects output missing `absolute_positioning`
- `08_thesis` discount fires correctly for `between_leader_and_average` + `neutral` industry combination
- Full test suite green after schema migration
- No existing 03_industry passing tickers drop in pass rate (regression gate)
- Full harness run on 5 test tickers: 06_peers pass rate ≥70%, 08_thesis pass rate ≥60%

**Critique sub-agent prompt addition:** *"This is the highest-risk wave. Verify: (1) all existing 03_industry test fixtures have been updated to the new object schema — no string peer_candidates remain; (2) the thesis discount is deterministic — same input always produces same reduction; (3) grounding checks for absolute_positioning_consistency correctly handle the case where leader-tier peer has no bundle data (should skip, not fail)."*

**Verifier sub-agent:** Run full `pytest harness/tests/ -v` and `pytest tests/ -v`. Report any test failures with exact assertion text.

**Merge target:** `rahul/issue51-peers-option-b` → then PR to `main`

---

## Peer Corpus Curation Prompt

Use this prompt to generate the peer CSV via any capable LLM (Claude Opus/Sonnet, GPT-4o).
Paste your full ticker list in place of `[PASTE YOUR TICKER LIST HERE]`.

```
You are a financial analyst building a peer comparison corpus for a qualitative research
harness. For each company in the list below, identify exactly 5 publicly traded peer
companies on US exchanges (NYSE/NASDAQ). The 5 peers must follow this tier distribution:
  - 2 industry LEADERS: best-in-class margins, ROIC, and competitive positioning
  - 2 AVERAGE peers: mid-tier metrics, viable but not exceptional, similar business model
  - 1 LAGGARD: structurally challenged — margin pressure, high debt, cyclical exposure,
    or declining competitive position. Must still be publicly listed (not delisted/bankrupt).

Rules:
- Peers must be in the same primary industry/business model (same SIC group or direct competitor)
- Primary listing on NYSE/NASDAQ only — no ADRs, no OTC-only tickers
- Do not repeat tickers across subjects unless they are genuinely cross-industry competitors
- For the laggard: pick a company that is visibly weaker (lower margins, higher debt, slower
  growth) but still a going concern — not a company in bankruptcy proceedings

Output one row per peer in this exact CSV format (no header, no extra columns):
subject_ticker,peer_ticker,peer_name,tier,one_line_rationale

Subject companies:
[PASTE YOUR TICKER LIST HERE]
```

**Expected output format:**
```
AAPL,MSFT,Microsoft Corporation,leader,Comparable scale; highest ROIC in tech at 35%+ sustained
AAPL,GOOGL,Alphabet Inc,leader,Strong ecosystem moat; 25%+ operating margins
AAPL,SAMSUNG,Samsung Electronics (use 005930.KS),average,Global hardware rival; lower margins and brand premium
...
SBUX,MCD,McDonald's Corporation,leader,Highest operating margin (44%) and ROIC in QSR
SBUX,YUM,Yum! Brands,average,Similar franchise model; mid-tier ROIC ~15%
SBUX,QSR,Restaurant Brands International,average,Tim Hortons + Burger King; adequate but not exceptional margins
SBUX,SHAK,Shake Shack,laggard,Negative ROIC; high capex intensity; margin structure challenged
```

**After running the prompt:** review the laggard column carefully. LLMs tend to pick
"slightly below average" companies as laggards — push back if the laggard looks too
strong. You want genuinely structurally challenged businesses.
