# Issue #51: 06_peers Option B Design — Real Peer Financial Data

**Branch:** `rahul/issue51-peers-option-b`  
**GitHub Issue:** https://github.com/rahul18cracker/common-investor/issues/51  
**Status:** Design / pre-implementation discussion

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
1. Real peer financial data (Option B core)
2. An explicit quality tier structure in `03_industry` peer candidates + an `absolute_positioning`
   signal in `06_peers` that feeds a deterministic discount in `08_thesis`

These are the Two-Step vs. One-Shot options described below.

---

## Implementation Options

### Option A (Rejected): Lower evaluator bar
Change `evidence_quality` rubric to accept directional/qualitative peer claims. Lower pass
threshold to 10. Quick — contract edit only.

**Why rejected:** Permanently weakens peer analysis. Downstream thesis quality depends on
peer comparison rigour. Accepting world-knowledge-only peer analysis means the harness can
never distinguish a genuinely well-positioned company from one that merely leads a weak pack.

---

### Option B-Step1: Real peer data, flat peer candidates (2-step approach, step 1)

Fix the 0% pass rate without restructuring `03_industry`. Pull agent-bundle data for each
peer named in `03_industry.peer_candidates` (currently flat `array[string]`). Feed peer
bundles into 06_peers builder context. Update evaluator to verify peer scores against real data.

**Does NOT solve:** the mediocre-industry absolute positioning problem. Peer tiers and the
thesis discount are deferred to step 2.

Estimated effort: **2–3 days**

---

### Option B-OneShot: Real peer data + quality tiers + thesis discount (one-shot approach)

Does everything in step 1, plus:
- Restructures `03_industry.peer_candidates` from `array[string]` to `array[object]` with
  `name`, `tier` (leader/average/laggard), and `rationale` fields
- Adds `absolute_positioning` required field to `06_peers` output (above_leader /
  at_leader / between_leader_and_average / below_average)
- Adds deterministic discount rule in `08_thesis.framework_focus`: when
  `absolute_positioning` is `between_leader_and_average` or lower AND
  `03_industry.verdict` is `neutral` or `poor`, cap `industry_structure` component and
  apply a 5–10 point quality_score reduction
- Full end-to-end signal: industry verdict → peer tier structure → relative positioning
  → thesis discount

**Solves:** both the 0% pass rate and the mediocre-industry absolute calibration problem.

**Risk:** `03_industry` schema change is breaking — affects existing passing tests, grounding
checks, and the builder prompt that reads `peer_candidates` as flat names. If the tier
classification produced by `03_industry` is wrong (LLM misclassifies peers), it
propagates a bad signal into `06_peers` and `08_thesis`.

Estimated effort: **4–5 days**

---

## Sub-Problems to Solve (both options)

### Sub-problem 1: Peer Ticker Resolution (the hard one)

`03_industry` outputs peer names as strings: `["McDonald's", "Yum Brands", "Restaurant Brands"]`.
The agent-bundle endpoint requires tickers: `MCD`, `YUM`, `QSR`.

Three resolution mechanisms:

#### Mechanism A: LLM-assisted resolution (recommended for Phase 1)
A lightweight pre-step calls haiku with a prompt: given company names, return their primary
exchange ticker symbols. One API call, ~$0.0002, works for S&P 500 universe.

```
Input:  ["McDonald's", "Yum Brands", "Restaurant Brands International"]
Output: {"McDonald's": "MCD", "Yum Brands": "YUM", "Restaurant Brands International": "QSR"}
```

Pros: Zero new HTTP dependencies, reuses existing LLM client, works for all well-known
companies. Fast (<1s).

Cons: Can hallucinate tickers for obscure companies. No authoritative validation. "Meta
Platforms" might return "META" or "FB" depending on model knowledge cutoff. Need a
validation step (see below).

Failure handling: if resolved ticker returns 404 from agent-bundle, mark that peer as
`data_unavailable` and continue with remaining peers. Partial peer bundles beat zero.

#### Mechanism B: SEC EDGAR full-text search
`https://efts.sec.gov/LATEST/search-index?q=%22McDonald%27s%22&forms=10-K` returns CIK
and company name. CIK → ticker requires a second call to the submissions endpoint.
Two HTTP calls per peer, ~3–4s per peer, zero hallucination risk.

Pros: Authoritative. Works for obscure companies.
Cons: Adds HTTP dependency, significant latency (3–4 peers × 3–4s = 12–16s overhead),
EDGAR search is fuzzy and can return wrong companies for ambiguous names.

#### Mechanism C: Static industry→ticker table
Pre-built dict covering the 50 most common S&P 500 peer relationships. Zero latency,
zero API cost, zero hallucination.

Cons: Doesn't generalise beyond the table. Maintenance burden. Wrong for niche companies
or international peers.

**Recommendation:** Mechanism A (LLM) with a EDGAR validation fallback. If the LLM-resolved
ticker returns a 404 from agent-bundle, try EDGAR search. If both fail, mark peer as
`data_unavailable`.

---

### Sub-problem 2: Peer Data Availability

For peer bundles to work, the peer companies must already be ingested in the local database.
A fresh environment analyzing AAPL will not have MSFT, GOOGL, META ingested.

Options:
- **Fail gracefully (recommended):** fetch available peers, skip missing ones, pass partial
  peer_bundles to builder. Builder acknowledges which peers have real data vs. world knowledge.
  Grounding checks only fire for peers with actual bundle data.
- **Auto-ingest on demand:** trigger `POST /company/{ticker}/ingest` for each uningested peer.
  Adds 1–2 min per peer × 3–4 peers = 6–8 min total. Not acceptable for Phase 1.
- **Pre-warm command:** add a CLI helper `harness pre-warm --ticker AAPL` that resolves peers
  and ingests them before the main run. User-controlled, zero runtime latency.

**Recommendation:** fail gracefully + pre-warm command. The pre-warm command is the right UX
for deliberate analysis runs (you want to analyse AAPL properly — spend 5 min ingesting
its peers first). The graceful fallback ensures existing runs don't break if pre-warm
wasn't run.

---

### Sub-problem 3: How Many Peers and Quality Distribution

Based on practitioner research (Damodaran, CFA methodology, buy-side practice) and
survivorship bias literature:

**Count:** 5 peers per company (up from current minimum of 3).
- 3 is too few to see a distribution
- 5 gives room for tier structure without ingestion overhead
- 8+ drifts into sector analysis, dilutes company-specific signal

**Quality distribution (One-Shot only):**
| Tier | Count | Purpose |
|------|-------|---------|
| leader | 1–2 | Sets the ceiling — best-in-class benchmark |
| average | 2 | Industry baseline — realistic comparison |
| laggard | 1 | Tests whether subject's advantage is real or just "better than bad" |

This directly addresses the survivorship bias problem: an LLM left to pick peers freely
will pick currently-successful companies (leaders and average performers), never laggards.
Explicit tier requirements force inclusion of a structurally challenged peer.

**Who picks the tiers?** The `03_industry` builder, with explicit instructions in
`framework_focus`. The builder classifies each peer candidate it identifies based on
publicly known financial reputation:
- leader: highest margins, ROIC, market share, pricing power in the industry
- average: mid-tier metrics, viable but not exceptional
- laggard: margin pressure, cyclical exposure, challenged competitive position

This classification is LLM-generated and imperfect. The grounding check only verifies
that each tier has at least one representative — not that the classification is correct.
The LLM evaluator in `03_industry` can flag obviously wrong tier assignments.

---

## Concrete File Changes

### Both options (Step 1 and One-Shot):

| File | Change | Risk |
|------|--------|------|
| `harness/ticker_resolver.py` | New file. LLM-based name→ticker with haiku. Returns `{name: ticker}` dict. Graceful skip on failure. | Low — isolated |
| `harness/data_fetcher.py` | Add `fetch_peer_bundles(peer_names)` method. Calls `ticker_resolver` then `fetch_agent_bundle` per resolved ticker. Returns `{name: bundle_or_None}` dict. | Low — additive |
| `harness/orchestrator.py` | Before running 06_peers: call `fetch_peer_bundles` on `prior_outputs.03_industry.peer_candidates`. Pass `peer_bundles` into `run_sprint`. `run_sprint` signature adds optional `peer_bundles` arg. | Medium — signature change, backward compatible |
| `harness/builder.py` | Include `peer_bundles` in `build_static_prefix()` under `<peer_financial_data>` tag when non-empty. | Low — additive |
| `harness/contracts/06_peers.json` | Update `framework_focus` to instruct builder to use peer bundle data. Add per-peer grounding checks against bundle data. Update `evidence_quality` LLM criterion (now can be rigorous). | Low |
| `harness/grounding.py` | Add `_check_peer_bundle_score()` handler: verifies each peer's score against its bundle data within ±1 tolerance, only if bundle is available. | Low — additive |
| New tests | `test_ticker_resolver.py`, `test_data_fetcher.py` (peer bundle fetch), `test_grounding.py` (peer bundle check) | Low |

### Additional for One-Shot only:

| File | Change | Risk |
|------|--------|------|
| `harness/contracts/03_industry.json` | `peer_candidates` type changes from `array[string]` to `array[object]`. `framework_focus` updated to instruct tier classification. New grounding check: at least 1 leader, 1 average, 1 laggard. | **High — breaking schema change** |
| `harness/contracts/06_peers.json` | Add `absolute_positioning` as required output field. Add grounding check: `absolute_positioning` must be consistent with whether subject scores beat the leader-tier peer. | Medium |
| `harness/contracts/08_thesis.json` | Add cross-signal rule in `framework_focus`: when `absolute_positioning` ≤ `between_leader_and_average` AND `03_industry.verdict` ≤ `neutral`, cap `industry_structure` component and document in `quality_score_breakdown`. | Medium |
| `harness/grounding.py` | Handler for `absolute_positioning_consistency` check. Handler for `03_industry` tier count validation. | Low — additive |
| `harness/tests/` | Update `03_industry` tests for new schema. Add `06_peers` tests for `absolute_positioning`. Add `08_thesis` tests for discount rule. | Medium |

---

## Open Questions (to decide before implementation)

1. **One-Shot vs. Two-Step?** Decision pending. See tradeoffs above. Leaning two-step to
   verify Option B base works in production before adding the tier overlay.

2. **Ticker resolution mechanism?** LLM (Mechanism A) is recommended but needs a validation
   step. What should happen when a resolved ticker returns 404 from agent-bundle — try EDGAR,
   or immediately mark as `data_unavailable`?

3. **Pre-warm command scope?** Should `harness pre-warm` also auto-ingest peers, or just
   resolve and list the tickers the user should ingest manually? Auto-ingest is more convenient
   but adds significant runtime (6–8 min).

4. **Peer bundle scope?** Should `peer_bundles` include the full agent-bundle payload (all
   metrics, timeseries, four_ms, quality_scores) or a trimmed version? Full bundle adds ~50KB
   per peer to the builder context. With 5 peers that's ~250KB additional context — relevant
   for haiku's 200K context window but not a blocker.

5. **06_peers minimum peer bundle coverage?** If only 2 of 5 peers have real bundle data,
   should the sprint still run, or should it require a minimum (e.g. at least 3 peers with
   real data)? Setting too high a floor means the sprint frequently degrades on uningested
   peers.

---

## Decision Log

| Date | Decision | Rationale |
|------|----------|-----------|
| 2026-05-20 | Option A rejected | Permanently weakens evaluator rigor |
| 2026-05-20 | Option B selected | Reuses existing infrastructure, fixes structural mismatch |
| 2026-05-20 | One-Shot vs. Two-Step TBD | Pending discussion on sequencing risk |
| 2026-05-20 | Peer count target: 5 | Balances tier distribution with ingestion overhead |
| 2026-05-20 | LLM ticker resolution preferred | Zero new HTTP deps, adequate for S&P 500 universe |

---

## Sub-task Decomposition (Updated)

Sub-tasks with estimates and dependencies:

- **`make db-backup`** (~0.5 day, no deps) — pg_dump to `~/.common-investor/backups/`, run before any batch ingestion

- **Sub-task 1: SEC Item 1 Competition Extractor** (~1 day, no deps) — parse competitor names from Item 1 text already in `sec_item1.py` output; returns list of raw company names

- **Sub-task 2: LLM Ticker Resolver** (~1 day, no deps) — haiku call converts names to tickers; records resolution source in sprint trace; no Tavily (deferred to #53); graceful skip on 404

- **Sub-task 3: Batch Ingestion Pipeline** (~3-4 days, depends on user Excel sheet) — full design in `BATCH-INGESTION-PIPELINE-DESIGN.md`; three modes: mass_ingest, quarterly_refresh, peer_prewarm; PostgreSQL job state tables; EDGAR rate limiting; resumable failures

- **Sub-task 4: Peer Bundle Fetching + Orchestrator wiring** (~2 days, depends on Sub-tasks 1+2) — `data_fetcher.fetch_peer_bundles()`; orchestrator passes peer_bundles to 06_peers builder; builder includes peer financial data in static context; graceful fallback for uningested peers

- **Sub-task 5: DB-Ranking Tier Classification** (~1 day, depends on Sub-task 3 corpus being ingested) — query own DB for same-SIC companies; rank by composite score (ROIC persistence + gross margin + rev CAGR); assign leader/average/laggard deterministically; fallback to LLM classification if < 3 ingested peers

- **Sub-task 6: 06_peers Contract + Grounding Updates** (~1 day, depends on Sub-tasks 4+5) — per-peer grounding checks against bundle data; evidence_quality criterion updated; tests

- **Sub-task 7 (One-Shot only): 03_industry Schema + absolute_positioning + thesis discount** (~3 days, depends on Sub-tasks 5+6) — breaking schema change to peer_candidates; absolute_positioning field; deterministic discount in 08_thesis

---

## Parallelisation Strategy

Which sub-tasks can run in parallel worktrees / separate Claude sessions:

**Wave 1 (fully parallel, no deps, start immediately):**
- Worktree A: `make db-backup` + Sub-task 1 (Item 1 extractor) + Sub-task 2 (ticker resolver) — small, can be done in one worktree
- Worktree B: Sub-task 3 (batch pipeline) — larger, isolated; blocked on user Excel sheet for actual corpus run but implementation can proceed

**Wave 2 (after Wave 1 completes):**
- Worktree C: Sub-task 4 (peer bundle fetching) — needs Sub-tasks 1+2 from Worktree A
- Human dependency: user runs corpus ingestion (Sub-task 3 Mode A with Excel sheet)

**Wave 3 (after Wave 2 + corpus ingested):**
- Worktree D: Sub-task 5 (DB tier classification) — needs corpus in DB
- Merges into Sub-task 6 (06_peers contract) — needs Sub-tasks 4+5

**Wave 4 (optional, one-shot):**
- Sub-task 7 (03_industry schema + thesis discount) — after Sub-task 6 verified in production

**Critical path:** Sub-task 3 corpus ingestion (human) → Sub-task 5 → Sub-task 6 → Sub-task 7
**Parallel path:** Sub-tasks 1+2 → Sub-task 4 → Sub-task 6

---

## DB Backup Decision

- **Immediate:** `make db-backup` command (manual, before batch runs)
- **Phase 2:** automated S3 backup (tracked in GitHub tech debt issue #54)
- **Rationale:** Phase 1 is laptop monolith; managed Postgres deferred to Phase 2 K8s migration

---

## Updated Decision Log entries

Add these rows to the Decision Log table:
- 2026-05-20: Tavily deferred — LLM world knowledge sufficient for S&P 500 universe; tracked in #53
- 2026-05-20: DB-persisted job state chosen over file-based — queryable, no artifact storage overhead
- 2026-05-20: pg_dump backup chosen — `make db-backup` immediate; S3 automation deferred to #54
- 2026-05-20: User owns corpus curation — Excel sheet with ~90 companies, 15 categories, 2/2/2 tier distribution
- 2026-05-20: Peer count target confirmed at 5 per company (was 3)
