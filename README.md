# Agentic Recruitment System

Built against the **Flipkart Senior Staff DS (G13), Bengaluru** JD.
Every number below is **measured from your Snowflake**.

---

## Quickstart (offline, free, no credentials)

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env          # MOCK_LLM=1 is already set

python test_e2e.py            # architecture invariants
python test_pipeline.py       # full pipeline, mock LLM
```

Both pass with **zero credentials and zero cost.**

## Live run

Fill `.env`, set `MOCK_LLM=0`, then:

```bash
python run.py --jd data/flipkart_jd.txt --limit 100   # dev — cost guard
python run.py --jd data/flipkart_jd.txt               # full 2,889
```

**Before your first live run**, cap the warehouse:
```sql
ALTER WAREHOUSE COMPUTE_WH SET
  WAREHOUSE_SIZE='XSMALL' AUTO_SUSPEND=60 STATEMENT_TIMEOUT_IN_SECONDS=600;
```

---

## The two decisions

### 1. The LLM never writes SQL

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
A prompt-injected profile can corrupt a *score*. It cannot touch the warehouse.

### 2. Refinement RELAXES. It never tightens.

You asked for the opposite — *"if I get 1000 people, make the query more precise."*
**That is the bug in your team's post-mortem.** Their 7-filter version: of **79
candidates already validated as good, 11 survived** (0.7⁷ ≈ 8%).

**1000 results is not a problem — it's the goal.** Rank 1000, show 40, lose
nothing. Filter to 40 and the rest are gone permanently, silently.

```python
pool < 150     → RELAX
pool > 20,000  → WARN "gate may be a no-op" — but RANK, don't filter
else           → PROCEED
```
**No code path tightens.** Asserted by test.

---

## Measured findings

### The funnel (real)

```
country=India, currently employed      54,302,248
+ city=Bengaluru                        5,511,482   (−48,790,766)
+ seniority 5–7                           666,883   (− 4,844,599)
+ title regex                               2,889   (−   663,994)  ← 231×
```
**One regex deleted 663,994 people.** Every other tool hides this.

### Evidence coverage — global vs. gated pool

| Source | Global | **Gated** | Verdict |
|---|---|---|---|
| titles + companies | 100% | ~100% | **T1 spine** |
| `users.summary` | 25% | **69.2%** | **PRIMARY** — 2.8× richer |
| `position.description` | 33% | **61.8%** | **PRIMARY** — 1.9× richer |
| certifications | 100% | 25.2% | T2 |
| projects | 79% | **7.9%** | **DEAD** — tested, failed |
| skills (11.2B) | — | — | **EXCLUDED** |

**Two findings overturn the handoff docs:**

1. The prior team read **global** stats, concluded descriptions were "empty for
   nearly every profile," and discarded the corpus. On the population they
   actually search, it's their **richest signal**.
2. **I was wrong about projects.** Predicted it'd be the find (79% globally).
   On seniors: **7.9%**. Tested, dropped.

---

## Two traps in your Snowflake

**1. `SNOWFLAKE_DATA_SHARE.DATA.INDIVIDUAL_USERS_202606` is broken.**
0 rows, carries the *skills* schema under a users name. Silent empty results,
no error. Use the ROUTED one. Tell your recruiter.

**2. `users.SUMMARY`: 89% non-NULL, median length 0.**
Empty strings, not NULLs. `IS NOT NULL` lets ~64% junk through.

---

## Structure

```
core/        DETERMINISTIC — no LLM. If a file here imports an LLM, the design is violated.
  contracts.py           Pydantic. THE security boundary. Gate capped at 6 fields.
  query_planner.py       Plan → parameterized SQL. Templates only.
  orchestrator.py        State machine. Relax-only.
  snowflake_client.py    Only module with DB creds. validate() before every execute.
  evidence_builder.py    Assigns provenance tiers.

agents/      LLM lives ONLY here
  jd_analyst.py          Any JD format → RetrievalPlan
  judge.py               Ranker AND eval — same rubric, same code path
  llm_client.py          Only module with API key. MOCK_LLM=1 → offline.
```

---

## The trap the tier system exists for

`test_pipeline.py` caught this — a real bug, before it cost anything:

| Candidate | Evidence | Naive keyword ranker | This system |
|---|---|---|---|
| Principal DS @ Google, 15y, **empty About** | T1 only | buried | **0.750**, low confidence, flagged |
| DS @ SmallCo, 6y, **keyword-stuffed About** | T4 only | **#1** | 0.730, penalized |

Verified employment record **beats** eloquent self-description. Always.
Thin profile = **low confidence**, not low score — missing *information*, not
missing *ability*.

---

## Eval

**Baseline: 0.37** — your team's measured correlation between the regex scorer
and recruiter judgment.

No human labels exist (the 79-set was never exported). So: **LLM-as-judge, 2-model
consensus, disagreement surfaced not averaged.**

The key move: **the ranker and the eval are the same component.** Same prompt,
same `rubric_version`. In-loop it ranks; offline on a fixed sample it evaluates.
You get evaluation for free — which is why nobody builds it separately, and why
every other "AI recruiter" is a demo.

---

## Next

1. Fill `.env`, run with `--limit 100`
2. **Check the coverage report before spending on the judge.** If T3/T4 aren't
   near 62%/69% for DS people, stop and tell me — I measured that on the
   *hardware* pool.
3. `MOCK_LLM=0` → score the full 2,889 → report against 0.37
