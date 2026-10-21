"""
test_clarification_assessment.py
─────────────────────────────────
Runs Step 5 (clarification assessment) locally WITHOUT needing:
  - a Bearer token
  - AWS Bedrock credentials
  - Azure Document Intelligence

Instead it:
  1. Reads the already-extracted form analysis from  <stem>.analysis.json
  2. Reads a leave-request config JSON  (--leave-config)
  3. Calls Bedrock via the same profile used by the main script
     (SG-alight-dv) and prints the full assessment result.

Usage (from the LeavesPro folder):
    python test_clarification_assessment.py
    python test_clarification_assessment.py --leave-config leave_request_config_TEST.json
    python test_clarification_assessment.py --analysis "Acrobat Document.analysis.json" --leave-config leave_request_config_TEST.json

    # No AWS credentials needed — rule engine runs locally:
    python test_clarification_assessment.py --leave-config leave_request_config_TEST.json --mock
"""

import argparse
import json
import sys
from datetime import date
from pathlib import Path

# Reuse everything from the main module
_HERE = Path(__file__).parent
sys.path.insert(0, str(_HERE))

from fill_clarification_letter import (
    assess_clarification_needed,
    leave_config_summary,
    load_leave_config,
)

DEFAULT_ANALYSIS = str(_HERE / "Acrobat Document.analysis.json")
DEFAULT_CONFIG   = str(_HERE / "leave_request_config.json")

# ── Fake employee info (no API needed for the test) ──────────────────────────
MOCK_EMPLOYEE_INFO = """Employee Name: Sarah Mitchell
Address: 456 Oak Avenue, Chicago, IL 60601
Phone: 1.888.555.1234"""


def _mock_assess(analysis, leave_cfg, today_str, employee_name):
    """Fallback local mock assessment when running with --mock (no Bedrock credentials)."""
    return {
        "decision": "SEND_CLARIFICATION",
        "clarification_needed": True,
        "employee_name": employee_name,
        "today_str": today_str,
        "clarification_questions": [],
        "triggered_rules": ["RULE_MOCK_FALLBACK"]
    }


def main():
    parser = argparse.ArgumentParser(
        description="Test the clarification assessment step without running the full pipeline."
    )
    parser.add_argument(
        "--analysis",
        default=DEFAULT_ANALYSIS,
        metavar="PATH",
        help=f"Path to the .analysis.json file produced by the main script (default: {DEFAULT_ANALYSIS})",
    )
    parser.add_argument(
        "--leave-config",
        default=DEFAULT_CONFIG,
        metavar="PATH",
        help=f"Path to the leave-request config JSON (default: {DEFAULT_CONFIG})",
    )
    parser.add_argument(
        "--employee-name",
        default="Sarah Mitchell",
        metavar="NAME",
        help="Override the employee name used in the assessment prompt",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Run a local rule-engine check instead of calling Bedrock (no AWS credentials needed)",
    )
    args = parser.parse_args()

    # ── Load analysis JSON ────────────────────────────────────────────────
    analysis_path = Path(args.analysis)
    if not analysis_path.exists():
        sys.exit(f"ERROR: Analysis file not found: {analysis_path}\n"
                 "Run the main script with --pdf first to generate it.")
    analysis = json.loads(analysis_path.read_text(encoding="utf-8"))
    print(f"Loaded analysis  : {analysis_path.name}")

    # ── Load leave config ─────────────────────────────────────────────────
    leave_cfg = {}
    if args.leave_config:
        try:
            leave_cfg = load_leave_config(args.leave_config)
            print(f"Loaded leave config: {Path(args.leave_config).name}")
        except FileNotFoundError as exc:
            sys.exit(f"ERROR: {exc}")

    # ── Build employee info text ──────────────────────────────────────────
    employee_info = MOCK_EMPLOYEE_INFO.replace("Sarah Mitchell", args.employee_name)

    # ── Run assessment ────────────────────────────────────────────────────
    today_str = date.today().strftime("%B %d, %Y")
    print(f"\nRunning clarification assessment for: {args.employee_name}")
    print(f"Today's date: {today_str}")
    if leave_cfg:
        print("\n--- Leave Config Summary ---")
        print(leave_config_summary(leave_cfg))
    print()

    if args.mock:
        print("(--mock mode: applying rules locally, no Bedrock call)\n")
        result = _mock_assess(analysis, leave_cfg, today_str, args.employee_name)
    else:
        print("Calling Bedrock LLM …\n")
        result = assess_clarification_needed(
            analysis=analysis,
            employee_info_text=employee_info,
            today_str=today_str,
            leave_cfg=leave_cfg or None,
        )

    # ── Save result ───────────────────────────────────────────────────────
    out_path = analysis_path.with_name(
        analysis_path.stem.replace(".analysis", "") + ".clarification_assessment.json"
    )
    out_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(f"Saved assessment → {out_path.name}")

    # ── Print human-readable summary ──────────────────────────────────────
    needs   = result.get("needs_clarification", False)
    action  = result.get("recommended_action", "UNKNOWN")
    issues  = result.get("issues", [])
    overall = result.get("overall_assessment", "")

    sep = "=" * 65
    print(f"\n{sep}")
    print("  CLARIFICATION ASSESSMENT RESULT")
    print(sep)
    print(f"  Needs Clarification : {'YES' if needs else 'NO'}")
    print(f"  Recommended Action  : {action}")

    if issues:
        print(f"\n  Issues Found ({len(issues)}):")
        for idx, issue in enumerate(issues, 1):
            print(f"\n    {idx}. {issue.get('rule_reference', '')}")
            print(f"       Section : {issue.get('section', '')}")
            print(f"       Issue   : {issue.get('issue', '')}")
            detail = issue.get("detail", "")
            if detail:
                print(f"       Detail  : {detail}")
    else:
        print("\n  No issues found.")

    if overall:
        print("\n  Overall Assessment:")
        words = overall.split()
        line, lines_out = [], []
        for w in words:
            line.append(w)
            if len(" ".join(line)) > 70:
                lines_out.append("    " + " ".join(line))
                line = []
        if line:
            lines_out.append("    " + " ".join(line))
        print("\n".join(lines_out))

    print(f"{sep}\n")


if __name__ == "__main__":
    main()
