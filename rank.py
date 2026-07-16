"""
rank.py — Snowflake CSV export -> ranked, tiered candidates.

    python rank.py --jd data/flipkart_jd.txt --csv evidence.csv
    python rank.py --csv evidence.csv --reference-plan --top 20

No Snowflake connection. No credentials. You export the CSV yourself.

Works with MOCK_LLM=1 (free, offline) or a real provider.
"""
from __future__ import annotations
import argparse
import csv
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from core.contracts import Scorecard, CandidateEvidence
from core.evidence_builder import build_all, coverage_report
from agents import jd_analyst, judge
from agents import llm_client as llm

OUT = Path("out")

# Snowflake CSV headers -> the keys evidence_builder expects.
# Snowflake exports UPPERCASE; be tolerant of case and whitespace anyway.
ALIASES = {
    "USER_ID": "USER_ID",
    "CURRENT_TITLE": "CURRENT_TITLE",
    "CURRENT_COMPANY": "CURRENT_COMPANY",
    "SENIORITY": "SENIORITY",
    "SENIORITY_PROGRESSION": "SENIORITY_PROGRESSION",
    "YEARS_EXPERIENCE": "YEARS_EXPERIENCE",
    "TITLE_HISTORY": "TITLE_HISTORY",
    "COMPANY_HISTORY": "COMPANY_HISTORY",
    "POSITION_DESCRIPTIONS": "POSITION_DESCRIPTIONS",
    "HEADLINE": "HEADLINE",
    "SUMMARY": "SUMMARY",
    "CERTS": "CERTS",
    "PROJECTS": "PROJECTS",
}


def load_csv(path: Path) -> list[dict]:
    """
    utf-8-sig strips the BOM Excel adds. Without it the first column name
    becomes '\ufeffUSER_ID' and every lookup silently misses.
    """
    csv.field_size_limit(10_000_000)   # LISTAGG'd descriptions are long
    with open(path, newline="", encoding="utf-8-sig") as f:
        raw = list(csv.DictReader(f))

    if not raw:
        raise SystemExit(f"[!] {path} is empty")

    found = {k.strip().upper() for k in raw[0]}
    missing = {"USER_ID", "CURRENT_TITLE", "SENIORITY"} - found
    if missing:
        raise SystemExit(
            f"[!] CSV is missing required columns: {sorted(missing)}\n"
            f"    Found: {sorted(found)}\n"
            f"    Did you export QUERY 2 (evidence), not QUERY 1 (funnel)?"
        )

    rows = []
    for r in raw:
        norm = {}
        for k, v in r.items():
            key = ALIASES.get(k.strip().upper())
            if key:
                # Snowflake exports SQL NULL as an empty string. Preserve the
                # distinction — evidence_builder tests LENGTH(TRIM(...)), and an
                # empty string is NOT the same as absent for users.SUMMARY, where
                # 89% are non-NULL but the median length is ZERO.
                norm[key] = v if (v is not None and v != "") else None
        rows.append(norm)
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description="Rank candidates from a Snowflake CSV export.")
    ap.add_argument("--csv", type=Path, required=True, help="QUERY 2 export")
    ap.add_argument("--jd", type=Path, help="JD file (parses a fresh plan; needs LLM key)")
    ap.add_argument("--plan", type=Path, help="reuse a plan.json from sql_gen.py")
    ap.add_argument("--reference-plan", action="store_true",
                    help="use the hand-checked Flipkart plan; no LLM key needed for the plan")
    ap.add_argument("--top", type=int, default=40)
    ap.add_argument("--limit", type=int, help="score only the first N (dev guard)")
    args = ap.parse_args()

    # ── plan ──────────────────────────────────────────────────
    from core.contracts import RetrievalPlan
    if args.plan:
        plan = RetrievalPlan.model_validate_json(args.plan.read_text())
    elif args.jd and not args.reference_plan:
        plan = jd_analyst.analyze_jd(args.jd.read_text(encoding="utf-8"))
    else:
        plan = jd_analyst.FLIPKART_SENIOR_STAFF_DS

    print("=" * 74)
    print(f"  {plan.role_title}")
    print("=" * 74)

    # ── load + assemble ───────────────────────────────────────
    rows = load_csv(args.csv)
    if args.limit:
        rows = rows[: args.limit]
    print(f"\n  loaded {len(rows):,} candidates from {args.csv.name}")

    evidence = build_all(rows)
    if not evidence:
        print("[!] no evidence assembled — check the CSV columns.")
        return 1

    print()
    print(coverage_report(evidence))

    # ── the checkpoint ────────────────────────────────────────
    n = len(evidence)
    from core.contracts import Tier
    t3 = sum(1 for c in evidence if any(i.tier is Tier.T3_MEDIUM for i in c.items)) / n
    t4 = sum(1 for c in evidence if any(i.tier is Tier.T4_LOW for i in c.items)) / n

    if t3 < 0.30 and t4 < 0.35:
        print()
        print("  " + "!" * 66)
        print("  🔴 COVERAGE IS FAR BELOW EXPECTATION.")
        print(f"     T3={t3:.0%} (expected ~62%)   T4={t4:.0%} (expected ~69%)")
        print()
        print("     Those numbers were measured on the HARDWARE pool. If they do")
        print("     not transfer to this role, ranking a corpus that isn't there")
        print("     is a waste of money. Candidates will be scored on titles alone.")
        print("     Consider stopping and re-checking the evidence query.")
        print("  " + "!" * 66)
        if input("\n  Continue anyway? [y/N]: ").strip().lower() != "y":
            return 1

    # ── rank ──────────────────────────────────────────────────
    print()
    print("=" * 74)
    print(f"  RANKING — {llm.PROVIDER}/{llm.MODEL_A}" + ("  [MOCK]" if llm.MOCK else ""))
    print(f"  {n:,} candidates | batch={judge.BATCH_SIZE} | rubric={judge.RUBRIC_VERSION}")
    print("=" * 74)

    if not llm.MOCK:
        calls = (n + judge.BATCH_SIZE - 1) // judge.BATCH_SIZE
        print(f"  ~{calls} API calls.", end="")
        if llm.PROVIDER == "gemini":
            print(f" Free tier = 15/min -> ~{calls/15:.0f} min. Backoff is automatic.")
        else:
            print()

    cards: list[Scorecard] = []
    stripped = 0
    by_id = {c.user_id: c for c in evidence}

    for i in range(0, n, judge.BATCH_SIZE):
        batch = evidence[i : i + judge.BATCH_SIZE]
        try:
            raw = llm.complete(judge.SYSTEM_PROMPT, judge.build_prompt(plan, batch))
            data = llm.parse_json(raw)
        except Exception as e:
            print(f"\n  [warn] batch {i//judge.BATCH_SIZE} failed: {str(e)[:70]}")
            continue

        for d in data.get("scorecards", []):
            try:
                sc = Scorecard.model_validate(d)
            except Exception:
                continue
            ev = by_id.get(sc.user_id)
            if ev:
                # Strip hallucinated qualifications. An ungrounded claim means a
                # real person is advanced or rejected for a reason that isn't true.
                sc, k = judge.enforce_groundedness(sc, ev)
                stripped += k
            cards.append(sc)

        print(f"  scored {min(i+judge.BATCH_SIZE, n)}/{n}", end="\r")

    print(f"\n  scored {len(cards)} | {stripped} ungrounded claim(s) stripped")
    print(f"  {llm.cost_report()}")

    if not cards:
        print("[!] nothing scored.")
        return 1

    # ── present ───────────────────────────────────────────────
    ranked = sorted(cards, key=lambda s: -s.composite)
    tiers = {t: sum(1 for s in cards if s.tier == t) for t in "ABCD"}
    low_conf = [s for s in ranked[: args.top] if s.confidence < 0.5]

    print()
    print("=" * 74)
    print("  RESULTS")
    print("=" * 74)
    print(f"  tiers: A={tiers['A']}  B={tiers['B']}  C={tiers['C']}  D={tiers['D']}")
    print()
    print(f"  {'#':<4} {'tier':<5} {'score':<7} {'conf':<7} candidate")
    print("  " + "-" * 68)
    for i, sc in enumerate(ranked[: args.top], 1):
        ev = by_id.get(sc.user_id)
        who = (f"{ev.current_title[:30]} @ {ev.current_company[:16]}"
               if ev else sc.user_id)
        flag = " ⚠" if sc.confidence < 0.5 else ""
        print(f"  {i:<4} {sc.tier:<5} {sc.composite:<7.3f} {sc.confidence:<7.3f} {who}{flag}")

    if low_conf:
        print()
        print(f"  ⚠ {len(low_conf)} of the top {args.top} have LOW CONFIDENCE.")
        print("    Thin profiles — scored on verified title/company history alone.")
        print("    Senior people stop maintaining their profiles. That is missing")
        print("    INFORMATION, not missing ABILITY. Review them; don't discard them.")

    # ── detail on the top 3 ───────────────────────────────────
    print()
    print("=" * 74)
    print("  TOP 3 — EVIDENCE")
    print("=" * 74)
    for sc in ranked[:3]:
        ev = by_id.get(sc.user_id)
        print(f"\n  [{sc.tier}] {sc.composite:.3f}  conf={sc.confidence:.2f}  {sc.user_id}")
        if ev:
            print(f"       {ev.current_title} @ {ev.current_company}  "
                  f"(seniority {ev.seniority}, {ev.years_experience or '?'}y)")
        print(f"       {sc.summary[:150]}")
        for ss in sc.subscores[:3]:
            print(f"       - {ss.dimension}: {ss.score:.2f}")
            for cl in ss.claims[:2]:
                print(f"           [{cl.tier.value}] \"{cl.quote[:58]}\"")
        if sc.confidence_drivers:
            print(f"       conf: {sc.confidence_drivers[0][:64]}")

    # ── persist ───────────────────────────────────────────────
    run_dir = OUT / f"rank_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "scorecards.json").write_text(
        json.dumps([s.model_dump() for s in ranked], indent=2, default=str))
    (run_dir / "plan.json").write_text(plan.model_dump_json(indent=2))
    (run_dir / "meta.json").write_text(json.dumps({
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "source_csv": str(args.csv),
        "n_candidates": n,
        "n_scored": len(cards),
        "provider": llm.PROVIDER,
        "model": llm.MODEL_A,
        "mock": llm.MOCK,
        "rubric_version": judge.RUBRIC_VERSION,
        "prompt_version": jd_analyst.PROMPT_VERSION,
        "tiers": tiers,
        "ungrounded_stripped": stripped,
    }, indent=2))

    with open(run_dir / "shortlist.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["rank", "tier", "score", "confidence", "user_id",
                    "current_title", "current_company", "seniority", "years", "summary"])
        for i, sc in enumerate(ranked[: args.top], 1):
            ev = by_id.get(sc.user_id)
            w.writerow([i, sc.tier, f"{sc.composite:.3f}", f"{sc.confidence:.3f}",
                        sc.user_id,
                        ev.current_title if ev else "",
                        ev.current_company if ev else "",
                        ev.seniority if ev else "",
                        ev.years_experience if ev else "",
                        sc.summary])

    print()
    print("-" * 74)
    print(f"  written -> {run_dir}/")
    print("    shortlist.csv    <- hand this to the recruiter")
    print("    scorecards.json  <- full evidence, per candidate")
    print("    meta.json        <- reproducibility (rubric/prompt/model versions)")
    print("-" * 74)
    return 0


if __name__ == "__main__":
    sys.exit(main())
