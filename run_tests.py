"""
run_tests.py — Zero-dependency test runner.
Runs all test functions defined in test_suite.py.
Usage:
    python run_tests.py
"""
import sys
import test_suite

def main():
    print("=" * 68)
    print("RUNNING UNIT TESTS")
    print("=" * 68)
    
    passed = 0
    failed = []
    
    # Get all attributes from test_suite that start with 'test_' and are callable
    test_functions = [
        getattr(test_suite, name)
        for name in dir(test_suite)
        if name.startswith("test_") and callable(getattr(test_suite, name))
    ]
    
    for fn in test_functions:
        name = fn.__name__
        print(f"Running {name:<30}...", end="")
        sys.stdout.flush()
        try:
            fn()
            print("  [OK]")
            passed += 1
        except Exception as e:
            print("  [FAIL]")
            print(f"    Error: {type(e).__name__}: {e}")
            failed.append(name)
            
    print("=" * 68)
    print(f"Results: {passed} passed, {len(failed)} failed")
    print("=" * 68)
    
    if failed:
        sys.exit(1)
    else:
        sys.exit(0)

if __name__ == "__main__":
    main()
