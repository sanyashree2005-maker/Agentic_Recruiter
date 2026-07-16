"""
agents/refinement.py — AGENT 4: Search Refinement.

Your spec: after ranking, critique the results, ask "can I find better
candidates?", propose alternative titles / adjacent skills, generate an improved
query, and rerun.

    Data Scientist  ->  also search: ML Engineer, Applied Scientist,
                                     Research Scientist, Analytics Scientist

This agent does exactly that — with ONE hard rule that comes from your own
production post-mortem:

    REFINEMENT ONLY WIDENS. It never narrows.

Alternative titles, adjacent skills, and emerging-tech synonyms are all
WIDENINGS — they ADD terms and RELAX bands. That fits your spec perfectly:
every example you gave ("ML Engineer", "AI Engineer", "Applied Scientist") is
an ADDITIONAL title to search, not a filter to add.

What this agent will NOT do: add an AND clause that shrinks the pool. That is
the move that turned 79 validated-good candidates into 11. If the pool is large,
the answer is to RANK, not to filter.

"Company layoffs / hiring trends / skill demand" from your spec are EXTERNAL
market signals — they are not in the Snowflake share. They're stubbed here as
ranking-feature hooks for a future data integration, not fabricated.
"""
from __future__ import annotations
from dataclasses import dataclass, field

from core.contracts import RetrievalPlan, RecallDiagnostic

# Curated alternative-title map. The LLM can extend this per-JD, but these are
# the safe, known equivalences that should never be missed.
ALT_TITLES = {
    "data scientist": ["ml engineer", "machine learning engineer", "applied scientist",
                       "research scientist", "analytics scientist", "ml scientist",
                       "data science"],
    "machine learning": ["ml engineer", "applied scientist", "research scientist",
                         "data scientist", "deep learning engineer"],
    "data analyst": ["business analyst", "bi analyst", "analytics", "insights analyst",
                     "reporting analyst"],
    "data engineer": ["analytics engineer", "etl developer", "data platform engineer",
                      "big data engineer"],
    "software engineer": ["software developer", "sde", "backend engineer",
                          "full stack engineer", "application developer"],
    "firmware": ["embedded engineer", "embedded software", "firmware developer",
                 "embedded systems"],
    "product manager": ["product management", "program manager", "product owner",
                        "group product manager"],
    "devops": ["sre", "site reliability engineer", "platform engineer",
               "infrastructure engineer"],
}

# Adjacent-skill expansion (your spec: "similar skills", "emerging technologies").
ADJACENT_SKILLS = {
    "pytorch": ["tensorflow", "jax", "deep learning"],
    "tensorflow": ["pytorch", "keras", "deep learning"],
    "spark": ["hadoop", "databricks", "distributed computing", "flink"],
    "genai": ["llm", "rag", "langchain", "agents", "prompt engineering"],
    "llm": ["genai", "rag", "fine-tuning", "transformers"],
    "aws": ["gcp", "azure", "cloud"],
    "kubernetes": ["docker", "containers", "helm"],
    "sql": ["snowflake", "bigquery", "redshift", "postgres"],
}


@dataclass
class RefinementProposal:
    """What Agent 4 hands the human to approve. WIDENINGS ONLY."""
    triggered: bool
    reason: str
    added_titles: list[str] = field(default_factory=list)
    added_skills: list[str] = field(default_factory=list)
    seniority_relaxation: tuple[int, int] | None = None   # (old_min, new_min)
    drop_city: bool = False
    external_signal_note: str = ""
    verdict: str = ""


def critique(plan: RetrievalPlan, pool_size: int,
             top_scores: list[float] | None = None) -> RefinementProposal:
    """
    Agent 4's core question: "can I find better candidates?"

    The honest answer depends on a SIGNAL, not on the LLM's optimism. An LLM
    asked "can you do better?" always says yes — so we trigger on arithmetic:

      * pool too small        -> widen (add titles, relax band, drop city)
      * scores all mediocre   -> widen (the good people are outside the gate)
      * pool healthy + strong -> stop. we found them. don't churn.
    """
    g = plan.hard_gate
    top_scores = top_scores or []
    strong = [s for s in top_scores if s >= 0.7]

    # ── decide whether refinement is even warranted ───────────
    too_few = pool_size < 150
    weak_results = bool(top_scores) and len(strong) < 5 and pool_size < 5000
    noop = pool_size > 20_000

    if not (too_few or weak_results):
        return RefinementProposal(
            triggered=False,
            reason=(f"Pool={pool_size:,}, {len(strong)} strong candidates in the "
                    f"top results. Good enough — refining further would only churn."),
            verdict="STOP — results are sufficient. Do not widen just to widen.",
        )

    # ── build WIDENINGS (never narrowings) ────────────────────
    prop = RefinementProposal(
        triggered=True,
        reason=("Too few candidates." if too_few else
                "Pool is fine but few strong matches — the better candidates are "
                "likely OUTSIDE the current title gate."),
    )

    # 1. alternative titles — your spec's headline feature
    current = set(g.title_terms)
    for term in g.title_terms:
        for canon, alts in ALT_TITLES.items():
            if canon in term or term in canon:
                for a in alts:
                    if a not in current:
                        prop.added_titles.append(a)
                        current.add(a)
    prop.added_titles = prop.added_titles[: 12 - len(g.title_terms)]  # respect the 12 cap

    # 2. seniority relaxation
    if g.seniority_min > 1 and too_few:
        prop.seniority_relaxation = (g.seniority_min, g.seniority_min - 1)

    # 3. drop city (known recall leak — keys on current employer location)
    if g.city and too_few:
        prop.drop_city = True

    # 4. external-signal HONESTY: your spec asks for layoffs/hiring-trends. Those
    #    are not in the share. Do not fabricate them.
    prop.external_signal_note = (
        "Requested external signals (company layoffs, hiring trends, skill demand) "
        "are NOT in the Snowflake share. They belong as RANKING FEATURES from an "
        "external provider (e.g. a layoffs feed, a job-postings index), added in a "
        "later integration — never as gate filters."
    )

    prop.verdict = (
        "WIDEN the search. Every change above ADDS candidates. Apply, then rerun "
        "the SQL. This is the only kind of refinement the system performs — "
        "narrowing is what turned 79 good candidates into 11 in production."
    )
    return prop


def apply_to_plan(plan: RetrievalPlan, prop: RefinementProposal) -> RetrievalPlan:
    """
    Produce the IMPROVED plan (your spec: "generate an improved SQL query").
    Returns a NEW plan; the caller re-runs sql_gen on it. Widenings only.
    """
    p = plan.model_copy(deep=True)
    g = p.hard_gate

    for t in prop.added_titles:
        if t not in g.title_terms and len(g.title_terms) < 12:
            g.title_terms.append(t)

    if prop.seniority_relaxation:
        g.seniority_min = prop.seniority_relaxation[1]

    if prop.drop_city:
        g.city = None

    # adjacent skills feed the RANKER, not the gate
    for s in plan.rank_signals.skills_required + plan.rank_signals.skills_preferred:
        for canon, adj in ADJACENT_SKILLS.items():
            if canon in s.lower():
                for a in adj:
                    if a not in p.rank_signals.skills_expanded:
                        p.rank_signals.skills_expanded.append(a)

    p.plan_version = plan.plan_version + "+refined"
    return p


def render(prop: RefinementProposal) -> str:
    L = ["=" * 70, "AGENT 4 — SEARCH REFINEMENT", "=" * 70, "", f"  {prop.reason}", ""]
    if not prop.triggered:
        L += [f"  VERDICT: {prop.verdict}", "=" * 70]
        return "\n".join(L)
    if prop.added_titles:
        L += ["  + Alternative titles to also search:",
              f"      {', '.join(prop.added_titles)}", ""]
    if prop.seniority_relaxation:
        o, n = prop.seniority_relaxation
        L += [f"  + Relax seniority_min: {o} -> {n}", ""]
    if prop.drop_city:
        L += ["  + Drop city filter (recall leak: keys on current employer location)", ""]
    L += [f"  NOTE: {prop.external_signal_note}", "",
          f"  VERDICT: {prop.verdict}", "=" * 70]
    return "\n".join(L)
