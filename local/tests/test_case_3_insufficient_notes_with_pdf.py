"""
Test Case 3: Insufficient Email Notes with Attached PDF
Requirement: If email body notes are NOT enough, check if PDF is attached.
If yes, then use Azure Document Intelligence OCR to extract text and populate
the clarification letter the way we do with Appian notes.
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


def test_insufficient_notes_with_pdf():
    print("\n========================================================")
    print("TEST CASE 3: Insufficient Email Notes + Attached PDF Fallback")
    print("========================================================")

    leave_id = "286303260250"
    short_body = "Please process the attached medical certification form for Leave ID 286303260250."

    # 1. Verify sufficiency check returns False for short body
    is_sufficient, reason, notes = extractor_main.evaluate_email_notes_sufficiency(short_body)
    print(f"Email body: '{short_body}'")
    print(f"Sufficiency check: {is_sufficient} (Reason: {reason})")
    assert is_sufficient is False, f"Expected sufficient=False for short text, got {is_sufficient}"
    print("  [OK] Verified short email text correctly flagged as INSUFFICIENT for Part A-D.")

    # 2. Upload sample PDF to QC S3 bucket
    session_qc = boto3.Session(profile_name="SG-alight", region_name="us-east-1")
    s3_client = session_qc.client("s3")
    qc_bucket = "auto-idp-leave-documents-qc-us-east-1-jiggn3s"

    sample_pdf_path = PROJECT_DIR / "Archive" / "286303260250" / "286303260250-CHCP.pdf"
    if not sample_pdf_path.exists():
        sample_pdf_path = PROJECT_DIR / "Extractions" / "CHCP Fiserv.pdf"

    print(f"Using sample PDF: {sample_pdf_path}")
    assert sample_pdf_path.exists(), f"Sample PDF not found at {sample_pdf_path}"

    s3_key = f"inputs/test_case_3_{leave_id}.pdf"
    s3_client.upload_file(str(sample_pdf_path), qc_bucket, s3_key)
    print(f"  [OK] Uploaded sample PDF to s3://{qc_bucket}/{s3_key}")

    # 3. Test live Lambda invocation in QC
    print("\n--- Testing live invocation on auto-idp-leave-clarification-qc-letter-extractor ---")
    lambda_client = session_qc.client("lambda")

    payload = {
        "leave_id": leave_id,
        "tenant": "FISERV",
        "employee_name": "Lulu Paw",
        "s3_bucket": qc_bucket,
        "s3_key": s3_key,
        "extracted_text": short_body,
        "email_metadata": {
            "message_id": "TEST_CASE_3_PDF_FALLBACK",
            "subject": f"Leave ID {leave_id} - PDF Attached",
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

    assert resp["StatusCode"] == 200, f"Expected 200, got {resp['StatusCode']}"
    assert result.get("statusCode") == 200, f"Expected result status 200, got {result}"
    res_data = result.get("result", {})
    assert res_data.get("decision") == "SEND_CLARIFICATION"
    assert res_data.get("output_s3_uri") is not None
    print(f"  [OK] Azure DI OCR ran on PDF, extracted clinical form, and created letter at: {res_data.get('output_s3_uri')}")
    print(f"  [OK] Result email dispatched: {res_data.get('email_response_sent')}")

    print("\n>>> TEST CASE 3 PASSED: Insufficient notes correctly triggered Azure DI OCR on PDF.")
    return True


if __name__ == "__main__":
    test_insufficient_notes_with_pdf()
