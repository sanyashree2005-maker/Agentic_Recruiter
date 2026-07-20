"""
sql_gen.py — JD -> annotated, copy-pasteable Snowflake SQL.

    python sql_gen.py --jd data/flipkart_jd.txt
    python sql_gen.py --jd data/flipkart_jd.txt --diagnose funnel.csv

No Snowflake connection. No credentials. You paste the SQL yourself, you run it,
you keep control of what touches the warehouse.

THE ONE RULE
------------
Query improvement means WIDER. Never narrower.

If the pool feels too big, RANK it — do not filter it. The moment a tool starts
adding AND clauses to trim a list, it is rebuilding the documented production
failure: seven stacked filters at ~70% pass-rate each = 0.7^7 ~= 8% survival.
Of 79 candidates ALREADY VALIDATED AS GOOD, eleven survived. Nobody noticed,
because the output looked clean.

Filtering is destructive and irreversible. Ranking is neither.
"""
from __future__ import annotations
import argparse
import csv
import json
import sys
from pathlib import Path

from core import query_planner as qp
from core.contracts import RetrievalPlan
from agents import jd_analyst
from agents import llm_client as llm

OUT = Path("out")


# ─────────────────────────────────────────────────────────────
# Render SQL with real values inlined (for copy-paste), not binds
# ─────────────────────────────────────────────────────────────

def _lit(v) -> str:
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        return str(v)
    s = str(v).replace("'", "''")
    # Double-escape backslashes to survive Snowflake's string literal parsing
    s = s.replace("\\", "\\\\")
    return "'" + s + "'"


def inline(sql: str, binds: dict) -> str:
    """
    Substitute binds so the SQL is directly runnable in the Snowflake UI.

    NOTE: this is for HUMAN COPY-PASTE ONLY. The production path
    (core/query_planner.py) uses real parameterized binds — string
    interpolation into SQL is never done at runtime.
    """
    out = sql
    for k, v in binds.items():
        out = out.replace(f"%({k})s", _lit(v))
    return out


HEADER = """\
-- ═══════════════════════════════════════════════════════════════════════════
-- {title}
-- ═══════════════════════════════════════════════════════════════════════════
--
-- Generated from JD. Every filter below is explained, including what it COSTS
-- you in recall. Read the comments before you run this.
--
-- CANONICAL TABLES (verified against live schema — do not substitute):
--   positions  SNOWFLAKE_DATA_SHARE.DATA.INDIVIDUAL_POSITIONS_202606   1.79B
--   users      ROUTED_DATA_SHARE.DATA.INDIVIDUAL_USERS_202606           707M
--   certs      SNOWFLAKE_DATA_SHARE.DATA.INDIVIDUAL_CERTIFICATIONS_202606
--   projects   SNOWFLAKE_DATA_SHARE.DATA.INDIVIDUAL_PROJECTS_202606
--
-- ⚠ TRAP 1: SNOWFLAKE_DATA_SHARE.DATA.INDIVIDUAL_USERS_202606 is BROKEN.
--           0 rows, and it carries the SKILLS schema under a USERS name.
--           Query it and you get silent empty results — no error.
--           Always use the ROUTED_DATA_SHARE users table.
--
-- ⚠ TRAP 2: users.SUMMARY is 89% non-NULL but its MEDIAN LENGTH IS 0.
--           They are stored as EMPTY STRINGS, not NULLs.
--           `WHERE SUMMARY IS NOT NULL` lets ~64% junk through.
--           Must use LENGTH(TRIM(SUMMARY)) > 0.
--
-- ⚠ EXCLUDED: individual_skills (11.2B rows / 262GB, in a share => no
--             clustering => every query is a full scan). Also: skill tags are
--             undated, unverifiable self-claims that people stop maintaining
--             around year eight — exactly the cohort worth hiring.
--
-- COST GUARD — run this once before anything else:
--   ALTER WAREHOUSE COMPUTE_WH SET
--     WAREHOUSE_SIZE='XSMALL' AUTO_SUSPEND=60 STATEMENT_TIMEOUT_IN_SECONDS=600;
-- ═══════════════════════════════════════════════════════════════════════════
"""


def gate_comment(plan: RetrievalPlan) -> str:
    g = plan.hard_gate
    rs = plan.rank_signals
    lines = [
        "--",
        "-- THE HARD GATE — exactly 6 conditions. This is deliberate.",
        "--",
        "--   Every filter you add here DESTROYS candidates permanently and",
        "--   silently. You cannot get them back, and you cannot know whether",
        "--   they were qualified.",
        "--",
        f"--   country          = {g.country}",
        f"--   city             = {g.city}",
        "--   currently employed (ENDDATE IS NULL)",
        "--   is_bad_user      != true",
        f"--   seniority        = {g.seniority_min}-{g.seniority_max}  (1-7 scale; 5=staff, 6=principal, 7=distinguished)",
        f"--   title matches    = {len(g.title_terms)} terms, word-anchored, OR'd",
        "--",
        "-- WHAT IS **NOT** IN THE GATE (and must never be):",
        "--",
    ]
    if rs.years_target:
        lines += [
            f"--   ✗ years >= {rs.years_target}          <-- A SCORE, NOT A FILTER.",
            "--     A 10.5-year candidate who owned Search ranking at Amazon",
            "--     beats a 13-year candidate building dashboards. A years",
            "--     filter makes that impossible. It has never once improved",
            "--     a search.",
        ]
    for s in rs.must_evidence[:3]:
        lines.append(f"--   ✗ {s.label[:62]}")
    for s in rs.strong_bonus[:3]:
        lines.append(f"--   ✗ {s.label[:62]}")
    lines += [
        "--",
        "--   All of the above are RANK SIGNALS. They are scored in the ranking",
        "--   step, never used to exclude anyone.",
        "--",
    ]
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────
# Query 1 — FUNNEL
# ─────────────────────────────────────────────────────────────

def render_funnel(plan: RetrievalPlan) -> str:
    q = qp.compile_funnel(plan)
    return f"""
-- ───────────────────────────────────────────────────────────────────────────
-- QUERY 1 of 2 — RECALL DIAGNOSTICS  ("who am I NOT seeing?")
-- ───────────────────────────────────────────────────────────────────────────
--
-- RUN THIS FIRST. ~20s on XSMALL.
--
-- It shows, filter by filter, how many people each condition destroys.
-- This is the number every other recruiting tool hides from you.
--
-- Export the single result row to CSV, then:
--     python sql_gen.py --jd <jd> --diagnose funnel.csv
--
{inline(q.sql, q.binds).strip()};
""".rstrip()


# ─────────────────────────────────────────────────────────────
# Query 1.5 — Title term breakdown
# ─────────────────────────────────────────────────────────────

def render_term_breakdown(plan: RetrievalPlan) -> str:
    q = qp.compile_term_breakdown(plan)
    return f"""
-- ───────────────────────────────────────────────────────────────────────────
-- QUERY 1.5 — TITLE TERM BREAKDOWN  ("which title terms match how many candidates?")
-- ───────────────────────────────────────────────────────────────────────────
--
-- Run this to see how many candidates match each individual title term.
-- Useful to verify if some title terms are matching zero candidates (useless)
-- or if some are matching too many false positives.
--
{inline(q.sql, q.binds).strip()};
""".rstrip()


# ─────────────────────────────────────────────────────────────
# Query 2 — EVIDENCE
# ─────────────────────────────────────────────────────────────

def render_evidence(plan: RetrievalPlan, limit: int | None) -> str:
    q = qp.compile_evidence(plan)
    sql = inline(q.sql, q.binds).strip()
    if limit:
        sql = f"SELECT * FROM (\n{sql}\n)\nLIMIT {limit}"

    return f"""
-- ───────────────────────────────────────────────────────────────────────────
-- QUERY 2 of 2 — EVIDENCE CORPUS
-- ───────────────────────────────────────────────────────────────────────────
--
-- Run AFTER Query 1 confirms the pool is healthy (150 - 20,000).
--
-- Pulls the evidence the ranker needs, PROVENANCE-TIERED. Coverage below is
-- measured on the GATED POOL, not the global population — a distinction the
-- previous team got wrong, at real cost:
--
--   source                  global   gated    tier   why
--   ────────────────────────────────────────────────────────────────────────
--   titles + companies       100%    ~100%    T1     dated employment record
--   users.summary             25%     69.2%   T4     ← 2.8x RICHER on seniors!
--   position.description      33%     61.8%   T3     ← 1.9x RICHER on seniors!
--   certifications           100%     25.2%   T2     third-party issued
--   projects                  79%      7.9%   T5     ← seniors don't fill it in
--
--   The prior team read the GLOBAL numbers, concluded role descriptions were
--   "empty for nearly every profile", and threw the corpus away. On the
--   population they actually search, it is their single richest signal.
--
-- ⚠ Export the FULL result to CSV (Snowflake UI: Download → CSV), then:
--     python rank.py --jd <jd> --csv evidence.csv
--
-- ⚠ LEFT JOINs go to PRE-AGGREGATED CTEs, never to raw tables. Joining certs
--   and projects directly fans out: one user with 5 certs and 3 projects
--   becomes 15 rows and every downstream count is silently wrong.
--
{sql};
""".rstrip()


# ─────────────────────────────────────────────────────────────
# DIAGNOSE — the ONLY refinement, and it only ever widens
# ─────────────────────────────────────────────────────────────

TOO_FEW = 150
NOOP = 20_000


def diagnose(plan: RetrievalPlan, csv_path: Path) -> str:
    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        return "empty CSV"

    r = {k.strip().upper(): v for k, v in rows[0].items()}

    def num(*keys) -> int:
        for k in keys:
            if k in r and r[k] not in (None, ""):
                return int(float(str(r[k]).replace(",", "")))
        raise KeyError(f"none of {keys} in CSV. Columns found: {list(r)}")

    a = num("STEP_A_COUNTRY_ACTIVE")
    b = num("STEP_B_CITY")
    c = num("STEP_C_SENIORITY")
    d = num("STEP_D_TITLE")

    g = plan.hard_gate
    L = [
        "=" * 74,
        "RECALL DIAGNOSTICS — who you are NOT seeing",
        "=" * 74,
        "",
        f"  {'country + currently employed':<44}{a:>14,}",
        f"  {'+ city = ' + str(g.city):<44}{b:>14,}   (-{a-b:,})",
        f"  {'+ seniority ' + f'{g.seniority_min}-{g.seniority_max}':<44}{c:>14,}   (-{b-c:,})",
        f"  {'+ title regex (' + str(len(g.title_terms)) + ' terms)':<44}{d:>14,}   (-{c-d:,})",
        "",
    ]

    steps = [("city", a - b, b), ("seniority", b - c, c), ("title regex", c - d, d)]
    worst = max(steps, key=lambda s: s[1])
    if worst[2]:
        prev = {"city": a, "seniority": b, "title regex": c}[worst[0]]
        L += [f"  >>> Biggest cut: '{worst[0]}' deleted {worst[1]:,} people "
              f"({prev/max(worst[2],1):.0f}x reduction).",
              "  >>> Some of them can do this job. You will never know which.",
              ""]

    L += ["-" * 74]

    if d < TOO_FEW:
        L += [
            f"VERDICT: TOO FEW ({d})  🔴",
            "",
            "  This is the collapse. The gate is destroying qualified people.",
            "",
            "  In the documented production failure, seven stacked filters at ~70%",
            "  pass-rate each (0.7^7 ≈ 8%) reduced 79 ALREADY-VALIDATED-GOOD",
            "  candidates to 11. The output looked clean. Nobody noticed.",
            "",
            "  WIDEN. Options, in order of expected recall gain:",
            "",
        ]
        if g.seniority_min > 1:
            L += [f"    1. seniority_min {g.seniority_min} -> {g.seniority_min-1}",
                  "       Title inflation is wildly inconsistent across companies.",
                  "       'Senior Staff' at one is 'Staff' at another.", ""]
        L += ["    2. Add title terms: data engineer, research engineer, ai engineer, mlops",
              "       The gate is a keyword match on a free-text field. It WILL miss",
              "       people whose title says the same job in different words.", ""]
        if g.city:
            L += [f"    3. Drop city='{g.city}' entirely.",
                  "       ⚠ KNOWN RECALL LEAK: the gate keys on CURRENT EMPLOYER",
                  "       LOCATION. It silently excludes every willing relocator, and",
                  "       everyone whose employer is registered in another city.", ""]
        L += ["  Re-run sql_gen.py after editing the plan, then re-run Query 1.", ""]

    elif d > NOOP:
        L += [
            f"VERDICT: GATE MAY BE A NO-OP ({d:,})  🟡",
            "",
            "  This is a DIAGNOSTIC, not a problem. Do NOT add filters.",
            "",
            "  Your title regex is probably matching almost everyone in the",
            "  seniority band. The documented example: '%Electronics%' matched every",
            "  silicon engineer in Bengaluru — it filtered nothing while looking",
            "  like it filtered something.",
            "",
            "  Check: are any of your title terms so generic they match everything?",
            f"    {g.title_terms}",
            "",
            "  Then RANK ANYWAY. A large pool is not a problem — that is what the",
            "  ranker is for. Rank 50,000 and show 40; you lose nothing.",
            "  Filter to 40 and everyone else is gone forever.",
            "",
        ]
    else:
        L += [
            f"VERDICT: HEALTHY ({d:,})  🟢",
            "",
            "  Big enough that ranking does real work. Small enough to score cheaply.",
            "",
            "  NEXT: run Query 2 (evidence corpus), export to CSV, then:",
            "      python rank.py --jd <jd> --csv evidence.csv",
            "",
            "  Do NOT narrow this. If 2,889 feels like a lot: that is correct, and",
            "  the ranker's job. Retrieval optimizes RECALL; ranking optimizes",
            "  PRECISION. Never make retrieval do ranking's job.",
            "",
        ]

    L.append("=" * 74)
    return "\n".join(L)


# ─────────────────────────────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser(description="JD -> Snowflake SQL. No credentials needed.")
    ap.add_argument("--jd", type=Path, help="path to JD text file (any format)")
    ap.add_argument("--reference-plan", action="store_true",
                    help="use the hand-checked Flipkart plan; no LLM key needed")
    ap.add_argument("--diagnose", type=Path, metavar="FUNNEL_CSV",
                    help="paste back Query 1's CSV -> verdict + WIDENING suggestions")
    ap.add_argument("--limit", type=int, help="cap rows in Query 2 (cost guard, NOT a filter)")
    ap.add_argument("-o", "--out", type=Path, default=OUT / "query.sql")
    args = ap.parse_args()

    # ── build the plan ────────────────────────────────────────
    if args.reference_plan or not args.jd:
        plan = jd_analyst.FLIPKART_SENIOR_STAFF_DS
        src = "hand-checked reference plan (no LLM call)"
    else:
        try:
            plan = jd_analyst.analyze_jd(args.jd.read_text(encoding="utf-8"))
            src = f"{llm.PROVIDER}/{llm.MODEL_A}" if not llm.MOCK else "MOCK"
        except Exception as e:
            print(f"[!] JD parse failed: {e}", file=sys.stderr)
            print("    Try --reference-plan, or set MOCK_LLM=1.", file=sys.stderr)
            return 1

    # ── diagnose mode ─────────────────────────────────────────
    if args.diagnose:
        print(diagnose(plan, args.diagnose))
        return 0

    # ── generate ──────────────────────────────────────────────
    doc = "\n".join([
        HEADER.format(title=plan.role_title),
        gate_comment(plan),
        render_funnel(plan),
        "",
        render_term_breakdown(plan),
        "",
        render_evidence(plan, args.limit),
        "",
    ])

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(doc, encoding="utf-8")
    (args.out.parent / "plan.json").write_text(plan.model_dump_json(indent=2))

    print("=" * 74)
    print(f"  {plan.role_title}")
    print(f"  plan source: {src}")
    print("=" * 74)
    print()
    print(f"  HARD GATE ({len(plan.hard_gate.model_dump())} fields — capped at 6):")
    for k, v in plan.hard_gate.model_dump().items():
        print(f"    {k:<15} = {v}")
    print()
    print(f"  RANK SIGNALS (scored, NEVER filtered): "
          f"years={plan.rank_signals.years_target}, "
          f"{len(plan.rank_signals.must_evidence)} must, "
          f"{len(plan.rank_signals.domain_bonus)} domain, "
          f"{len(plan.rank_signals.strong_bonus)} bonus")
    print()
    if plan.jd_quality.flags:
        print(f"  JD QUALITY: {plan.jd_quality.score}")
        for f in plan.jd_quality.flags:
            print(f"    [FLAG] {f[:100]}")
        print()
    print("-" * 74)
    print(f"  SQL written -> {args.out}")
    print(f"  plan       -> {args.out.parent / 'plan.json'}")
    print()
    print("  WORKFLOW:")
    print(f"    1. Paste QUERY 1 into Snowflake            (~20s)")
    print(f"    2. Export result CSV, then:")
    print(f"         python sql_gen.py --jd {args.jd or '<jd>'} --diagnose funnel.csv")
    print(f"    3. If verdict is HEALTHY: paste QUERY 2, export CSV")
    print(f"    4. python rank.py --jd {args.jd or '<jd>'} --csv evidence.csv")
    print("-" * 74)
    return 0


if __name__ == "__main__":
    sys.exit(main())
