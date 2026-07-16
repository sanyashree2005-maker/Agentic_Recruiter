# Setup

## 1. Install (2 min, no keys)

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env               # Windows: copy .env.example .env
```

## 2. Verify — no credentials needed

```bash
python test_compat.py      # 28 checks: imports, providers, invariants
python test_e2e.py         # architecture invariants
python test_pipeline.py    # full pipeline, mock LLM
```

All three must PASS before you spend anything.

## 3. Cap Snowflake spend — DO THIS FIRST

In the Snowflake UI:

```sql
ALTER WAREHOUSE COMPUTE_WH SET
  WAREHOUSE_SIZE = 'XSMALL'
  AUTO_SUSPEND = 60
  STATEMENT_TIMEOUT_IN_SECONDS = 600;
```

$400 trial. `INDIVIDUAL_POSITIONS` is 272 GB. One runaway query hurts.

## 4. Free LLM key

**Gemini** — free, no card, 1,500 req/day:
1. https://aistudio.google.com/apikey
2. Sign in → Create API key

```
LLM_PROVIDER=gemini
GEMINI_API_KEY=<paste>
```

Alternative: **Groq** (also free) → https://console.groq.com/keys
```
LLM_PROVIDER=groq
GROQ_API_KEY=<paste>
```

## 5. First live run — Snowflake real, LLM still mocked

Fill Snowflake creds. **Leave `MOCK_LLM=1`.**

```bash
python run.py --jd data/flipkart_jd.txt --reference-plan --limit 100
```

This hits Snowflake but not the LLM — you find connection problems for free.

### 🔴 STOP AND READ THE COVERAGE REPORT

```
EVIDENCE COVERAGE  (n=100)
  T3 role desc / headline    ~62%   expect ~62%
  T4 About section           ~69%   expect ~69%
```

| Result | Action |
|---|---|
| T3 ≳60%, T4 ≳65% | ✅ Design holds. Continue. |
| T3 <30%, T4 <35% | 🔴 **STOP.** Those numbers were measured on the *hardware* pool. If they don't transfer to DS people, ranking a corpus that isn't there wastes money. Tell me. |

## 6. Real judge

```
MOCK_LLM=0
```

```bash
python run.py --jd data/flipkart_jd.txt --limit 100   # ~13 calls, ~1 min
```

**Read the top 10. Would you actually call these people?** If no, the rubric is
wrong — cheaper to learn at 100 than at 2,889.

## 7. Full pool

```bash
python run.py --jd data/flipkart_jd.txt      # 2,889 candidates
```

⚠️ Gemini free tier = 15 req/min. 2,889 ÷ 8 per batch = **362 calls ≈ 25 min.**
Backoff is automatic. To speed up, raise `BATCH_SIZE` to 12 in `agents/judge.py`.

Output → `out/run_<id>/`

---

## Troubleshooting

| Error | Cause |
|---|---|
| `ModuleNotFoundError: core` | Wrong directory. Run from inside `recruit/`. |
| `250001 Could not connect` | Account ID. Should be `fnmsvgi-pe26221`. |
| `002003 Object does not exist` | Missing grant on `ROUTED_DATA_SHARE`. |
| `GEMINI_API_KEY not set` | Fill `.env`, or set `MOCK_LLM=1`. |
| `[rate limit] backing off` | Normal on free tier. It self-recovers. |
| Coverage 0% everywhere | Column names differ. Paste the error. |
