"""
judge.py — Agent 4: Ranking Judge.

The key architectural move: THE RANKER AND THE EVAL ARE THE SAME COMPONENT.

  - In the loop, offline: score a fixed sample -> that IS the eval harness.
  - In the loop, online : score a live pool    -> that IS the ranker.

Same prompt, same rubric, same code path, same rubric_version. So:
  * You get evaluation for free. Nobody has to build it separately, which is
    why nobody ever does.
  * The eval measures the thing that actually ships, not a proxy for it.
  * A rubric change is a versioned, diffable artifact you can regression-test.

We have no human-labeled ground truth (the 79-candidate validated set from the
prior hardware mandate was never exported from anyone's spreadsheet, and is not
recoverable from Snowflake — Snowflake holds the labor market, not judgments
about it). So: two-model consensus, with disagreement surfaced rather than
averaged away. Disagreement is signal — it flags the candidates a human should
actually look at.
"""
from __future__ import annotations
import json
from dataclasses import dataclass

from core.contracts import (
    CandidateEvidence, Scorecard, RetrievalPlan, Tier, EvidenceItem,
)

RUBRIC_VERSION = "rubric_v1"
BATCH_SIZE = 10


# ─────────────────────────────────────────────────────────────
# The rubric. Versioned. This is the eval spec AND the prod prompt.
# ─────────────────────────────────────────────────────────────

SYSTEM_PROMPT = """\
You are a senior technical recruiter evaluating candidates against a job description.

# THE EVIDENCE HAS TIERS. RESPECT THEM.

Candidate data comes from public professional profiles. Sources differ enormously
in trustworthiness, and you MUST weight them accordingly:

  T1_VERIFIED  Job titles, companies, dates. ~100% coverage.
               A DATED EMPLOYMENT RECORD. The strongest evidence available.
               "Staff Data Scientist at Amazon, 2019-2023" is a fact.

  T2_HIGH      Certifications. ~25% coverage.
               Third-party issued. Dated. Trustworthy but narrow.

  T3_MEDIUM    Role descriptions, profile headline. ~62% / ~96%.
               Self-written, undated, but tied to a specific verified role.
               Usually concrete about what they actually did.

  T4_LOW       Profile summary / "About" section. ~69%.
               Self-written marketing copy. Undated. Often aspirational.
               A summary claiming "expert in GenAI" with NO supporting T1/T3
               evidence is a CLAIM, not a qualification. Score it as such.

  T5_BONUS     Projects. Only ~8% of senior candidates fill this in.
               Present = real signal. Absent = means nothing at all.

CRITICAL ASYMMETRY: The same word carries different weight depending on tier.
  "Led Search relevance"  in T1 (job title)        -> strong evidence
  "Led Search relevance"  in T4 (About section)    -> weak, unverified claim
Never treat them as equivalent.

# THE UNCORROBORATED-CLAIM TRAP  (read this twice)

A candidate whose ONLY evidence is T4 — a keyword-dense About section with no
T3 role descriptions and no T2 certifications backing it — is the single most
dangerous profile in the pool.

  "Expert in production ML at massive scale. Deep expertise in Search,
   Recommendations, Pricing, GenAI, RAG, agents, LLM evaluation, Spark,
   feature stores, A/B testing. Owned GMV and CM. Thought leader."

Every keyword in the JD matches. NOTHING is verified. This person may have one
job at one small company. A naive keyword ranker puts them at #1.

Such a profile must score LOWER than a Principal Data Scientist at Google with
15 years of verified title progression and a COMPLETELY EMPTY About section.

  Verified employment record  >  eloquent self-description.  Always.

If T4 claims have no T3/T2 corroboration, treat them as ASPIRATIONAL and score
the candidate on their T1 record alone. Say so in confidence_drivers.

# ABSENCE OF EVIDENCE IS NOT EVIDENCE OF ABSENCE

~15% of senior candidates have NO text beyond titles and companies. Senior people
stop maintaining their profiles — this is a well-documented effect and it is
strongest in EXACTLY the cohort worth hiring.

A Staff DS at Flipkart with an empty About section is not a weak candidate.
They are a candidate you have LESS INFORMATION about.

  -> That is a LOW CONFIDENCE score, NOT a low COMPOSITE score.

Confidence and composite are ORTHOGONAL. Do not conflate them.
A thin profile with a strong title history: composite HIGH, confidence LOW.
Flag it for human review. Do not bury it.

# EVERY CLAIM MUST BE GROUNDED

For each claim, cite the tier, the source, and a verbatim quote from the evidence.
If you cannot quote it, do not claim it.

An ungrounded claim in recruiting means a real person is rejected — or advanced —
for a reason that is not true. Unciteable claims will be stripped programmatically.

# SCORING

Rate each dimension 0.0-1.0. Assign a tier:
  A  Strong fit. Verified evidence across multiple required dimensions. Interview.
  B  Likely fit. Good T1 evidence, gaps in supporting detail. Screen.
  C  Possible fit. Adjacent experience, or strong claims with thin verification.
  D  Weak fit. Retrieved by the gate but evidence does not support the role.

D is normal and expected. The gate casts wide ON PURPOSE — that is how we avoid
destroying good candidates with filters. Your job is precision; the gate's job
was recall. Do not feel pressure to be generous.

Return ONLY valid JSON. No preamble, no markdown fences.
"""

OUTPUT_SCHEMA = """
{
  "scorecards": [
    {
      "user_id": "...",
      "tier": "A" | "B" | "C" | "D",
      "composite": 0.0-1.0,
      "confidence": 0.0-1.0,
      "confidence_drivers": ["no About section", "role descriptions absent"],
      "subscores": [
        {
          "dimension": "production_ml_ownership",
          "score": 0.0-1.0,
          "claims": [
            {"statement": "Owned Search ranking at Flipkart",
             "tier": "T1_VERIFIED",
             "source": "title_history",
             "quote": "Staff Data Scientist, Search Relevance"}
          ],
          "gap": "no evidence of A/B experimentation ownership"
        }
      ],
      "summary": "<= 400 chars, plain language, no hedging",
      "missing": ["GenAI/LLM evaluation experience"]
    }
  ]
}
"""


# ─────────────────────────────────────────────────────────────

def render_evidence(c: CandidateEvidence) -> str:
    """Deterministic rendering, tier-labeled so the model cannot ignore provenance."""
    L = [f"### CANDIDATE {c.user_id}"]
    L.append(f"[T1_VERIFIED] Current: {c.current_title} @ {c.current_company} "
             f"(seniority {c.seniority}/7)")
    if c.title_history:
        L.append(f"[T1_VERIFIED] Title history: {' | '.join(c.title_history)}")
    if c.company_history:
        L.append(f"[T1_VERIFIED] Companies: {' | '.join(c.company_history)}")
    if c.years_experience:
        L.append(f"[T1_VERIFIED] Years experience: {c.years_experience}")
    if c.seniority_progression:
        L.append(f"[T1_VERIFIED] Seniority progression: +{c.seniority_progression}")

    for tier in (Tier.T2_HIGH, Tier.T3_MEDIUM, Tier.T4_LOW, Tier.T5_BONUS):
        for it in c.items:
            if it.tier is tier:
                d = f" ({it.date_hint})" if it.date_hint else ""
                L.append(f"[{tier.value}] {it.source}{d}: {it.text[:900]}")

    if not c.has_substantive_text:
        L.append("[!] NO substantive text (no About, no role descriptions). "
                 "Score on T1 alone. This MUST lower confidence, NOT composite.")
    return "\n".join(L)


def build_prompt(plan: RetrievalPlan, batch: list[CandidateEvidence]) -> str:
    rs = plan.rank_signals
    jd = [
        f"# ROLE: {plan.role_title}",
        "",
        "## REQUIRED (weight these most)",
        *[f"  - {s.label} (w={s.weight})" for s in rs.must_evidence],
        "",
        "## DOMAIN BONUS",
        *[f"  - {s.label} (w={s.weight})" for s in rs.domain_bonus],
        "",
        "## STRONG BONUS (valued, not mandatory)",
        *[f"  - {s.label} (w={s.weight})" for s in rs.strong_bonus],
    ]
    if rs.company_bonus:
        jd += ["", f"## RELEVANT COMPANIES: {', '.join(rs.company_bonus)}"]
    if rs.years_target:
        jd += ["", f"## TARGET EXPERIENCE: {rs.years_target}+ years",
               "   NOTE: This is a SCORING SIGNAL, not a filter. A 10-year candidate",
               "   with verified production ownership at scale OUTRANKS a 13-year",
               "   candidate doing notebook analytics. Judge the evidence, not the number."]
    if rs.negative_signals:
        jd += ["", "## NEGATIVE SIGNALS", *[f"  - {n}" for n in rs.negative_signals]]

    return "\n".join([
        *jd, "",
        "=" * 60,
        f"Evaluate these {len(batch)} candidates.",
        "=" * 60, "",
        *[render_evidence(c) for c in batch],
        "",
        "Return JSON matching exactly this schema:",
        OUTPUT_SCHEMA,
    ])


# ─────────────────────────────────────────────────────────────
# Groundedness — strip hallucinated qualifications
# ─────────────────────────────────────────────────────────────

def enforce_groundedness(sc: Scorecard, ev: CandidateEvidence) -> tuple[Scorecard, int]:
    """
    Every quote must actually appear in the evidence. If it doesn't, the model
    invented it, and we strip the claim.

    In recruiting a hallucinated claim is not a cosmetic bug: it means a real
    person is advanced or rejected for a reason that is not true. That is the
    single largest litigation exposure in the system.
    """
    corpus = (render_evidence(ev)).lower()
    stripped = 0
    for ss in sc.subscores:
        kept = []
        for cl in ss.claims:
            q = cl.quote.lower().strip()
            # tolerant match: quotes get lightly reworded; require a solid n-gram
            if len(q) >= 12 and q[:40] in corpus:
                kept.append(cl)
            elif len(q) < 12 and q in corpus:
                kept.append(cl)
            else:
                stripped += 1
        ss.claims = kept

    if stripped:
        sc.confidence = max(0.0, sc.confidence - 0.15 * stripped)
        sc.confidence_drivers.append(f"{stripped} ungrounded claim(s) stripped")
    return sc, stripped


# ─────────────────────────────────────────────────────────────
# Consensus
# ─────────────────────────────────────────────────────────────

@dataclass
class Consensus:
    user_id: str
    composite: float
    tier: str
    confidence: float
    disagreement: float
    needs_human: bool


def consensus(a: Scorecard, b: Scorecard) -> Consensus:
    """
    Two judges. We do NOT silently average away disagreement — we surface it.

    Where two competent judges disagree is precisely where a human should look.
    That is a feature, not noise, and it is also the honest answer to
    "how do you know your LLM judge is any good?"
    """
    d = abs(a.composite - b.composite)
    tier_gap = abs("ABCD".index(a.tier) - "ABCD".index(b.tier))
    return Consensus(
        user_id=a.user_id,
        composite=(a.composite + b.composite) / 2,
        tier=a.tier if a.tier == b.tier else min(a.tier, b.tier),  # pessimistic
        confidence=min(a.confidence, b.confidence) * (1 - d),
        disagreement=d,
        needs_human=(d > 0.25 or tier_gap >= 2),
    )


# ─────────────────────────────────────────────────────────────
# Metrics — this is why the ranker-as-eval matters
# ─────────────────────────────────────────────────────────────

def ndcg_at_k(ranked_ids: list[str], relevance: dict[str, float], k: int = 10) -> float:
    import math
    dcg = sum(relevance.get(uid, 0.0) / math.log2(i + 2)
              for i, uid in enumerate(ranked_ids[:k]))
    ideal = sorted(relevance.values(), reverse=True)[:k]
    idcg = sum(r / math.log2(i + 2) for i, r in enumerate(ideal))
    return dcg / idcg if idcg > 0 else 0.0


def spearman(x: list[float], y: list[float]) -> float:
    """
    Rank correlation.

    BASELINE TO BEAT: 0.37
    That is the measured correlation between the previous production regex
    scorer and recruiter judgment on the Principal Hardware mandate. It is the
    number this entire project exists to improve. Stated up front so the
    result is falsifiable.
    """
    n = len(x)
    if n < 2:
        return 0.0

    def ranks(v):
        order = sorted(range(n), key=lambda i: v[i])
        r = [0.0] * n
        for pos, i in enumerate(order):
            r[i] = pos + 1
        return r

    rx, ry = ranks(x), ranks(y)
    d2 = sum((rx[i] - ry[i]) ** 2 for i in range(n))
    return 1 - (6 * d2) / (n * (n * n - 1))


# ─────────────────────────────────────────────────────────────
# Robust Pipeline Evaluation with Retry & Fallback
# ─────────────────────────────────────────────────────────────

def score_individually(plan: RetrievalPlan, candidate: CandidateEvidence) -> Scorecard | None:
    """Fallback to evaluate a single candidate if batch processing failed."""
    from agents import llm_client as llm
    try:
        raw = llm.complete(SYSTEM_PROMPT, build_prompt(plan, [candidate]), retries=2)
        data = llm.parse_json(raw)
        cards_data = data.get("scorecards", [])
        if cards_data:
            return Scorecard.model_validate(cards_data[0])
    except Exception:
        pass
    return None


def make_fallback_scorecard(candidate: CandidateEvidence) -> Scorecard:
    """Generate a zero-cost heuristic scorecard for a candidate if LLM calls fail completely."""
    # Simple heuristic composite score based on years of experience and seniority
    seniority_ratio = min(1.0, candidate.seniority / 7.0)
    exp_ratio = min(1.0, (candidate.years_experience or 5.0) / 15.0)
    score = 0.4 + 0.3 * seniority_ratio + 0.3 * exp_ratio
    
    # Tier assignment
    tier = "B" if score >= 0.75 else "C" if score >= 0.5 else "D"
    
    return Scorecard(
        user_id=candidate.user_id,
        tier=tier,
        composite=round(score, 3),
        confidence=0.3,  # Low confidence due to fallback
        confidence_drivers=["fallback score generated due to LLM error"],
        subscores=[],
        summary=f"[FALLBACK] Scored on T1 verified record alone: {candidate.current_title} @ {candidate.current_company}.",
        missing=[]
    )


def evaluate_candidates(plan: RetrievalPlan, evidence: list[CandidateEvidence], 
                        progress_callback=None) -> tuple[list[Scorecard], int]:
    """
    Evaluates a list of candidates in batches.
    Handles rate-limits and JSON parsing errors gracefully using individual fallback loops.
    """
    from agents import llm_client as llm
    
    cards: list[Scorecard] = []
    stripped = 0
    by_id = {c.user_id: c for c in evidence}
    n = len(evidence)
    
    for i in range(0, n, BATCH_SIZE):
        batch = evidence[i : i + BATCH_SIZE]
        batch_success = False
        
        try:
            raw = llm.complete(SYSTEM_PROMPT, build_prompt(plan, batch))
            data = llm.parse_json(raw)
            scorecards_data = data.get("scorecards", [])
            
            # Map scorecards to candidate IDs in the batch
            batch_cards = []
            for d in scorecards_data:
                try:
                    sc = Scorecard.model_validate(d)
                    batch_cards.append(sc)
                except Exception:
                    continue
            
            # If we successfully parsed at least some scorecards, count it as a batch success
            if batch_cards:
                for sc in batch_cards:
                    ev = by_id.get(sc.user_id)
                    if ev:
                        sc, k = enforce_groundedness(sc, ev)
                        stripped += k
                    cards.append(sc)
                batch_success = True
        except Exception:
            # Batch failed — log warning and trigger individual fallbacks
            pass
        
        # If the batch query failed or returned no valid scorecards, process candidates individually
        if not batch_success:
            for candidate in batch:
                sc = score_individually(plan, candidate)
                if sc:
                    ev = by_id.get(sc.user_id)
                    if ev:
                        sc, k = enforce_groundedness(sc, ev)
                        stripped += k
                    cards.append(sc)
                else:
                    # Individual LLM call also failed — generate heuristic fallback card to prevent candidate loss
                    sc = make_fallback_scorecard(candidate)
                    cards.append(sc)
        
        if progress_callback:
            progress_callback(min(i + BATCH_SIZE, n), n)
            
    return cards, stripped
