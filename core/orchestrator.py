"""
orchestrator.py — The state machine.

This is a STATE MACHINE, not an autonomous agent loop. The distinction is
load-bearing:

  * Transitions are DETERMINISTIC. No LLM decides the next node.
  * Bounded: MAX_ROUNDS = 2. It cannot spin.
  * Refinement is RELAX-ONLY and HUMAN-GATED.
  * Every run persists the reproducibility quadruple
    (plan / template / prompt / rubric version) so any recommendation
    can be replayed exactly, months later.

An "agentic system" where the LLM picks the next step is a system whose
behavior you cannot test, whose cost you cannot bound, and whose output changes
between identical runs. Recruiters notice that immediately and stop trusting it.

  START
    -> [1] JD Analyst        (LLM)  -> RetrievalPlan
    -> HUMAN: review / edit plan
    -> [2] Query Planner     (deterministic) -> SQL -> Snowflake
    -> [5] Recall Auditor    (deterministic trigger)
         pool < 150      -> RELAX -> HUMAN approve -> re-run (max 2)
         pool > 20,000   -> WARN "gate may be a no-op" -> PROCEED ANYWAY
         else            -> PROCEED
    -> [3] Evidence Assembler (deterministic)
    -> [4] Ranking Judge      (LLM, batched, 2-model consensus)
    -> Top N, tiered A/B/C/D, with recall diagnostics attached
    -> HUMAN: accept / reject  -> feedback -> eval set
"""
from __future__ import annotations
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import uuid

from .contracts import (
    RetrievalPlan, RecallDiagnostic, CandidateEvidence, Scorecard,
    FilterExclusion, refinement_action, MAX_ROUNDS, TOO_FEW, NOOP_WARNING,
)
from . import query_planner as qp


class Node(str, Enum):
    JD_ANALYSIS   = "jd_analysis"
    HUMAN_PLAN    = "human_approve_plan"
    RETRIEVE      = "retrieve"
    RECALL_AUDIT  = "recall_audit"
    HUMAN_RELAX   = "human_approve_relaxation"
    EVIDENCE      = "assemble_evidence"
    RANK          = "rank"
    PRESENT       = "present"
    DONE          = "done"


@dataclass
class RunState:
    """
    Everything needed to replay this run EXACTLY.

    The prior production system could not answer "why did we recommend this
    person six months ago?" because none of this was persisted. Without it you
    have no audit trail, no regression test, and no way to attribute a change in
    output to a change in prompt vs. a change in data.
    """
    run_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    started_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    jd_text: str = ""
    plan: RetrievalPlan | None = None

    # reproducibility quadruple
    template_version: str = qp.TEMPLATE_VERSION
    prompt_version: str = "jd_analyst_v1"
    rubric_version: str = "rubric_v1"
    plan_fingerprint: str = ""

    round: int = 0
    funnel: list[FilterExclusion] = field(default_factory=list)
    pool_size: int = 0
    diagnostic: RecallDiagnostic | None = None

    evidence: list[CandidateEvidence] = field(default_factory=list)
    scorecards: list[Scorecard] = field(default_factory=list)

    node: Node = Node.JD_ANALYSIS
    history: list[str] = field(default_factory=list)
    needs_human: bool = False
    human_prompt: str = ""

    def log(self, msg: str) -> None:
        self.history.append(f"[round {self.round}] {msg}")


# ─────────────────────────────────────────────────────────────
# Node: RECALL AUDIT — the anti-collapse enforcement point
# ─────────────────────────────────────────────────────────────

def recall_audit(state: RunState) -> RunState:
    """
    Deterministic trigger. The LLM does NOT get to decide whether the results
    are "good enough" — that question is unanswerable without ground truth, and
    an LLM asked "can you find better candidates?" will always say yes. Always.
    Self-critique without an external signal is theater.

    So the trigger is arithmetic:
        pool < 150     -> RELAX  (the gate is destroying people)
        pool > 20,000  -> WARN   (the gate probably isn't gating)
        else           -> PROCEED

    And note what is NOT here: there is no branch that TIGHTENS the query.
    Not one. That is deliberate and it is the entire lesson of the post-mortem.
    """
    action, msg = refinement_action(state.pool_size)
    plan = state.plan
    assert plan is not None

    if action == "RELAX":
        state.diagnostic = RecallDiagnostic(
            funnel=state.funnel,
            final_pool=state.pool_size,
            verdict="TOO_FEW",
            message=msg,
            proposed_relaxations=plan.jd_quality.suggested_relaxations,
        )
        if state.round >= MAX_ROUNDS:
            state.log(f"pool={state.pool_size} still low, but MAX_ROUNDS reached. "
                      f"Proceeding — bounded is better than looping.")
            state.node = Node.EVIDENCE
            return state

        state.needs_human = True
        state.human_prompt = (
            f"Only {state.pool_size} candidates.\n\n"
            f"{_render_funnel(state.funnel)}\n\n"
            f"Proposed RELAXATIONS (never tightenings):\n"
            + "\n".join(f"  - {r}" for r in plan.jd_quality.suggested_relaxations)
            + "\n\n[Apply] [Show me who was excluded] [Proceed anyway]"
        )
        state.node = Node.HUMAN_RELAX
        return state

    if action == "WARN_NOOP":
        # NOT an error, and emphatically NOT a reason to add a filter.
        # Rank them. Show 40. Tell the recruiter the gate is loose.
        state.diagnostic = RecallDiagnostic(
            funnel=state.funnel,
            final_pool=state.pool_size,
            verdict="GATE_MAY_BE_NOOP",
            message=msg,
            proposed_relaxations=[],
        )
        state.log(f"pool={state.pool_size:,} — wide. Ranking anyway. NOT filtering.")
        state.node = Node.EVIDENCE
        return state

    state.diagnostic = RecallDiagnostic(
        funnel=state.funnel,
        final_pool=state.pool_size,
        verdict="OK",
        message=msg,
        proposed_relaxations=[],
    )
    state.log(f"pool={state.pool_size:,} healthy -> rank")
    state.node = Node.EVIDENCE
    return state


def _render_funnel(funnel: list[FilterExclusion]) -> str:
    """
    THE differentiator. Nobody else shows you who you are NOT seeing.

    Real output for the Flipkart JD:

        country=India, currently employed        54,302,248
        city=Bengaluru                            5,511,482   (-48,790,766)
        seniority 5-7                               666,883   (-4,844,599)
        title matches [...]                           2,889   (-663,994)

    663,994 human beings deleted by ONE regex. Some of them can do the job.
    Every competing tool hides this behind a clean result list.
    """
    lines = ["RECALL DIAGNOSTICS — who you are NOT seeing:"]
    for f in funnel:
        excl = f"  (-{f.excluded:,})" if f.excluded else ""
        lines.append(f"  {f.filter_name:<42} {f.remaining:>12,}{excl}")
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────
# Node: RELAXATION — only ever loosens
# ─────────────────────────────────────────────────────────────

def apply_relaxation(state: RunState, approved: list[str]) -> RunState:
    """
    Human-approved only. And structurally incapable of tightening:
    every operation here either WIDENS a band, ADDS a title term, or REMOVES
    a constraint. There is no code path that narrows anything.
    """
    plan = state.plan
    assert plan is not None
    g = plan.hard_gate
    state.round += 1

    for r in approved:
        low = r.lower()
        if "seniority" in low and g.seniority_min > 1:
            old = g.seniority_min
            g.seniority_min = max(1, g.seniority_min - 1)
            state.log(f"RELAX seniority_min {old} -> {g.seniority_min}")
        if "title" in low:
            extra = ["data engineer", "research engineer", "ai engineer", "mlops"]
            new = [t for t in extra if t not in g.title_terms]
            g.title_terms.extend(new[: 12 - len(g.title_terms)])
            state.log(f"RELAX title_terms += {new}")
        if "city" in low or "relocat" in low:
            g.city = None   # drop entirely; CURRENT-EMPLOYER-LOCATION is a leaky proxy
            state.log("RELAX city dropped — gate keyed on current employer location, "
                      "which silently excludes every willing relocator")

    state.needs_human = False
    state.node = Node.RETRIEVE
    return state


# ─────────────────────────────────────────────────────────────
# Node: PRESENT
# ─────────────────────────────────────────────────────────────

def present(state: RunState, top_n: int = 40) -> dict:
    """
    Tiered, not thresholded.

    Threshold-and-cut is how you get the 79 -> 11 collapse: a hard score floor
    combined with stacked filters destroys candidates who are strong on the
    dimensions you did not happen to filter on. Tiers preserve everyone and let
    the recruiter decide how deep to go.
    """
    ranked = sorted(state.scorecards, key=lambda s: -s.composite)
    tiers = {"A": [], "B": [], "C": [], "D": []}
    for sc in ranked:
        tiers[sc.tier].append(sc)

    low_conf = [s for s in ranked[:top_n] if s.confidence < 0.5]

    return {
        "run_id": state.run_id,
        "reproducibility": {
            "template_version": state.template_version,
            "prompt_version": state.prompt_version,
            "rubric_version": state.rubric_version,
            "plan_fingerprint": state.plan_fingerprint,
        },
        "pool_size": state.pool_size,
        "recall_diagnostics": _render_funnel(state.funnel),
        "diagnostic_verdict": state.diagnostic.verdict if state.diagnostic else None,
        "tier_counts": {k: len(v) for k, v in tiers.items()},
        "top": ranked[:top_n],
        "needs_human_review": low_conf,   # thin profiles — LOW CONFIDENCE, not low score
        "note": (
            f"{len(low_conf)} of the top {top_n} have low confidence — thin profiles, "
            f"scored on verified title/company history alone. Senior people stop "
            f"maintaining their profiles. That is missing INFORMATION, not missing "
            f"ABILITY. Review them; do not discard them."
        ),
    }
