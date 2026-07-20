"""
cache_manager.py — Persistent file-based cache for JD analyses.
Avoids re-calling the LLM and incurring charges when analyzing the same JD.
"""
from __future__ import annotations
import hashlib
import json
from pathlib import Path

from core.contracts import RetrievalPlan

CACHE_DIR = Path("out/cache")


def _hash(jd_text: str) -> str:
    return hashlib.sha256(jd_text.encode("utf-8")).hexdigest()


def get_plan(jd_text: str) -> RetrievalPlan | None:
    """Retrieve a cached RetrievalPlan for the given JD text, if exists."""
    if not jd_text or not jd_text.strip():
        return None
    
    h = _hash(jd_text)
    cache_file = CACHE_DIR / f"{h}.json"
    if cache_file.exists():
        try:
            raw = cache_file.read_text(encoding="utf-8")
            return RetrievalPlan.model_validate_json(raw)
        except Exception:
            # Corrupted or old schema cache — ignore and return None
            return None
    return None


def save_plan(jd_text: str, plan: RetrievalPlan) -> None:
    """Save the RetrievalPlan to the persistent cache folder."""
    if not jd_text or not jd_text.strip() or plan is None:
        return
    
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    h = _hash(jd_text)
    cache_file = CACHE_DIR / f"{h}.json"
    try:
        cache_file.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
    except Exception:
        pass  # Fail silent, caching is optional
