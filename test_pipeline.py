"""Full pipeline in MOCK mode with synthetic Snowflake rows. No creds, no cost."""
import os, sys
os.environ["MOCK_LLM"] = "1"
sys.path.insert(0, ".")

from core.contracts import Scorecard
from core.evidence_builder import build_all, coverage_report
from agents import llm_client as llm, judge
from agents.jd_analyst import FLIPKART_SENIOR_STAFF_DS

# Synthetic rows shaped exactly like Snowflake DictCursor output.
# Coverage deliberately mirrors the MEASURED gated-pool distribution:
#   T3 ~62%, T4 ~69%, T2 ~25%, T5 ~8%, thin ~15%
rows = [
    {  # rich: T1+T2+T3+T4 — the ideal case
        "USER_ID": "u_rich", "CURRENT_TITLE": "Staff Data Scientist",
        "CURRENT_COMPANY": "Flipkart", "SENIORITY": 6, "SENIORITY_PROGRESSION": 2,
        "YEARS_EXPERIENCE": 12.5,
        "TITLE_HISTORY": "Staff Data Scientist | Senior Data Scientist | Data Scientist",
        "COMPANY_HISTORY": "Flipkart | Amazon | Myntra",
        "POSITION_DESCRIPTIONS": "Owned the Search relevance ranking model end to end, driving a 4.2% lift in conversion. Led migration from GBDT to a two-tower neural retriever serving 1M QPS at peak during Big Billion Days.",
        "HEADLINE": "Staff DS @ Flipkart | Search & Ranking",
        "SUMMARY": "12 years building production ML. I own Search relevance at Flipkart, where I led the two-tower retrieval rewrite. Previously Amazon Ads. I care about eval discipline and shipping, not slideware.",
        "CERTS": "AWS ML Specialty | Deep Learning Specialization",
        "PROJECTS": None,
    },
    {  # THIN: T1 only — the critical test case.
       # Senior person, empty profile. Must get HIGH composite, LOW confidence.
        "USER_ID": "u_thin", "CURRENT_TITLE": "Principal Data Scientist",
        "CURRENT_COMPANY": "Google", "SENIORITY": 7, "SENIORITY_PROGRESSION": 3,
        "YEARS_EXPERIENCE": 15.0,
        "TITLE_HISTORY": "Principal Data Scientist | Staff Data Scientist | Senior DS",
        "COMPANY_HISTORY": "Google | Uber | Walmart Labs",
        "POSITION_DESCRIPTIONS": None, "HEADLINE": None,
        "SUMMARY": "", "CERTS": None, "PROJECTS": None,   # <- empty string, not NULL!
    },
    {  # ALL TALK: T4 only, keyword-stuffed, no verified backing.
       # Must NOT outrank u_thin. This is the trap the tier system exists for.
        "USER_ID": "u_talk", "CURRENT_TITLE": "Data Scientist",
        "CURRENT_COMPANY": "SmallCo", "SENIORITY": 5, "SENIORITY_PROGRESSION": 0,
        "YEARS_EXPERIENCE": 6.0,
        "TITLE_HISTORY": "Data Scientist", "COMPANY_HISTORY": "SmallCo",
        "POSITION_DESCRIPTIONS": None,
        "HEADLINE": "GenAI | LLM | RAG | Agents | Search | Recommendations",
        "SUMMARY": "Expert in production ML at massive scale. Deep expertise in Search, Recommendations, Pricing, GenAI, RAG, agents, LLM evaluation, Spark, feature stores, A/B testing. Owned GMV and CM metrics. Thought leader.",
        "CERTS": None, "PROJECTS": None,
    },
]

print("=" * 72); print("PIPELINE TEST — MOCK MODE (offline, free, deterministic)"); print("=" * 72)

ev = build_all(rows)
print(); print(coverage_report(ev))

plan = FLIPKART_SENIOR_STAFF_DS
raw = llm.complete(judge.SYSTEM_PROMPT, judge.build_prompt(plan, ev))
data = llm.parse_json(raw)

cards, stripped = [], 0
by_id = {c.user_id: c for c in ev}
for d in data["scorecards"]:
    sc = Scorecard.model_validate(d)
    sc, n = judge.enforce_groundedness(sc, by_id[sc.user_id])
    stripped += n
    cards.append(sc)

print(); print("=" * 72); print("SCORECARDS"); print("=" * 72)
print(f"  {'id':<10} {'tier':<5} {'score':<7} {'conf':<7} drivers")
print("  " + "-" * 66)
for sc in sorted(cards, key=lambda s: -s.composite):
    d = sc.confidence_drivers[0][:34] if sc.confidence_drivers else "-"
    print(f"  {sc.user_id:<10} {sc.tier:<5} {sc.composite:<7.3f} {sc.confidence:<7.3f} {d}")
print(f"\n  {stripped} ungrounded claim(s) stripped")

# ── THE INVARIANTS THAT MATTER ────────────────────────────────
print(); print("=" * 72); print("INVARIANTS"); print("=" * 72)
m = {c.user_id: c for c in cards}

assert not by_id["u_thin"].has_substantive_text
assert m["u_thin"].confidence < 0.5, "thin profile must be LOW CONFIDENCE"
print(f"  PASS  thin profile -> confidence {m['u_thin'].confidence:.2f} (<0.5), flagged for review")
print(f"        Principal DS @ Google, 15yrs, empty About section.")
print(f"        Missing INFORMATION, not missing ABILITY. Not buried.")

assert m["u_thin"].composite >= m["u_talk"].composite, \
    "T1 employment record must beat T4 self-praise!"
print(f"\n  PASS  u_thin ({m['u_thin'].composite:.3f}) >= u_talk ({m['u_talk'].composite:.3f})")
print(f"        Verified title history BEATS a keyword-stuffed About section.")
print(f"        This is the entire point of the tier system.")

assert m["u_rich"].composite > m["u_talk"].composite
print(f"\n  PASS  u_rich ({m['u_rich'].composite:.3f}) > u_talk ({m['u_talk'].composite:.3f})")
print(f"        Corroborated evidence (T1+T2+T3) beats unverified claims (T4).")

summ_item = [i for i in by_id["u_thin"].items if "summary" in i.source]
assert not summ_item, "empty-string SUMMARY leaked through as evidence!"
print(f"\n  PASS  empty-string SUMMARY correctly rejected")
print(f"        (89% of rows are non-NULL but median length is 0 — they're '')")

print(); print("=" * 72); print("PIPELINE WORKS END TO END"); print("=" * 72)
print("  Set MOCK_LLM=0 + creds -> runs against the real 2,889.")
