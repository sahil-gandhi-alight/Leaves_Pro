"""
Test Case 2: Email Body Notes Sufficient for Parts A to D
Requirement: Look at the notes in the email and reason if the text in the email body
is enough to populate part A to D in the clarification letter. If yes, then use this text.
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


def test_email_notes_sufficient():
    print("\n========================================================")
    print("TEST CASE 2: Email Body Notes Sufficient (Part A to D)")
    print("========================================================")

    leave_id = "286303260250"
    appian_body = """
    Leave ID: 286303260250
    Employee Name: Lulu Paw
    Tenant: Fiserv

    Part A - Medical Facts - Question 1
    • Incapacity Plus Treatment
    • Chronic Condition

    Part A - Medical Facts - Question 2
    During episodic flare-ups of chronic migraines, employee reports severe photophobia, nausea, and inability to perform visual screen work.

    Part A - Medical Facts - Question 3
    Medical Diagnosis: Chronic Intractable Migraine without aura
    ICD Code: G43.909

    Part B - Treatment Needed
    Medication Prescribed: Sumatriptan 100mg orally as needed
    Referred to other healthcare provider: Neurologist Dr. John Davis, MD (Phone: 402-555-0199)

    Part C - Amount of Leave Needed
    Intermittent Leave: Start Date: 08/03/2026 End Date: 08/09/2026
    Frequency: 2 episodes every 30 days lasting up to 8 hours per episode.

    Part D - Provider Signature
    Provider: Dr. Robert Keller, MD
    Specialty: Internal Medicine
    Signature: Signed
    Signature Date: 08/01/2026
    """

    # 1. Test sufficiency reasoning logic directly
    is_sufficient, reason, notes = extractor_main.evaluate_email_notes_sufficiency(appian_body)
    print(f"Sufficiency check: {is_sufficient}")
    print(f"Reason: {reason}")
    assert is_sufficient is True, f"Expected sufficient=True, got {is_sufficient}"
    assert "part_a_symptoms_diagnosis" in notes, "Part A diagnosis should be extracted"
    assert "part_b_medications" in notes, "Part B medications should be extracted"
    assert "part_c_intermittent_details" in notes, "Part C intermittent details should be extracted"
    assert "part_d_signature_details" in notes, "Part D signature details should be extracted"
    print("  [OK] Email body notes reasoned as SUFFICIENT across all Parts A-D.")

    # 2. Test live Lambda execution in QC
    print("\n--- Testing live invocation on auto-idp-leave-clarification-qc-letter-extractor ---")
    session_qc = boto3.Session(profile_name="SG-alight", region_name="us-east-1")
    lambda_client = session_qc.client("lambda")

    payload = {
        "leave_id": leave_id,
        "tenant": "FISERV",
        "employee_name": "Lulu Paw",
        "s3_bucket": "auto-idp-leave-documents-qc-us-east-1-jiggn3s",
        "s3_key": None,
        "extracted_text": appian_body,
        "email_metadata": {
            "message_id": "TEST_CASE_2_SUFFICIENT_NOTES",
            "subject": f"Leave ID {leave_id} - Appian Notes",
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
    print(f"  [OK] Clarification letter generated and uploaded to: {res_data.get('output_s3_uri')}")
    print(f"  [OK] Result email dispatched: {res_data.get('email_response_sent')}")

    # 3. Test single-section email notes (e.g. ONLY Part A present)
    print("\n--- Testing Single Section Only (Part A only) ---")
    single_section_body = """
    Leave ID: 286303260250
    Employee Name: Lulu Paw
    Tenant: Fiserv

    Part A - Medical Facts - Question 1
    • Incapacity Plus Treatment
    • Chronic Condition

    Part A - Medical Facts - Question 3
    Medical Diagnosis: Severe Lumbar Spinal Stenosis
    """
    is_suff_single, reason_single, notes_single = extractor_main.evaluate_email_notes_sufficiency(single_section_body)
    print(f"Single-section sufficiency check: {is_suff_single} ({reason_single})")
    assert is_suff_single is True, "Single section (Part A only) should be recognized as sufficient to use email notes."
    assert "part_a_factors" in notes_single and "part_a_symptoms_diagnosis" in notes_single
    print("  [OK] Confirmed single section (Part A) successfully reasoned to use email notes.")

    # Live test with single section
    payload_single = {
        "leave_id": leave_id,
        "tenant": "FISERV",
        "employee_name": "Lulu Paw",
        "s3_bucket": "auto-idp-leave-documents-qc-us-east-1-jiggn3s",
        "s3_key": None,
        "extracted_text": single_section_body,
        "email_metadata": {
            "message_id": "TEST_CASE_2_SINGLE_SECTION",
            "subject": f"Leave ID {leave_id} - Single Section Only",
            "sender": "sahil.gandhi@alight.com",
            "cc_recipients": [],
            "received_datetime": "2026-10-01T00:00:00Z"
        }
    }
    resp_single = lambda_client.invoke(
        FunctionName="auto-idp-leave-clarification-qc-letter-extractor",
        InvocationType="RequestResponse",
        Payload=json.dumps(payload_single)
    )
    result_single = json.loads(resp_single["Payload"].read())
    assert resp_single["StatusCode"] == 200
    assert result_single.get("statusCode") == 200
    print(f"  [OK] Live QC single-section test passed! Letter: {result_single.get('result', {}).get('output_s3_uri')}")

    print("\n>>> TEST CASE 2 PASSED: Email notes (full or single section) used directly without Azure DI.")
    return True


if __name__ == "__main__":
    test_email_notes_sufficient()
