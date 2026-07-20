"""
evidence_builder.py — SQL rows -> CandidateEvidence. DETERMINISTIC.

This is where PROVENANCE TIERS GET ASSIGNED, and it is more important than it
looks. The judge can only respect provenance if this module labels it correctly.

The whole trust model of the system rests here:

    "Led Search relevance"  in a JOB TITLE (T1)  = a dated employment record
    "Led Search relevance"  in an ABOUT section (T4) = an unverified claim

Same words. Wildly different evidentiary weight. If this module flattens them
into one blob of text, the judge cannot tell them apart, and the system will
confidently recommend people whose only qualification is that they wrote it
about themselves.

COVERAGE — measured on the GATED pool (n=1,248 senior), NOT globally:

    source                 global   gated    tier
    titles + companies      100%    ~100%    T1  spine
    users.summary            25%     69.2%   T4  <- 2.8x richer than global!
    position.description     33%     61.8%   T3  <- 1.9x richer than global!
    certifications          100%     25.2%   T2
    projects                 79%      7.9%   T5  <- thesis tested, FAILED

The prior team read the GLOBAL numbers, concluded role descriptions were "empty
for nearly every profile", and discarded the corpus. On the population they
actually search, it is their single richest signal.
"""
from __future__ import annotations

from .contracts import CandidateEvidence, EvidenceItem, Tier
from core.logger import logger

MIN_SUMMARY_LEN = 50
MIN_DESC_LEN = 100
MIN_PROJ_LEN = 50


def _split(v: str | None, sep: str = " | ") -> list[str]:
    if not v or not v.strip():
        return []
    return [p.strip() for p in v.split(sep) if p.strip()]


def build(row: dict) -> CandidateEvidence:
    """
    One Snowflake row -> one CandidateEvidence.

    Snowflake DictCursor returns UPPERCASE keys.
    """
    items: list[EvidenceItem] = []

    # ── T2: certifications. Third-party issued, dated. 25% of the pool.
    if row.get("CERTS"):
        items.append(EvidenceItem(
            tier=Tier.T2_HIGH,
            source="certifications",
            text=row["CERTS"][:1200],
        ))

    # ── T3: position descriptions. 62% on the gated pool.
    #    Self-written, undated — but tied to a SPECIFIC VERIFIED ROLE, which is
    #    what makes them T3 and not T4. "What I did at Amazon 2019-2023" is
    #    anchored to a real employment record. An About section is not.
    desc = row.get("POSITION_DESCRIPTIONS")
    if desc and len(desc.strip()) > MIN_DESC_LEN:
        for i, chunk in enumerate(_split(desc, " ||| ")[:4]):
            if len(chunk) > MIN_DESC_LEN:
                items.append(EvidenceItem(
                    tier=Tier.T3_MEDIUM,
                    source=f"position.description[{i}]",
                    text=chunk[:900],
                ))

    # ── T3: headline. 96% coverage, but it's one line of self-branding.
    if row.get("HEADLINE"):
        items.append(EvidenceItem(
            tier=Tier.T3_MEDIUM,
            source="users.title (headline)",
            text=row["HEADLINE"][:300],
        ))

    # ── T4: About section. 69% on gated pool.
    #    ⚠️ TRAP: 89% of SUMMARY rows are non-NULL but the MEDIAN LENGTH IS 0.
    #    They are stored as EMPTY STRINGS, not NULLs. `IS NOT NULL` lets ~64%
    #    junk through. The SQL already filters on LENGTH(TRIM(...)) > 50;
    #    this is the second line of defence.
    summ = row.get("SUMMARY")
    if summ and len(summ.strip()) > MIN_SUMMARY_LEN:
        items.append(EvidenceItem(
            tier=Tier.T4_LOW,
            source="users.summary (About)",
            text=summ[:1500],
        ))

    # ── T5: projects. Only 7.9% of senior candidates.
    #    I predicted this would be the differentiator (79% globally). It is not.
    #    Senior engineers do not fill in the projects section — the same
    #    profile-decay effect that makes skills unreliable. Tested. Demoted to
    #    a bonus. PRESENT = real signal. ABSENT = means nothing at all.
    proj = row.get("PROJECTS")
    if proj and len(proj.strip()) > MIN_PROJ_LEN:
        items.append(EvidenceItem(
            tier=Tier.T5_BONUS,
            source="projects",
            text=proj[:900],
        ))

    return CandidateEvidence(
        user_id=str(row["USER_ID"]),
        current_title=row.get("CURRENT_TITLE") or "(unknown)",
        current_company=row.get("CURRENT_COMPANY") or "(unknown)",
        seniority=int(row.get("SENIORITY") or 0),
        title_history=_split(row.get("TITLE_HISTORY")),
        company_history=_split(row.get("COMPANY_HISTORY")),
        years_experience=float(row["YEARS_EXPERIENCE"]) if row.get("YEARS_EXPERIENCE") else None,
        seniority_progression=int(row.get("SENIORITY_PROGRESSION") or 0),
        items=items,
    )


def build_all(rows: list[dict]) -> list[CandidateEvidence]:
    out, failed = [], 0
    for r in rows:
        try:
            out.append(build(r))
        except Exception:
            failed += 1
    if failed:
        logger.warning(f"{failed} candidate rows failed to parse")
    return out


def coverage_report(evidence: list[CandidateEvidence]) -> str:
    """
    Print this BEFORE spending money on the judge.

    If coverage here is materially worse than 62%/69%, the design assumption is
    broken and we should stop and rethink rather than paying to rank a corpus
    that isn't there. Measure, then spend.
    """
    n = len(evidence)
    if n == 0:
        return "no candidates"

    counts = {t: 0 for t in Tier}
    thin = 0
    for c in evidence:
        for t in {i.tier for i in c.items}:
            counts[t] += 1
        if not c.has_substantive_text:
            thin += 1

    lines = [
        f"EVIDENCE COVERAGE  (n={n:,})",
        "-" * 58,
        f"  T1 titles/companies      {n:>6,}  100.0%   (always present)",
        f"  T2 certifications        {counts[Tier.T2_HIGH]:>6,}  "
        f"{100*counts[Tier.T2_HIGH]/n:>5.1f}%   expect ~25%",
        f"  T3 role desc / headline  {counts[Tier.T3_MEDIUM]:>6,}  "
        f"{100*counts[Tier.T3_MEDIUM]/n:>5.1f}%   expect ~62%",
        f"  T4 About section         {counts[Tier.T4_LOW]:>6,}  "
        f"{100*counts[Tier.T4_LOW]/n:>5.1f}%   expect ~69%",
        f"  T5 projects              {counts[Tier.T5_BONUS]:>6,}  "
        f"{100*counts[Tier.T5_BONUS]/n:>5.1f}%   expect ~8% (thesis failed)",
        "-" * 58,
        f"  THIN (T1 only)           {thin:>6,}  {100*thin/n:>5.1f}%",
        "",
        "  Thin profiles are NOT weak candidates. Senior people stop maintaining",
        "  their profiles. That is missing INFORMATION, not missing ABILITY.",
        "  They get LOW CONFIDENCE, not a low score, and they get flagged for review.",
    ]
    return "\n".join(lines)
