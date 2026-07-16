"""
query_planner.py — DETERMINISTIC. No LLM. No string interpolation into SQL.

This module is where a text-to-SQL system would have put an LLM.
It doesn't. That single decision buys:

  * Reproducibility  — same plan -> same SQL -> same candidates, always.
  * Zero injection   — the LLM emits data; binds are parameterized.
                       A prompt-injected resume can corrupt a *score*.
                       It cannot exfiltrate the warehouse.
  * Testability      — templates are code. They get unit tests.
  * Cost control     — hand-tuned against the actual table sizes.

CANONICAL TABLE MAP (resolved from live schema — do not guess):

  positions  SNOWFLAKE_DATA_SHARE.DATA.INDIVIDUAL_POSITIONS_202606   1.79B
             ^ has NORMALIZED_TITLE, ROLE_K17000, IS_BAD_USER.
               The ROUTED cut lacks all three.

  users      ROUTED_DATA_SHARE.DATA.INDIVIDUAL_USERS_202606           707M
             ^ NOT the SNOWFLAKE one. SNOWFLAKE.INDIVIDUAL_USERS_202606
               is BROKEN: 0 rows, and carries the *skills* schema under a
               users name. Query it and you get silent empty results.

  certs      SNOWFLAKE_DATA_SHARE.DATA.INDIVIDUAL_CERTIFICATIONS_202606  224M
  projects   SNOWFLAKE_DATA_SHARE.DATA.INDIVIDUAL_PROJECTS_202606         55M

  skills     EXCLUDED. 11.2B rows / 262GB, in a share (=> unclusterable,
             no pruning). Every skills query is a full scan. And the data is
             undated, unverifiable self-claims that people stop maintaining
             around year eight — exactly the cohort we hire.

JOIN HAZARD (silent, will not error):
  users/positions/certs USER_ID = TEXT
  skills                USER_ID = NUMBER
  Snowflake returns ZERO ROWS on the mismatch. It does not raise.
  Irrelevant while skills stays excluded — documented so it stays that way.
"""
from __future__ import annotations
import re
from dataclasses import dataclass

from .contracts import RetrievalPlan, HardGate, FilterExclusion

POSITIONS = "SNOWFLAKE_DATA_SHARE.DATA.INDIVIDUAL_POSITIONS_202606"
USERS     = "ROUTED_DATA_SHARE.DATA.INDIVIDUAL_USERS_202606"
CERTS     = "SNOWFLAKE_DATA_SHARE.DATA.INDIVIDUAL_CERTIFICATIONS_202606"
PROJECTS  = "SNOWFLAKE_DATA_SHARE.DATA.INDIVIDUAL_PROJECTS_202606"

TEMPLATE_VERSION = "v1.0.0"


@dataclass
class CompiledQuery:
    sql: str
    binds: dict
    template_version: str
    plan_fingerprint: str


# ─────────────────────────────────────────────────────────────
# Title regex — ANCHORED
# ─────────────────────────────────────────────────────────────

def build_title_regex(terms: list[str]) -> str:
    r"""
    Word-anchored, Snowflake-safe.

    The documented production bug:  '%EMI%'  matched  "s-EMI-conductors"
    -> 568 false hits. Substring matching in a title field is a defect, so we
    still anchor with \b.

    CRITICAL FIX (Snowflake regex engine, RE2-based):
      Python's re.escape() escapes SPACES as '\ '. Snowflake's REGEXP_LIKE does
      NOT accept '\ ' — the pattern compiles to something that matches NOTHING,
      with no error. That silently returned 0 candidates for every multi-word
      title like "machine learning engineer".

      Fix: escape only true regex metacharacters, and leave spaces literal.
      A space in a title is just a space.

    Terms are validated as literals upstream (HardGate.no_regex_injection), so
    they contain no metacharacters anyway — this escaping is belt-and-braces.
    """
    if not terms:
        raise ValueError("title_terms cannot be empty — that is a no-op gate")

    def esc(t: str) -> str:
        # escape only chars that are regex-special in RE2; keep spaces literal
        out = []
        for ch in t.lower().strip():
            if ch in r".^$*+?()[]{}|\\":
                out.append("\\" + ch)
            else:
                out.append(ch)          # spaces, letters, digits, hyphens pass through
        return "".join(out)

    alts = "|".join(esc(t) for t in terms)
    # \b works in Snowflake RE2. Multi-word alternatives now match correctly:
    #   .*\b(data scientist|machine learning engineer)\b.*
    return r".*\b(" + alts + r")\b.*"


# ─────────────────────────────────────────────────────────────
# TEMPLATE 1 — The gate. Six conditions. Never more.
# ─────────────────────────────────────────────────────────────

GATE_TEMPLATE = f"""
SELECT DISTINCT p.USER_ID
FROM {POSITIONS} p
WHERE p.COUNTRY = %(country)s
  AND p.ENDDATE IS NULL
  AND COALESCE(p.IS_BAD_USER, 'false') != 'true'
  {{city_clause}}
  AND p.SENIORITY BETWEEN %(sen_min)s AND %(sen_max)s
  AND REGEXP_LIKE(LOWER(p.JOBTITLE_RAW), %(title_regex)s)
"""
# NOTE on COALESCE(IS_BAD_USER,'false'):
#   A later internal doc proposed dropping this "for pruning performance".
#   That is WRONG and would introduce a silent recall leak: if IS_BAD_USER
#   IS NULL, then `IS_BAD_USER != 'true'` evaluates to NULL, and the row is
#   DROPPED. COALESCE keeps it. We take the scan cost. Correctness first.


def compile_gate(plan: RetrievalPlan) -> CompiledQuery:
    g: HardGate = plan.hard_gate
    binds = {
        "country":     g.country,
        "sen_min":     g.seniority_min,
        "sen_max":     g.seniority_max,
        "title_regex": build_title_regex(g.title_terms),
    }
    city_clause = ""
    if g.city:
        city_clause = "AND p.CITY = %(city)s"
        binds["city"] = g.city   # 'Bengaluru' — exact casing CONFIRMED against data

    sql = GATE_TEMPLATE.format(city_clause=city_clause)
    fp = f"{g.country}|{g.city}|{g.seniority_min}-{g.seniority_max}|{'+'.join(sorted(g.title_terms))}"
    return CompiledQuery(sql, binds, TEMPLATE_VERSION, fp)


# ─────────────────────────────────────────────────────────────
# TEMPLATE 2 — Recall diagnostics. THE differentiator.
# ─────────────────────────────────────────────────────────────

FUNNEL_TEMPLATE = f"""
SELECT
  COUNT(DISTINCT USER_ID) AS step_a_country_active,

  COUNT(DISTINCT CASE WHEN {{city_pred}} THEN USER_ID END)
    AS step_b_city,

  COUNT(DISTINCT CASE WHEN {{city_pred}}
                       AND SENIORITY BETWEEN %(sen_min)s AND %(sen_max)s
                  THEN USER_ID END)
    AS step_c_seniority,

  COUNT(DISTINCT CASE WHEN {{city_pred}}
                       AND SENIORITY BETWEEN %(sen_min)s AND %(sen_max)s
                       AND REGEXP_LIKE(LOWER(JOBTITLE_RAW), %(title_regex)s)
                  THEN USER_ID END)
    AS step_d_title
FROM {POSITIONS}
WHERE COUNTRY = %(country)s
  AND ENDDATE IS NULL
  AND COALESCE(IS_BAD_USER, 'false') != 'true'
"""


def compile_funnel(plan: RetrievalPlan) -> CompiledQuery:
    """
    One query. Tells the recruiter exactly how many people each filter destroyed.

    Real output, Flipkart Senior Staff DS / Bengaluru:
        a  country+active   54,302,248
        b  + city            5,511,482   -48,790,766
        c  + seniority         666,883    -4,844,599
        d  + title              2,889      -663,994   <-- 231x in ONE regex

    663,994 people deleted by one line. Some of them could do the job.
    Every other tool on the market hides this. That is the pitch.
    """
    g = plan.hard_gate
    binds = {
        "country":     g.country,
        "sen_min":     g.seniority_min,
        "sen_max":     g.seniority_max,
        "title_regex": build_title_regex(g.title_terms),
    }
    if g.city:
        city_pred = "CITY = %(city)s"
        binds["city"] = g.city
    else:
        city_pred = "TRUE"

    sql = FUNNEL_TEMPLATE.format(city_pred=city_pred)
    return CompiledQuery(sql, binds, TEMPLATE_VERSION, "funnel")


def parse_funnel(row: dict, plan: RetrievalPlan) -> list[FilterExclusion]:
    a = row["STEP_A_COUNTRY_ACTIVE"]
    b = row["STEP_B_CITY"]
    c = row["STEP_C_SENIORITY"]
    d = row["STEP_D_TITLE"]
    g = plan.hard_gate
    return [
        FilterExclusion(filter_name=f"country={g.country}, currently employed",
                        excluded=0, remaining=a),
        FilterExclusion(filter_name=f"city={g.city}",
                        excluded=a - b, remaining=b),
        FilterExclusion(filter_name=f"seniority {g.seniority_min}-{g.seniority_max}",
                        excluded=b - c, remaining=c),
        FilterExclusion(filter_name=f"title matches {g.title_terms}",
                        excluded=c - d, remaining=d),
    ]


# ─────────────────────────────────────────────────────────────
# TEMPLATE 3 — Evidence corpus
# ─────────────────────────────────────────────────────────────
#
# Coverage measured on the GATED POOL, not globally. This distinction is the
# single most important empirical finding in the project:
#
#   source              global      gated pool (n=1,248 senior)
#   users.summary        ~25%          69.2%    <-- 2.8x richer
#   position.description  33%          61.8%    <-- 1.9x richer
#   certifications       100%          25.2%
#   projects              79%           7.9%    <-- thesis DEAD
#
# The prior team read the GLOBAL stats, concluded descriptions were "empty for
# nearly every profile", and threw the corpus away. On the population they
# actually search, it is the richest signal they have.
#
# And projects — which looked like the find at 79% globally — collapses to 7.9%
# on senior hires. Seniors don't fill in the projects section. Tested, dropped.

EVIDENCE_TEMPLATE = f"""
WITH gate AS (
    {{gate_sql}}
),
pos AS (
    SELECT
        p.USER_ID,
        MAX(CASE WHEN p.ENDDATE IS NULL THEN p.JOBTITLE_RAW   END) AS current_title,
        MAX(CASE WHEN p.ENDDATE IS NULL THEN p.COMPANY_CLEANED END) AS current_company,
        MAX(CASE WHEN p.ENDDATE IS NULL THEN p.SENIORITY       END) AS seniority,
        MIN(p.SENIORITY)                                            AS seniority_first,
        MIN(TRY_TO_DATE(p.STARTDATE))                               AS career_start,
        LISTAGG(DISTINCT p.JOBTITLE_RAW,    ' | ') WITHIN GROUP (ORDER BY p.JOBTITLE_RAW)
            AS title_history,
        LISTAGG(DISTINCT p.COMPANY_CLEANED, ' | ') WITHIN GROUP (ORDER BY p.COMPANY_CLEANED)
            AS company_history,
        LISTAGG(DISTINCT
            CASE WHEN LENGTH(TRIM(p.DESCRIPTION)) > 100
                 THEN LEFT(p.DESCRIPTION, 800) END, ' ||| ')
            AS position_descriptions
    FROM {POSITIONS} p
    JOIN gate g ON g.USER_ID = p.USER_ID
    GROUP BY p.USER_ID
),
usr AS (
    SELECT u.USER_ID, u.TITLE AS headline,
           -- CRITICAL: 89% of SUMMARY rows are non-NULL but the MEDIAN is 0 chars.
           -- They are stored EMPTY STRINGS, not NULLs. `IS NOT NULL` lets ~64%
           -- junk through. Must test LENGTH(TRIM(...)).
           CASE WHEN LENGTH(TRIM(u.SUMMARY)) > 50 THEN u.SUMMARY END AS summary
    FROM {USERS} u
    JOIN gate g ON g.USER_ID = u.USER_ID
),
crt AS (
    SELECT c.USER_ID,
           LISTAGG(DISTINCT c.CERT_NAME, ' | ') WITHIN GROUP (ORDER BY c.CERT_NAME) AS certs
    FROM {CERTS} c
    JOIN gate g ON g.USER_ID = c.USER_ID
    GROUP BY c.USER_ID
),
prj AS (
    SELECT pr.USER_ID,
           LISTAGG(DISTINCT pr.PROJ_NAME || ': ' || LEFT(COALESCE(pr.DESCRIPTION,''), 300),
                   ' ||| ') AS projects
    FROM {PROJECTS} pr
    JOIN gate g ON g.USER_ID = pr.USER_ID
    WHERE LENGTH(TRIM(pr.DESCRIPTION)) > 50
    GROUP BY pr.USER_ID
)
SELECT
    p.USER_ID,
    p.current_title, p.current_company, p.seniority,
    p.seniority - p.seniority_first                          AS seniority_progression,
    ROUND(DATEDIFF(month, p.career_start, CURRENT_DATE)/12.0, 1) AS years_experience,
    p.title_history, p.company_history, p.position_descriptions,
    u.headline, u.summary,
    c.certs, pj.projects
FROM pos p
LEFT JOIN usr u  ON u.USER_ID  = p.USER_ID
LEFT JOIN crt c  ON c.USER_ID  = p.USER_ID
LEFT JOIN prj pj ON pj.USER_ID = p.USER_ID
"""
# LEFT JOINs to pre-aggregated CTEs, never to raw tables. Joining raw
# certs+projects directly fans out: one user with 5 certs and 3 projects
# becomes 15 rows, and every COUNT downstream is silently wrong.


def compile_evidence(plan: RetrievalPlan) -> CompiledQuery:
    gate = compile_gate(plan)
    sql = EVIDENCE_TEMPLATE.format(gate_sql=gate.sql.strip())
    return CompiledQuery(sql, gate.binds, TEMPLATE_VERSION, gate.plan_fingerprint)


# ─────────────────────────────────────────────────────────────
# Validation gates — all must pass before anything executes
# ─────────────────────────────────────────────────────────────

def validate(q: CompiledQuery) -> None:
    """Fail closed. A query that doesn't pass here never reaches Snowflake."""
    banned = ["DROP", "DELETE", "UPDATE", "INSERT", "MERGE", "CREATE",
              "ALTER", "GRANT", "TRUNCATE", "COPY"]
    upper = q.sql.upper()
    for kw in banned:
        if re.search(rf"\b{kw}\b", upper):
            raise ValueError(f"SECURITY: mutation keyword {kw!r} in generated SQL")

    if ";" in q.sql.strip().rstrip(";"):
        raise ValueError("SECURITY: statement stacking detected")

    # Every %(name)s in the SQL must have a bind. No exceptions.
    needed = set(re.findall(r"%\((\w+)\)s", q.sql))
    missing = needed - set(q.binds)
    if missing:
        raise ValueError(f"unbound parameters: {missing}")

    if not q.sql.strip().upper().startswith(("SELECT", "WITH")):
        raise ValueError("SECURITY: query is not read-only")


# ─────────────────────────────────────────────────────────────
# AGENT 2 — "explain why these tables and filters"
# ─────────────────────────────────────────────────────────────

def explain_plan(plan: RetrievalPlan) -> str:
    """
    Agent 2's schema-reasoning output: WHY these tables, WHY these filters.

    Deterministic — no LLM. The table choices and the filter/score split are
    architectural decisions, not per-JD guesses, so the explanation is stable.
    """
    g = plan.hard_gate
    lines = [
        "AGENT 2 — DATABASE INTELLIGENCE: why this query looks the way it does",
        "",
        "TABLES SELECTED (and why):",
        f"  positions  {POSITIONS}",
        "     Primary entity. Has NORMALIZED_TITLE, SENIORITY, IS_BAD_USER, and",
        "     the dated employment record. The gate lives here.",
        f"  users      {USERS}",
        "     For headline + summary text. NOTE: the SNOWFLAKE cut of this table",
        "     is broken (0 rows), so we join the ROUTED cut. Cross-DB join on USER_ID.",
        f"  certs      {CERTS}",
        "     Third-party-issued signal for the ranker (T2).",
        f"  projects   {PROJECTS}",
        "     Dated project evidence (T5). Present for only ~8% of seniors, so bonus-only.",
        "",
        "TABLE DELIBERATELY EXCLUDED:",
        "  individual_skills — 11.2B rows / 262GB, in a share so it cannot be",
        "     clustered; every query is a full scan. And skill tags are undated,",
        "     unverifiable self-claims. Excluded for both cost and trust.",
        "",
        "HARD FILTERS (these EXCLUDE people — kept to exactly 6):",
        f"  COUNTRY = {g.country!r}          — non-negotiable geography",
        f"  CITY = {g.city!r}                — location (relaxable; keys on current employer)",
        "  ENDDATE IS NULL              — currently employed only",
        "  COALESCE(IS_BAD_USER,'false') != 'true'  — data-quality flag, COALESCE keeps NULLs",
        f"  SENIORITY {g.seniority_min}-{g.seniority_max}              — level band, generous by design",
        f"  REGEXP_LIKE(title, ...)     — {len(g.title_terms)} word-anchored terms, OR'd",
        "",
        "WHY EVERYTHING ELSE IS A SCORE, NOT A FILTER:",
        "  Skills, tools, education, certs, domain, years — all extracted from the",
        "  JD, all passed to the ranker as WEIGHTED SIGNALS. None of them filter.",
        "  Every added filter multiplies recall loss geometrically: the documented",
        "  failure was 7 filters turning 79 good candidates into 11 (0.7^7 ~= 8%).",
        "",
        "VALIDATION BEFORE EXECUTION:",
        "  - parameterized binds only (zero SQL-injection surface)",
        "  - read-only assertion (SELECT/WITH only; mutation keywords rejected)",
        "  - no statement stacking",
        "  - every bind present",
    ]
    return "\n".join(lines)
