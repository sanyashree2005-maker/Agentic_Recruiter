"""
app.py — Streamlit UI for the Agentic Recruiter project.
Features a premium design, visual funnel diagnostics, and interactive plan editing.
"""
from __future__ import annotations
import io
import json
import csv as _csv
from pathlib import Path
import pandas as pd
import streamlit as st

from core.jd_extract import extract
from core.evidence_builder import build_all, coverage_report
from agents import jd_analyst, judge, refinement as refine, llm_client as llm
from core.contracts import Scorecard, RetrievalPlan
from core import query_planner as qp
from sql_gen import inline

# Set page config first
st.set_page_config(
    page_title="Agentic Recruiter",
    page_icon="🔎",
    layout="wide",
    initial_sidebar_state="expanded"
)

# Custom CSS for Premium UI Aesthetics
st.markdown("""
<style>
/* Glassmorphism style cards for candidates */
.candidate-card {
    background: rgba(255, 255, 255, 0.03) !important;
    border: 1px solid rgba(255, 255, 255, 0.08) !important;
    border-radius: 12px !important;
    padding: 20px !important;
    margin-bottom: 16px !important;
    transition: all 0.3s cubic-bezier(0.4, 0, 0.2, 1) !important;
}

.candidate-card:hover {
    transform: translateY(-2px) !important;
    border-color: rgba(56, 189, 248, 0.4) !important;
    box-shadow: 0 4px 20px rgba(56, 189, 248, 0.15) !important;
}

/* Badge styles */
.badge {
    padding: 5px 10px !important;
    border-radius: 20px !important;
    font-size: 0.8em !important;
    font-weight: 700 !important;
    text-transform: uppercase !important;
    letter-spacing: 0.05em !important;
    display: inline-block !important;
}

.badge-a { background: linear-gradient(135deg, #059669 0%, #10b981 100%) !important; color: white !important; }
.badge-b { background: linear-gradient(135deg, #2563eb 0%, #3b82f6 100%) !important; color: white !important; }
.badge-c { background: linear-gradient(135deg, #d97706 0%, #f59e0b 100%) !important; color: white !important; }
.badge-d { background: linear-gradient(135deg, #dc2626 0%, #ef4444 100%) !important; color: white !important; }

.badge-warn {
    background: linear-gradient(135deg, #ea580c 0%, #f97316 100%) !important;
    color: white !important;
}

.badge-fallback {
    background: linear-gradient(135deg, #4b5563 0%, #6b7280 100%) !important;
    color: white !important;
}

/* Custom visual funnel styling */
.funnel-metric {
    background: rgba(255, 255, 255, 0.03) !important;
    border: 1px solid rgba(255, 255, 255, 0.05) !important;
    border-radius: 12px !important;
    padding: 16px !important;
    text-align: center !important;
}
</style>
""", unsafe_allow_html=True)


# ── session state management ──────────────────────────────────
S = st.session_state
if "plan" not in S:          S.plan = None
if "plan_jd" not in S:       S.plan_jd = ""
if "jd_text" not in S:       S.jd_text = ""
if "funnel" not in S:        S.funnel = None
if "term_breakdown" not in S: S.term_breakdown = None
if "scorecards" not in S:    S.scorecards = None
if "evidence" not in S:      S.evidence = None
if "jd_from_file" not in S:  S.jd_from_file = None


def plan_is_stale() -> bool:
    if not S.plan or not S.jd_text:
        return False
    return S.plan_jd.strip() != S.jd_text.strip()


def require_plan() -> bool:
    if not S.plan:
        st.info("Please provide and analyze a Job Description in **① JD Analyzer** first.")
        return False
    if plan_is_stale():
        st.warning("⚠️ Plan is stale — the JD has been modified. Please re-run **Analyze JD** or revert changes.")
    return True


# ── sidebar configuration ─────────────────────────────────────
with st.sidebar:
    st.markdown("### ⚙️ Engine Settings")
    st.caption("Customize LLM orchestrators and mock execution modes.")
    st.divider()

    m_llm = st.toggle("Mock LLM Mode (Offline)", value=llm.MOCK)
    llm.MOCK = m_llm

    prov = st.selectbox("LLM Provider", ["groq", "gemini", "openai", "anthropic"],
                        index=["groq", "gemini", "openai", "anthropic"].index(llm.PROVIDER))
    llm.configure(provider=prov)

    key_env_var = {"groq": "GROQ_API_KEY", "gemini": "GEMINI_API_KEY",
                   "openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}[prov]
    
    key = st.text_input(f"{prov.upper()} API Key", value=llm.get_api_key(), type="password")
    if key:
        llm.set_api_key(key)

    st.divider()
    st.caption("🔧 Useful utilities")
    if st.button("Reset Session State", use_container_width=True):
        st.session_state.clear()
        st.rerun()

    st.caption(f"App Version: 2.1.0\nTemplate Schema: {qp.TEMPLATE_VERSION}")


# ── Title Layout ──────────────────────────────────────────────
st.title("🔎 Agentic Recruiter")
st.caption("A production-grade 4-agent recruitment pipeline on Snowflake. No raw SQL outputted by the LLM by design.")

tab1, tab2, tab3, tab4 = st.tabs([
    "① JD Analyzer", "② Database Intelligence", "③ Search Refinement", "④ Candidate Ranking"
])


# ══════════════════════════════════════════════════════════════
# TAB 1: AGENT 1 — JD ANALYZER
# ══════════════════════════════════════════════════════════════
with tab1:
    st.subheader("Agent 1 — JD Analyzer")
    st.caption("Upload or paste a Job Description to generate a structured candidate retrieval plan.")

    # Upload block
    up = st.file_uploader("Upload a JD file (PDF · DOCX · TXT · MD)",
                          type=["pdf", "docx", "txt", "md"], key="jd_file")
    if up is not None:
        text, warn = extract(up.name, up.getvalue())
        if warn:
            st.warning(warn)
        if text:
            S.jd_text = text
            S.jd_from_file = up.name
            st.toast("File successfully parsed!")
    elif S.jd_from_file:
        S.jd_from_file = None

    # Text Area editor
    if S.jd_from_file:
        with st.expander(f"Extracted text preview from {S.jd_from_file}", expanded=False):
            st.text(S.jd_text[:3000] + ("..." if len(S.jd_text) > 3000 else ""))
        jd_text = S.jd_text
        if st.button("Clear File & Paste Instead", type="secondary"):
            S.jd_from_file = None
            S.jd_text = ""
            st.rerun()
    else:
        jd_text = st.text_area(
            "Paste Job Description text:", value=S.jd_text, height=260, key="jd_area",
            placeholder="Paste raw JD text here. The pipeline will parse it to identify target fields."
        )
        S.jd_text = jd_text

    # Action buttons
    col_a, col_b = st.columns([1, 4])
    with col_a:
        analyze = st.button("Analyze JD", type="primary", disabled=not jd_text.strip())
    with col_b:
        if not jd_text.strip():
            st.caption("Provide a JD to execute analysis.")

    if analyze:
        with st.spinner("Agent 1 extracting criteria..."):
            try:
                S.plan = jd_analyst.analyze_jd(jd_text)
                S.plan_jd = jd_text
                S.funnel = None            # invalidate downstream
                S.scorecards = None
                S.evidence = None
                st.success(f"✓ Analyzed successfully: {S.plan.role_title}")
            except Exception as e:
                st.error(f"Analysis failed: {e}")

    # Render results
    if S.plan and not plan_is_stale():
        p: RetrievalPlan = S.plan
        st.divider()
        
        st.markdown(f"### Interactive Retrieval Plan: **{p.role_title}**")
        st.caption("Review the plan generated by the LLM. You can make adjustments to the JSON directly below to override title terms, seniority bands, or bonus signals.")

        # Interactive plan editing
        col_json, col_preview = st.columns([3, 2])
        
        with col_json:
            st.markdown("**✏️ Edit Plan Schema**")
            edited_json = st.text_area(
                "RetrievalPlan Schema (JSON)",
                value=p.model_dump_json(indent=2),
                height=450,
                key="json_editor"
            )
            try:
                # Update plan in-session if successfully parsed
                parsed_plan = RetrievalPlan.model_validate_json(edited_json)
                if parsed_plan != p:
                    S.plan = parsed_plan
                    st.toast("Plan changes saved!")
                    st.rerun()
            except Exception as e:
                st.error(f"Validation Error: {e}")

        with col_preview:
            st.markdown("**👁️ Plan Details Summary**")
            
            # Hard Gate Info
            st.markdown("**🔒 Hard Gate Filters** (Strictly max 6)")
            st.json({
                "country": p.hard_gate.country,
                "city": p.hard_gate.city,
                "active_only": p.hard_gate.active_only,
                "seniority": f"{p.hard_gate.seniority_min} to {p.hard_gate.seniority_max}",
                "title_terms": p.hard_gate.title_terms
            })
            
            # Rank Signals Info
            st.markdown("**📊 Rank Signals** (Scored in ranker phase)")
            st.json({
                "years_target": p.rank_signals.years_target,
                "skills_required": p.rank_signals.skills_required,
                "skills_preferred": p.rank_signals.skills_preferred,
                "tools": p.rank_signals.tools
            })

            if p.jd_quality.flags:
                st.markdown("**⚠️ Extraction Flags**")
                for f in p.jd_quality.flags:
                    st.warning(f)
            
            st.download_button("Download plan.json", p.model_dump_json(indent=2),
                               "plan.json", "application/json", use_container_width=True)


# ══════════════════════════════════════════════════════════════
# TAB 2: AGENT 2 — DATABASE INTELLIGENCE
# ══════════════════════════════════════════════════════════════
with tab2:
    st.subheader("Agent 2 — Database Intelligence")
    if require_plan():
        p = S.plan
        st.caption("Templates compile plan criteria into parameterized, safe SQL. Run Query 1 to assess recall before running Query 2.")

        strict_skills = st.checkbox("Apply strict JD skill matching in SQL (Narrow pool size to ~100-200 candidates)", value=False)

        with st.expander("Explain query structures & exclusions"):
            st.code(qp.explain_plan(p), language="text")

        funnel_q = qp.compile_funnel(p, strict_skills=strict_skills)
        tb_q = qp.compile_term_breakdown(p)
        ev_q = qp.compile_evidence(p, strict_skills=strict_skills)
        
        qp.validate(funnel_q)
        qp.validate(tb_q)
        qp.validate(ev_q)

        # SQL Display
        st.markdown("#### Query 1 — Recall Funnel Diagnostics")
        st.caption("Paste into Snowflake to check how many profiles survive each filter step.")
        st.code(inline(funnel_q.sql, funnel_q.binds).strip() + ";", language="sql")

        st.markdown("#### Query 1.5 — Title Term Match Breakdown (Optional)")
        st.caption("Paste into Snowflake to see match counts per individual title keyword.")
        st.code(inline(tb_q.sql, tb_q.binds).strip() + ";", language="sql")

        st.markdown("#### Query 2 — Evidence Corpus")
        st.caption("Paste into Snowflake only after confirming the funnel is healthy (150 - 20,000 matches). Export results → Tab 3.")
        st.code(inline(ev_q.sql, ev_q.binds).strip() + ";", language="sql")

        st.divider()

        # Funnel Upload & Diagnostics
        col_up_f, col_up_tb = st.columns(2)
        
        with col_up_f:
            st.markdown("#### 📂 Upload Query 1 (Funnel) Result")
            f_csv = st.file_uploader("Upload funnel.csv", type="csv", key="funnel_up")
            if f_csv:
                rows = list(_csv.DictReader(io.StringIO(f_csv.getvalue().decode("utf-8-sig"))))
                if rows:
                    r = {k.strip().upper(): v for k, v in rows[0].items()}
                    try:
                        cols = ["STEP_A_COUNTRY_ACTIVE", "STEP_B_CITY", "STEP_C_SENIORITY", "STEP_D_TITLE"]
                        if "STEP_E_SKILLS" in r:
                            cols.append("STEP_E_SKILLS")
                        vals = tuple(int(float(str(r[k]).replace(",", ""))) for k in cols)
                        S.funnel = vals
                    except Exception as e:
                        st.error(f"Funnel column error: {e}")
                        
        with col_up_tb:
            st.markdown("#### 📂 Upload Query 1.5 (Term Breakdown) Result")
            tb_csv = st.file_uploader("Upload term_breakdown.csv", type="csv", key="tb_up")
            if tb_csv:
                tb_rows = list(_csv.DictReader(io.StringIO(tb_csv.getvalue().decode("utf-8-sig"))))
                if tb_rows:
                    r_tb = {k.strip().upper(): v for k, v in tb_rows[0].items()}
                    try:
                        S.term_breakdown = qp.parse_term_breakdown(r_tb, p)
                    except Exception as e:
                        st.error(f"Term breakdown column error: {e}")

        # Render Funnel Visualization
        if S.funnel:
            st.divider()
            st.markdown("### 📊 Recall Diagnostics funnel")
            if len(S.funnel) == 5:
                a, b, c, d, e = S.funnel
                m1, m2, m3, m4, m5 = st.columns(5)
                m1.metric("Country + Employed", f"{a:,}")
                m2.metric("In City", f"{b:,}", f"-{a-b:,}", delta_color="inverse")
                m3.metric("In Seniority Band", f"{c:,}", f"-{b-c:,}", delta_color="inverse")
                m4.metric("Passed Title Regex", f"{d:,}", f"-{c-d:,}", delta_color="inverse")
                m5.metric("Passed Skill Filter", f"{e:,}", f"-{d-e:,}", delta_color="inverse")

                funnel_data = pd.DataFrame({
                    "Filter Step": ["1. Country+Active", "2. +City Location", "3. +Seniority Range", "4. +Title Regex", "5. +JD Skills"],
                    "Candidates Remaining": [a, b, c, d, e]
                })
                st.bar_chart(funnel_data.set_index("Filter Step"))
                last_val = e
            else:
                a, b, c, d = S.funnel
                m1, m2, m3, m4 = st.columns(4)
                m1.metric("Country + Employed", f"{a:,}")
                m2.metric("In City", f"{b:,}", f"-{a-b:,}", delta_color="inverse")
                m3.metric("In Seniority Band", f"{c:,}", f"-{b-c:,}", delta_color="inverse")
                m4.metric("Passed Title Regex", f"{d:,}", f"-{c-d:,}", delta_color="inverse")

                funnel_data = pd.DataFrame({
                    "Filter Step": ["1. Country+Active", "2. +City Location", "3. +Seniority Range", "4. +Title Regex"],
                    "Candidates Remaining": [a, b, c, d]
                })
                st.bar_chart(funnel_data.set_index("Filter Step"))
                last_val = d

            # Diagnostics alert
            if last_val < 150:
                st.error(f"🔴 CRITICAL RECALL LOSS ({last_val} candidates). The retrieval gate is too narrow. Go to **Tab 3 (Search Refinement)** to widen selection terms.")
            elif last_val > 20000:
                st.warning(f"🟡 GATE IS A NO-OP ({last_val:,} candidates). The title matching criteria is very broad. Do not add filters; rely on the Ranker to establish precision.")
            else:
                st.success(f"🟢 HEALTHY RETRIEVAL BAND ({last_val:,} candidates). Proceed with Query 2 in Snowflake and upload results to Tab 4.")

        # Render Term Breakdown Visualization
        if S.term_breakdown:
            st.markdown("### 🏷️ Title Term Breakdown Matches")
            tb_df = pd.DataFrame([{"Term": k, "Matches": v} for k, v in S.term_breakdown.items()])
            st.bar_chart(tb_df.set_index("Term"))


# ══════════════════════════════════════════════════════════════
# TAB 3: AGENT 3 — SEARCH REFINEMENT
# ══════════════════════════════════════════════════════════════
with tab3:
    st.subheader("Agent 3 — Search Refinement")
    if require_plan():
        st.caption('"Can we widen the search net?" — Critiques current results and proposes alternate title mappings to expand recall.')

        have_funnel = S.funnel is not None
        have_scores = bool(S.scorecards)
        
        if not have_funnel and not have_scores:
            st.info("Agent 3 activates automatically after Tab 2 (funnel) or Tab 4 (ranking) contains data. You can preview recommendations using mock numbers below.")

        pool = S.funnel[3] if have_funnel else st.number_input(
            "Pool size (auto-filled once Tab 2 runs)", min_value=0, value=2889)
        scores = [s.composite for s in S.scorecards] if have_scores else []

        st.caption(f"Input State: Current Gated Pool = {pool:,} | Rated Profiles = {len(scores) if scores else 'None'}")

        force_widen = st.checkbox("Force Search Refinement / Query Widening (Override STOP verdict)", value=False)
        sim_pool = 100 if force_widen else pool

        prop = refine.critique(S.plan, pool_size=sim_pool, top_scores=scores)
        st.code(refine.render(prop), language="text")

        if prop.triggered:
            g = S.plan.hard_gate
            base = g.title_terms[0] if g.title_terms else "the role"
            if prop.added_titles:
                st.markdown(f"**{base.title()} → Proposed Title Expansions:**")
                st.write(", ".join(prop.added_titles))
            if st.button("Apply Proposals & Regenerate SQL", type="primary", use_container_width=True):
                S.plan = refine.apply_to_plan(S.plan, prop)
                S.plan_jd = S.jd_text        # align history
                S.funnel = None
                S.scorecards = None
                st.success("Plan updated with widened title terms! Return to Tab 2 to get the new Snowflake queries.")
        elif not have_scores:
            st.caption("Widenings will be calculated once candidate scores are uploaded, or you can manually adjust plan parameters in Tab 1.")
        else:
            st.success("Target retrieval metrics are optimal. Widening further would only dilute candidate precision.")


# ══════════════════════════════════════════════════════════════
# TAB 4: AGENT 4 — CANDIDATE RANKING
# ══════════════════════════════════════════════════════════════
with tab4:
    st.subheader("Agent 4 — Candidate Ranking")
    if require_plan():
        st.caption("Upload Query 2's CSV containing candidate evidence. Evaluates matches using weighted criteria, tier provenance, and flags thin profiles.")

        e_csv = st.file_uploader("Upload evidence.csv", type="csv", key="ev_up")
        
        max_eval = 50
        if e_csv:
            try:
                _csv.field_size_limit(10_000_000)
                raw_data = e_csv.getvalue().decode("utf-8-sig")
                total_candidates = raw_data.count("\n") - 1
                max_eval = st.slider("Limit LLM Evaluation to Top N Candidates (Pre-sorted by profile richness)", 10, max(10, total_candidates), min(50, max(10, total_candidates)))
            except Exception:
                pass

        top_n = st.slider("Display Top Candidates", 5, 100, 20)

        if e_csv and st.button("Rank Candidates Now", type="primary"):
            _csv.field_size_limit(10_000_000)
            rows = list(_csv.DictReader(io.StringIO(e_csv.getvalue().decode("utf-8-sig"))))
            norm = [{k.strip().upper(): (v if v else None) for k, v in r.items()} for r in rows]
            ev = build_all(norm)
            S.evidence = ev
            
            if not ev:
                st.error("No candidate evidence assembled. Did you upload Query 2's CSV?")
            else:
                from core.contracts import Tier
                
                # Pre-sort by profile richness heuristic to filter out empty profiles
                def pre_rank_heuristic(c):
                    score = 0.0
                    if c.years_experience:
                        score += min(15.0, c.years_experience) * 0.1
                    for item in c.items:
                        if item.tier == Tier.T2_HIGH:
                            score += 1.0
                        elif item.tier == Tier.T3_MEDIUM:
                            score += 0.5
                        elif item.tier == Tier.T4_LOW:
                            score += 0.3
                        elif item.tier == Tier.T5_BONUS:
                            score += 0.2
                    return score

                ev_sorted = sorted(ev, key=pre_rank_heuristic, reverse=True)
                ev_to_eval = ev_sorted[:max_eval]

                st.text(coverage_report(ev_to_eval))
                st.caption(f"Evaluating the top {max_eval} candidates out of {len(ev)} total (sorted by profile richness).")
                prog = st.progress(0.0, "Ranking Candidates...")
                
                def update_prog(done, total):
                    prog.progress(min(1.0, done / total), f"Evaluating candidates: {done}/{total}...")
                
                # Call robust evaluation logic
                cards, stripped = judge.evaluate_candidates(S.plan, ev_to_eval, progress_callback=update_prog)
                prog.empty()
                
                S.scorecards = sorted(cards, key=lambda s: -s.composite)
                st.success(f"Successfully ranked {len(cards)} candidates. {llm.cost_report()}")

        # Display shortlist cards
        if S.scorecards:
            st.divider()
            ranked = S.scorecards[:top_n]
            by_id = {c.user_id: c for c in (S.evidence or [])}
            
            tiers = {t: sum(1 for s in S.scorecards if s.tier == t) for t in "ABCD"}
            st.markdown(f"**Shortlist Tiers breakdown:** A={tiers['A']} | B={tiers['B']} | C={tiers['C']} | D={tiers['D']}")
            
            st.caption("Low confidence indicates an empty/thin online profile, not a poor candidate. These profiles are surfaced with warning flags.")

            # Render custom cards for candidates
            for idx, sc in enumerate(ranked, 1):
                ev = by_id.get(sc.user_id)
                curr_title = ev.current_title if ev else "Unknown Title"
                curr_company = ev.current_company if ev else "Unknown Company"
                exp = f"{ev.years_experience} years exp" if ev and ev.years_experience else ""
                
                # Check for heuristic fallbacks or low confidence
                is_fallback = any("fallback" in d.lower() for d in sc.confidence_drivers)
                is_thin = sc.confidence < 0.5 and not is_fallback

                # HTML structure
                badge_class = f"badge-{sc.tier.lower()}"
                
                st.markdown(f"""
                <div class="candidate-card">
                    <div style="display: flex; justify-content: space-between; align-items: center;">
                        <div>
                            <span class="badge {badge_class}">Tier {sc.tier}</span>
                            <strong>{curr_title}</strong> at <strong>{curr_company}</strong>
                            <span style="color: gray; margin-left: 10px;">{exp}</span>
                        </div>
                        <div style="font-size: 1.1em; font-weight: bold;">
                            Composite Score: {sc.composite:.3f}
                        </div>
                    </div>
                    <div style="margin-top: 10px;">
                        <span style="font-size: 0.9em; color: gray;">Candidate ID: <code>{sc.user_id}</code> | Confidence: {sc.confidence:.2f}</span>
                        {f'<span class="badge badge-warn" style="margin-left: 10px;">⚠️ Thin Profile (Requires Verification)</span>' if is_thin else ''}
                        {f'<span class="badge badge-fallback" style="margin-left: 10px;">⚙️ Heuristic Fallback Score</span>' if is_fallback else ''}
                    </div>
                </div>
                """, unsafe_allow_html=True)
                
                # Expander details
                with st.expander(f"Inspect evidence details for candidate: {sc.user_id}", expanded=False):
                    st.write(sc.summary)
                    
                    if ev:
                        st.markdown("**Verified Title History:**")
                        st.write(ev.title_history)
                        st.markdown("**Company History:**")
                        st.write(ev.company_history)
                        
                    c1, c2 = st.columns(2)
                    with c1:
                        st.markdown("**Dimension scores:**")
                        for ss in sc.subscores:
                            st.write(f"- **{ss.dimension}**: {ss.score:.2f}")
                    with c2:
                        st.markdown("**Cited Evidence & Provenance Tiers:**")
                        for ss in sc.subscores:
                            for cl in ss.claims:
                                st.caption(f"[{cl.tier.value}] \"{cl.quote}\"")
                    
                    if sc.missing:
                        st.markdown("**Missing details from resume:**")
                        st.write(", ".join(sc.missing))
                        
            st.divider()

            # CSV Downloader
            out = io.StringIO()
            w = _csv.writer(out)
            w.writerow(["rank", "tier", "score", "confidence", "user_id", "title", "company"])
            for i, sc in enumerate(ranked, 1):
                ev = by_id.get(sc.user_id)
                w.writerow([i, sc.tier, f"{sc.composite:.3f}", f"{sc.confidence:.3f}",
                            sc.user_id, ev.current_title if ev else "",
                            ev.current_company if ev else ""])
            st.download_button("📥 Download Shortlist CSV", out.getvalue(),
                               "shortlist.csv", "text/csv", use_container_width=True)
