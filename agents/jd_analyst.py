"""
jd_analyst.py — Agent 1. The ONLY place raw JD text meets an LLM.

This agent exists so that JD FORMAT CHAOS IS ABSORBED HERE and nowhere else.

    any JD (LinkedIn / Workday / Word doc / an email / a Slack message)
        -> [LLM]
        -> RetrievalPlan   (rigid Pydantic schema, `extra="forbid"`)
        -> [DETERMINISTIC] templates
        -> parameterized SQL

A new JD template changes NOTHING downstream. That is the entire payoff of not
doing text-to-SQL: the generative surface is confined to one node, and its
output is validated data, not executable code.

THE ONE RULE THIS AGENT MUST NOT BREAK
--------------------------------------
It is forbidden from putting anything in the hard gate except the 6 allowed
fields. "11+ years", "PhD preferred", "GenAI experience", "e-commerce
background" are ALL rank signals. None of them are filters.

Why, concretely — measured on this exact JD:

    India + currently employed          54,302,248
    + city = Bengaluru                   5,511,482
    + seniority 5-7                        666,883
    + title regex                            2,889

Three filters. 18,000x reduction. A FOURTH filter — say, "11+ years" — would
have cut this to a few hundred, and every candidate it removed would be gone
permanently, invisibly, with no way to know whether they were any good.

The documented production failure: seven stacked filters at ~70% pass-rate each
= 0.7^7 ~= 8% survival. Of 79 candidates ALREADY VALIDATED AS GOOD, eleven
survived. Nobody noticed, because the output looked clean.

Filtering is destructive and irreversible. Ranking is not. If the gate returns
5,000 people, rank them and show 40 — you lose nothing. If the gate returns 40
because you filtered to 40, you have thrown away everyone else forever.
"""
from __future__ import annotations
import json

from core.contracts import RetrievalPlan, ALLOWED_GATE_FIELDS

PROMPT_VERSION = "jd_analyst_v1"

SYSTEM_PROMPT = f"""\
You convert a job description — in ANY format — into a structured RetrievalPlan
for a candidate search over a labor-market database.

# THE MOST IMPORTANT RULE

You are allowed to put exactly SIX things in `hard_gate`:
    {sorted(ALLOWED_GATE_FIELDS)}

Nothing else. Ever.

`hard_gate` becomes a SQL WHERE clause. Every condition you add there DESTROYS
candidates permanently and silently. There is no way to get them back and no way
to know whether they were qualified.

Everything else — years of experience, degrees, specific technologies, domain
background, company pedigree, certifications, "must have GenAI", "PhD preferred"
— goes in `rank_signals`, where it becomes a SCORE.

The difference in practice:
    "11+ years" as a FILTER  -> a 10.5-year candidate who owned Search ranking
                                at Amazon is DELETED. You never see them.
    "11+ years" as a SCORE   -> they rank slightly lower on one dimension and
                                still surface if the rest is strong.

The second is correct. A years-of-experience filter has never once improved a
search. If you feel tempted to add a filter to make the result set smaller:
DON'T. A large result set is fine. That is what the ranker is for.

# SENIORITY (1-7 scale, from the database)

    1-2  entry / individual contributor
    3-4  mid-level, senior IC
    5    staff / lead / principal-track
    6    senior staff / principal / director
    7    distinguished / VP / senior director

Map the JD's level to a BAND, and make the band generous — title inflation is
wildly inconsistent across companies. "Senior Staff" at one company is "Staff"
at another and "Principal" at a third.

For a Senior Staff / 11+ years role: use 5-7, NOT 6-7.
Excluding 5 to be "precise" is exactly the conjunctive-collapse mistake.

# TITLE TERMS

Broad. 5-10 terms. These are OR'd and word-anchored (\\b...\\b).

Include adjacent titles that do the same job under a different name:
    "Data Scientist" also means: Machine Learning Engineer, Applied Scientist,
    Research Scientist, ML Scientist, Data Science.

Terms must be LITERAL WORDS. No regex, no wildcards, no metacharacters — those
are added by the deterministic layer, not by you.

Do not use single generic words that match everything ("engineer", "analyst",
"manager"). A term that matches everything is a no-op gate and it wastes the
one filter you get.

# JD QUALITY

Flag JDs that are unfillable by construction:
  - more than ~8 "required" items (historically yields near-zero matches)
  - contradictions (e.g. "PhD required" + "5 years experience")
  - unspecified sub-team where the sub-teams need genuinely different profiles
  - a laundry list of technologies with no indication of which matter

Say so BEFORE the search runs, not after it returns four people.

Return ONLY valid JSON. No preamble, no markdown fences.
"""


def build_prompt(jd_text: str) -> str:
    return f"""{SYSTEM_PROMPT}

=== JOB DESCRIPTION (any format) ===
{jd_text}
=== END ===

Return JSON exactly matching this schema:

{{
  "role_title": "...",
  "hard_gate": {{
    "country": "India",
    "city": "Bengaluru" | null,
    "active_only": true,
    "seniority_min": 5,
    "seniority_max": 7,
    "title_terms": ["data scientist", "machine learning", "..."]
  }},
  "rank_signals": {{
    "must_evidence":   [{{"label": "...", "weight": 0.0-1.0}}],
    "domain_bonus":    [{{"label": "...", "weight": 0.0-1.0}}],
    "strong_bonus":    [{{"label": "...", "weight": 0.0-1.0}}],
    "company_bonus":   ["..."],
    "negative_signals":["..."],
    "years_target":    11,
    "seniority_target": 6,

    "skills_required":  ["skills the JD marks as required/must-have"],
    "skills_preferred": ["skills the JD marks as nice-to-have/preferred"],
    "skills_expanded":  ["synonyms + related technologies you inferred"],
    "tools":            ["specific tools/frameworks named"],
    "certifications":   ["certs named or implied"],
    "education":        ["degree level / field, e.g. 'B.Tech CS', 'PhD Statistics'"],
    "domain":           ["business domains, e.g. 'e-commerce', 'payments', 'ADAS'"]
  }},
  "jd_quality": {{
    "score": 0.0-1.0,
    "flags": ["..."],
    "suggested_relaxations": ["..."]
  }},
  "plan_version": "v1"
}}
"""


def parse_plan(raw: str) -> RetrievalPlan:
    """
    Strict parse. `extra="forbid"` means a hallucinated gate field is a hard
    reject, not a silent pass-through. This is the security boundary — the LLM
    does not get to invent a filter column.
    """
    import re as _re
    txt = raw.strip()
    # tolerant fence stripping (Gemini sometimes wraps, sometimes doesn't)
    if txt.startswith("```"):
        txt = _re.sub(r"^```(?:json)?\s*", "", txt)
        txt = _re.sub(r"\s*```$", "", txt).strip()
    # salvage the outermost JSON object if the model added prose
    if not txt.startswith("{"):
        m = _re.search(r"\{.*\}", txt, _re.S)
        if m:
            txt = m.group(0)
    return RetrievalPlan.model_validate_json(txt.strip())


def analyze_jd(jd_text: str, *, retries: int = 2) -> RetrievalPlan:
    """
    Full Agent-1 step against the configured LLM (or mock), with a validation
    retry loop.

    Real LLMs occasionally return a plan that violates the strict schema — most
    often by putting an extra field in hard_gate (which is exactly what we must
    reject). Instead of failing, we feed the validation error back and let the
    model correct itself. This is what makes real-LLM extraction production-safe
    rather than fragile.
    """
    from agents import llm_client as llm
    from core import cache_manager

    # Check cache first
    cached = cache_manager.get_plan(jd_text)
    if cached:
        return cached

    prompt = build_prompt(jd_text)
    last_err = None
    for attempt in range(retries + 1):
        raw = llm.complete(SYSTEM_PROMPT, prompt)
        try:
            plan = parse_plan(raw)
            # Cache the successful plan
            cache_manager.save_plan(jd_text, plan)
            return plan
        except Exception as e:
            last_err = e
            # feed the error back so the model fixes ITS mistake, not ours
            prompt = (build_prompt(jd_text) +
                      f"\n\nYOUR PREVIOUS OUTPUT WAS REJECTED:\n{e}\n"
                      f"Fix it. Remember: hard_gate may contain ONLY these 6 keys — "
                      f"country, city, active_only, seniority_min, seniority_max, "
                      f"title_terms. Everything else goes in rank_signals. "
                      f"Return ONLY corrected JSON.")
    raise ValueError(f"Agent 1 failed after {retries+1} attempts. Last error: {last_err}")


# ─────────────────────────────────────────────────────────────
# Reference plan — the Flipkart Senior Staff DS JD.
# What a correct Agent-1 output looks like. Used as a regression fixture.
# ─────────────────────────────────────────────────────────────

FLIPKART_SENIOR_STAFF_DS = RetrievalPlan.model_validate({
    "role_title": "Senior Staff Data Scientist (G13) — Central Data Science, Flipkart",
    "hard_gate": {
        "country": "India",
        "city": "Bengaluru",
        "active_only": True,
        "seniority_min": 5,          # NOT 6 — title inflation is uneven
        "seniority_max": 7,
        "title_terms": [
            "data scientist", "data science", "machine learning",
            "ml engineer", "ml scientist", "applied scientist",
            "research scientist",
        ],
    },
    "rank_signals": {
        # NOTE: "11+ years" is HERE, not in the gate. This is the whole design.
        "must_evidence": [
            {"label": "shipped production ML/DS systems at scale (not notebooks/decks)", "weight": 1.0},
            {"label": "measurable business impact — owns a metric (GMV, CM, relevance)", "weight": 1.0},
            {"label": "technical ownership / set direction, not just executed it",       "weight": 0.9},
            {"label": "production Python + ML toolchain (PyTorch/TF, sklearn)",          "weight": 0.7},
        ],
        "domain_bonus": [
            {"label": "Search & Retrieval",        "weight": 0.9},
            {"label": "Recommendations",           "weight": 0.9},
            {"label": "Pricing & Promotions",      "weight": 0.9},
            {"label": "Ads & Monetisation",        "weight": 0.9},
            {"label": "Supply Chain & Planning",   "weight": 0.8},
            {"label": "Trust & Safety / Fraud",    "weight": 0.8},
            {"label": "Fintech & CX",              "weight": 0.7},
        ],
        "strong_bonus": [
            {"label": "GenAI in production — RAG, agents, LLM-as-judge, golden sets", "weight": 0.8},
            {"label": "re-architected a large-scale ML system from scratch",          "weight": 0.8},
            {"label": "Spark / Hive / distributed feature computation",               "weight": 0.6},
            {"label": "experimentation platform, A/B rigour, feature stores",         "weight": 0.6},
            {"label": "mentored senior ICs; raised team bar",                         "weight": 0.5},
            {"label": "public technical presence — papers, talks, OSS",               "weight": 0.4},
            {"label": "high-growth e-commerce / marketplace / consumer internet",     "weight": 0.7},
        ],
        "company_bonus": [
            "Flipkart", "Amazon", "Myntra", "Swiggy", "Zomato", "Meesho",
            "Google", "Microsoft", "Uber", "Walmart", "PhonePe", "Cred",
            "Ola", "Paytm", "Rapido", "Zepto", "Blinkit",
        ],
        "negative_signals": [
            "notebook-to-deck analytics with no production ownership",
            "BI/dashboarding only",
            "direction set for them — no evidence of choosing the problem",
        ],
        "years_target": 11,
        "seniority_target": 6,
    },
    "jd_quality": {
        "score": 0.72,
        "flags": [
            "Pod is UNSPECIFIED. Search vs Pricing vs Trust & Safety require "
            "materially different profiles. The JD lists 9 active areas and says "
            "'candidates are evaluated against the specific Pod' — but does not "
            "say which. Ranking must treat domain as a BONUS, not a requirement, "
            "or we will over-fit to the wrong Pod.",
            "'11+ years' plus 'or equivalent capability demonstrated through "
            "deployed systems' — the JD itself says years are not the bar. "
            "Reinforces that years belongs in rank_signals, never the gate.",
        ],
        "suggested_relaxations": [
            "If pool < 150: drop seniority_min to 4 (Staff-level ICs at strong "
            "companies frequently out-perform Senior Staff at weak ones).",
            "If pool < 150: add title terms 'data engineer', 'research engineer', "
            "'ai engineer', 'MLOps'.",
            "If pool < 150: relax city to include Pune/Hyderabad/NCR — the gate "
            "keys on CURRENT EMPLOYER LOCATION, which misses relocators entirely. "
            "This is a known recall leak in the gate design.",
        ],
    },
    "plan_version": "v1",
})
