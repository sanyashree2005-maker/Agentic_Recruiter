# Workflow — the query is generated FROM YOUR JD

**Every JD produces a different query.** City, seniority band, and title matching
are all extracted from the JD text. Nothing is hardcoded.

```
   any JD  ──►  [Agent 1: LLM]  ──►  RetrievalPlan  ──►  [deterministic]  ──►  SQL
                                                                                 │
                                                                                 ▼
                                                              you paste it into Snowflake
```

Proof (run it): `python test_dynamic.py`
```
  hardware JD  -> city=Pune       seniority=6-7  regex=(firmware|embedded)
  analyst JD   -> city=Gurgaon    seniority=4-6  regex=(data analyst|analytics)
  PM JD        -> city=Bengaluru  seniority=4-6  regex=(product manager|...)
  SDE JD       -> city=Hyderabad  seniority=5-7  regex=(software engineer)
```

---

## The main command — parses YOUR JD

```bash
python sql_gen.py --jd data/your_jd.txt
```

- **With a Gemini key** (`LLM_PROVIDER=gemini`, `MOCK_LLM=0`): best extraction.
- **Offline** (`MOCK_LLM=1`): a built-in parser reads city/seniority/role from
  the JD. Weaker than the LLM, but genuinely JD-driven — proves nothing is
  hardcoded. Free, no key.

Writes `out/query.sql` with two annotated queries + `out/plan.json`.

> `--reference-plan` exists ONLY as a fallback that reuses a saved Flipkart plan
> for a offline smoke-test. **Do not use it for real JDs** — it ignores your JD.
> The normal path is `--jd`.

## Then

```
1. python sql_gen.py --jd data/your_jd.txt      # generate
2. paste QUERY 1 into Snowflake -> export funnel.csv
3. python sql_gen.py --jd data/your_jd.txt --diagnose funnel.csv
4. paste QUERY 2 into Snowflake -> export evidence.csv
5. python rank.py --csv evidence.csv --jd data/your_jd.txt
```

Steps 1 and 3 and 5 all re-parse the JD (or pass `--plan out/plan.json` to reuse
the exact plan from step 1 without re-calling the LLM).

---

## What gets extracted from each JD

| Field | From the JD | Becomes |
|---|---|---|
| city | "Bengaluru", "Pune", "Gurgaon"... | hard gate |
| seniority band | "14+ years", "Principal", "Senior" | hard gate |
| title terms | role family — firmware / data / PM / SDE | hard gate (regex) |
| country | US mentions vs default India | hard gate |
| domain bonus | search, pricing, fraud, payments... | **rank signal** |
| strong bonus | GenAI, Spark, PyTorch, K8s... | **rank signal** |
| years target | "11+ years" | **rank signal — NOT a filter** |

Gate = 6 fields, always. Everything else is a score. That cap is enforced by the
contract and survives every JD (`test_dynamic.py` checks it).

---

## The rule the generator enforces

**Query improvement means WIDER. Never narrower.** `--diagnose` proposes only
relaxations. There is no code path that tightens — that is the documented
failure (79 validated-good candidates -> 11 survivors across 7 stacked filters).
