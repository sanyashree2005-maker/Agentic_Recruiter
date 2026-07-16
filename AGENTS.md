# The 4-Agent Architecture

Every stage is dynamic. The SQL is generated from your JD — nothing hardcoded.
Proof: `python test_dynamic.py` (4 JDs → 4 different queries).

---

## Agent 1 — JD Analyzer  (`agents/jd_analyst.py`)

Any JD format → structured JSON.

**Input: paste text OR upload a file (PDF / DOCX / TXT / MD).**

Extracts: job title · seniority · **skills (required / preferred / expanded with
synonyms)** · **tools** · **certifications** · **education** · **domain** ·
experience · company signals.

Splits everything into two buckets:
- **Hard gate** (6 fields) — these *filter*
- **Rank signals** (everything else) — these *score*, never filter

The split is the safety property. "11+ years", skills, education, tools all go
to rank_signals. A years filter would delete a 10.5-year star; a skills filter
would delete anyone who phrased it differently.

## Agent 2 — Database Intelligence  (`core/query_planner.py`)

Plan → parameterized SQL, with `explain_plan()` narrating **why these tables and
why these filters**.

Knows the schema: which table for positions/users/certs/projects, the broken
`INDIVIDUAL_USERS_202606` trap, the empty-string `SUMMARY` trap, the excluded
11.2B-row skills table.

**The LLM never writes raw SQL.** It emits a plan; deterministic templates emit
SQL. Same outcome (SQL from JD), but reproducible, injection-proof, testable.
Validates before it hands you anything: read-only, parameterized, no stacking.

## Agent 3 — Candidate Ranking  (`agents/judge.py`)

Evidence CSV → tiered top candidates.

Ranks on: skills · experience · career progression · company relevance ·
education · certifications · project relevance · recency · domain · location.

Semantic, not keyword — it reads the evidence and weighs it by **provenance
tier** (a verified job title outweighs a keyword-stuffed About section). Cites
every claim with a quote. Flags thin profiles as **low-confidence, not low-score**.

## Agent 4 — Search Refinement  (`agents/refinement.py`)

Critiques the results: *"can I find better candidates?"*

Generates **alternative titles** (Data Scientist → ML Engineer, Applied
Scientist, Research Scientist, Analytics Scientist), adjacent skills, and
emerging-tech synonyms, then produces an **improved plan** you re-run.

**One rule, from your production post-mortem: refinement only WIDENS.** Alt-titles
and relaxed bands ADD candidates. There is no code path that narrows — narrowing
is what turned 79 validated-good candidates into 11.

External signals (layoffs, hiring trends, skill demand) are **not** in the
Snowflake share. They're flagged as future ranking-feature integrations, not
fabricated.

---

## Two ways to run

**UI** (recommended):
```bash
streamlit run app.py
```
Four tabs, one per agent. Paste JD → copy SQL → run in Snowflake → upload CSV →
ranked candidates → refine. Everything dynamic.

**CLI**:
```bash
python sql_gen.py --jd data/your_jd.txt          # Agents 1+2 → SQL
python sql_gen.py --jd data/your_jd.txt --diagnose funnel.csv
python rank.py --csv evidence.csv --jd data/your_jd.txt   # Agent 3
```

Provider: set `LLM_PROVIDER=gemini` + `GEMINI_API_KEY` in `.env`
(free: aistudio.google.com/apikey). `MOCK_LLM=1` runs everything offline.
