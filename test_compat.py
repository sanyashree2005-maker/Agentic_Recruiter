"""Compatibility check. Runs BEFORE you spend anything. No creds needed."""
import os, sys, importlib, json
sys.path.insert(0, ".")
ok, fail = [], []

def check(name, fn):
    try:
        r = fn()
        ok.append(f"{name}" + (f"  ({r})" if r else ""))
    except Exception as e:
        fail.append(f"{name}: {type(e).__name__}: {e}")

print("=" * 68); print("COMPATIBILITY CHECK"); print("=" * 68)

check("python >= 3.10", lambda: (
    sys.version_info >= (3, 10) or (_ for _ in ()).throw(RuntimeError(f"need 3.10+, have {sys.version_info[:2]}")),
    f"{sys.version_info.major}.{sys.version_info.minor}")[1])

for m in ["pydantic", "dotenv"]:
    check(f"import {m}", lambda m=m: getattr(importlib.import_module(m), "VERSION", "ok"))

# Optional SDKs
for m, prov in [("google.genai","gemini"), ("openai","groq/openai"), ("anthropic","anthropic"),
                ("snowflake.connector","snowflake")]:
    try:
        importlib.import_module(m)
        ok.append(f"import {m}  ({prov})")
    except ImportError:
        ok.append(f"import {m}  -- NOT INSTALLED (fine unless using {prov})")

# Core modules
for m in ["core.contracts","core.query_planner","core.orchestrator",
          "core.evidence_builder","core.jd_extract","agents.jd_analyst","agents.judge","agents.llm_client"]:
    check(f"import {m}", lambda m=m: importlib.import_module(m) and "")

print()
# Every provider branch must be constructible with a fake key
os.environ["MOCK_LLM"] = "0"
for prov, key in [("gemini","GEMINI_API_KEY"), ("groq","GROQ_API_KEY"),
                  ("openai","OPENAI_API_KEY"), ("anthropic","ANTHROPIC_API_KEY")]:
    def t(prov=prov, key=key):
        os.environ["LLM_PROVIDER"] = prov
        os.environ[key] = "fake-key-for-construction-test"
        for m in list(sys.modules):
            if m.startswith("agents.llm_client"): del sys.modules[m]
        import agents.llm_client as L
        assert L.PROVIDER == prov
        assert L.MODEL_A, "no default model"
        L._get()                       # must construct without network
        return f"model={L.MODEL_A}"
    try:
        importlib.import_module({"gemini":"google.genai","groq":"openai",
                                 "openai":"openai","anthropic":"anthropic"}[prov])
        check(f"provider: {prov}", t)
    except ImportError:
        ok.append(f"provider: {prov}  -- SDK not installed (skip; fine unless you use it)")
    os.environ.pop(key, None)

# JSON parser robustness
os.environ["MOCK_LLM"] = "1"
for m in list(sys.modules):
    if m.startswith("agents.llm_client"): del sys.modules[m]
import agents.llm_client as L
check("parse_json: plain",  lambda: L.parse_json('{"a":1}')["a"] == 1 or 1/0)
check("parse_json: fenced", lambda: L.parse_json('```json\n{"a":1}\n```')["a"] == 1 or 1/0)
check("parse_json: prose",  lambda: L.parse_json('Here you go:\n{"a":1}\nDone')["a"] == 1 or 1/0)
check("preflight (mock)",   lambda: L.preflight())

# The invariants that actually matter
from core.contracts import refinement_action, RetrievalPlan
from agents.jd_analyst import FLIPKART_SENIOR_STAFF_DS as P
from core import query_planner as qp

check("gate capped at 6 fields", lambda: len(P.hard_gate.model_dump()) == 6 or 1/0)
check("years is a SCORE not a filter",
      lambda: ("years_target" not in P.hard_gate.model_dump()
               and P.rank_signals.years_target == 11) or 1/0)

def inj():
    try:
        RetrievalPlan.model_validate({**P.model_dump(),
            "hard_gate": {**P.hard_gate.model_dump(), "min_years": 11}})
        raise AssertionError("extra gate field ACCEPTED — security boundary broken!")
    except AssertionError: raise
    except Exception: return "rejected"
check("extra gate field rejected", inj)

check("no TIGHTEN path exists",
      lambda: "TIGHTEN" not in {refinement_action(n)[0] for n in (10,50,2889,80_000,500_000)} or 1/0)
check("SQL compiles + validates",
      lambda: (qp.validate(qp.compile_gate(P)), "read-only, parameterized")[1])
check("regex is word-anchored",
      lambda: (qp.build_title_regex(["emi"]) == r".*\b(emi)\b.*") or 1/0)

print("PASSED:")
for x in ok: print(f"  [ok]   {x}")
if fail:
    print("\nFAILED:")
    for x in fail: print(f"  [FAIL] {x}")
print()
print("=" * 68)
print(f"{len(ok)} passed, {len(fail)} failed")
print("=" * 68)
sys.exit(1 if fail else 0)
