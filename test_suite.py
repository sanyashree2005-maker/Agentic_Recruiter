"""
test_suite.py — Unified pytest suite for the Agentic Recruiter project.
Can be executed via:
    pytest test_suite.py -v
"""
from __future__ import annotations
import os
os.environ["MOCK_LLM"] = "1"
import re
try:
    import pytest
except ImportError:
    class MockPytest:
        @staticmethod
        def raises(exc_type):
            class ContextManager:
                def __enter__(self):
                    return self
                def __exit__(self, exc_type_got, exc_val, tb):
                    if exc_type_got is None:
                        raise AssertionError(f"Expected exception {exc_type.__name__} not raised")
                    return issubclass(exc_type_got, exc_type)
            return ContextManager()
    pytest = MockPytest

import pydantic
import dotenv

from core.contracts import RetrievalPlan, HardGate, FilterExclusion, refinement_action
from core import query_planner as qp
from core.evidence_builder import build_all, coverage_report
from agents import jd_analyst, llm_client as llm, judge
llm.configure(mock=True)
from agents.jd_analyst import FLIPKART_SENIOR_STAFF_DS as P


def test_compat_imports():
    """Verify core and optional SDK modules are importable."""
    assert pydantic.__version__
    assert dotenv.__file__
    
    # Check core imports
    import core.contracts
    import core.query_planner
    import core.orchestrator
    import core.evidence_builder
    import core.jd_extract
    import agents.jd_analyst
    import agents.judge
    import agents.llm_client


def test_title_normalization():
    """Test that seniority/grade tokens are stripped from title terms."""
    terms = ["Senior Data Scientist", "Staff Machine Learning Engineer", "Principal DS"]
    normalized = qp.normalize_title_terms(terms)
    # Senior/Staff/Principal should be removed
    assert "data scientist" in normalized
    assert "machine learning engineer" in normalized
    assert "ds" in normalized
    # Check that "ii" is stripped
    assert qp.normalize_title_terms(["software engineer ii"]) == ["software engineer"]


def test_synonym_expansion():
    """Test that abbreviations like 'ml', 'ds' expand to synonyms."""
    terms = ["ml", "ds"]
    expanded = qp.expand_synonyms(terms)
    assert "machine learning" in expanded
    assert "data scientist" in expanded
    assert "data science" in expanded


def test_regex_generation():
    """Test the title regex builder for anchoring and spaces."""
    terms = ["data scientist", "machine learning engineer"]
    rx = qp.build_title_regex(terms)
    
    # 1. No backslash-escaped spaces (Snowflake compatibility)
    assert "\\ " not in rx
    
    # 2. Spaces are replaced with [- /_]+
    assert "data[- /_]+scientist" in rx
    
    # 3. Match checks
    assert re.match(rx, "data scientist")
    assert re.match(rx, "data-scientist")
    assert re.match(rx, "data_scientist")
    assert re.match(rx, "machine learning engineer")
    
    # 4. Word boundary check
    rx_emi = qp.build_title_regex(["emi"])
    assert not re.search(rx_emi, "semiconductors")  # Should not match substring


def test_extra_gate_field_rejection():
    """Verify that pydantic contracts enforce a strict 6-field gate."""
    # Try to validate a plan with an extra field in the gate
    with pytest.raises(Exception):
        RetrievalPlan.model_validate({
            **P.model_dump(),
            "hard_gate": {**P.hard_gate.model_dump(), "min_years": 11},
        })


def test_no_tighten_refinement():
    """Verify that query refinement only relaxes/warns, never tightens."""
    assert refinement_action(50)[0] == "RELAX"
    assert refinement_action(2889)[0] == "PROCEED"
    assert refinement_action(50000)[0] == "WARN_NOOP"
    
    actions = {refinement_action(n)[0] for n in (10, 50, 500, 2889, 50000, 200000)}
    assert "TIGHTEN" not in actions


def test_dynamic_plans():
    """Test that different job descriptions generate different planning outcomes."""
    os.environ["MOCK_LLM"] = "1"
    
    jds = {
        "hardware": "Principal Firmware Engineer, Pune. Required: MCAL, RTOS, AUTOSAR.",
        "analyst": "Senior Data Analyst, Gurgaon. Required: SQL, Power BI, dashboarding."
    }
    
    plans = {}
    for name, text in jds.items():
        raw = llm.complete(jd_analyst.SYSTEM_PROMPT, jd_analyst.build_prompt(text))
        plans[name] = jd_analyst.parse_plan(raw)
        
    assert plans["hardware"].hard_gate.city == "Pune"
    assert plans["analyst"].hard_gate.city == "Gurgaon"
    assert plans["hardware"].hard_gate.seniority_min > plans["analyst"].hard_gate.seniority_min


def test_mock_pipeline_e2e():
    """Run the pipeline in mock mode with synthetic rows and verify invariants."""
    os.environ["MOCK_LLM"] = "1"
    
    rows = [
        {  # Rich candidate
            "USER_ID": "u_rich", "CURRENT_TITLE": "Staff Data Scientist",
            "CURRENT_COMPANY": "Flipkart", "SENIORITY": 6, "SENIORITY_PROGRESSION": 2,
            "YEARS_EXPERIENCE": 12.5,
            "TITLE_HISTORY": "Staff Data Scientist | Senior Data Scientist | Data Scientist",
            "COMPANY_HISTORY": "Flipkart | Amazon",
            "POSITION_DESCRIPTIONS": "Owned Search relevance ranking model end to end.",
            "HEADLINE": "Staff DS @ Flipkart",
            "SUMMARY": "12 years building production ML. Own Search relevance.",
            "CERTS": "AWS ML Specialty", "PROJECTS": None,
        },
        {  # Thin candidate
            "USER_ID": "u_thin", "CURRENT_TITLE": "Principal Data Scientist",
            "CURRENT_COMPANY": "Google", "SENIORITY": 7, "SENIORITY_PROGRESSION": 3,
            "YEARS_EXPERIENCE": 15.0,
            "TITLE_HISTORY": "Principal Data Scientist",
            "COMPANY_HISTORY": "Google",
            "POSITION_DESCRIPTIONS": None, "HEADLINE": None,
            "SUMMARY": "", "CERTS": None, "PROJECTS": None,
        },
        {  # All talk candidate
            "USER_ID": "u_talk", "CURRENT_TITLE": "Data Scientist",
            "CURRENT_COMPANY": "SmallCo", "SENIORITY": 5, "SENIORITY_PROGRESSION": 0,
            "YEARS_EXPERIENCE": 6.0,
            "TITLE_HISTORY": "Data Scientist", "COMPANY_HISTORY": "SmallCo",
            "POSITION_DESCRIPTIONS": None,
            "HEADLINE": "GenAI | LLM | RAG | Search",
            "SUMMARY": "Expert in production ML. Deep expertise in Search, Recommendations, GenAI.",
            "CERTS": None, "PROJECTS": None,
        },
    ]
    
    evidence = build_all(rows)
    assert len(evidence) == 3
    
    # Verify empty string summary was correctly filtered from evidence
    thin_candidate = next(c for c in evidence if c.user_id == "u_thin")
    assert not any("summary" in item.source for item in thin_candidate.items)
    
    # Run ranking
    cards, stripped = judge.evaluate_candidates(P, evidence)
    assert len(cards) == 3
    
    scores = {c.user_id: c for c in cards}
    
    # 1. Thin candidate has low confidence
    assert scores["u_thin"].confidence < 0.5
    
    # 2. Verified T1 history beats keyword-stuffed T4
    assert scores["u_thin"].composite >= scores["u_talk"].composite
    
    # 3. Corroborated rich details beat keyword-stuffed T4
    assert scores["u_rich"].composite > scores["u_talk"].composite
