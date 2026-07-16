"""
app.py — Streamlit UI for the 4-agent recruitment pipeline.

    streamlit run app.py

Everything is driven by the JD you provide. Nothing is precomputed:
  - Tab 1 starts EMPTY. No JD, no plan, no SQL anywhere.
  - Tabs 2/3/4 are LOCKED until Agent 1 has analyzed a real JD.
  - Every downstream tab shows WHICH JD's plan it is operating on, so it can
    never silently show a stale default.

No Snowflake connection: you copy the generated SQL out, run it yourself, paste
the CSV back.
"""
from __future__ import annotations
import os
import io
import csv as _csv

import streamlit as st

from core import query_planner as qp
from core.contracts import RetrievalPlan, Scorecard
from core.evidence_builder import build_all, coverage_report
from core.jd_extract import extract
from agents import jd_analyst, judge, refinement as refine
from agents import llm_client as llm
from sql_gen import inline

st.set_page_config(page_title="Agentic Recruiter", page_icon="🔎", layout="wide")

S = st.session_state
S.setdefault("jd_text", "")        # the JD currently loaded (may be unanalyzed)
S.setdefault("plan", None)         # Agent 1 output — None until analyzed
S.setdefault("plan_jd", "")        # the exact JD text the plan was built from
S.setdefault("funnel", None)
S.setdefault("scorecards", None)
S.setdefault("evidence", None)
S.setdefault("engine_applied", False)
S.setdefault("jd_from_file", None)


def plan_is_stale() -> bool:
    """True if the loaded JD differs from the JD the current plan was built on."""
    return bool(S.plan) and S.jd_text.strip() != S.plan_jd.strip()


def require_plan() -> bool:
    """Gate for downstream tabs. Returns True if OK to proceed."""
    if not S.plan:
        st.info("🔒 Locked. Go to **① JD Analyzer**, provide a JD, and click "
                "**Analyze JD** first. Everything here is generated from that JD.")
        return False
    st.caption(f"Operating on plan for: **{S.plan.role_title}**")
    if plan_is_stale():
        st.warning("⚠️ The JD in Tab 1 has changed since this plan was built. "
                   "Re-run **Analyze JD** to refresh, or you're seeing the old plan.")
    return True


# ── sidebar ───────────────────────────────────────────────────
with st.sidebar:
    st.header("Engine")

    prov = st.selectbox("Provider", ["gemini", "groq", "openai", "anthropic"],
                        index=["gemini", "groq", "openai", "anthropic"].index(
                            os.getenv("LLM_PROVIDER", "gemini")))
    model_defaults = {
        "gemini": ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-1.5-flash"],
        "groq": ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"],
        "openai": ["gpt-4o-mini", "gpt-4o"],
        "anthropic": ["claude-sonnet-4-5-20250929"],
    }
    model = st.selectbox("Model", model_defaults[prov])
    key_in = st.text_input(f"{prov} API key", type="password",
                           placeholder="paste key (or leave blank to use .env)")
    use_mock = st.toggle("Offline mock (no key)", value=(
        os.getenv("MOCK_LLM", "1") in ("1", "true", "True")))

    if st.button("Apply engine settings", use_container_width=True):
        llm.configure(provider=prov, model=model, mock=use_mock,
                      api_key=key_in or None)
        S.engine_applied = True
        st.rerun()

    # keep llm module in sync with the widgets even without pressing Apply
    if not S.get("engine_applied"):
        llm.configure(provider=prov, model=model, mock=use_mock,
                      api_key=key_in or None)

    if use_mock:
        st.warning("**MOCK mode** — offline & free, but the JD parser only knows "
                   "hardcoded cities/roles. Turn this OFF + add a key for real "
                   "extraction on ANY JD.")
    else:
        st.success(f"**{prov}** / {model}")
        if st.button("🔑 Test key", use_container_width=True):
            try:
                with st.spinner("Testing..."):
                    msg = llm.preflight()
                st.success(f"Works: {msg}")
            except Exception as e:
                st.error(str(e))
    st.caption("Free Gemini key: aistudio.google.com/apikey · "
               "Free Groq key: console.groq.com/keys")

    st.divider()
    if S.plan:
        st.markdown(f"**Loaded JD:** {S.plan.role_title[:40]}")
        if plan_is_stale():
            st.caption("⚠️ plan is stale — JD changed")
    else:
        st.markdown("*No JD analyzed yet.*")

    st.divider()
    st.markdown(
        "**The rule this system enforces:**\n\n"
        "Retrieval maximizes *recall*. Ranking does *precision*. "
        "Refinement only **widens** — never narrows.\n\n"
        "*Narrowing is what turned 79 validated-good candidates into 11 "
        "in production.*"
    )

st.title("🔎 Agentic Recruiter")
st.caption("Four agents. Every query is generated live from your JD — nothing precomputed.")

tab1, tab2, tab3, tab4 = st.tabs([
    "① JD Analyzer", "② Database Intelligence", "③ Ranking", "④ Refinement"])


# ══════════════════════════════════════════════════════════════
# AGENT 1 — JD ANALYZER
# ══════════════════════════════════════════════════════════════
with tab1:
    st.subheader("Agent 1 — JD Analyzer")
    st.caption("Provide a JD (upload or paste), then Analyze. This drives everything else.")

    up = st.file_uploader("Upload a JD  (PDF · DOCX · TXT · MD)",
                          type=["pdf", "docx", "txt", "md"], key="jd_file")
    if up is not None:
        text, warn = extract(up.name, up.getvalue())
        if warn:
            st.warning(warn)
        if text:
            S.jd_text = text
            S.jd_from_file = up.name
            st.success(f"✓ Extracted {len(text):,} characters from **{up.name}**. "
                       "No need to paste — click Analyze below.")
    elif S.get("jd_from_file"):
        # file was removed
        S.jd_from_file = None

    # If a file is loaded, show a collapsed preview instead of a big edit box.
    # If not, show the paste box. Never both — that was the confusing part.
    if S.get("jd_from_file"):
        with st.expander(f"Preview extracted text from {S.jd_from_file}", expanded=False):
            st.text(S.jd_text[:3000] + ("..." if len(S.jd_text) > 3000 else ""))
        jd_text = S.jd_text
        if st.button("✕ Clear file / paste instead"):
            S.jd_from_file = None
            S.jd_text = ""
            st.rerun()
    else:
        jd_text = st.text_area(
            "Or paste a JD", value=S.jd_text, height=260, key="jd_area",
            placeholder="Paste a JD here, or upload a file above. "
                        "The whole pipeline is built from this text.")
        S.jd_text = jd_text

    col_a, col_b = st.columns([1, 4])
    with col_a:
        analyze = st.button("Analyze JD", type="primary", disabled=not jd_text.strip())
    with col_b:
        if not jd_text.strip():
            st.caption("Provide a JD to enable analysis.")

    if analyze:
        with st.spinner("Agent 1 extracting structure..."):
            try:
                S.plan = jd_analyst.analyze_jd(jd_text)
                S.plan_jd = jd_text
                S.funnel = None            # invalidate everything downstream
                S.scorecards = None
                S.evidence = None
                st.success(f"Analyzed: {S.plan.role_title}")
            except Exception as e:
                st.error(f"Extraction failed: {e}")

    if S.plan and not plan_is_stale():
        p: RetrievalPlan = S.plan
        st.divider()
        st.markdown(f"### Plan: {p.role_title}")

        c1, c2 = st.columns(2)
        with c1:
            st.markdown("**🔒 Hard gate** — these *filter* (exactly 6)")
            g = p.hard_gate
            st.json({"country": g.country, "city": g.city,
                     "seniority": f"{g.seniority_min}–{g.seniority_max}",
                     "title_terms": g.title_terms})
            st.caption("Every filter here permanently excludes people. Minimal by design.")
        with c2:
            st.markdown("**📊 Rank signals** — these *score*, never filter")
            rs = p.rank_signals
            st.json({"years_target": rs.years_target,
                     "skills_required": rs.skills_required,
                     "skills_preferred": rs.skills_preferred,
                     "tools": rs.tools, "certifications": rs.certifications,
                     "education": rs.education, "domain": rs.domain})
            st.caption("'11+ years', skills, education, tools — all scored, never excluded.")

        if p.jd_quality.flags:
            for f in p.jd_quality.flags:
                st.warning(f)

        st.download_button("Download plan.json", p.model_dump_json(indent=2),
                           "plan.json", "application/json")


# ══════════════════════════════════════════════════════════════
# AGENT 2 — DATABASE INTELLIGENCE
# ══════════════════════════════════════════════════════════════
with tab2:
    st.subheader("Agent 2 — Database Intelligence")
    if require_plan():
        p = S.plan
        st.caption("SQL generated from THIS plan. The LLM never writes raw SQL — it "
                   "emits a plan, deterministic templates emit parameterized SQL.")

        with st.expander("Why these tables & filters"):
            st.code(qp.explain_plan(p), language="text")

        funnel_q = qp.compile_funnel(p)
        ev_q = qp.compile_evidence(p)
        qp.validate(funnel_q)
        qp.validate(ev_q)

        st.markdown("#### Query 1 — Recall diagnostics (run first, ~20s)")
        st.caption("Export the single result row to CSV, upload below.")
        st.code(inline(funnel_q.sql, funnel_q.binds).strip() + ";", language="sql")

        st.markdown("#### Query 2 — Evidence corpus")
        st.caption("Run after Query 1 is healthy. Export ALL rows to CSV → Tab 3.")
        st.code(inline(ev_q.sql, ev_q.binds).strip() + ";", language="sql")

        st.divider()
        st.markdown("#### Upload Query 1 result")
        f_csv = st.file_uploader("funnel.csv", type="csv", key="funnel_up")
        if f_csv:
            rows = list(_csv.DictReader(io.StringIO(f_csv.getvalue().decode("utf-8-sig"))))
            if rows:
                r = {k.strip().upper(): v for k, v in rows[0].items()}
                try:
                    vals = tuple(int(float(str(r[k]).replace(",", "")))
                                 for k in ("STEP_A_COUNTRY_ACTIVE", "STEP_B_CITY",
                                           "STEP_C_SENIORITY", "STEP_D_TITLE"))
                    S.funnel = vals
                except Exception as e:
                    st.error(f"Unexpected columns {list(r)}: {e}")

        if S.funnel:
            a, b, c, d = S.funnel
            st.markdown("**Who you are NOT seeing:**")
            st.text(f"  country + employed        {a:>14,}\n"
                    f"  + city                    {b:>14,}   (-{a-b:,})\n"
                    f"  + seniority               {c:>14,}   (-{b-c:,})\n"
                    f"  + title regex             {d:>14,}   (-{c-d:,})")
            if d < 150:
                st.error(f"🔴 TOO FEW ({d}). Gate is destroying candidates → go to Tab 4 to WIDEN.")
            elif d > 20000:
                st.warning(f"🟡 {d:,} — title regex may be a no-op. Rank anyway; don't add filters.")
            else:
                st.success(f"🟢 HEALTHY ({d:,}). Run Query 2 → Tab 3.")


# ══════════════════════════════════════════════════════════════
# AGENT 3 — RANKING
# ══════════════════════════════════════════════════════════════
with tab3:
    st.subheader("Agent 3 — Candidate Ranking")
    if require_plan():
        st.caption("Upload the Query 2 CSV. Ranks by provenance-tiered evidence, "
                   "cites every claim, flags thin profiles as low-confidence.")
        e_csv = st.file_uploader("evidence.csv", type="csv", key="ev_up")
        top_n = st.slider("Top N", 5, 50, 20)

        if e_csv and st.button("Rank candidates", type="primary"):
            _csv.field_size_limit(10_000_000)
            rows = list(_csv.DictReader(io.StringIO(e_csv.getvalue().decode("utf-8-sig"))))
            norm = [{k.strip().upper(): (v if v else None) for k, v in r.items()} for r in rows]
            ev = build_all(norm)
            S.evidence = ev
            if not ev:
                st.error("No evidence assembled — did you upload Query 2 (not Query 1)?")
            else:
                st.text(coverage_report(ev))
                cards, by_id = [], {c.user_id: c for c in ev}
                prog = st.progress(0.0, "Ranking...")
                for i in range(0, len(ev), judge.BATCH_SIZE):
                    batch = ev[i:i + judge.BATCH_SIZE]
                    try:
                        data = llm.parse_json(
                            llm.complete(judge.SYSTEM_PROMPT, judge.build_prompt(S.plan, batch)))
                        for d in data.get("scorecards", []):
                            try:
                                sc = Scorecard.model_validate(d)
                            except Exception:
                                continue
                            if sc.user_id in by_id:
                                sc, _ = judge.enforce_groundedness(sc, by_id[sc.user_id])
                            cards.append(sc)
                    except Exception as ex:
                        st.warning(f"batch {i//judge.BATCH_SIZE} failed: {str(ex)[:80]}")
                    prog.progress(min(1.0, (i + judge.BATCH_SIZE) / len(ev)))
                prog.empty()
                S.scorecards = sorted(cards, key=lambda s: -s.composite)
                st.success(f"Ranked {len(cards)}. {llm.cost_report()}")

        if S.scorecards:
            ranked = S.scorecards[:top_n]
            by_id = {c.user_id: c for c in (S.evidence or [])}
            tiers = {t: sum(1 for s in S.scorecards if s.tier == t) for t in "ABCD"}
            st.markdown(f"**Tiers:** A={tiers['A']} B={tiers['B']} C={tiers['C']} D={tiers['D']}")
            st.dataframe([{
                "#": i, "tier": sc.tier, "score": round(sc.composite, 3),
                "conf": round(sc.confidence, 3),
                "title": (by_id.get(sc.user_id).current_title if by_id.get(sc.user_id) else ""),
                "company": (by_id.get(sc.user_id).current_company if by_id.get(sc.user_id) else ""),
                "flag": "⚠ thin" if sc.confidence < 0.5 else "",
            } for i, sc in enumerate(ranked, 1)], use_container_width=True, hide_index=True)
            st.caption("⚠ thin = scored on verified title/company history alone. "
                       "Low confidence ≠ weak candidate.")

            with st.expander("Top 3 — cited evidence"):
                for sc in S.scorecards[:3]:
                    st.markdown(f"**[{sc.tier}] {sc.composite:.3f}** · conf {sc.confidence:.2f} · `{sc.user_id}`")
                    st.write(sc.summary)
                    for ss in sc.subscores[:3]:
                        st.markdown(f"- **{ss.dimension}**: {ss.score:.2f}")
                        for cl in ss.claims[:2]:
                            st.caption(f"  [{cl.tier.value}] \"{cl.quote[:70]}\"")

            out = io.StringIO()
            w = _csv.writer(out)
            w.writerow(["rank", "tier", "score", "confidence", "user_id", "title", "company"])
            for i, sc in enumerate(ranked, 1):
                ev = by_id.get(sc.user_id)
                w.writerow([i, sc.tier, f"{sc.composite:.3f}", f"{sc.confidence:.3f}",
                            sc.user_id, ev.current_title if ev else "",
                            ev.current_company if ev else ""])
            st.download_button("Download shortlist.csv", out.getvalue(),
                               "shortlist.csv", "text/csv")


# ══════════════════════════════════════════════════════════════
# AGENT 4 — SEARCH REFINEMENT
# ══════════════════════════════════════════════════════════════
with tab4:
    st.subheader("Agent 4 — Search Refinement")
    if require_plan():
        st.caption('"Can I find better candidates?" — proposes alternative titles and '
                   'widenings for THIS plan. Never narrows.')

        # be explicit about what state Agent 4 is reacting to
        have_funnel = S.funnel is not None
        have_scores = bool(S.scorecards)
        if not have_funnel and not have_scores:
            st.info("Agent 4 works best AFTER you have a pool size (Tab 2) and/or "
                    "ranking scores (Tab 3). You can still preview widenings using the "
                    "manual pool size below.")

        pool = S.funnel[3] if have_funnel else st.number_input(
            "Pool size (auto-filled once Tab 2 runs)", min_value=0, value=2889)
        scores = [s.composite for s in S.scorecards] if have_scores else []

        st.caption(f"Reacting to: pool={pool:,}, "
                   f"{'ranked ' + str(len(scores)) + ' candidates' if scores else 'NO ranking yet'}")

        prop = refine.critique(S.plan, pool_size=pool, top_scores=scores)
        st.code(refine.render(prop), language="text")

        if prop.triggered:
            g = S.plan.hard_gate
            base = g.title_terms[0] if g.title_terms else "the role"
            if prop.added_titles:
                st.markdown(f"**{base.title()} → also search:**")
                st.write(", ".join(prop.added_titles))
            if st.button("Apply widening & regenerate SQL", type="primary"):
                S.plan = refine.apply_to_plan(S.plan, prop)
                S.plan_jd = S.jd_text        # keep provenance aligned
                S.funnel = None
                S.scorecards = None
                st.success("Plan widened. Go to **Tab 2** — the SQL is regenerated "
                           "with the new titles. Re-run it in Snowflake.")
        elif not have_scores:
            st.caption("No widening proposed yet because there's no ranking signal. "
                       "Run Tab 3 first, or widen manually if the pool feels too small.")
        else:
            st.success("Results are sufficient — widening would only add noise.")
