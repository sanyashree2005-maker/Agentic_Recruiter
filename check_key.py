#!/usr/bin/env python3
"""
check_key.py — verify your LLM key works before running anything else.

    python check_key.py

Reads .env. Makes ONE tiny call. Tells you plainly whether it worked, and if not,
exactly what's wrong. Costs nothing meaningful (a few tokens).
"""
import os
import sys

from dotenv import load_dotenv

load_dotenv(override=True)


def main() -> int:
    mock = os.getenv("MOCK_LLM", "1").strip() in ("1", "true", "True")
    provider = os.getenv("LLM_PROVIDER", "gemini").strip().lower()

    print("=" * 60)
    print("LLM KEY CHECK")
    print("=" * 60)
    print(f"  LLM_PROVIDER = {provider}")
    print(f"  MOCK_LLM     = {os.getenv('MOCK_LLM', '1')}")

    if mock:
        print()
        print("  ⚠️  MOCK_LLM is ON — no real key is used.")
        print("      The offline parser only knows hardcoded cities/roles.")
        print("      To use your Gemini key, set MOCK_LLM=0 in .env")
        print("=" * 60)
        return 0

    key_env = {"gemini": "GEMINI_API_KEY", "groq": "GROQ_API_KEY",
               "openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}.get(provider)
    key = os.getenv(key_env, "").strip() if key_env else ""

    if not key:
        print()
        print(f"  🔴 {key_env} is empty in .env")
        print(f"     Free Gemini key: https://aistudio.google.com/apikey")
        print("=" * 60)
        return 1

    print(f"  {key_env}   = {key[:6]}...{key[-4:]}  ({len(key)} chars)")
    print()
    print("  Making a test call...")

    try:
        from agents import llm_client as llm
        result = llm.preflight()
        print(f"  [SUCCESS] — {result}")
        print()
        print("  Your key works. You can now run:")
        print("     streamlit run app.py        (upload a JD, Analyze)")
        print("     python sql_gen.py --jd data/your_jd.txt")
        print("=" * 60)
        return 0

    except Exception as e:
        msg = str(e).lower()
        print(f"  [FAILED]: {e}")
        print()
        if "api_key" in msg or "api key" in msg or "invalid" in msg or "401" in msg:
            print("  → The key looks wrong. Copy it again from")
            print("    https://aistudio.google.com/apikey (it starts with 'AIza').")
        elif "quota" in msg or "429" in msg or "resource_exhausted" in msg:
            print("  → Rate limit / quota. Free tier = 15 req/min, 1500/day.")
            print("    Wait a minute and retry.")
        elif "model" in msg or "not found" in msg or "404" in msg:
            print(f"  → Model name issue. Try MODEL_A=gemini-2.0-flash in .env")
            print("    (or gemini-1.5-flash if 2.0 isn't available in your region).")
        elif "module" in msg or "import" in msg:
            print("  → SDK not installed:  pip install google-genai")
        else:
            print("  → Check internet connection and that the key is active.")
        print("=" * 60)
        return 1


if __name__ == "__main__":
    sys.exit(main())
