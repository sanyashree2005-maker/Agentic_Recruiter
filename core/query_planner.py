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
# Title regex — ANCHORED & NORMALIZED
# ─────────────────────────────────────────────────────────────

SYNONYM_MAP = {
    "ml": ["machine learning"],
    "machine learning": ["ml"],
    "ds": ["data scientist", "data science"],
    "data scientist": ["ds"],
    "de": ["data engineer", "data engineering"],
    "data engineer": ["de"],
    "swe": ["software engineer", "software developer", "sde"],
    "sde": ["software engineer", "swe"],
    "pm": ["product manager", "product owner"],
    "product manager": ["pm"],
}


def normalize_title_terms(terms: list[str]) -> list[str]:
    """
    Remove grade/seniority tokens (senior, staff, lead, principal, sr., jr., II, etc.)
    to avoid double-filtering when a seniority band already handles levels.
    """
    to_remove = {
        "senior", "staff", "lead", "principal", "sr", "jr", "junior", "associate",
        "ii", "iii", "iv", "i", "v", "level", "grade", "g13", "g14", "g12", "group",
        "central", "lead-track", "principal-track"
    }
    normalized = []
    for t in terms:
        # Split by spaces/hyphens/underscores/slashes
        parts = re.split(r"[- /_]+", t.lower().strip())
        filtered = []
        for part in parts:
            w = part.strip(".,;:()[]{}")
            if w and w not in to_remove:
                filtered.append(w)
        if filtered:
            normalized.append(" ".join(filtered))
        else:
            normalized.append(t)  # fallback
    # Deduplicate while preserving order
    return list(dict.fromkeys(normalized))


def expand_synonyms(terms: list[str]) -> list[str]:
    """Expand terms using common abbreviations and equivalents."""
    expanded = list(terms)
    for t in terms:
        low = t.lower().strip()
        if low in SYNONYM_MAP:
            for syn in SYNONYM_MAP[low]:
                if syn not in expanded:
                    expanded.append(syn)
    return expanded


def build_title_regex(terms: list[str]) -> str:
    r"""
    Word-anchored, Snowflake-safe.

    Fix: escape only true regex metacharacters, and map spaces to [- /_]+.
    """
    if not terms:
        raise ValueError("title_terms cannot be empty — that is a no-op gate")

    # Step 1: Strip seniority tokens
    normalized = normalize_title_terms(terms)

    # Step 2: Expand synonyms
    expanded = expand_synonyms(normalized)

    def esc(t: str) -> str:
        # escape only chars that are regex-special in RE2; spaces become [- /_]+
        out = []
        for ch in t.lower().strip():
            if ch in r".^$*+?()[]{}|\\":
                out.append("\\" + ch)
            elif ch == " ":
                out.append(r"[- /_]+")
            else:
                out.append(ch)
        return "".join(out)

    alts = "|".join(esc(t) for t in expanded)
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
  AND (p.IS_BAD_USER IS NULL OR p.IS_BAD_USER != 'true')
  {{city_clause}}
  AND p.SENIORITY BETWEEN %(sen_min)s AND %(sen_max)s
  AND REGEXP_LIKE(p.JOBTITLE_RAW, %(title_regex)s, 'i')
"""
# NOTE on (p.IS_BAD_USER IS NULL OR p.IS_BAD_USER != 'true'):
#   A later internal doc proposed dropping this "for pruning performance".
#   That is WRONG and would introduce a silent recall leak: if IS_BAD_USER
#   IS NULL, then `IS_BAD_USER != 'true'` evaluates to NULL, and the row is
#   DROPPED. The OR condition keeps it while avoiding COALESCE which disables
#   partition pruning. Correctness and performance together.


def build_skills_regex(skills: list[str]) -> str | None:
    if not skills:
        return None
    esc_skills = []
    for s in skills:
        parts = []
        for ch in s.lower().strip():
            if ch in r".^$*+?()[]{}|\\":
                parts.append("\\" + ch)
            elif ch == " ":
                parts.append(r"[- /_]+")
            else:
                parts.append(ch)
        esc_skills.append("".join(parts))
    return r".*\b(" + "|".join(esc_skills) + r")\b.*"


def compile_gate(plan: RetrievalPlan, strict_skills: bool = False) -> CompiledQuery:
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

    skills_regex = build_skills_regex(plan.rank_signals.skills_required) if strict_skills else None
    
    if skills_regex:
        binds["skills_regex"] = skills_regex
        sql = f"""
SELECT DISTINCT p.USER_ID
FROM {POSITIONS} p
LEFT JOIN {USERS} u ON u.USER_ID = p.USER_ID
WHERE p.COUNTRY = %(country)s
  AND p.ENDDATE IS NULL
  AND (p.IS_BAD_USER IS NULL OR p.IS_BAD_USER != 'true')
  {city_clause}
  AND p.SENIORITY BETWEEN %(sen_min)s AND %(sen_max)s
  AND REGEXP_LIKE(p.JOBTITLE_RAW, %(title_regex)s, 'i')
  AND (REGEXP_LIKE(COALESCE(p.DESCRIPTION, ''), %(skills_regex)s, 'i') OR REGEXP_LIKE(COALESCE(u.SUMMARY, ''), %(skills_regex)s, 'i'))
"""
    else:
        sql = GATE_TEMPLATE.format(city_clause=city_clause)

    fp = f"{g.country}|{g.city}|{g.seniority_min}-{g.seniority_max}|{'+'.join(sorted(g.title_terms))}|strict_skills={strict_skills}"
    return CompiledQuery(sql, binds, TEMPLATE_VERSION, fp)


# ─────────────────────────────────────────────────────────────
# TEMPLATE 2 — Recall diagnostics. THE differentiator.
# ─────────────────────────────────────────────────────────────

FUNNEL_TEMPLATE = f"""
SELECT
  APPROX_COUNT_DISTINCT(USER_ID) AS step_a_country_active,

  APPROX_COUNT_DISTINCT(CASE WHEN {{city_pred}} THEN USER_ID END)
    AS step_b_city,

  APPROX_COUNT_DISTINCT(CASE WHEN {{city_pred}}
                       AND SENIORITY BETWEEN %(sen_min)s AND %(sen_max)s
                  THEN USER_ID END)
    AS step_c_seniority,

  APPROX_COUNT_DISTINCT(CASE WHEN {{city_pred}}
                       AND SENIORITY BETWEEN %(sen_min)s AND %(sen_max)s
                       AND REGEXP_LIKE(JOBTITLE_RAW, %(title_regex)s, 'i')
                  THEN USER_ID END)
    AS step_d_title
FROM {POSITIONS}
WHERE COUNTRY = %(country)s
  AND ENDDATE IS NULL
  AND (IS_BAD_USER IS NULL OR IS_BAD_USER != 'true')
"""


def compile_funnel(plan: RetrievalPlan, strict_skills: bool = False) -> CompiledQuery:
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

    skills_regex = build_skills_regex(plan.rank_signals.skills_required) if strict_skills else None

    if skills_regex:
        binds["skills_regex"] = skills_regex
        sql = f"""
SELECT
  APPROX_COUNT_DISTINCT(p.USER_ID) AS step_a_country_active,

  APPROX_COUNT_DISTINCT(CASE WHEN {city_pred} THEN p.USER_ID END)
    AS step_b_city,

  APPROX_COUNT_DISTINCT(CASE WHEN {city_pred}
                       AND p.SENIORITY BETWEEN %(sen_min)s AND %(sen_max)s
                  THEN p.USER_ID END)
    AS step_c_seniority,

  APPROX_COUNT_DISTINCT(CASE WHEN {city_pred}
                       AND p.SENIORITY BETWEEN %(sen_min)s AND %(sen_max)s
                       AND REGEXP_LIKE(p.JOBTITLE_RAW, %(title_regex)s, 'i')
                  THEN p.USER_ID END)
    AS step_d_title,

  APPROX_COUNT_DISTINCT(CASE WHEN {city_pred}
                       AND p.SENIORITY BETWEEN %(sen_min)s AND %(sen_max)s
                       AND REGEXP_LIKE(p.JOBTITLE_RAW, %(title_regex)s, 'i')
                       AND (REGEXP_LIKE(COALESCE(p.DESCRIPTION, ''), %(skills_regex)s, 'i') OR REGEXP_LIKE(COALESCE(u.SUMMARY, ''), %(skills_regex)s, 'i'))
                  THEN p.USER_ID END)
    AS step_e_skills
FROM {POSITIONS} p
LEFT JOIN {USERS} u ON u.USER_ID = p.USER_ID
WHERE p.COUNTRY = %(country)s
  AND p.ENDDATE IS NULL
  AND (p.IS_BAD_USER IS NULL OR p.IS_BAD_USER != 'true')
"""
    else:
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
# TEMPLATE 2B — Title terms match count breakdown
# ─────────────────────────────────────────────────────────────

def compile_term_breakdown(plan: RetrievalPlan) -> CompiledQuery:
    """
    Compiles a single, highly efficient query to count matches per individual title term
    among candidates who have already passed the geography + seniority gates.
    """
    g = plan.hard_gate
    normalized = normalize_title_terms(g.title_terms)
    expanded = expand_synonyms(normalized)

    select_lines = []
    binds = {
        "country": g.country,
        "sen_min": g.seniority_min,
        "sen_max": g.seniority_max,
    }
    if g.city:
        binds["city"] = g.city
        city_clause = "AND CITY = %(city)s"
    else:
        city_clause = ""

    for i, term in enumerate(expanded):
        # Escaping only true metacharacters, spaces mapping to [- /_]+
        esc_parts = []
        for ch in term.lower().strip():
            if ch in r".^$*+?()[]{}|\\":
                esc_parts.append("\\" + ch)
            elif ch == " ":
                esc_parts.append(r"[- /_]+")
            else:
                esc_parts.append(ch)
        term_regex = r".*\b(" + "".join(esc_parts) + r")\b.*"
        bind_key = f"term_regex_{i}"
        binds[bind_key] = term_regex
        select_lines.append(
            f"  APPROX_COUNT_DISTINCT(CASE WHEN REGEXP_LIKE(JOBTITLE_RAW, %({bind_key})s, 'i') THEN USER_ID END) AS term_{i}"
        )

    select_clause = ",\n".join(select_lines)
    sql = f"""
SELECT
{select_clause}
FROM {POSITIONS}
WHERE COUNTRY = %(country)s
  AND ENDDATE IS NULL
  AND (IS_BAD_USER IS NULL OR IS_BAD_USER != 'true')
  {city_clause}
  AND SENIORITY BETWEEN %(sen_min)s AND %(sen_max)s
"""
    return CompiledQuery(sql, binds, TEMPLATE_VERSION, "term_breakdown")


def parse_term_breakdown(row: dict, plan: RetrievalPlan) -> dict[str, int]:
    g = plan.hard_gate
    normalized = normalize_title_terms(g.title_terms)
    expanded = expand_synonyms(normalized)
    breakdown = {}
    for i, term in enumerate(expanded):
        col_name = f"TERM_{i}"
        val = row.get(col_name, 0)
        breakdown[term] = int(float(str(val).replace(",", ""))) if val is not None else 0
    return breakdown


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
    SELECT u.USER_ID, 
           MAX(u.TITLE) AS headline,
           -- CRITICAL: 89% of SUMMARY rows are non-NULL but the MEDIAN is 0 chars.
           -- They are stored EMPTY STRINGS, not NULLs. `IS NOT NULL` lets ~64%
           -- junk through. Must test LENGTH(TRIM(...)).
           MAX(CASE WHEN LENGTH(TRIM(u.SUMMARY)) > 50 THEN u.SUMMARY END) AS summary
    FROM {USERS} u
    JOIN gate g ON g.USER_ID = u.USER_ID
    GROUP BY u.USER_ID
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


def compile_evidence(plan: RetrievalPlan, strict_skills: bool = False) -> CompiledQuery:
    gate = compile_gate(plan, strict_skills=strict_skills)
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
        "  (IS_BAD_USER IS NULL OR IS_BAD_USER != 'true') — data-quality flag (prune-friendly)",
        f"  SENIORITY {g.seniority_min}-{g.seniority_max}              — level band, generous by design",
        f"  REGEXP_LIKE(title, ..., 'i')  — {len(g.title_terms)} word-anchored terms, case-insensitive",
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
