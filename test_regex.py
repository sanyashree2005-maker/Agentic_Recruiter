r"""Regression test for the Snowflake multi-word title regex bug.

BUG: re.escape() turned "machine learning engineer" into
     "machine\ learning\ engineer". Snowflake's RE2 engine rejects '\ ',
     so the pattern matched ZERO rows — silently, with no error.
     Every multi-word title JD returned 0 candidates.
"""
import sys, re
sys.path.insert(0, ".")
from core.query_planner import build_title_regex

print("=" * 66)
print("REGEX REGRESSION — multi-word titles must match")
print("=" * 66)

# Real titles pulled from the user's actual Snowflake data
REAL_TITLES = [
    "Data Scientist", "Senior Data Scientist", "Machine Learning Engineer",
    "Lead Data Scientist", "Senior Machine Learning Engineer",
    "Principal Data Scientist", "Staff Data Scientist",
    "Staff Machine Learning Engineer", "Applied Scientist",
    "Sr. Data Scientist", "Data Scientist II",
]

terms = ["data scientist", "machine learning engineer", "applied scientist",
         "research scientist", "ml scientist", "data science"]
rx = build_title_regex(terms)
print(f"\n  regex: {rx}\n")

# 1. no backslash-escaped spaces (the bug)
assert "\\ " not in rx, "BUG PRESENT: backslash-space in regex — Snowflake will match 0 rows"
print("  PASS  no backslash-escaped spaces")

# 2. every real multi-word title matches
misses = [t for t in REAL_TITLES if not re.match(rx, t.lower())]
assert not misses, f"these real titles did NOT match: {misses}"
print(f"  PASS  all {len(REAL_TITLES)} real titles from Snowflake match")

# 3. word-anchoring still works (the OTHER bug — no substring false hits)
#    'emi' must NOT match 'semiconductors'
rx2 = build_title_regex(["emi"])
assert not re.search(rx2, "semiconductors"), "substring false-hit regression"
print("  PASS  word anchoring intact ('emi' does not match 'semiconductors')")

# 4. metacharacters still escaped (injection safety)
rx3 = build_title_regex(["c++"])  # would be rejected upstream, but esc must be safe
assert "\\+" in rx3
print("  PASS  metacharacters still escaped")

print("\n" + "=" * 66)
print("Multi-word title matching fixed. Snowflake will now return rows.")
print("=" * 66)
