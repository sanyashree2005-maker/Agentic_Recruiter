#!/usr/bin/env python3
"""
run.py — Entrypoint.

    python run.py --jd data/flipkart_jd.txt --limit 100     # dev
    python run.py --jd data/flipkart_jd.txt                 # full pool (2,889)
    python run.py --jd data/flipkart_jd.txt --reference-plan # skip Agent 1

Set MOCK_LLM=1 in .env to run the whole pipeline offline for free.

The orchestrator is a STATE MACHINE, not an autonomous agent loop:
  * transitions are deterministic — no LLM decides the next node
  * bounded — MAX_ROUNDS=2, it cannot spin
  * refinement is RELAX-ONLY and human-gated
"""
from __future__ import annotations
import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from core import query_planner as qp
from core.contracts import RetrievalPlan, Scorecard
from core.orchestrator import RunState, Node, recall_audit, apply_relaxation, present, _render_funnel
from core.evidence_builder import build_all, coverage_report
from agents import llm_client as llm
from agents import jd_analyst, judge

OUT = Path("out")


def banner(s: str) -> None:
    print(f"\n{'=' * 72}\n{s}\n{'=' * 72}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--jd", type=Path, help="path to JD text file (any format)")
    ap.add_argument("--reference-plan", action="store_true",
                    help="use the hand-checked Flipkart plan; skip Agent 1")
    ap.add_argument("--limit", type=int, default=None,
                    help="DEV GUARD: cap rows to control Snowflake cost. "
                         "NOT a filter — never use this to shrink the pool.")
    ap.add_argument("--top", type=int, default=40)
    args = ap.parse_args()

    st = RunState()
    run_dir = OUT / f"run_{st.run_id[:8]}"
    run_dir.mkdir(parents=True, exist_ok=True)

    # ── [0] PREFLIGHT ──────────────────────────────────────────
    # Verify the LLM works BEFORE spending Snowflake credits. A bad API key
    # discovered on batch 40 of 362 is an expensive way to find a typo.
    banner("[0] PREFLIGHT")
    try:
        print(f"  {llm.preflight()}")
    except Exception as e:
        print(f"  [!] LLM check failed:\n      {e}")
        return 1

    # ── [1] JD ANALYST ─────────────────────────────────────────
    banner("[1] JD ANALYST  (LLM — the only place raw JD text is seen)")
    if args.reference_plan or not args.jd:
        plan = jd_analyst.FLIPKART_SENIOR_STAFF_DS
        print("  using hand-checked reference plan (Flipkart Senior Staff DS)")
    else:
        st.jd_text = args.jd.read_text()
        raw = llm.complete(jd_analyst.SYSTEM_PROMPT,
                           jd_analyst.build_prompt(st.jd_text))
        plan = jd_analyst.parse_plan(raw)   # strict — extra gate field = hard reject
        print(f"  parsed: {plan.role_title}")

    st.plan = plan
    print(f"\n  HARD GATE ({len(plan.hard_gate.model_dump())} fields — capped at 6):")
    for k, v in plan.hard_gate.model_dump().items():
        print(f"    {k:15} = {v}")
    print(f"\n  RANK SIGNALS (never filters): years_target={plan.rank_signals.years_target}, "
          f"{len(plan.rank_signals.must_evidence)} must, "
          f"{len(plan.rank_signals.domain_bonus)} domain, "
          f"{len(plan.rank_signals.strong_bonus)} bonus")
    print(f"\n  JD QUALITY: {plan.jd_quality.score}")
    for f in plan.jd_quality.flags:
        print(f"    [FLAG] {f[:110]}")

    (run_dir / "plan.json").write_text(plan.model_dump_json(indent=2))

    # ── [2] QUERY PLANNER + RECALL DIAGNOSTICS ─────────────────
    banner("[2] QUERY PLANNER  (DETERMINISTIC — no LLM writes SQL)")
    gate_q = qp.compile_gate(plan)
    qp.validate(gate_q)
    st.plan_fingerprint = gate_q.plan_fingerprint
    print(f"  template {gate_q.template_version} | fingerprint {gate_q.plan_fingerprint[:50]}")
    print("  validated: read-only, parameterized, no statement stacking")

    try:
        from core.snowflake_client import run as sf_run, run_one, close
    except ImportError:
        print("\n  [!] snowflake-connector-python not installed.")
        print("      pip install -r requirements.txt")
        return 1

    banner("[3] RECALL DIAGNOSTICS  (who you are NOT seeing)")
    try:
        funnel_row = run_one(qp.compile_funnel(plan))
    except Exception as e:
        print(f"\n  [!] Snowflake failed: {e}")
        print("      Check .env credentials. Or run test_e2e.py (no creds needed).")
        return 1

    st.funnel = qp.parse_funnel(funnel_row, plan)
    st.pool_size = st.funnel[-1].remaining
    print(_render_funnel(st.funnel))

    title_step = st.funnel[-1]
    if title_step.excluded:
        cut = st.funnel[-2].remaining / max(title_step.remaining, 1)
        print(f"\n  >>> The title regex alone deleted {title_step.excluded:,} people ({cut:.0f}x).")
        print(f"  >>> Some of them can do this job. Every other tool hides this.")

    (run_dir / "funnel.json").write_text(
        json.dumps([f.model_dump() for f in st.funnel], indent=2))

    # ── [4] RECALL AUDIT — the anti-collapse enforcement point ──
    banner("[4] RECALL AUDIT  (RELAX-only. There is no TIGHTEN path.)")
    st = recall_audit(st)
    print(f"  verdict : {st.diagnostic.verdict}")
    print(f"  message : {st.diagnostic.message}")

    while st.node == Node.HUMAN_RELAX:
        print("\n" + st.human_prompt)
        ans = input("\n  Apply relaxations? [y/N/proceed]: ").strip().lower()
        if ans == "y":
            st = apply_relaxation(st, st.diagnostic.proposed_relaxations)
            funnel_row = run_one(qp.compile_funnel(plan))
            st.funnel = qp.parse_funnel(funnel_row, plan)
            st.pool_size = st.funnel[-1].remaining
            print(f"\n  after relaxation: pool = {st.pool_size:,}")
            print(_render_funnel(st.funnel))
            st = recall_audit(st)
        else:
            print("  proceeding with current pool (NOT tightening)")
            st.node = Node.EVIDENCE
            break

    # ── [5] EVIDENCE ASSEMBLER ─────────────────────────────────
    banner("[5] EVIDENCE ASSEMBLER  (DETERMINISTIC — tiers assigned here)")
    ev_q = qp.compile_evidence(plan)
    qp.validate(ev_q)
    rows = sf_run(ev_q, limit=args.limit)
    st.evidence = build_all(rows)
    print()
    print(coverage_report(st.evidence))

    if not st.evidence:
        print("\n  [!] no evidence assembled — stopping.")
        close()
        return 1

    # ── [6] RANKING JUDGE ──────────────────────────────────────
    banner("[6] RANKING JUDGE  (LLM — ranker AND eval, same rubric)")
    print(f"  {len(st.evidence)} candidates | batch={judge.BATCH_SIZE} "
          f"| rubric={judge.RUBRIC_VERSION} | mock={llm.MOCK}")

    cards: list[Scorecard] = []
    stripped_total = 0
    ev_by_id = {c.user_id: c for c in st.evidence}

    for i in range(0, len(st.evidence), judge.BATCH_SIZE):
        batch = st.evidence[i:i + judge.BATCH_SIZE]
        raw = llm.complete(judge.SYSTEM_PROMPT, judge.build_prompt(plan, batch))
        try:
            data = llm.parse_json(raw)
        except Exception as e:
            print(f"  [warn] batch {i//judge.BATCH_SIZE} unparseable: {e}")
            continue

        for d in data.get("scorecards", []):
            try:
                sc = Scorecard.model_validate(d)
            except Exception:
                continue
            ev = ev_by_id.get(sc.user_id)
            if ev:
                # strip hallucinated qualifications — an ungrounded claim means
                # a real person is advanced or rejected for a reason that isn't true
                sc, n = judge.enforce_groundedness(sc, ev)
                stripped_total += n
            cards.append(sc)

        done = min(i + judge.BATCH_SIZE, len(st.evidence))
        print(f"  scored {done}/{len(st.evidence)}", end="\r")

    st.scorecards = cards
    print(f"\n  scored {len(cards)} | {stripped_total} ungrounded claim(s) stripped")
    print(llm.cost_report())

    # ── [7] PRESENT ────────────────────────────────────────────
    banner("[7] RESULTS  (tiered, not thresholded)")
    result = present(st, top_n=args.top)
    print(f"  pool           : {result['pool_size']:,}")
    print(f"  tiers          : {result['tier_counts']}")
    print(f"  needs review   : {len(result['needs_human_review'])}")
    print(f"\n  {result['note']}")

    print("\n  TOP 10:")
    print(f"  {'rank':<5} {'tier':<5} {'score':<7} {'conf':<7} candidate")
    print("  " + "-" * 66)
    for i, sc in enumerate(result["top"][:10], 1):
        ev = ev_by_id.get(sc.user_id)
        who = f"{ev.current_title[:32]} @ {ev.current_company[:18]}" if ev else sc.user_id
        flag = " ⚠" if sc.confidence < 0.5 else ""
        print(f"  {i:<5} {sc.tier:<5} {sc.composite:<7.3f} {sc.confidence:<7.3f} {who}{flag}")

    (run_dir / "scorecards.json").write_text(
        json.dumps([s.model_dump() for s in cards], indent=2))
    (run_dir / "reproducibility.json").write_text(json.dumps({
        "run_id": st.run_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        **result["reproducibility"],
        "pool_size": st.pool_size,
        "mock": llm.MOCK,
    }, indent=2))

    print(f"\n  written -> {run_dir}/")
    print("    plan.json  funnel.json  scorecards.json  reproducibility.json")
    print("\n  The reproducibility quadruple (plan/template/prompt/rubric versions)")
    print("  means this exact recommendation can be replayed months from now.")
    print("  The prior system could not answer 'why did we recommend this person?'")

    close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
