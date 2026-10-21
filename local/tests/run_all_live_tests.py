"""
Unified Test Runner for LeavesPro Clarification Workflow
Executes Test Cases 1 through 4 live against QC / DV environments.
"""
import sys
import time
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TEST_DIR))

import test_case_1_missing_leave_id
import test_case_2_email_notes_sufficient
import test_case_3_insufficient_notes_with_pdf
import test_case_4_leave_id_only


def run_all_tests():
    print("=" * 70)
    print("   LEAVESPRO AUTOMATED CLARIFICATION - END-TO-END TEST SUITE")
    print("=" * 70)

    start_total = time.time()
    results = {}

    tests = [
        ("Case 1: Missing Leave ID Business Error", test_case_1_missing_leave_id.test_missing_leave_id),
        ("Case 2: Email Notes Sufficient (Parts A-D)", test_case_2_email_notes_sufficient.test_email_notes_sufficient),
        ("Case 3: Insufficient Notes + PDF via Azure DI", test_case_3_insufficient_notes_with_pdf.test_insufficient_notes_with_pdf),
        ("Case 4: Leave ID Only Graceful Fallback", test_case_4_leave_id_only.test_leave_id_only)
    ]

    for name, test_fn in tests:
        t0 = time.time()
        try:
            passed = test_fn()
            elapsed = time.time() - t0
            results[name] = ("PASSED", elapsed)
        except Exception as e:
            elapsed = time.time() - t0
            results[name] = (f"FAILED: {e}", elapsed)
            print(f"\n[FAIL] {name} FAILED: {e}")

    total_time = time.time() - start_total

    print("\n" + "=" * 70)
    print("                       TEST SUMMARY REPORT")
    print("=" * 70)
    all_ok = True
    for name, (status, elapsed) in results.items():
        icon = "[PASS]" if status == "PASSED" else "[FAIL]"
        print(f"  {icon} {name:<45} : {status} ({elapsed:.2f}s)")
        if status != "PASSED":
            all_ok = False

    print("-" * 70)
    print(f"Total Execution Time: {total_time:.2f}s")
    if all_ok:
        print("ALL 4 TEST CASES PASSED SUCCESSFULLY!")
    else:
        print("SOME TEST CASES FAILED - CHECK OUTPUT ABOVE.")
    print("=" * 70)


if __name__ == "__main__":
    run_all_tests()
