"""
contracts.py — The security boundary.

Every LLM output must parse into one of these models or it is REJECTED.
The LLM emits *data*. Deterministic code emits *SQL*. Nothing generative
ever touches the warehouse.

Design rule enforced structurally here:
    HardGate has exactly 6 fields. Nothing else can become a WHERE clause.
    Everything else lives in RankSignals and can only ever be a SCORE.

This is what prevents the conjunctive collapse (54M -> 1,248 in 3 filters;
79 known-good -> 11 survivors in the documented production failure).
"""
from __future__ import annotations
from enum import Enum
from typing import Literal
from pydantic import BaseModel, Field, field_validator, ConfigDict


# ─────────────────────────────────────────────────────────────
# 1. RETRIEVAL PLAN  (output of Agent 1: JD Analyst)
# ─────────────────────────────────────────────────────────────

# Allowlist. The LLM cannot invent a filter column. If it tries, we reject.
ALLOWED_GATE_FIELDS = {
    "country", "city", "active_only", "seniority_min",
    "seniority_max", "title_terms",
}


class HardGate(BaseModel):
    """
    The ONLY things that become a SQL WHERE clause.

    Deliberately tiny. Every field added here multiplies recall loss.
    Measured on the Flipkart Senior Staff DS JD:
        India + active              54,302,248
        + city=Bengaluru             5,511,482   (÷10)
        + seniority 5-7                666,883   (÷8)
        + title regex                    2,889   (÷231)
    Three filters, 18,000x reduction. A fourth would have shipped garbage.
    """
    model_config = ConfigDict(extra="forbid")  # reject unknown fields outright

    country: str
    city: str | None = None
    active_only: bool = True
    seniority_min: int = Field(ge=1, le=7)
    seniority_max: int = Field(ge=1, le=7)
    title_terms: list[str] = Field(
        min_length=1, max_length=12,
        description="OR'd together, word-anchored. Broad by design — this is "
                    "retrieval, not selection. The ranker does precision."
    )

    @field_validator("title_terms")
    @classmethod
    def no_regex_injection(cls, v: list[str]) -> list[str]:
        """
        Terms are LITERALS. We anchor and escape them ourselves.
        A term containing regex metachars is either an injection attempt or
        an LLM hallucinating syntax. Either way: reject.
        """
        bad = set(r".*+?[]{}()|^$\\")
        for t in v:
            if not t.strip():
                raise ValueError("empty title term")
            if any(c in bad for c in t):
                raise ValueError(f"regex metacharacter in literal term: {t!r}")
        return [t.lower().strip() for t in v]

    @field_validator("seniority_max")
    @classmethod
    def band_ordered(cls, v: int, info) -> int:
        lo = info.data.get("seniority_min")
        if lo is not None and v < lo:
            raise ValueError(f"seniority_max {v} < seniority_min {lo}")
        return v


class WeightedSignal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str
    weight: float = Field(ge=0.0, le=1.0)


class RankSignals(BaseModel):
    """
    Everything that is NOT a filter.

    "11+ years experience" lives HERE, not in HardGate. This is the single
    most important design decision in the system. A 10.5-year candidate with
    Search relevance ownership at Amazon should outrank a 12-year candidate
    doing dashboards — a years filter makes that impossible.
    """
    model_config = ConfigDict(extra="forbid")

    must_evidence: list[WeightedSignal] = Field(default_factory=list)
    domain_bonus: list[WeightedSignal] = Field(default_factory=list)
    strong_bonus: list[WeightedSignal] = Field(default_factory=list)
    company_bonus: list[str] = Field(default_factory=list)
    negative_signals: list[str] = Field(default_factory=list)
    years_target: int | None = None      # a SCORE, never a gate
    seniority_target: int | None = None

    # ── Agent-1 spec fields (extracted from JD, used by the ranker) ──
    # These are the structured facts the JD Analyzer identifies. They are
    # SCORING inputs, never filters — same rule as everything outside HardGate.
    skills_required: list[str] = Field(default_factory=list)
    skills_preferred: list[str] = Field(default_factory=list)
    skills_expanded: list[str] = Field(default_factory=list)   # synonyms + related tech
    tools: list[str] = Field(default_factory=list)
    certifications: list[str] = Field(default_factory=list)
    education: list[str] = Field(default_factory=list)
    domain: list[str] = Field(default_factory=list)


class JDQuality(BaseModel):
    """
    Half of enterprise JDs are unfillable by construction.
    Flag it BEFORE searching, not after returning 4 candidates.
    """
    model_config = ConfigDict(extra="forbid")
    score: float = Field(ge=0.0, le=1.0)
    flags: list[str] = Field(default_factory=list)
    suggested_relaxations: list[str] = Field(default_factory=list)


class RetrievalPlan(BaseModel):
    """Agent 1's complete output. Human-editable before execution."""
    model_config = ConfigDict(extra="forbid")

    role_title: str
    hard_gate: HardGate
    rank_signals: RankSignals
    jd_quality: JDQuality
    plan_version: str = "v1"


# ─────────────────────────────────────────────────────────────
# 2. EVIDENCE  (output of Agent 3: Evidence Assembler — deterministic)
# ─────────────────────────────────────────────────────────────

class Tier(str, Enum):
    """
    Provenance tiers. Coverage measured on the ACTUAL gated pool
    (n=1,248 senior hardware, Bengaluru) — NOT the global population.
    That distinction matters enormously: the global stats misled the
    previous team into dropping sources that are rich on senior hires.
    """
    T1_VERIFIED = "T1_VERIFIED"   # titles, companies, dates  ~100% — employment record
    T2_HIGH     = "T2_HIGH"       # certifications            ~25%  — third-party issued
    T3_MEDIUM   = "T3_MEDIUM"     # position.description      ~62%  — (global was 33%!)
                                  # users.title (headline)    ~96%
    T4_LOW      = "T4_LOW"        # users.summary             ~69%  — (global was ~25%!)
                                  # publications              niche
    T5_BONUS    = "T5_BONUS"      # projects                  ~8%   — thesis tested, failed


class EvidenceItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tier: Tier
    source: str            # "position.description", "users.summary", ...
    text: str
    date_hint: str | None = None   # T1/T2/T5 are DATED. T3/T4 mostly are not.


class CandidateEvidence(BaseModel):
    """
    What the judge sees. Assembled deterministically from Snowflake.
    Skills table (11.2B rows) is deliberately absent.
    """
    model_config = ConfigDict(extra="forbid")

    user_id: str
    current_title: str
    current_company: str
    seniority: int
    title_history: list[str] = Field(default_factory=list)
    company_history: list[str] = Field(default_factory=list)
    years_experience: float | None = None
    seniority_progression: int = 0     # e.g. 4 -> 6 = +2
    items: list[EvidenceItem] = Field(default_factory=list)

    @property
    def has_substantive_text(self) -> bool:
        """
        ~15% of the pool has NO text beyond titles/companies.
        They must be scored on T1 alone AND the system must SAY SO.
        A thin profile is a low-CONFIDENCE score, not a low score.
        Senior people stop maintaining profiles — that is not incompetence.
        """
        return any(i.tier in (Tier.T3_MEDIUM, Tier.T4_LOW) and len(i.text) > 100
                   for i in self.items)


# ─────────────────────────────────────────────────────────────
# 3. SCORECARD  (output of Agent 4: Ranking Judge)
# ─────────────────────────────────────────────────────────────

class Claim(BaseModel):
    """
    Every claim is GROUNDED. An ungrounded claim is a hallucinated
    qualification, which in recruiting means a real person is rejected
    for a reason that isn't true. Unciteable claims get stripped.
    """
    model_config = ConfigDict(extra="forbid")
    statement: str
    tier: Tier
    source: str
    quote: str = Field(max_length=200)   # must appear in the evidence


class SubScore(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dimension: str
    score: float = Field(ge=0.0, le=1.0)
    claims: list[Claim] = Field(default_factory=list)
    gap: str | None = None


class Scorecard(BaseModel):
    """
    Decomposed, NOT an opaque float.

    The previous production system emitted a single relevance score that
    correlated 0.37 with recruiter judgment. Its failure modes were only
    diagnosable in hindsight because nobody could see inside the number.
    Decomposition makes the failure mode visible at inspection time.
    """
    model_config = ConfigDict(extra="forbid")

    user_id: str
    tier: Literal["A", "B", "C", "D"]
    composite: float = Field(ge=0.0, le=1.0)
    subscores: list[SubScore]
    confidence: float = Field(ge=0.0, le=1.0)
    confidence_drivers: list[str] = Field(default_factory=list)
    summary: str = Field(max_length=400)
    missing: list[str] = Field(default_factory=list)


# ─────────────────────────────────────────────────────────────
# 4. RECALL DIAGNOSTICS  (Agent 5)
# ─────────────────────────────────────────────────────────────

class FilterExclusion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filter_name: str
    excluded: int
    remaining: int


class RecallDiagnostic(BaseModel):
    """
    THE differentiator. No competitor tells you who you are NOT seeing.

    Measured on the real funnel:
        india_active            -> 54,302,248
        + city                  ->  5,511,482  (excluded 48,790,766)
        + seniority             ->    666,883  (excluded  4,844,599)
        + title_regex           ->      2,889  (excluded    663,994)  <-- 231x

    That last line is the whole product. 663,994 people were deleted by one
    regex. Some were qualified. Showing this is what makes the tool honest.
    """
    model_config = ConfigDict(extra="forbid")

    funnel: list[FilterExclusion]
    final_pool: int
    verdict: Literal["OK", "TOO_FEW", "GATE_MAY_BE_NOOP"]
    message: str
    proposed_relaxations: list[str] = Field(default_factory=list)


# ─────────────────────────────────────────────────────────────
# 5. THE ANTI-COLLAPSE RULE  (enforced in code, not prose)
# ─────────────────────────────────────────────────────────────

TOO_FEW      = 150
NOOP_WARNING = 20_000
MAX_ROUNDS   = 2


def refinement_action(pool: int) -> tuple[str, str]:
    """
    Refinement NEVER tightens. This is the entire lesson of the production
    post-mortem, encoded as a function.

    The 7-filter "improvement" narrowed the query to make the list manageable.
    Result: of 79 candidates already validated as GOOD, 11 survived.
    Seven filters at ~70% pass-rate each = 0.7^7 ~= 8% survival.
    The good people were destroyed BY the narrowing, invisibly.

    If retrieval returns 5,000, that is not a problem — rank them and show 40.
    Ranking is recoverable. Filtering is not.
    """
    if pool < TOO_FEW:
        return "RELAX", (
            f"Only {pool} candidates. The gate is too tight — this is how "
            f"good candidates are silently destroyed. Propose RELAXATIONS."
        )
    if pool > NOOP_WARNING:
        return "WARN_NOOP", (
            f"{pool:,} candidates — the gate may not be gating (cf. '%Electronics%' "
            f"matching every silicon engineer in Bengaluru). Proceed and RANK; "
            f"do NOT add filters. Surface this to the recruiter as a diagnostic."
        )
    return "PROCEED", f"Pool of {pool:,} is healthy. Rank, do not filter."


assert refinement_action(50)[0] == "RELAX"
assert refinement_action(2889)[0] == "PROCEED"
assert refinement_action(80000)[0] == "WARN_NOOP"
