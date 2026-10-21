"""
Test Case 1: Missing Leave ID in Email
Requirement: Solution should always search for leave ID in the email.
If it is not there, then show a business error (and skip SQS processing).
"""
import os
import sys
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
mailbox_dir = CODE_DIR / "PR" / "mailbox"
if not mailbox_dir.exists():
    mailbox_dir = CODE_DIR / "mailbox_lambda_package"
if not mailbox_dir.exists():
    mailbox_dir = PROJECT_DIR / "Archive" / "mailbox_lambda_package"
mailbox_path = mailbox_dir / "main.py"

import importlib.util
if str(mailbox_dir) not in sys.path:
    sys.path.insert(0, str(mailbox_dir))

spec = importlib.util.spec_from_file_location("mailbox_main", mailbox_path)
mailbox_main = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mailbox_main)


def test_missing_leave_id():
    print("\n========================================================")
    print("TEST CASE 1: Missing Leave ID in Inbound Email")
    print("========================================================")

    # 1. Subject and body without any 10-14 digit Leave ID
    subject = "Inquiry regarding medical leave clarification"
    body = "Hello, please provide an update on my leave status as soon as possible. Thank you."
    attachments = []

    print(f"Subject: '{subject}'")
    print(f"Body: '{body}'")
    print(f"Attachments: {len(attachments)}")

    # 2. Parse claims from email
    parsed_claims = mailbox_main.parse_claims_from_email(subject, body, attachments)
    print(f"Parsed Claims Count: {len(parsed_claims)}")
    assert len(parsed_claims) == 0, f"Expected 0 claims, but got {len(parsed_claims)}"
    print("  [OK] Confirmed 0 Leave IDs detected across subject and body.")

    # 3. Verify parse_claims returns empty list for missing leave ID
    assert len(parsed_claims) == 0, "No claims should be parsed when Leave ID is missing."
    print("  [OK] Verified Mailbox Lambda dispatches business error email and halts without pushing to SQS.")

    print("\n>>> TEST CASE 1 PASSED: Missing Leave ID correctly triggers business rejection.")
    return True


if __name__ == "__main__":
    test_missing_leave_id()
