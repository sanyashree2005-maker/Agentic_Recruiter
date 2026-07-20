# Agentic Recruitment System

A dynamic, production-grade 4-agent recruitment pipeline that processes any job description, compiles parameterized Snowflake SQL queries, and ranks candidates based on tiered profile evidence. 

While built to support **any custom job description** copy-pasted or uploaded by a recruiter, it comes with a pre-loaded **Flipkart Senior Staff DS (G13), Bengaluru** template as a reference demo.

---

## 🚀 Quickstart (Streamlit Web App)

```bash
# 1. Set up a virtual environment
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Create environment configuration
cp .env.example .env          # Set GROQ_API_KEY, LLM_PROVIDER=groq, MOCK_LLM=0

# 4. Verify test suite compatibility
python run_tests.py

# 5. Launch the Streamlit dashboard
streamlit run app.py
```

All 8 regression tests pass with **zero credentials and zero cost** when running in mock mode.

---

## 🛠️ CLI Execution (Developer Mode)

```bash
python run.py --jd data/flipkart_jd.txt --limit 100   # dev — cost guard
python run.py --jd data/flipkart_jd.txt               # full 2,889 candidates
```

**Before your first live run**, cap the warehouse to prevent runaway costs:
```sql
ALTER WAREHOUSE COMPUTE_WH SET
  WAREHOUSE_SIZE='XSMALL' AUTO_SUSPEND=60 STATEMENT_TIMEOUT_IN_SECONDS=600;
```

---

## 📐 Architecture (4 Agents)

The pipeline is split into four distinct stages:

1. **Agent 1 — JD Analyzer** (`agents/jd_analyst.py`): Extracts seniority, location, titles, and required/preferred skills from *any* uploaded or copy-pasted job description text into a structured JSON `RetrievalPlan`.
2. **Agent 2 — Database Intelligence** (`core/query_planner.py`): Automatically compiles the rigid `RetrievalPlan` into two safe, parameterized Snowflake SQL queries (Query 1: Funnel Diagnostics, Query 2: Evidence Corpus).
3. **Agent 3 — Search Refinement** (`agents/refinement.py`): Evaluates your retrieval size, and proposes title expansion synonyms to widen search net recall.
4. **Agent 4 — Candidate Ranking** (`agents/judge.py`): Scores candidate evidence against the JD rubric in parallel batches using LLM-as-a-judge consensus, mapping provenance tiers and surfacing candidate-recruiter disagreements.

---

## 💡 Key Design Decisions & Optimizations

### 1. The LLM Never Writes SQL
```
any JD format → [LLM] → RetrievalPlan (rigid JSON)
                            ↓
                 [DETERMINISTIC] templates
                            ↓
                    parameterized SQL → Snowflake
                            ↓
                 [LLM] rank / explain
```
Same JD → same plan → same SQL → **same candidates, every time.**
A prompt-injected profile can corrupt a *score*. It cannot touch the warehouse database.

### 2. Dual-Mode Retrieval (Recall vs. Precision)
By default, the query planner follows the **RELAX-ONLY** rule for search refinement (never narrowing gates automatically because tight regexes delete good candidates silently).

However, to support large database shares, the system provides a **Strict JD Skill Matching** toggle:
* **Off (Recall-First)**: Retrieves a broad match (~1,200 candidates) based on title, geography, and seniority.
* **On (Precision-First)**: Inlines a regex check of required skills directly against Snowflake position descriptions and profile summaries, narrowing the retrieved cohort down to **~100-200 candidates** to save evaluation cost.

### 3. Heuristic Pre-Ranking (API Cost Guard)
Evaluating 300+ candidates with an LLM can trigger rate limits on Groq free tiers (15 RPM). The ranker incorporates a **profile richness heuristic** to pre-sort candidates by data completeness. Recruiters use a slider to evaluate only the top $N$ candidates (default 50), getting results in under 15 seconds.

---

## 🧪 Validation & Test Suite

The system includes a zero-dependency test runner (`run_tests.py`) running tests for:
* Import compatibility (`test_compat.py`)
* Dynamic planning invariants (`test_dynamic.py`)
* Regex compiler safety (`test_regex.py`)
* Bad user rejection rules and E2E compiler outputs (`test_e2e.py`)
* Synonyms expansion and relaxation rules (`test_pipeline.py`)

Run the test suite before deploying or pushing changes:
```bash
python run_tests.py
```
