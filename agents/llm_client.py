"""
llm_client.py — The ONLY module with an LLM API key.

PROVIDERS (set LLM_PROVIDER in .env):

    gemini     FREE. 1,500 req/day. No card.   <-- default
               key: https://aistudio.google.com/apikey
               pip install google-genai

    groq       FREE. Fast. Aggressive rate limits.
               key: https://console.groq.com/keys
               pip install openai

    openai     Paid.      pip install openai
    anthropic  Paid.      pip install anthropic

MOCK MODE
    MOCK_LLM=1  ->  whole pipeline runs offline, free, deterministic.
                    No API key of any kind. Use this first.

The mock is not a toy: it reproduces the tier-weighting the real rubric demands,
including the uncorroborated-claim penalty. If the mock ranks a keyword-stuffed
About section above a Principal Engineer, the real judge probably would too — and
that is a rubric bug worth catching for free.
"""
from __future__ import annotations
import json
import os
import re
import time

from dotenv import load_dotenv

load_dotenv(override=True)

MOCK = os.getenv("MOCK_LLM", "0").strip() in ("1", "true", "True")
PROVIDER = os.getenv("LLM_PROVIDER", "gemini").strip().lower()

_DEFAULT_MODEL = {
    "gemini":    "gemini-2.0-flash",
    "groq":      "llama-3.3-70b-versatile",
    "openai":    "gpt-4o-mini",
    "anthropic": "claude-sonnet-4-5-20250929",
}
MODEL_A = os.getenv("MODEL_A", "").strip() or _DEFAULT_MODEL.get(PROVIDER, "gemini-2.0-flash")

_KEY_ENV = {
    "gemini":    "GEMINI_API_KEY",
    "groq":      "GROQ_API_KEY",
    "openai":    "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
}
_BASE_URL = {
    "groq":   "https://api.groq.com/openai/v1",
    "openai": None,
}

_client = None
_cost = {"in": 0, "out": 0, "calls": 0}


def configure(provider: str | None = None, model: str | None = None,
              mock: bool | None = None, api_key: str | None = None) -> None:
    """
    Live reconfiguration — lets the UI switch provider/model without restarting
    or editing .env. Resets the cached client so the next call uses new settings.
    """
    global PROVIDER, MODEL_A, MOCK, _client
    if provider is not None:
        PROVIDER = provider.strip().lower()
        MODEL_A = _DEFAULT_MODEL.get(PROVIDER, MODEL_A)  # sensible default for new provider
    if model:
        MODEL_A = model.strip()
    if mock is not None:
        MOCK = mock
    if api_key:
        os.environ[_KEY_ENV.get(PROVIDER, "GEMINI_API_KEY")] = api_key.strip()
    _client = None  # force rebuild on next call


def get_api_key() -> str:
    """Get the current provider's API key from the environment."""
    env = _KEY_ENV.get(PROVIDER)
    if not env:
        return ""
    return os.getenv(env, "").strip()


def set_api_key(key: str) -> None:
    """Set the current provider's API key in the environment and reset client."""
    global _client
    env = _KEY_ENV.get(PROVIDER)
    if env:
        os.environ[env] = key.strip()
        _client = None  # force rebuild client


def _key() -> str:
    env = _KEY_ENV.get(PROVIDER)
    if env is None:
        raise RuntimeError(
            f"Unknown LLM_PROVIDER={PROVIDER!r}. Use one of {sorted(_KEY_ENV)}. "
            f"Or set MOCK_LLM=1 to run offline."
        )
    k = os.getenv(env, "").strip()
    if not k:
        raise RuntimeError(
            f"{env} not set in .env  (LLM_PROVIDER={PROVIDER})\n"
            f"  Free key -> https://aistudio.google.com/apikey  (LLM_PROVIDER=gemini)\n"
            f"  Or set MOCK_LLM=1 to run the whole pipeline offline, free."
        )
    return k


def _get():
    global _client
    if _client is not None:
        return _client

    if PROVIDER == "gemini":
        try:
            from google import genai
        except ImportError:
            raise RuntimeError("pip install google-genai")
        _client = genai.Client(api_key=_key())

    elif PROVIDER == "anthropic":
        try:
            import anthropic
        except ImportError:
            raise RuntimeError("pip install anthropic")
        _client = anthropic.Anthropic(api_key=_key())

    else:  # groq / openai — both OpenAI-compatible
        try:
            from openai import OpenAI
        except ImportError:
            raise RuntimeError("pip install openai")
        _client = OpenAI(
            api_key=_key(),
            base_url=os.getenv("LLM_BASE_URL") or _BASE_URL.get(PROVIDER),
        )

    return _client


def complete(system: str, user: str, *, model: str | None = None,
             max_tokens: int = 8000, retries: int = 4) -> str:
    """
    temperature=0 on every provider. Determinism is not optional here: the same
    JD must yield the same candidate list, or recruiters stop trusting the tool.
    """
    if MOCK:
        return _mock(system, user)

    model = model or MODEL_A
    client = _get()
    last: Exception | None = None

    for attempt in range(retries):
        try:
            # ── GEMINI ────────────────────────────────────────
            if PROVIDER == "gemini":
                from google.genai import types
                r = client.models.generate_content(
                    model=model,
                    contents=user,
                    config=types.GenerateContentConfig(
                        system_instruction=system,
                        temperature=0,
                        max_output_tokens=max_tokens,
                        response_mime_type="application/json",  # forces valid JSON
                    ),
                )
                _cost["calls"] += 1
                um = getattr(r, "usage_metadata", None)
                if um:
                    _cost["in"] += getattr(um, "prompt_token_count", 0) or 0
                    _cost["out"] += getattr(um, "candidates_token_count", 0) or 0
                txt = getattr(r, "text", None)
                if not txt:
                    raise RuntimeError("empty response (safety filter or token cap hit)")
                return txt

            # ── ANTHROPIC ─────────────────────────────────────
            if PROVIDER == "anthropic":
                r = client.messages.create(
                    model=model, max_tokens=max_tokens, temperature=0,
                    system=system,
                    messages=[{"role": "user", "content": user}],
                )
                _cost["in"] += r.usage.input_tokens
                _cost["out"] += r.usage.output_tokens
                _cost["calls"] += 1
                return r.content[0].text

            # ── OPENAI-COMPATIBLE (groq, openai) ──────────────
            kwargs = dict(
                model=model, temperature=0, max_tokens=max_tokens,
                messages=[{"role": "system", "content": system},
                          {"role": "user", "content": user}],
            )
            # Not every Groq model supports json_object. Degrade, don't crash —
            # parse_json() strips fences anyway.
            try:
                r = client.chat.completions.create(
                    **kwargs, response_format={"type": "json_object"})
            except Exception:
                r = client.chat.completions.create(**kwargs)

            if r.usage:
                _cost["in"] += r.usage.prompt_tokens
                _cost["out"] += r.usage.completion_tokens
            _cost["calls"] += 1
            return r.choices[0].message.content

        except Exception as e:
            last = e
            if attempt == retries - 1:
                break
            wait = 2 ** attempt * 3
            msg = str(e).lower()
            # Free tiers rate-limit hard (Gemini: 15 rpm). Back off generously.
            if any(s in msg for s in ("429", "rate", "quota", "resource_exhausted")):
                wait = max(wait, 20)
                print(f"    [rate limit] backing off {wait}s...")
            time.sleep(wait)

    raise RuntimeError(friendly_error(last, model))


def friendly_error(e: Exception | None, model: str) -> str:
    """Turn a wall-of-JSON API error into one actionable sentence."""
    msg = str(e or "")
    low = msg.lower()

    if "limit: 0" in low or ("resource_exhausted" in low and "limit: 0" in low):
        return (
            f"Your {PROVIDER} key has ZERO free quota (limit: 0) for {model}. "
            "This is a project-level quota, not rate-limiting — switching models "
            "won't help. Fix: create a NEW key at aistudio.google.com/apikey and "
            "choose 'Create API key in NEW project' (fresh projects get the free "
            "tier). Or switch to Groq (free): set LLM_PROVIDER=groq in the sidebar."
        )
    if "429" in low or "quota" in low or "resource_exhausted" in low:
        return (f"{PROVIDER} rate limit / quota hit for {model}. Free tier is "
                "15 req/min. Wait a minute and retry, or switch model/provider "
                "in the sidebar.")
    if "api key" in low or "api_key" in low or "invalid" in low or "401" in low or "403" in low:
        where = {"gemini": "aistudio.google.com/apikey (starts with 'AIza')",
                 "groq": "console.groq.com/keys (starts with 'gsk_')",
                 "openai": "platform.openai.com/api-keys",
                 "anthropic": "console.anthropic.com"}.get(PROVIDER, "your provider's console")
        return (f"{PROVIDER} key rejected for {model}. The key is empty, wrong, or "
                f"revoked. Re-copy it from {where}, paste it in the sidebar box, and "
                f"click Apply. (A key in .env only loads on restart — the sidebar box "
                f"is the reliable path.)")
    if "not found" in low or "404" in low or ("model" in low and "does not" in low):
        return (f"Model '{model}' not available on your {PROVIDER} key. Pick a "
                "different model in the sidebar (try gemini-1.5-flash).")
    if "host not in allowlist" in low or "egress" in low:
        return (f"Network blocked from reaching {PROVIDER}. Check your firewall/"
                "proxy allows generativelanguage.googleapis.com.")
    return f"{PROVIDER}/{model} failed: {msg[:200]}"


def parse_json(raw: str) -> dict:
    """Strip markdown fences. Models add them even when told not to."""
    t = (raw or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```(?:json)?\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    t = t.strip()
    if not t:
        raise ValueError("empty LLM response")
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", t, re.S)   # salvage if the model added prose
        if m:
            return json.loads(m.group(0))
        raise


def cost_report() -> str:
    if MOCK:
        return "  [MOCK MODE] no tokens spent, no API key needed"
    line = (f"  [llm] {PROVIDER}/{MODEL_A} | {_cost['calls']} calls | "
            f"{_cost['in']:,} in / {_cost['out']:,} out")
    if PROVIDER in ("gemini", "groq"):
        line += "  (free tier)"
    return line


def preflight() -> str:
    """
    Fail fast, with a useful message, instead of dying on batch 40 of 362.
    Called by run.py before any Snowflake spend.
    """
    if MOCK:
        return "MOCK_LLM=1 — offline, free, no API key required"
    _get()
    out = complete("Reply with JSON only.", 'Return exactly: {"ok": true}',
                   max_tokens=64)
    d = parse_json(out)
    if not d.get("ok"):
        raise RuntimeError(f"preflight got unexpected payload: {d}")
    return f"{PROVIDER}/{MODEL_A} reachable, JSON mode OK"


# ─────────────────────────────────────────────────────────────
# MOCK — deterministic, mirrors the rubric's tier weighting
# ─────────────────────────────────────────────────────────────

def _mock(system: str, user: str) -> str:
    if "RetrievalPlan" in user or "hard_gate" in user:
        return _mock_plan(user)
    return _mock_scores(user)


def _mock_plan(prompt: str) -> str:
    """
    OFFLINE JD parser. Not as good as a real LLM, but genuinely DYNAMIC — it
    reads the JD and produces a different plan for a different role/city/level.
    This proves the architecture is JD-driven even without an API key.

    A real provider (LLM_PROVIDER=gemini) does this far better. This exists so
    the pipeline is demonstrably not hardcoded when running free/offline.
    """
    import re as _re

    # CRITICAL: scan ONLY the JD, not the surrounding prompt. The prompt's schema
    # example contains "data scientist" and "Bengaluru"; scanning the whole prompt
    # would make every JD look like the Flipkart one. Extract between the markers
    # that jd_analyst.build_prompt() places around the JD.
    m = _re.search(r"=== JOB DESCRIPTION.*?===\s*(.*?)\s*=== END ===", prompt, _re.S)
    jd_text = m.group(1) if m else prompt
    t = jd_text.lower()

    # ── city: scan for known Indian tech hubs ─────────────────
    CITIES = {
        "bengaluru": ["bengaluru", "bangalore"], "hyderabad": ["hyderabad"],
        "pune": ["pune"], "chennai": ["chennai"], "mumbai": ["mumbai"],
        "gurgaon": ["gurgaon", "gurugram"], "noida": ["noida"], "delhi": ["delhi", "new delhi"],
        "kolkata": ["kolkata"], "ahmedabad": ["ahmedabad"],
    }
    city = None
    for canon, variants in CITIES.items():
        if any(v in t for v in variants):
            city = "Bengaluru" if canon == "bengaluru" else canon.title()
            break

    # ── seniority band: from years + level words ──────────────
    yrs = 0
    m = _re.search(r"(\d{1,2})\+?\s*years", t)
    if m:
        yrs = int(m.group(1))
    lvl = t
    if any(w in lvl for w in ["principal", "distinguished", "director", "vp ", "vice president"]):
        smin, smax = 6, 7
    elif any(w in lvl for w in ["senior staff", "staff", "lead", "architect"]) or yrs >= 11:
        smin, smax = 5, 7
    elif any(w in lvl for w in ["senior", "sr."]) or yrs >= 6:
        smin, smax = 4, 6
    elif any(w in lvl for w in ["junior", "associate", "entry", "fresher"]) or (0 < yrs <= 3):
        smin, smax = 1, 3
    else:
        smin, smax = 3, 6

    # ── title terms: match role families present in the JD ────
    FAMILIES = {
        "data scientist":   ["data scientist", "data science", "machine learning",
                             "ml engineer", "ml scientist", "applied scientist", "research scientist"],
        "data engineer":    ["data engineer", "data engineering", "etl", "data platform",
                             "analytics engineer"],
        "software engineer":["software engineer", "software developer", "sde", "backend engineer",
                             "full stack", "backend developer"],
        "hardware":         ["hardware", "firmware", "embedded", "silicon", "asic",
                             "soc", "vlsi", "rtl"],
        "product manager":  ["product manager", "product management", "program manager"],
        "data analyst":     ["data analyst", "business analyst", "bi analyst", "analytics"],
        "devops":           ["devops", "sre", "site reliability", "platform engineer",
                             "infrastructure engineer"],
        "designer":         ["designer", "ux", "ui designer", "product designer"],
    }
    hits, scored = [], []
    def _present(term: str) -> bool:
        # word-boundary match — the same anti-substring rule the whole system
        # enforces. Without it "ux" matches "auxiliary", "ml" matches "html", etc.
        return bool(_re.search(r"\b" + _re.escape(term) + r"\b", t))
    for fam, terms in FAMILIES.items():
        c = sum(1 for term in terms if _present(term))
        if c:
            scored.append((c, fam, terms))
    scored.sort(reverse=True)
    for _, fam, terms in scored[:2]:          # top 2 families present
        for term in terms:
            if _present(term) and term not in hits:
                hits.append(term)
    if not hits:                               # fallback: pull the role_title line
        hits = ["engineer"]
    hits = hits[:12]

    # ── country ───────────────────────────────────────────────
    country = "India"
    if any(c in t for c in ["united states", " usa", " u.s.", "california", "new york", "seattle"]):
        country = "United States"

    # ── role title: first non-empty line ──────────────────────
    role = next((ln.strip() for ln in jd_text.splitlines() if ln.strip()), "Role")[:80]

    # ── domain / company / bonus signals actually present ─────
    DOMAINS = ["search", "recommendation", "pricing", "ads", "fraud", "trust",
               "supply chain", "fintech", "payments", "catalog", "ranking"]
    domain_bonus = [{"label": d.title(), "weight": 0.8} for d in DOMAINS if d in t][:8]

    STRONG = {"genai": "GenAI / RAG / LLM", "rag": "RAG", "llm": "LLM evaluation",
              "spark": "Spark / distributed", "pytorch": "PyTorch", "tensorflow": "TensorFlow",
              "a/b": "A/B experimentation", "feature store": "feature stores",
              "kubernetes": "Kubernetes", "aws": "AWS", "gcp": "GCP"}
    strong_bonus = [{"label": v, "weight": 0.6} for k, v in STRONG.items() if k in t][:8]

    flags = []
    req = t.count("required") + t.count("must have") + t.count("mandatory")
    if req > 8:
        flags.append(f"~{req} 'required' items — historically yields near-zero matches. Consider relaxing.")
    if city is None:
        flags.append("No city detected — gate will not filter by location (wider pool).")
    if not any(s[1] for s in scored):
        flags.append("Could not confidently detect a role family — title_terms are a guess. "
                     "Use a real LLM (LLM_PROVIDER=gemini) for better extraction.")

    return json.dumps({
        "role_title": role,
        "hard_gate": {
            "country": country, "city": city, "active_only": True,
            "seniority_min": smin, "seniority_max": smax,
            "title_terms": hits,
        },
        "rank_signals": {
            "must_evidence": [
                {"label": "shipped production systems with measurable impact", "weight": 1.0},
                {"label": "real technical ownership, not just execution", "weight": 0.9},
            ],
            "domain_bonus": domain_bonus,
            "strong_bonus": strong_bonus,
            "company_bonus": [],
            "negative_signals": ["notebook-to-deck / no production ownership"]
                                if "data scientist" in t else [],
            "years_target": yrs or None,
            "seniority_target": smax,
            "skills_required": [s for s in
                ["python","sql","c++","java","pytorch","tensorflow","spark","autosar",
                 "power bi","tableau","kubernetes","rtos"] if _present(s)][:8],
            "skills_preferred": [],
            "skills_expanded": [],
            "tools": [s for s in
                ["power bi","tableau","spark","pytorch","tensorflow","kubernetes",
                 "docker","airflow","snowflake"] if _present(s)][:6],
            "certifications": [],
            "education": [d for d in ["b.tech","m.tech","phd","mba","b.e.","m.e."]
                          if _present(d)][:3],
            "domain": [d for d in
                ["e-commerce","fintech","payments","automotive","healthcare",
                 "search","recommendation","pricing","ads","fraud"] if _present(d)][:6],
        },
        "jd_quality": {
            "score": round(max(0.3, 1.0 - 0.05 * max(0, req - 6)), 2),
            "flags": flags,
            "suggested_relaxations": [
                f"drop seniority_min {smin} -> {max(1, smin-1)}",
                "add adjacent title terms",
                f"relax city='{city}'" if city else "no city filter to relax",
            ],
        },
        "plan_version": "v1",
    })


def _mock_scores(user: str) -> str:
    blocks = re.findall(r"### CANDIDATE (\S+)(.*?)(?=### CANDIDATE |\Z)", user, re.S)
    cards = []

    for uid, body in blocks:
        t1 = len(re.findall(r"\[T1_VERIFIED\]", body))
        t2 = len(re.findall(r"\[T2_HIGH\]", body))
        t3 = len(re.findall(r"\[T3_MEDIUM\]", body))
        t4 = len(re.findall(r"\[T4_LOW\]", body))
        thin = "NO substantive text" in body

        # T4 is worth almost nothing. An About section is marketing copy.
        score = min(1.0, 0.15 * t1 + 0.10 * t2 + 0.12 * t3 + 0.01 * t4)

        # UNCORROBORATED-CLAIM PENALTY.
        # T4 with no T3/T2 backing is the keyword-stuffing trap: "Expert in
        # Search, GenAI, RAG, agents, LLM eval, Spark, feature stores..." from
        # someone with one job at one small company. Every JD keyword matches.
        # Nothing is verified.
        #
        # WITHOUT this penalty, such a profile OUTRANKS a Principal DS at Google
        # with an empty About section — exactly backwards, and exactly how
        # keyword rankers get gamed. Caught by test_pipeline.py, for free.
        if t4 and not t3 and not t2:
            score *= 0.65

        # Confidence is ORTHOGONAL to composite. A thin profile means we know
        # LESS about them, not that they are WORSE.
        conf = 0.35 if thin else min(1.0, 0.4 + 0.12 * (t2 + t3) + 0.03 * t4)
        if t4 and not t3:
            conf *= 0.7

        tier = "A" if score >= .75 else "B" if score >= .55 else "C" if score >= .35 else "D"

        drivers = []
        if thin:
            drivers.append("no About section, no role descriptions — scored on "
                           "verified title/company history alone")
        if t4 and not t3:
            drivers.append("claims are self-reported (T4) with no T3 corroboration")

        m = re.search(r"\[T1_VERIFIED\] Current: (.+?) \(seniority", body)
        cur = m.group(1) if m else "unknown"

        cards.append({
            "user_id": uid,
            "tier": tier,
            "composite": round(score, 3),
            "confidence": round(conf, 3),
            "confidence_drivers": drivers,
            "subscores": [{
                "dimension": "production_ml_ownership",
                "score": round(score, 3),
                "claims": [{
                    "statement": f"Current role: {cur}",
                    "tier": "T1_VERIFIED",
                    "source": "title_history",
                    "quote": cur[:60],
                }],
                "gap": "MOCK — no real evaluation performed",
            }],
            "summary": f"[MOCK] T1={t1} T2={t2} T3={t3} T4={t4}. Set MOCK_LLM=0 for real scoring.",
            "missing": [],
        })

    return json.dumps({"scorecards": cards})
