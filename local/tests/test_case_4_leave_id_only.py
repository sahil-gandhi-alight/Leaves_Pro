"""
Test Case 4: Leave ID Only (No Clinical Notes, No PDF)
Requirement: If no clinical notes and no PDF, gracefully fall back to LeavePro API
master data (employee, employer, address, dates, client info) without failing.
"""
import os
import sys
import json
import boto3
import importlib.util
from pathlib import Path

os.environ.setdefault("AWS_PROFILE", "SG-alight")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

TEST_DIR = Path(__file__).resolve().parent
PROJECT_DIR = TEST_DIR.parent.parent if TEST_DIR.parent.name == "local" else TEST_DIR.parent
CODE_DIR = PROJECT_DIR / "Code"
extractor_dir = CODE_DIR / "PR" / "extractor"
if not extractor_dir.exists():
    extractor_dir = CODE_DIR / "lambda_package"
if not extractor_dir.exists():
    extractor_dir = PROJECT_DIR / "Archive" / "lambda_package"
extractor_path = extractor_dir / "main.py"

if str(extractor_dir) not in sys.path:
    sys.path.insert(0, str(extractor_dir))

spec = importlib.util.spec_from_file_location("extractor_main", extractor_path)
extractor_main = importlib.util.module_from_spec(spec)
spec.loader.exec_module(extractor_main)


def test_leave_id_only():
    print("\n========================================================")
    print("TEST CASE 4: Leave ID Only (No Clinical Notes, No PDF)")
    print("========================================================")

    leave_id = "286303260250"
    minimal_body = "Leave ID 286303260250"

    # 1. Verify sufficiency check returns False
    is_sufficient, reason, _ = extractor_main.evaluate_email_notes_sufficiency(minimal_body)
    print(f"Email body: '{minimal_body}'")
    print(f"Sufficiency check: {is_sufficient} (Reason: {reason})")
    assert is_sufficient is False

    # 2. Test live Lambda invocation in QC
    print("\n--- Testing live invocation on auto-idp-leave-clarification-qc-letter-extractor ---")
    session_qc = boto3.Session(profile_name="SG-alight", region_name="us-east-1")
    lambda_client = session_qc.client("lambda")

    payload = {
        "leave_id": leave_id,
        "tenant": "",
        "employee_name": "",
        "s3_bucket": "auto-idp-leave-documents-qc-us-east-1-jiggn3s",
        "s3_key": None,
        "extracted_text": minimal_body,
        "email_metadata": {
            "message_id": "TEST_CASE_4_LEAVE_ID_ONLY",
            "subject": f"Leave ID {leave_id}",
            "sender": "sahil.gandhi@alight.com",
            "cc_recipients": [],
            "received_datetime": "2026-10-01T00:00:00Z"
        }
    }

    resp = lambda_client.invoke(
        FunctionName="auto-idp-leave-clarification-qc-letter-extractor",
        InvocationType="RequestResponse",
        Payload=json.dumps(payload)
    )
    result = json.loads(resp["Payload"].read())
    print(f"QC Lambda StatusCode: {resp['StatusCode']}")
    print(f"QC Result: {json.dumps(result, indent=2)}")

    assert resp["StatusCode"] == 200
    assert result.get("statusCode") == 200
    res_data = result.get("result", {})
    assert res_data.get("employee_name") == "Lulu Paw"
    assert res_data.get("client_name") == "Fiserv"
    assert res_data.get("output_s3_uri") is not None
    print(f"  [OK] Successfully resolved LeavePro metadata: {res_data.get('employee_name')} ({res_data.get('client_name')})")
    print(f"  [OK] Clarification letter generated and uploaded: {res_data.get('output_s3_uri')}")

    print("\n>>> TEST CASE 4 PASSED: Leave ID only handled gracefully with LeavePro API master data.")
    return True


if __name__ == "__main__":
    test_leave_id_only()
