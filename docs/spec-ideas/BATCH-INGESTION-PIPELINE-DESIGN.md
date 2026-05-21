# Batch Ingestion Pipeline Design

**Date:** May 2026  
**Status:** Design (pre-implementation)  
**Related Issues:** Phase 1B follow-up infrastructure  

---

## 1. Overview and Motivation

The platform currently supports single-company ingestion via `POST /company/{ticker}/ingest`, which triggers an async Celery task to fetch and parse SEC EDGAR data. This handles reactive queries well but doesn't support:

1. **Corpus seeding** — bulk ingestion of ~90 initial companies across 15 industry categories
2. **Automated refresh** — keeping company data up-to-date without manual intervention
3. **Peer discovery workflows** — resolving peer company names to tickers, then pre-warming the database so peer analysis contracts can access real financial data

The batch ingestion pipeline adds three *trigger modes* that handle these use cases, with robust job tracking, rate limiting, resumability, and full observability via PostgreSQL-backed job state.

### Key Design Principles

- **Rate limiting compliance**: EDGAR API demands 100ms gap between calls; we'll implement strict throttling in the Celery worker pool
- **Resumability**: A job interrupted mid-stream can restart from the last unprocessed item without re-fetching already-ingested companies
- **Observability**: Full audit trail of success/failure/retries stored in the database, queryable via new API endpoints
- **Cost tracking**: LLM calls (only for peer resolution) are tracked with token counts and estimated USD cost
- **No single point of failure**: Individual ticker failures don't block the entire batch; they're retried or marked failed

---

## 2. Trigger Modes with Precise Input/Output Interfaces

### 2.1 Mode 1: `mass_ingest`

**Purpose:** Seed the database with an initial corpus of companies, or bulk-import a manually curated list.

**Input Interface:**
```json
POST /api/v1/ingestion/mass-ingest
{
  "tickers": ["AAPL", "MSFT", "GOOGL", "JPM", "..."],
  "created_by": "manual" | "peer_prewarm" | "other_tag"
}
```

- `tickers` (required): list of uppercase ticker strings
- `created_by` (required): string tag for audit trail (e.g., "manual", "peer_prewarm", "corpus_seeding")

**Response:**
```json
{
  "job_id": "uuid",
  "trigger_mode": "mass_ingest",
  "status": "pending",
  "total_tickers": 90,
  "created_at": "2026-05-20T14:30:00Z"
}
```

**Output Interface:**
- Returns immediately with `job_id`
- Celery task `ingest_batch` queued with job metadata
- Caller polls `GET /api/v1/ingestion-jobs/{job_id}` to monitor progress

### 2.2 Mode 2: `quarterly_refresh`

**Purpose:** Automatically re-ingest companies where `last_ingested_at` exceeds 90 days (quarterly cadence).

**Input Interface:**
- Triggered by Celery Beat scheduler (cron task)
- No HTTP input; runs deterministically at scheduled time
- Equivalent to: "select all companies where `now() - last_ingested_at > 90 days`"

**Celery Beat Schedule:**
```python
# In celery_app configuration
beat_schedule = {
    'quarterly-refresh': {
        'task': 'app.workers.tasks.ingest_batch_quarterly_refresh',
        'schedule': crontab(hour=2, minute=0),  # 2 AM daily; workers poll for expired companies
    },
}
```

**Response:**
- Task runs silently; creates a job record with `trigger_mode='quarterly_refresh'`, `created_by='quarterly_cron'`
- Returns `job_id` to Celery result backend (visible via `GET /api/v1/ingestion-jobs/{job_id}`)
- Idempotent: if no companies need refresh, job completes immediately with status `completed` and `processed_count=0`

### 2.3 Mode 3: `peer_prewarm`

**Purpose:** Given a subject ticker (e.g., "AAPL"), resolve its peer companies via LLM (once), then run `mass_ingest` on any uningested peers.

**Input Interface:**
```json
POST /api/v1/ingestion/peer-prewarm
{
  "subject_ticker": "AAPL",
  "created_by": "manual" | "workflow_trigger"
}
```

- `subject_ticker` (required): uppercase ticker string
- `created_by` (required): audit trail tag

**Peer Resolution Step:**
1. Check if subject company is ingested; if not, ingest it first (synchronously)
2. Call LLM ticker resolver (new `app/ingest/ticker_resolver.py`, uses haiku model) to resolve peer company names to tickers
3. Inputs: subject company name, industry, subject's peer candidates from agent-bundle
4. Output: dict mapping peer names → tickers, with confidence scores
5. Filter to tickers not yet in the database (uningested peers only)
6. Record LLM call: model, tokens, estimated cost in the job record

**Response (immediate):**
```json
{
  "job_id": "uuid",
  "trigger_mode": "peer_prewarm",
  "status": "pending",
  "resolved_peers": {
    "McDonald's": { "ticker": "MCD", "confidence": 0.99 },
    "Yum Brands": { "ticker": "YUM", "confidence": 0.98 },
    "Restaurant Brands": { "ticker": "QSR", "confidence": 0.97 }
  },
  "uningested_peer_count": 2,
  "created_at": "2026-05-20T14:30:00Z"
}
```

**Output Interface:**
- Returns immediately with `job_id` and `resolved_peers` dict
- Internally creates a `mass_ingest` job for the uningested peers (linked via parent `job_id` field in `ingestion_job` table)
- Caller can monitor both the resolution job and the downstream ingest job via the API

---

## 3. Database Schema

### 3.1 New Table: `ingestion_job`

Tracks overall batch job state.

```sql
CREATE TABLE ingestion_job (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    trigger_mode TEXT NOT NULL CHECK (trigger_mode IN ('mass_ingest', 'quarterly_refresh', 'peer_prewarm')),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'running', 'completed', 'failed', 'partial')),
    created_by TEXT NOT NULL,  -- e.g., "manual", "quarterly_cron", "peer_prewarm"
    
    total_tickers INTEGER NOT NULL,
    processed_count INTEGER NOT NULL DEFAULT 0,
    ingested_count INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    skipped_count INTEGER NOT NULL DEFAULT 0,
    
    started_at TIMESTAMP WITH TIME ZONE,
    completed_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    
    -- LLM cost tracking (peer_prewarm mode only)
    llm_model TEXT,  -- e.g., "claude-3-5-haiku-20241022"
    llm_input_tokens INTEGER,
    llm_output_tokens INTEGER,
    llm_cost_usd NUMERIC(10, 4),  -- estimated cost
    
    -- Parent job reference (for peer_prewarm -> mass_ingest link)
    parent_job_id UUID REFERENCES ingestion_job(id) ON DELETE CASCADE,
    
    -- Metadata
    error_summary TEXT,  -- short description of terminal failure, if any
    
    CONSTRAINT valid_counts CHECK (
        processed_count >= ingested_count + failed_count + skipped_count
    )
);

CREATE INDEX idx_ingestion_job_trigger_mode ON ingestion_job(trigger_mode);
CREATE INDEX idx_ingestion_job_created_by ON ingestion_job(created_by);
CREATE INDEX idx_ingestion_job_status ON ingestion_job(status);
CREATE INDEX idx_ingestion_job_parent_job_id ON ingestion_job(parent_job_id);
CREATE INDEX idx_ingestion_job_created_at ON ingestion_job(created_at DESC);
```

### 3.2 New Table: `ingestion_job_item`

Per-ticker line items within a job. Enables per-ticker retry and observability.

```sql
CREATE TABLE ingestion_job_item (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    job_id UUID NOT NULL REFERENCES ingestion_job(id) ON DELETE CASCADE,
    ticker TEXT NOT NULL,
    
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'ingested', 'failed', 'skipped')),
    attempted_at TIMESTAMP WITH TIME ZONE,
    completed_at TIMESTAMP WITH TIME ZONE,
    
    sec_calls_made INTEGER NOT NULL DEFAULT 0,  -- count of EDGAR HTTP calls
    retry_count INTEGER NOT NULL DEFAULT 0,
    
    error_message TEXT,  -- NULL on success; error details on failure
    error_code TEXT,  -- e.g., "TICKER_NOT_FOUND", "EDGAR_TIMEOUT", "NETWORK_ERROR", "SEC_RATE_LIMITED"
    
    -- For debugging: track which step failed (resolve_cik, fetch_facts, parse_xbrl, db_insert)
    failure_step TEXT,
    
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    
    CONSTRAINT unique_job_ticker_attempts UNIQUE (job_id, ticker, retry_count)
);

CREATE INDEX idx_ingestion_job_item_job_id ON ingestion_job_item(job_id);
CREATE INDEX idx_ingestion_job_item_ticker ON ingestion_job_item(ticker);
CREATE INDEX idx_ingestion_job_item_status ON ingestion_job_item(status);
CREATE INDEX idx_ingestion_job_item_error_code ON ingestion_job_item(error_code);
CREATE INDEX idx_ingestion_job_item_completed_at ON ingestion_job_item(completed_at DESC);
```

### 3.3 Alteration to Existing Table: `company`

Add `last_ingested_at` column to track refresh eligibility.

```sql
ALTER TABLE company ADD COLUMN last_ingested_at TIMESTAMP WITH TIME ZONE;

-- Backfill for existing companies: assume they were just ingested
UPDATE company SET last_ingested_at = NOW() WHERE last_ingested_at IS NULL;

-- Trigger: whenever company data is refreshed (new filing inserted), update this timestamp
-- (See Celery task logic below for implementation)
```

---

## 4. Celery Task Architecture

### 4.1 Task Hierarchy

```
ingest_batch_from_trigger (orchestrator)
├── ingest_batch_mass_ingest (mode 1)
│   └── ingest_batch_worker (pool of workers)
│       └── ingest_company_with_tracking
│           └── ingest_companyfacts_richer_by_ticker (existing function)
├── ingest_batch_quarterly_refresh (mode 2)
│   └── ingest_batch_worker
│       └── ingest_company_with_tracking
└── ingest_batch_peer_prewarm (mode 3)
    ├── resolve_peer_tickers (haiku LLM call)
    └── ingest_batch_mass_ingest (for uningested peers)
```

### 4.2 Task Definitions (pseudo-code)

**File: `app/workers/tasks.py`**

```python
from app.workers.celery_app import celery_app
from app.ingest.sec import ingest_companyfacts_richer_by_ticker
from app.ingest.ticker_resolver import resolve_peer_tickers_for_company
from app.db.session import execute
import uuid
import logging
from datetime import datetime, timedelta
from time import sleep

log = logging.getLogger(__name__)

# ───────────────────────────────────────────────────────────────────
# MAIN ORCHESTRATOR
# ───────────────────────────────────────────────────────────────────

@celery_app.task(name="app.workers.tasks.ingest_batch_from_trigger")
def ingest_batch_from_trigger(trigger_mode: str, payload: dict):
    """
    Route to the appropriate batch mode based on trigger_mode.
    
    Args:
        trigger_mode: "mass_ingest", "quarterly_refresh", "peer_prewarm"
        payload: dict with mode-specific data
    """
    if trigger_mode == "mass_ingest":
        return ingest_batch_mass_ingest.delay(payload).get()
    elif trigger_mode == "quarterly_refresh":
        return ingest_batch_quarterly_refresh.delay(payload).get()
    elif trigger_mode == "peer_prewarm":
        return ingest_batch_peer_prewarm.delay(payload).get()
    else:
        raise ValueError(f"Unknown trigger_mode: {trigger_mode}")


# ───────────────────────────────────────────────────────────────────
# MODE 1: MASS INGEST
# ───────────────────────────────────────────────────────────────────

@celery_app.task(name="app.workers.tasks.ingest_batch_mass_ingest", bind=True)
def ingest_batch_mass_ingest(self, payload: dict):
    """
    Bulk-ingest a list of tickers with EDGAR rate limiting.
    
    Args:
        payload: {
            "tickers": ["AAPL", "MSFT", ...],
            "created_by": "manual" | "peer_prewarm" | ...
        }
    """
    tickers = payload["tickers"]
    created_by = payload["created_by"]
    parent_job_id = payload.get("parent_job_id")
    
    # Create job record
    job_id = str(uuid.uuid4())
    execute(
        """
        INSERT INTO ingestion_job 
        (id, trigger_mode, status, created_by, total_tickers, parent_job_id)
        VALUES (%(id)s, 'mass_ingest', 'running', %(created_by)s, %(total)s, %(parent)s)
        """,
        id=job_id,
        created_by=created_by,
        total=len(tickers),
        parent=parent_job_id
    )
    
    execute(
        """
        UPDATE ingestion_job SET started_at = NOW() WHERE id = %(job_id)s
        """,
        job_id=job_id
    )
    
    # Insert per-ticker items
    for ticker in tickers:
        execute(
            """
            INSERT INTO ingestion_job_item (job_id, ticker, status)
            VALUES (%(job_id)s, %(ticker)s, 'pending')
            """,
            job_id=job_id,
            ticker=ticker
        )
    
    # Process items
    completed_count = 0
    ingested_count = 0
    failed_count = 0
    skipped_count = 0
    
    rows = execute(
        """
        SELECT id, ticker FROM ingestion_job_item 
        WHERE job_id = %(job_id)s AND status = 'pending'
        ORDER BY created_at
        """,
        job_id=job_id
    )
    
    for item_row in rows:
        item_id = item_row["id"]
        ticker = item_row["ticker"]
        
        result = ingest_company_with_tracking.delay(
            job_id, item_id, ticker
        ).get()
        
        # EDGAR rate limiting: mandatory 100ms gap between calls
        sleep(0.1)
        
        if result["status"] == "ingested":
            ingested_count += 1
        elif result["status"] == "failed":
            failed_count += 1
        elif result["status"] == "skipped":
            skipped_count += 1
        
        completed_count += 1
        
        # Update job counts every 10 items
        if completed_count % 10 == 0:
            execute(
                """
                UPDATE ingestion_job 
                SET processed_count = %(processed)s, 
                    ingested_count = %(ingested)s,
                    failed_count = %(failed)s,
                    skipped_count = %(skipped)s
                WHERE id = %(job_id)s
                """,
                processed=completed_count,
                ingested=ingested_count,
                failed=failed_count,
                skipped=skipped_count,
                job_id=job_id
            )
    
    # Mark job as completed
    job_status = "completed" if failed_count == 0 else "partial" if failed_count < len(tickers) else "failed"
    
    execute(
        """
        UPDATE ingestion_job 
        SET status = %(status)s, 
            completed_at = NOW(),
            processed_count = %(processed)s,
            ingested_count = %(ingested)s,
            failed_count = %(failed)s,
            skipped_count = %(skipped)s
        WHERE id = %(job_id)s
        """,
        status=job_status,
        processed=completed_count,
        ingested=ingested_count,
        failed=failed_count,
        skipped=skipped_count,
        job_id=job_id
    )
    
    log.info(
        "Batch ingestion job %s completed: %d ingested, %d failed, %d skipped",
        job_id, ingested_count, failed_count, skipped_count
    )
    
    return {"job_id": job_id, "status": job_status}


# ───────────────────────────────────────────────────────────────────
# MODE 2: QUARTERLY REFRESH
# ───────────────────────────────────────────────────────────────────

@celery_app.task(name="app.workers.tasks.ingest_batch_quarterly_refresh")
def ingest_batch_quarterly_refresh():
    """
    Find companies with last_ingested_at > 90 days and re-ingest them.
    """
    # Query stale companies
    rows = execute(
        """
        SELECT ticker FROM company 
        WHERE last_ingested_at < NOW() - INTERVAL '90 days'
        ORDER BY last_ingested_at
        """,
    )
    
    stale_tickers = [row["ticker"] for row in rows]
    
    if not stale_tickers:
        log.info("No stale companies found for quarterly refresh")
        # Still create a job record for audit trail
        job_id = str(uuid.uuid4())
        execute(
            """
            INSERT INTO ingestion_job 
            (id, trigger_mode, status, created_by, total_tickers, started_at, completed_at)
            VALUES (%(id)s, 'quarterly_refresh', 'completed', 'quarterly_cron', 0, NOW(), NOW())
            """,
            id=job_id,
        )
        return {"job_id": job_id, "status": "completed", "tickers_refreshed": 0}
    
    # Delegate to mass_ingest
    payload = {
        "tickers": stale_tickers,
        "created_by": "quarterly_cron"
    }
    
    result = ingest_batch_mass_ingest.delay(payload).get()
    return result


# ───────────────────────────────────────────────────────────────────
# MODE 3: PEER PREWARM
# ───────────────────────────────────────────────────────────────────

@celery_app.task(name="app.workers.tasks.ingest_batch_peer_prewarm")
def ingest_batch_peer_prewarm(payload: dict):
    """
    Resolve peer tickers via LLM, then run mass_ingest on uningested peers.
    
    Args:
        payload: {
            "subject_ticker": "AAPL",
            "created_by": "manual" | "workflow_trigger"
        }
    """
    subject_ticker = payload["subject_ticker"]
    created_by = payload["created_by"]
    
    # Create job record
    job_id = str(uuid.uuid4())
    execute(
        """
        INSERT INTO ingestion_job 
        (id, trigger_mode, status, created_by, total_tickers)
        VALUES (%(id)s, 'peer_prewarm', 'running', %(created_by)s, 1)
        """,
        id=job_id,
        created_by=created_by
    )
    
    execute(
        """
        UPDATE ingestion_job SET started_at = NOW() WHERE id = %(job_id)s
        """,
        job_id=job_id
    )
    
    # Step 1: Ensure subject company is ingested
    subject_company = execute(
        """SELECT id, ticker, name, industry FROM company WHERE ticker = %(ticker)s""",
        ticker=subject_ticker
    )
    
    if not subject_company:
        log.info("Subject ticker %s not in database; ingesting first", subject_ticker)
        ingest_company_with_tracking.delay(
            job_id, str(uuid.uuid4()), subject_ticker
        ).get()
        sleep(0.1)
        
        subject_company = execute(
            """SELECT id, ticker, name, industry FROM company WHERE ticker = %(ticker)s""",
            ticker=subject_ticker
        )
        
        if not subject_company:
            error_msg = f"Failed to ingest subject company {subject_ticker}"
            execute(
                """
                UPDATE ingestion_job 
                SET status = 'failed', completed_at = NOW(), error_summary = %(error)s
                WHERE id = %(job_id)s
                """,
                error=error_msg,
                job_id=job_id
            )
            log.error(error_msg)
            return {"job_id": job_id, "status": "failed", "error": error_msg}
    
    subject_company = subject_company[0]
    
    # Step 2: Resolve peer tickers via LLM
    log.info("Resolving peer tickers for %s via LLM", subject_ticker)
    resolution_result = resolve_peer_tickers_for_company(subject_company)
    
    resolved_peers = resolution_result["resolved_peers"]  # dict: name -> {ticker, confidence}
    llm_cost = resolution_result.get("llm_cost_usd", 0)
    llm_input_tokens = resolution_result.get("llm_input_tokens", 0)
    llm_output_tokens = resolution_result.get("llm_output_tokens", 0)
    
    # Step 3: Filter to uningested peers
    peer_tickers = [v["ticker"] for v in resolved_peers.values()]
    
    existing_peer_tickers = set()
    if peer_tickers:
        rows = execute(
            """
            SELECT ticker FROM company WHERE ticker = ANY(%(tickers)s)
            """,
            tickers=peer_tickers
        )
        existing_peer_tickers = {row["ticker"] for row in rows}
    
    uningested_peers = [t for t in peer_tickers if t not in existing_peer_tickers]
    
    log.info(
        "Peer resolution for %s: found %d peers, %d uningested",
        subject_ticker, len(peer_tickers), len(uningested_peers)
    )
    
    # Step 4: Run mass_ingest on uningested peers
    if uningested_peers:
        ingest_payload = {
            "tickers": uningested_peers,
            "created_by": f"peer_prewarm_{subject_ticker}",
            "parent_job_id": job_id
        }
        ingest_result = ingest_batch_mass_ingest.delay(ingest_payload).get()
        ingest_job_id = ingest_result["job_id"]
    else:
        ingest_job_id = None
    
    # Step 5: Update peer_prewarm job record with LLM cost and final status
    execute(
        """
        UPDATE ingestion_job 
        SET status = 'completed', 
            completed_at = NOW(),
            llm_model = 'claude-3-5-haiku-20241022',
            llm_input_tokens = %(input_tokens)s,
            llm_output_tokens = %(output_tokens)s,
            llm_cost_usd = %(cost)s,
            total_tickers = %(total)s,
            processed_count = %(total)s,
            ingested_count = %(total)s
        WHERE id = %(job_id)s
        """,
        input_tokens=llm_input_tokens,
        output_tokens=llm_output_tokens,
        cost=llm_cost,
        total=len(uningested_peers),
        job_id=job_id
    )
    
    return {
        "job_id": job_id,
        "status": "completed",
        "resolved_peers": resolved_peers,
        "uningested_peer_count": len(uningested_peers),
        "ingest_job_id": ingest_job_id
    }


# ───────────────────────────────────────────────────────────────────
# WORKER: Per-ticker ingestion with tracking
# ───────────────────────────────────────────────────────────────────

@celery_app.task(name="app.workers.tasks.ingest_company_with_tracking", bind=True)
def ingest_company_with_tracking(self, job_id: str, item_id: str, ticker: str):
    """
    Ingest a single company and track success/failure in ingestion_job_item.
    
    Args:
        job_id: ingestion_job.id
        item_id: ingestion_job_item.id
        ticker: company ticker symbol
    
    Returns:
        {"status": "ingested" | "failed" | "skipped", "error": error_msg_or_null}
    """
    
    def mark_item(status, error_msg=None, error_code=None, failure_step=None, sec_calls=0):
        execute(
            """
            UPDATE ingestion_job_item 
            SET status = %(status)s, 
                error_message = %(error)s,
                error_code = %(error_code)s,
                failure_step = %(failure_step)s,
                sec_calls_made = %(sec_calls)s,
                completed_at = NOW(),
                updated_at = NOW()
            WHERE id = %(item_id)s
            """,
            status=status,
            error=error_msg,
            error_code=error_code,
            failure_step=failure_step,
            sec_calls=sec_calls,
            item_id=item_id
        )
    
    try:
        # Check if already ingested
        existing = execute(
            """SELECT id FROM company WHERE ticker = %(ticker)s""",
            ticker=ticker
        )
        
        if existing:
            log.info("Ticker %s already ingested; skipping", ticker)
            mark_item("skipped")
            return {"status": "skipped"}
        
        # Ingest via existing function
        log.info("Starting ingestion for ticker %s", ticker)
        result = ingest_companyfacts_richer_by_ticker(ticker)
        
        # Track EDGAR calls (need to instrument ingest_companyfacts_richer_by_ticker)
        # For now, assume ~3-4 calls per company
        sec_calls = result.get("sec_calls_made", 3)
        
        # Update company.last_ingested_at
        execute(
            """
            UPDATE company SET last_ingested_at = NOW() WHERE ticker = %(ticker)s
            """,
            ticker=ticker
        )
        
        mark_item("ingested", sec_calls=sec_calls)
        log.info("Successfully ingested %s", ticker)
        return {"status": "ingested"}
    
    except Exception as e:
        error_msg = str(e)
        error_code = "UNKNOWN_ERROR"
        
        # Categorize error
        if "not found" in error_msg.lower() or "cik" in error_msg.lower():
            error_code = "TICKER_NOT_FOUND"
        elif "timeout" in error_msg.lower():
            error_code = "EDGAR_TIMEOUT"
        elif "rate" in error_msg.lower():
            error_code = "SEC_RATE_LIMITED"
        elif "connection" in error_msg.lower():
            error_code = "NETWORK_ERROR"
        
        log.error("Failed to ingest %s: %s (%s)", ticker, error_msg, error_code)
        
        # Retry logic: exponential backoff, max 3 retries
        retry_count = execute(
            """SELECT retry_count FROM ingestion_job_item WHERE id = %(item_id)s""",
            item_id=item_id
        )[0]["retry_count"]
        
        if retry_count < 3:
            backoff_sec = 2 ** (retry_count + 1)
            log.warning("Retrying %s in %d seconds (attempt %d/3)", ticker, backoff_sec, retry_count + 1)
            
            execute(
                """
                UPDATE ingestion_job_item 
                SET retry_count = retry_count + 1
                WHERE id = %(item_id)s
                """,
                item_id=item_id
            )
            
            # Re-queue with exponential backoff
            ingest_company_with_tracking.apply_async(
                args=(job_id, item_id, ticker),
                countdown=backoff_sec
            )
            
            return {"status": "retrying", "next_attempt_in_sec": backoff_sec}
        
        else:
            # Max retries exceeded
            mark_item("failed", error_msg=error_msg, error_code=error_code)
            return {"status": "failed", "error": error_msg}
```

### 4.3 Celery Configuration Updates

**File: `app/workers/celery_app.py`** (existing file; add beat schedule)

```python
from celery.schedules import crontab

celery_app.conf.beat_schedule = {
    'quarterly-refresh-companies': {
        'task': 'app.workers.tasks.ingest_batch_quarterly_refresh',
        'schedule': crontab(hour=2, minute=0),  # Run daily at 2 AM
    },
}
```

### 4.4 Existing Function Instrumentation

Modify `app/ingest/sec.py` to return SEC call count:

```python
def ingest_companyfacts_richer_by_ticker(ticker: str) -> dict:
    """
    ... existing docstring ...
    
    Returns:
        dict with keys:
        - "success": bool
        - "cik": str
        - "filings_inserted": int
        - "sec_calls_made": int  <-- NEW
        - "error": str (if success=False)
    """
    sec_calls = 0
    try:
        # ... existing code ...
        
        # Track calls
        sec_calls += 1  # ticker_map() or CIK lookup
        sec_calls += 1  # company_facts()
        sec_calls += 1  # company_submissions() for SIC
        
        # ... rest of code ...
        
        return {
            "success": True,
            "cik": cik_str,
            "filings_inserted": count,
            "sec_calls_made": sec_calls
        }
    except Exception as e:
        return {
            "success": False,
            "error": str(e),
            "sec_calls_made": sec_calls
        }
```

---

## 5. Rate Limiting and Error Handling Strategy

### 5.1 EDGAR Rate Limiting

**Requirement:** 100ms mandatory gap between consecutive EDGAR API calls, max 10 requests/second.

**Implementation:**
- In `ingest_batch_mass_ingest`, after each ticker's ingestion completes, insert a `time.sleep(0.1)` call
- This ensures sequential processing with mandatory gaps
- If parallelization is needed later (Phase 2), use a distributed rate limiter (e.g., Redis-based token bucket)

**Current approach (Phase 1B):**
```python
for item_row in rows:
    # ... process ticker ...
    sleep(0.1)  # Mandatory 100ms gap
```

### 5.2 Error Classification and Retry Strategy

**Error codes** (tracked in `ingestion_job_item.error_code`):

| Code | Meaning | Retry? | Backoff |
|------|---------|--------|---------|
| `TICKER_NOT_FOUND` | SEC has no data for this ticker | No | — |
| `EDGAR_TIMEOUT` | EDGAR API call timed out | Yes | Exponential (2^n sec) |
| `SEC_RATE_LIMITED` | Rate limit hit (429 response) | Yes | Exponential + long wait |
| `NETWORK_ERROR` | Connection failed | Yes | Exponential |
| `XBRL_PARSE_ERROR` | Invalid/incomplete XBRL data | No | — |
| `DATABASE_ERROR` | DB insert/transaction failed | Yes | Exponential |
| `UNKNOWN_ERROR` | Unclassified exception | Yes | Exponential |

**Retry policy:**
- Max 3 retries per ticker
- Backoff: 2^(attempt+1) seconds (2s, 4s, 8s for attempts 1-3)
- Failed items remain in database with status `failed` for manual inspection/rerun

### 5.3 Partial Failure Handling

- Job status = `completed` if all tickers succeeded
- Job status = `partial` if some succeeded and some failed
- Job status = `failed` if all tickers failed
- Caller can query `GET /api/v1/ingestion-jobs/{job_id}/items?status=failed` to see what went wrong
- Individual failed items can be retried via `POST /api/v1/ingestion/retry-failed-items` (see API endpoints section)

---

## 6. Resumability and Failure Recovery

### 6.1 Checkpoint/Resume Mechanism

Jobs are resumable by design:

1. **If Celery worker crashes mid-job:**
   - Completed items have `status='ingested'|'failed'|'skipped'` and `completed_at` set
   - Pending items have `status='pending'` and `completed_at=NULL`
   - Restarting the job queries for `WHERE status='pending'` and processes only those

2. **Implementation in Celery task:**
   ```python
   rows = execute(
       """
       SELECT id, ticker FROM ingestion_job_item 
       WHERE job_id = %(job_id)s AND status = 'pending'
       ORDER BY created_at
       """,
       job_id=job_id
   )
   ```

3. **Caller-initiated restart:**
   ```
   POST /api/v1/ingestion/retry-job/{job_id}
   ```
   - Re-queues all `pending` items (idempotent if called multiple times)
   - Does not re-process already-completed items

### 6.2 Manual Recovery / Rerun Failures

**Retry all failed items from a job:**
```
POST /api/v1/ingestion/retry-failed-items
{
  "job_id": "uuid",
  "status_filter": "failed"  # or "pending" to resume interrupted job
}
```

Creates a new `ingestion_job_item` records with `retry_count=0` for each failed ticker, resets them to `pending`, and re-queues. Maintains lineage via the original `job_id`.

---

## 7. Observability: What You Can Query

### 7.1 Job Summary

```sql
SELECT 
    id, trigger_mode, status, created_by, 
    total_tickers, processed_count, ingested_count, failed_count, skipped_count,
    created_at, started_at, completed_at,
    llm_cost_usd
FROM ingestion_job
WHERE id = 'xxx'
```

### 7.2 Per-Ticker Status

```sql
SELECT 
    ticker, status, error_code, error_message, 
    sec_calls_made, retry_count, completed_at
FROM ingestion_job_item
WHERE job_id = 'xxx'
ORDER BY completed_at DESC
```

### 7.3 Failed Items Only

```sql
SELECT ticker, error_code, error_message, failure_step
FROM ingestion_job_item
WHERE job_id = 'xxx' AND status = 'failed'
```

### 7.4 Job History

```sql
SELECT 
    id, trigger_mode, created_by, status,
    ingested_count, failed_count, 
    created_at, completed_at,
    EXTRACT(EPOCH FROM (completed_at - created_at)) as duration_sec
FROM ingestion_job
WHERE created_by IN ('manual', 'quarterly_cron', 'peer_prewarm_AAPL')
ORDER BY created_at DESC
LIMIT 50
```

### 7.5 Cost Summary (LLM + EDGAR)

```sql
SELECT 
    trigger_mode,
    COUNT(*) as job_count,
    SUM(ingested_count) as total_ingested,
    SUM(llm_cost_usd) as total_llm_cost,
    SUM((SELECT SUM(sec_calls_made) FROM ingestion_job_item WHERE job_id = ingestion_job.id)) as total_sec_calls
FROM ingestion_job
WHERE created_at >= '2026-05-01'
GROUP BY trigger_mode
```

---

## 8. API Endpoints

### 8.1 Trigger Endpoints

#### `POST /api/v1/ingestion/mass-ingest`

```json
// Request
{
  "tickers": ["AAPL", "MSFT", "GOOGL"],
  "created_by": "manual"
}

// Response (202 Accepted)
{
  "job_id": "uuid",
  "trigger_mode": "mass_ingest",
  "status": "pending",
  "total_tickers": 3,
  "created_at": "2026-05-20T14:30:00Z"
}
```

**Implementation:** Parse request, validate tickers (non-empty, all uppercase), create job record, call `ingest_batch_from_trigger.delay()`.

#### `POST /api/v1/ingestion/peer-prewarm`

```json
// Request
{
  "subject_ticker": "AAPL",
  "created_by": "manual"
}

// Response (202 Accepted)
{
  "job_id": "uuid",
  "trigger_mode": "peer_prewarm",
  "status": "pending",
  "resolved_peers": {
    "McDonald's": { "ticker": "MCD", "confidence": 0.99 },
    "Yum Brands": { "ticker": "YUM", "confidence": 0.98 }
  },
  "uningested_peer_count": 2,
  "ingest_job_id": "uuid",
  "created_at": "2026-05-20T14:30:00Z"
}
```

**Implementation:** Parse request, validate subject ticker exists in database (or ingest it first), call `ingest_batch_peer_prewarm.delay()`, return immediately with resolved peers.

### 8.2 Status Query Endpoints

#### `GET /api/v1/ingestion-jobs/{job_id}`

```json
// Response
{
  "id": "uuid",
  "trigger_mode": "mass_ingest",
  "status": "partial",
  "created_by": "manual",
  "total_tickers": 90,
  "processed_count": 45,
  "ingested_count": 43,
  "failed_count": 2,
  "skipped_count": 0,
  "created_at": "2026-05-20T14:30:00Z",
  "started_at": "2026-05-20T14:30:05Z",
  "completed_at": null,
  "llm_model": null,
  "llm_cost_usd": null
}
```

**Implementation:** Query `ingestion_job` table, return row as JSON.

#### `GET /api/v1/ingestion-jobs/{job_id}/items`

```json
// Query parameters: ?status=failed&limit=50&offset=0

// Response
{
  "job_id": "uuid",
  "total_items": 90,
  "filtered_count": 2,
  "items": [
    {
      "id": "uuid",
      "ticker": "INVALID",
      "status": "failed",
      "error_code": "TICKER_NOT_FOUND",
      "error_message": "SEC has no filing data for INVALID",
      "sec_calls_made": 1,
      "retry_count": 0,
      "failure_step": "resolve_cik",
      "completed_at": "2026-05-20T14:35:00Z"
    },
    ...
  ]
}
```

**Implementation:** Query `ingestion_job_item` with job_id, apply optional status filter, return paginated results.

#### `GET /api/v1/ingestion-jobs`

```json
// Query parameters: ?trigger_mode=mass_ingest&created_by=manual&limit=20&offset=0&sort=created_at:desc

// Response
{
  "total": 145,
  "limit": 20,
  "offset": 0,
  "jobs": [
    {
      "id": "uuid",
      "trigger_mode": "mass_ingest",
      "status": "completed",
      "created_by": "manual",
      "ingested_count": 90,
      "failed_count": 0,
      "created_at": "2026-05-20T10:00:00Z",
      "completed_at": "2026-05-20T10:45:00Z"
    },
    ...
  ]
}
```

### 8.3 Recovery Endpoints

#### `POST /api/v1/ingestion/retry-job/{job_id}`

```json
// Request (no body required)

// Response
{
  "job_id": "uuid",
  "action": "resumed",
  "pending_items": 5,
  "message": "Queued 5 pending items for retry"
}
```

**Implementation:** Query for `status='pending'` items, re-queue them all as Celery tasks, return count.

#### `POST /api/v1/ingestion/retry-failed-items/{job_id}`

```json
// Request (no body required)

// Response
{
  "job_id": "uuid",
  "action": "retry_failed",
  "failed_items_found": 2,
  "message": "Queued 2 failed items for retry"
}
```

**Implementation:** Query for `status='failed'` items, reset to `pending`, increment `retry_count`, re-queue.

---

## 9. Migration Requirements

### 9.1 Alembic Migration

Create a new migration file (e.g., `alembic/versions/0004_add_batch_ingestion_tables.py`):

```python
"""Add batch ingestion job tracking tables."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID
import uuid

def upgrade() -> None:
    # Create ingestion_job table
    op.create_table(
        'ingestion_job',
        sa.Column('id', UUID(as_uuid=True), primary_key=True, default=uuid.uuid4),
        sa.Column('trigger_mode', sa.Text(), nullable=False),
        sa.Column('status', sa.Text(), nullable=False, server_default='pending'),
        sa.Column('created_by', sa.Text(), nullable=False),
        sa.Column('total_tickers', sa.Integer(), nullable=False),
        sa.Column('processed_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('ingested_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('failed_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('skipped_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('started_at', sa.DateTime(timezone=True)),
        sa.Column('completed_at', sa.DateTime(timezone=True)),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('llm_model', sa.Text()),
        sa.Column('llm_input_tokens', sa.Integer()),
        sa.Column('llm_output_tokens', sa.Integer()),
        sa.Column('llm_cost_usd', sa.Numeric(10, 4)),
        sa.Column('parent_job_id', UUID(as_uuid=True), sa.ForeignKey('ingestion_job.id', ondelete='CASCADE')),
        sa.Column('error_summary', sa.Text()),
        sa.CheckConstraint("trigger_mode IN ('mass_ingest', 'quarterly_refresh', 'peer_prewarm')"),
        sa.CheckConstraint("status IN ('pending', 'running', 'completed', 'failed', 'partial')"),
    )
    op.create_index('idx_ingestion_job_trigger_mode', 'ingestion_job', ['trigger_mode'])
    op.create_index('idx_ingestion_job_created_by', 'ingestion_job', ['created_by'])
    op.create_index('idx_ingestion_job_status', 'ingestion_job', ['status'])
    op.create_index('idx_ingestion_job_parent_job_id', 'ingestion_job', ['parent_job_id'])
    op.create_index('idx_ingestion_job_created_at', 'ingestion_job', ['created_at'], postgresql_using='DESC')

    # Create ingestion_job_item table
    op.create_table(
        'ingestion_job_item',
        sa.Column('id', UUID(as_uuid=True), primary_key=True, default=uuid.uuid4),
        sa.Column('job_id', UUID(as_uuid=True), nullable=False, index=True),
        sa.Column('ticker', sa.Text(), nullable=False, index=True),
        sa.Column('status', sa.Text(), nullable=False, server_default='pending', index=True),
        sa.Column('attempted_at', sa.DateTime(timezone=True)),
        sa.Column('completed_at', sa.DateTime(timezone=True), index=True),
        sa.Column('sec_calls_made', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('retry_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('error_message', sa.Text()),
        sa.Column('error_code', sa.Text(), index=True),
        sa.Column('failure_step', sa.Text()),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(['job_id'], ['ingestion_job.id'], ondelete='CASCADE'),
        sa.CheckConstraint("status IN ('pending', 'ingested', 'failed', 'skipped')"),
        sa.UniqueConstraint('job_id', 'ticker', 'retry_count', name='unique_job_ticker_attempts'),
    )
    op.create_index('idx_ingestion_job_item_job_id', 'ingestion_job_item', ['job_id'])
    op.create_index('idx_ingestion_job_item_ticker', 'ingestion_job_item', ['ticker'])
    op.create_index('idx_ingestion_job_item_status', 'ingestion_job_item', ['status'])
    op.create_index('idx_ingestion_job_item_error_code', 'ingestion_job_item', ['error_code'])
    op.create_index('idx_ingestion_job_item_completed_at', 'ingestion_job_item', ['completed_at'], postgresql_using='DESC')

    # Add last_ingested_at to company table
    op.add_column('company', sa.Column('last_ingested_at', sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column('company', 'last_ingested_at')
    op.drop_table('ingestion_job_item')
    op.drop_table('ingestion_job')
```

**Run migration:**
```bash
docker compose exec api alembic upgrade head
```

---

## 10. Dependencies on Other Sub-tasks

### 10.1 Ticker Resolver (Sub-task 2)

**File:** `app/ingest/ticker_resolver.py` (new, to be implemented)

The peer_prewarm mode depends on a ticker resolver that converts peer company names to tickers via LLM. Specification:

```python
def resolve_peer_tickers_for_company(company: dict) -> dict:
    """
    Given a company record, resolve peer names to tickers via LLM.
    
    Args:
        company: dict with keys: id, ticker, name, industry, sector
    
    Returns:
        {
            "resolved_peers": {
                "McDonald's": {"ticker": "MCD", "confidence": 0.99},
                "Yum Brands": {"ticker": "YUM", "confidence": 0.98},
                ...
            },
            "llm_model": "claude-3-5-haiku-20241022",
            "llm_input_tokens": 512,
            "llm_output_tokens": 256,
            "llm_cost_usd": 0.001234
        }
    """
```

**Input data needed from company:**
- Company name, industry, sector, financial metrics (ROIC, revenue growth, etc.)
- Peer candidates from agent-bundle (if available)

**Output:** Dict mapping peer names → {ticker, confidence}

**LLM call:** Single haiku API call, inputs pre-computed from agent-bundle data

**Not in scope for this doc:** Exact LLM prompt, confidence scoring logic, fallback handling.

### 10.2 Tier Classification (Sub-task 3)

This design supports but does not require tier classification. The peer_prewarm mode can work with flat peer candidates. Tier classification (distinguishing leader/average/laggard peers) is deferred to a follow-up design if needed.

---

## 11. Out of Scope

### 11.1 Not in This Design

- **Quarterly data (10-Q):** Pipeline ingests only annual (10-K/20-F) data
- **TTM (trailing twelve months):** Metrics calculations don't use TTM; defer to Phase 2
- **Concurrent worker processing:** Rate limiting is sequential; parallelization deferred to Phase 2
- **Distributed rate limiting:** Uses single-worker sleep; scaling beyond one Celery worker requires Redis token bucket (Phase 2)
- **Scheduled backups of job history:** Job history persists in PostgreSQL; backup strategy is ops-level
- **Web UI for job monitoring:** API endpoints exist; UI dashboard is separate work
- **Bulk export of job results:** Can query the database directly for reporting
- **Peer tier classification logic:** Depends on separate sub-task

### 11.2 Future Enhancements (Phase 2+)

- Multi-worker parallel ingestion with distributed rate limiting
- Quarterly data (10-Q) support
- TTM metrics
- Segment/geography parsing
- Currency conversion
- PDF export of ingestion reports
- Webhooks for job completion events
- Job cancellation and pause/resume UI
- Cost optimization (batching EDGAR calls, caching)

---

## 12. Implementation Roadmap

### Phase 1B Implementation Steps

1. **Create migration** (Alembic): Add `ingestion_job`, `ingestion_job_item` tables, `last_ingested_at` column
2. **Implement ticker resolver stub** (`app/ingest/ticker_resolver.py`): LLM integration with token/cost tracking
3. **Implement Celery tasks** (`app/workers/tasks.py`): All three modes + worker + error handling
4. **Create API routes** (`app/api/v1/routes.py`): Trigger endpoints + status query endpoints
5. **Update settings** (`app/core/config.py`): Ensure Celery beat schedule is configured
6. **Test with 10-15 tickers:** Verify rate limiting, error handling, resumability
7. **Load production corpus:** Run mass_ingest with full 90-company seed list

### Testing Strategy

- **Unit tests:** Test job creation, state transitions, error classification (mock DB, no Celery)
- **Integration tests:** End-to-end with test Celery broker (in-memory), test DB (SQLite)
- **Smoke test:** Run mass_ingest with 5-10 real tickers, verify EDGAR calls throttled, job state correct
- **Failure scenarios:** Simulate EDGAR timeout, invalid ticker, network error; verify retry + final state correct

---

## 13. Example Walkthroughs

### 13.1 Walkthrough: Mass Ingest 90 Companies

```bash
curl -X POST http://localhost:8080/api/v1/ingestion/mass-ingest \
  -H "Content-Type: application/json" \
  -d '{
    "tickers": ["AAPL", "MSFT", "GOOGL", "...", "T"],
    "created_by": "manual"
  }'

# Response:
# {
#   "job_id": "550e8400-e29b-41d4-a716-446655440000",
#   "trigger_mode": "mass_ingest",
#   "status": "pending",
#   "total_tickers": 90,
#   "created_at": "2026-05-20T14:30:00Z"
# }

# Poll for progress:
curl http://localhost:8080/api/v1/ingestion-jobs/550e8400-e29b-41d4-a716-446655440000

# Monitor:
# After ~15 minutes (90 tickers * 3 sec + 100ms gaps), job status = "completed"
# Check failures:
curl 'http://localhost:8080/api/v1/ingestion-jobs/550e8400-e29b-41d4-a716-446655440000/items?status=failed'
```

### 13.2 Walkthrough: Peer Prewarm for AAPL

```bash
curl -X POST http://localhost:8080/api/v1/ingestion/peer-prewarm \
  -H "Content-Type: application/json" \
  -d '{
    "subject_ticker": "AAPL",
    "created_by": "manual"
  }'

# Response (immediate):
# {
#   "job_id": "660e8400-e29b-41d4-a716-446655440000",
#   "trigger_mode": "peer_prewarm",
#   "status": "pending",
#   "resolved_peers": {
#     "Microsoft": { "ticker": "MSFT", "confidence": 0.99 },
#     "Nvidia": { "ticker": "NVDA", "confidence": 0.98 },
#     ...
#   },
#   "uningested_peer_count": 3,
#   "ingest_job_id": "770e8400-e29b-41d4-a716-446655440000",
#   "created_at": "2026-05-20T14:35:00Z"
# }

# Two jobs are now running:
# 1. peer_prewarm job (resolving peers via LLM)
# 2. mass_ingest job (ingesting uningested peers MSFT, NVDA, etc.)

# Check status:
curl http://localhost:8080/api/v1/ingestion-jobs/660e8400-e29b-41d4-a716-446655440000
curl http://localhost:8080/api/v1/ingestion-jobs/770e8400-e29b-41d4-a716-446655440000
```

### 13.3 Walkthrough: Quarterly Refresh (Cron)

```
# Celery Beat runs daily at 2 AM:
# - Queries company table for last_ingested_at < NOW() - 90 days
# - Finds 12 stale companies
# - Creates ingestion_job with trigger_mode='quarterly_refresh'
# - Runs mass_ingest on those 12 tickers
# - Updates company.last_ingested_at for each successful ingest

# Dashboard/metrics query:
SELECT 
    DATE(created_at) as date,
    COUNT(*) as jobs_run,
    SUM(ingested_count) as tickers_refreshed
FROM ingestion_job
WHERE trigger_mode = 'quarterly_refresh'
GROUP BY DATE(created_at)
ORDER BY date DESC;
```

