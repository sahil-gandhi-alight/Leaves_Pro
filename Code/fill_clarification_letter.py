"""
Fetch employee details and fill the Clarification Letter Template.

Usage:
    python fill_clarification_letter.py --config "tenant=xx,employerId=xx,employeeId=xx"
    python fill_clarification_letter.py --config "tenant=xx,employerId=xx,employeeId=xx" --pdf "path/to/scanned.pdf"
    python fill_clarification_letter.py --config "tenant=xx,employerId=xx,employeeId=xx" --pdf "path/to/scanned.pdf" --leave-config leave_request_config.json

The Bearer token is read from the ALIGHT_TOKEN environment variable:
    $env:ALIGHT_TOKEN = "your_token_here"   # PowerShell

AWS credentials for Bedrock and SSM (PDF OCR) use the SG-alight-dv profile.

The --leave-config file (JSON) supplies the leave application details from LeavePro
(requested dates, leave type, leave ID, etc.) so the clarification assessment can
detect date / leave-type mismatches against the provider-certified form.
"""

import argparse
import json
import os
import re
import shutil
import smtplib
import tempfile
import time
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email import encoders
from pathlib import Path
from typing import Any, Dict

import boto3
import requests
import urllib3
import yaml
from botocore.config import Config
from docx import Document
from docx.enum.text import WD_COLOR_INDEX

# Suppress InsecureRequestWarning for internal nonprod endpoints
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
ENV_CONFIGS = {
    "qa": {
        "token_url": "https://als-api-qa-lp.alight.com/oauth2/token/generate",
        "leave_base_url": "https://saas-lp-svc-leave-qa.alssitnonprod.us-east-1.aws.alight.com/leave/v1",
        "employee_base_url": "https://als-api-qa-lp.alight.com/lsa/employee/v1/employees",
        "secret_name": "/secret/auto-idp/leavepro/qa/lp-user-pool-qa",
    },
    "qc": {
        "token_url": "https://als-api-qc-lp.alight.com/oauth2/token/generate",
        "leave_base_url": "https://saas-lp-svc-leave-qc.alsuatnonprod.us-east-1.aws.alight.com/leave/v1",
        "employee_base_url": "https://als-api-qc-lp.alight.com/lsa/employee/v1/employees",
        "secret_name": "/secret/auto-idp/leavepro/qc/lp-user-pool-qc",
    },
}

BASE_URL = ENV_CONFIGS["qa"]["employee_base_url"]

# Paths are relative to the script's own directory (Code/ folder)
_SCRIPT_DIR = Path(__file__).parent
TEMPLATE_FILE = str(_SCRIPT_DIR / "Clarification Letter Template.docx")
OUTPUT_FILE   = str(_SCRIPT_DIR / "Clarification_Letter_Filled.docx")

# Email settings (loaded from settings.yaml)
SETTINGS_FILE = str(_SCRIPT_DIR / "settings.yaml")

# Azure Document Intelligence (OCR for scanned PDFs)
AZURE_DI_ENDPOINT = "https://testdevnprclaims.cognitiveservices.azure.com/"
SSM_KEY_PATH = "/deploymentconfig/auto-idp-ysa-claims/s3/dv/di_key"
SSM_TOKEN_PATH = "/deploymentconfig/auto-idp-ysa-claims/s3/dv/alight_bearer_token"
AWS_PROFILE = "SG-alight-dv"
AWS_REGION = "us-east-1"

# Bedrock LLM model for form analysis
BEDROCK_MODEL_ID = "us.anthropic.claude-sonnet-4-5-20250929-v1:0"


# ---------------------------------------------------------------------------
# API helpers (employee data & token)
# ---------------------------------------------------------------------------

def fetch_alight_token(env: str = "qa") -> str:
    """
    Retrieve or generate the Alight Bearer token automatically.
    Priority:
      1. ALIGHT_TOKEN environment variable (fastest)
      2. Automated OAuth2 token generation using Secrets Manager credentials
         (/secret/auto-idp/leavepro/{env}/lp-user-pool-{env}) or env client credentials
      3. AWS SSM Parameter Store (SSM_TOKEN_PATH)
    Returns the token string, or '' if none succeed.
    """
    # 1. Environment variable
    token = os.environ.get("ALIGHT_TOKEN", "").strip()
    if token:
        return token

    cfg = ENV_CONFIGS.get(env.lower(), ENV_CONFIGS["qa"])
    token_url = cfg["token_url"]
    secret_name = cfg["secret_name"]

    # 2. Automated OAuth2 generation using client credentials
    client_id = os.environ.get("ALIGHT_CLIENT_ID", "").strip()
    client_secret = os.environ.get("ALIGHT_CLIENT_SECRET", "").strip()

    if not (client_id and client_secret):
        for prof in [f"{AWS_PROFILE}-itops", AWS_PROFILE, "default"]:
            try:
                session = boto3.Session(profile_name=prof, region_name=AWS_REGION)
                sm = session.client("secretsmanager")
                val = sm.get_secret_value(SecretId=secret_name)
                sec_dict = json.loads(val["SecretString"])
                for k, v in sec_dict.items():
                    if k and v:
                        client_id = k.strip()
                        client_secret = str(v).strip()
                        break
                if client_id and client_secret:
                    break
            except Exception:
                continue

    if client_id and client_secret:
        try:
            resp = requests.post(
                token_url,
                auth=(client_id, client_secret),
                data={"grant_type": "client_credentials"},
                verify=False,
                timeout=15,
            )
            if resp.status_code == 200:
                tok_data = resp.json()
                token = tok_data.get("access_token", "").strip()
                if token:
                    print(f"  Bearer token generated via OAuth2 ({len(token)} chars, env={env}).")
                    os.environ["ALIGHT_TOKEN"] = token
                    return token
        except Exception as tok_err:
            print(f"  OAuth2 token generation warning: {tok_err}")

    # 3. SSM Parameter Store
    try:
        session = boto3.Session(profile_name=AWS_PROFILE, region_name=AWS_REGION)
        ssm = session.client("ssm")
        token = ssm.get_parameter(
            Name=SSM_TOKEN_PATH, WithDecryption=True
        )["Parameter"]["Value"].strip()
        if token:
            print(f"  Bearer token loaded from SSM ({len(token)} chars).")
            os.environ["ALIGHT_TOKEN"] = token
            return token
    except Exception:
        pass

    return ""


def _api_headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }


def get_employee_details(token: str, tenant: str, employer_id: str, employee_id: str, base_url: str = BASE_URL) -> dict:
    url = f"{base_url}/{tenant}/{employer_id}/{employee_id}"
    resp = requests.get(url, headers=_api_headers(token), verify=False, timeout=30)
    resp.raise_for_status()
    return resp.json()


def get_employee_addresses(token: str, tenant: str, employer_id: str, employee_id: str, base_url: str = BASE_URL) -> Any:
    url = f"{base_url}/{tenant}/{employer_id}/{employee_id}/addresses"
    resp = requests.get(url, headers=_api_headers(token), verify=False, timeout=30)
    resp.raise_for_status()
    return resp.json()


def get_employee_contacts(token: str, tenant: str, employer_id: str, employee_id: str, base_url: str = BASE_URL) -> Any:
    url = (
        f"{base_url}/{tenant}/{employer_id}/{employee_id}"
        f"/personalcontacts?personalContactTypeGroup=PER"
    )
    resp = requests.get(url, headers=_api_headers(token), verify=False, timeout=30)
    resp.raise_for_status()
    return resp.json()


def get_leave_details(token: str, tenant: str, leave_id: str, env: str = "qa") -> dict:
    """Fetch leave details by leaveId (internal or external) from Leave Service."""
    cfg = ENV_CONFIGS.get(env.lower(), ENV_CONFIGS["qa"])
    leave_base = cfg["leave_base_url"]
    url = f"{leave_base}/leaves/{tenant}/{leave_id}"
    resp = requests.get(url, headers=_api_headers(token), verify=False, timeout=30)
    resp.raise_for_status()
    return resp.json()


# ---------------------------------------------------------------------------
# Leave-request config (from leave_request_config.json)
# ---------------------------------------------------------------------------

def load_leave_config(path: str) -> dict:
    """Load and validate the leave request config JSON file."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Leave config not found: {path}")
    data = json.loads(p.read_text(encoding="utf-8"))
    # Strip comment keys so they don't confuse downstream code
    return {k: v for k, v in data.items() if not k.startswith("_")}


def leave_config_summary(cfg: dict) -> str:
    """Return a human-readable summary of the leave request config for the LLM prompt."""
    lines = []

    # ── Metadata ──────────────────────────────────────────────────────────
    meta = cfg.get("leave_metadata", {})
    if meta.get("leave_id"):
        lines.append(f"Leave ID: {meta['leave_id']}")
    if meta.get("client_name"):
        lines.append(f"Client: {meta['client_name']}")
    if meta.get("date_form_received"):
        lines.append(f"Date Form Received: {meta['date_form_received']}")

    # ── Employee ───────────────────────────────────────────────────────────
    emp = cfg.get("employee", {})
    if emp.get("name"):
        lines.append(f"Employee Name (config): {emp['name']}")
    if emp.get("employee_id"):
        lines.append(f"Employee ID: {emp['employee_id']}")
    if emp.get("employer_name"):
        lines.append(f"Employer: {emp['employer_name']}")
    ws = emp.get("work_schedule", {})
    if ws.get("hours_per_week"):
        lines.append(f"Work Schedule (from employee page): {ws['hours_per_week']} hrs/week")
    if ws.get("schedule_description"):
        lines.append(f"Work Schedule Description: {ws['schedule_description']}")

    # ── Family member ──────────────────────────────────────────────────────
    fm = cfg.get("family_member", {})
    if fm.get("name"):
        lines.append(f"Family Member: {fm['name']} (Relationship: {fm.get('relationship', 'unknown')})")
    if fm.get("date_of_birth"):
        lines.append(f"Family Member DOB: {fm['date_of_birth']}")

    # ── LeavePro cross-check data ──────────────────────────────────────────
    lp = cfg.get("leavepro_data", {})
    if lp:
        lines.append("--- LeavePro System Values (for cross-check) ---")
        if lp.get("leavepro_employee_name"):
            lines.append(f"  LeavePro Employee Name: {lp['leavepro_employee_name']}")
        if lp.get("leavepro_family_member_name"):
            lines.append(f"  LeavePro Family Member Name: {lp['leavepro_family_member_name']}")
        if lp.get("leavepro_work_schedule_hours_per_week"):
            lines.append(f"  LeavePro Work Schedule: {lp['leavepro_work_schedule_hours_per_week']} hrs/week")
        if lp.get("leavepro_leave_type_on_file"):
            lines.append(f"  LeavePro Leave Type: {lp['leavepro_leave_type_on_file']}")
        if lp.get("leavepro_leave_reason_on_file"):
            lines.append(f"  LeavePro Leave Reason: {lp['leavepro_leave_reason_on_file']}")

    # ── Leave application ──────────────────────────────────────────────────
    app = cfg.get("leave_application", {})
    lines.append("--- Requested Leave Details ---")
    if app.get("leave_reason"):
        lines.append(f"  Leave Reason: {app['leave_reason']}")

    cont = app.get("continuous", {})
    if cont.get("requested"):
        lines.append(
            f"  Continuous Leave Requested: {cont.get('start_date', '?')} to {cont.get('end_date', '?')}"
        )
    else:
        lines.append("  Continuous Leave Requested: No")

    interm = app.get("intermittent", {})
    if interm.get("requested"):
        lines.append(
            f"  Intermittent Leave Requested: {interm.get('start_date', '?')} to {interm.get('end_date', '?')}"
        )
        if interm.get("estimated_episodes_per_period"):
            lines.append(
                f"    Episodes: {interm['estimated_episodes_per_period']} per "
                f"{interm.get('period_days', '?')} days, "
                f"each lasting {interm.get('episode_duration_hours_or_days', '?')}"
            )
    else:
        lines.append("  Intermittent Leave Requested: No")

    red = app.get("reduced_schedule", {})
    if red.get("requested"):
        lines.append(
            f"  Reduced Schedule Requested: {red.get('start_date', '?')} to {red.get('end_date', '?')}, "
            f"{red.get('hours_per_day', '?')} hrs/day, {red.get('days_per_week', '?')} days/week"
        )
    else:
        lines.append("  Reduced Schedule Requested: No")

    # ── Determination ──────────────────────────────────────────────────────
    det = cfg.get("determination", {})
    if det.get("determination_due_date"):
        lines.append(f"Determination Due Date: {det['determination_due_date']}")
    if det.get("current_leave_status"):
        lines.append(f"Current Leave Status: {det['current_leave_status']}")
    if det.get("partially_determined"):
        lines.append(
            f"Partially Determined: {det.get('partial_determination_start')} to "
            f"{det.get('partial_determination_end')}"
        )

    # ── Form completeness expectations ─────────────────────────────────────
    exp = cfg.get("form_completeness_expectations", {})
    if exp:
        lines.append("--- Form Completeness Expectations ---")
        lines.append(
            f"  Standard CHCP Form Expected: {exp.get('is_standard_chcp_form', True)}"
        )
        pa = exp.get("part_a", {})
        lines.append(f"  Part A Q1 (Serious Health Condition) Required: {pa.get('q1_serious_health_condition_required', True)}")
        lines.append(f"  Part A Q1 Option-G Triggers Clarification: {pa.get('q1_none_of_above_triggers_clarification', True)}")
        lines.append(f"  Part A Q2 (Job Duties) Required: {pa.get('q2_job_duties_required', False)}")
        lines.append(f"  Part A Q3 (ICD/Medical Facts) Required: {pa.get('q3_icd_code_and_medical_facts_required', True)}")
        lines.append(f"  Part A Q4 (ADLs/Caregiving) Required: {pa.get('q4_adls_caregiving_required', False)}")
        lines.append(f"  Part A Q5 (Treatment Dates) Required: {pa.get('q5_treatment_dates_required', True)}")
        pb = exp.get("part_b", {})
        lines.append(f"  Part B Specialist Contact Required if Referred: {pb.get('specialist_contact_required_if_referred', True)}")
        pc = exp.get("part_c", {})
        lines.append(f"  Part C Leave Dates Required: {pc.get('leave_dates_required', True)}")
        pd = exp.get("part_d", {})
        lines.append(f"  Part D Signature Required: {pd.get('signature_required', True)}")
        lines.append(f"  Part D Date Signed Required: {pd.get('date_signed_required', True)}")
        lines.append(f"  Part D Legibility Required: {pd.get('legibility_required', True)}")

    # ── Client configuration ───────────────────────────────────────────────
    cc = cfg.get("client_configuration", {})
    if cc:
        lines.append("--- Client Configuration ---")
        lines.append(f"  Cover Page Required with Letter: {cc.get('requires_cover_page_with_letter', False)}")
        lines.append(f"  Chiropractor (DC) Addendum Required: {cc.get('chiropractor_addendum_required', False)}")
        lines.append(f"  Attach Blank CHCP Form with Letter: {cc.get('attach_blank_chcp_with_letter', False)}")
        if cc.get("qualified_provider_types"):
            lines.append(f"  Qualified Provider Types: {', '.join(cc['qualified_provider_types'])}")
        if cc.get("unqualified_provider_types"):
            lines.append(f"  Unqualified Provider Types: {', '.join(cc['unqualified_provider_types'])}")
        if cc.get("client_phone_number"):
            lines.append(f"  Client Phone: {cc['client_phone_number']}")
        if cc.get("client_fax_number"):
            lines.append(f"  Client Fax: {cc['client_fax_number']}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Data extraction helpers  (adapt keys to actual API response structure)
# ---------------------------------------------------------------------------

def extract_employee_name(details: dict) -> str:
    """Return 'FirstName LastName' from the employee details payload."""
    # Common response shapes — adjust if the real payload differs
    emp = details.get("data") or details
    if isinstance(emp, list):
        emp = emp[0]
    first = emp.get("firstName", "") or emp.get("first_name", "")
    last = emp.get("lastName", "") or emp.get("last_name", "")
    return f"{first} {last}".strip()


def extract_employer_name(details: dict) -> str:
    """Return the employer / client name from the employee details payload."""
    emp = details.get("data") or details
    if isinstance(emp, list) and emp:
        emp = emp[0]
    return (
        emp.get("employerName")
        or emp.get("employerDisplayName")
        or emp.get("clientName")
        or emp.get("employer_name")
        or emp.get("client_name")
        or ""
    )


def extract_address(addresses: Any) -> dict:
    """Return a dict with addressLine1, addressLine2, city, state, zip."""
    if isinstance(addresses, list):
        data = addresses
    elif isinstance(addresses, dict):
        data = addresses.get("data") or addresses
    else:
        data = []

    def get_addr_type(a: dict) -> str:
        t = a.get("addressType") or a.get("type") or ""
        if isinstance(t, dict):
            return (t.get("code") or t.get("value") or "").upper()
        return str(t).upper()

    if isinstance(data, list):
        # Prefer MAIL or HOME address; fall back to first entry
        addr = next(
            (a for a in data if get_addr_type(a) in ("MAIL", "MAILING", "HOME", "RESIDENTIAL")),
            data[0] if data else {},
        )
    elif isinstance(data, dict):
        addr = data
    else:
        addr = {}

    return {
        "line1": addr.get("addressLine1") or addr.get("address1") or addr.get("line1", "") or "",
        "line2": addr.get("addressLine2") or addr.get("address2") or addr.get("line2", "") or "",
        "city": addr.get("city", "") or "",
        "state": addr.get("state") or addr.get("stateCode", "") or "",
        "zip": addr.get("zipCode") or addr.get("postalCode") or addr.get("zip", "") or "",
    }


def extract_contact_phone(contacts: Any) -> str:
    """Return the first personal-contact phone number found."""
    if isinstance(contacts, list):
        data = contacts
    elif isinstance(contacts, dict):
        data = contacts.get("data") or contacts
    else:
        data = []

    if isinstance(data, list):
        for c in data:
            phone = c.get("phoneNumber") or c.get("phone", "")
            if phone:
                return phone
    elif isinstance(data, dict):
        return data.get("phoneNumber") or data.get("phone", "") or ""
    return ""


# ---------------------------------------------------------------------------
# PDF OCR via Azure Document Intelligence
# ---------------------------------------------------------------------------

def _get_azure_di_key() -> str:
    """Fetch the Azure DI API key from AWS SSM Parameter Store."""
    session = boto3.Session(profile_name=AWS_PROFILE, region_name=AWS_REGION)
    ssm = session.client("ssm")
    return ssm.get_parameter(Name=SSM_KEY_PATH)["Parameter"]["Value"]


def extract_text_from_pdf(pdf_path: str) -> str:
    """OCR a scanned PDF using Azure Document Intelligence and return full text."""
    from azure.core.credentials import AzureKeyCredential
    from azure.ai.documentintelligence import DocumentIntelligenceClient
    from azure.ai.documentintelligence.models import AnalyzeDocumentRequest

    pdf_bytes = Path(pdf_path).read_bytes()
    print(f"  PDF size: {len(pdf_bytes):,} bytes")

    key = _get_azure_di_key()
    client = DocumentIntelligenceClient(
        endpoint=AZURE_DI_ENDPOINT,
        credential=AzureKeyCredential(key),
    )
    poller = client.begin_analyze_document(
        "prebuilt-layout",
        AnalyzeDocumentRequest(bytes_source=pdf_bytes),
    )
    result = poller.result()

    # Try paragraphs first (better structure), fall back to lines
    paragraphs = getattr(result, "paragraphs", None)
    if paragraphs:
        parts = [p.content for p in paragraphs if getattr(p, "content", None)]
        if parts:
            return "\n\n".join(parts)

    pages = getattr(result, "pages", None)
    if pages:
        page_texts = []
        for i, page in enumerate(pages, 1):
            lines = getattr(page, "lines", None)
            if lines:
                page_texts.append(
                    f"--- Page {i} ---\n"
                    + "\n".join(ln.content for ln in lines if getattr(ln, "content", None))
                )
        if page_texts:
            return "\n\n".join(page_texts)

    return ""


# ---------------------------------------------------------------------------
# Bedrock LLM — parse medical form text into structured JSON
# ---------------------------------------------------------------------------

_BEDROCK_CLIENT = None  # module-level singleton — reuses the SSL connection pool


def _get_bedrock_client():
    global _BEDROCK_CLIENT
    if _BEDROCK_CLIENT is not None:
        return _BEDROCK_CLIENT

    session = boto3.Session(profile_name=AWS_PROFILE, region_name=AWS_REGION)
    # Force SSO credential resolution now (before the actual Bedrock call)
    # to surface auth errors early and avoid silent hangs inside urllib3.
    try:
        creds = session.get_credentials()
        if creds is not None:
            creds.get_frozen_credentials()
    except Exception as _cred_err:
        raise RuntimeError(
            f"AWS credential refresh failed for profile '{AWS_PROFILE}'. "
            f"Run:  aws sso login --sso-session SG-QC\n  Detail: {_cred_err}"
        ) from _cred_err

    _BEDROCK_CLIENT = session.client(
        "bedrock-runtime",
        region_name=AWS_REGION,
        config=Config(
            region_name=AWS_REGION,
            read_timeout=300,
            connect_timeout=30,
            retries={"max_attempts": 2, "mode": "adaptive"},
        ),
    )
    return _BEDROCK_CLIENT


def invoke_bedrock(prompt: str, system_text: str, model_id: str = BEDROCK_MODEL_ID) -> dict:
    """Call Bedrock Converse API and return parsed JSON."""
    client = _get_bedrock_client()

    start = time.time()
    resp = client.converse(
        modelId=model_id,
        system=[{"text": system_text}],
        messages=[{"role": "user", "content": [{"text": prompt}]}],
        inferenceConfig={"temperature": 0.05, "maxTokens": 8192},
    )
    duration = time.time() - start

    content_blocks = resp["output"]["message"]["content"]
    response_text = "".join(
        block.get("text", "") for block in content_blocks if isinstance(block, dict)
    )

    usage = resp.get("usage", {})
    print(f"  Bedrock: {usage.get('inputTokens', 0)} in / {usage.get('outputTokens', 0)} out tokens, {duration:.1f}s")

    # Strip code fences and parse JSON
    cleaned = re.sub(r"^\s*```(?:json)?\s*", "", response_text.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```\s*$", "", cleaned)
    return json.loads(cleaned)


MEDICAL_FORM_SYSTEM = (
    "You are a medical leave form analyst. Extract structured information from the "
    "scanned Health Care Provider Statement form. Return ONLY valid JSON."
)

MEDICAL_FORM_PROMPT = """Analyze the following OCR text extracted from a scanned Health Care Provider Statement form.

Extract the information and return a JSON object with the following structure. For each field, provide the text that the health care provider wrote/checked on the form. Use null if a section is blank or not applicable.

{{
  "part_a": {{
    "question_1_serious_health_conditions": "What factors (1a-1g) are checked and any dates",
    "question_1a_inpatient_dates": "Admission and discharge dates if applicable",
    "question_2_job_duties": "Job duties the employee cannot perform (null if not applicable)",
    "question_3_icd_code_and_specifics": "ICD code, diagnosis, symptoms, treatment details",
    "question_4_caregiving_duties": "Medically necessary caregiving duties described",
    "question_5_dates_frequency": "Start dates, frequency of appointments, end dates"
  }},
  "part_b": {{
    "question_1_medications": "Whether medications are prescribed",
    "question_2_other_provider": "Whether referred to another provider",
    "question_3_provider_contact": "Name and contact info of referral",
    "question_4_specialist_type": "Type of specialist"
  }},
  "part_c": {{
    "question_1_continuous_leave_dates": "Start and end dates for continuous leave",
    "leave_type": "continuous, reduced, intermittent, or combination",
    "intermittent_details": "Frequency, duration, dates if intermittent"
  }},
  "part_d": {{
    "provider_name": "Provider's name",
    "provider_title": "Provider's title/credentials",
    "provider_signature": "Present or Not present",
    "provider_specialty": "Provider's specialty",
    "provider_date": "Date signed",
    "provider_address": "Present or address text",
    "provider_phone_fax": "Phone and fax numbers"
  }}
}}

--- OCR TEXT ---
{ocr_text}
--- END OCR TEXT ---

Return ONLY the JSON object, no other text."""


def analyze_medical_form(ocr_text: str) -> dict:
    """Send OCR text to Bedrock and get structured medical form data."""
    prompt = MEDICAL_FORM_PROMPT.format(ocr_text=ocr_text)
    return invoke_bedrock(prompt, MEDICAL_FORM_SYSTEM)


# ---------------------------------------------------------------------------
# Clarification assessment — rules, prompts, and LLM call
# ---------------------------------------------------------------------------

CLARIFICATION_RULES = """
CLARIFICATION LETTER RULES — Health Care Provider Statement (FMLA/Leave)

PART A — HEALTH CARE PROVIDER STATEMENT:
Rule 1 — SERIOUS HEALTH CONDITION (Q1): Must be checked. If blank OR only option 'g'
  (None of the above) is checked → clarification required.
  Accepted options: (a) Inpatient care, (b) Incapacity plus treatment, (c) Pregnancy,
  (d) Chronic condition, (e) Permanent/long-term, (f) Multiple treatments.

Rule 2 — INPATIENT DATES (Q1a): If option (a) Inpatient care is selected, admission
  AND discharge dates must be provided. Missing dates → clarification required.

Rule 3 — JOB DUTIES (Q2): Required ONLY when the leave reason is for the EMPLOYEE'S
  OWN health condition. NOT required for family-member leave. Blank when required →
  clarification required.

Rule 4 — ICD CODE / DIAGNOSIS (Q3): Medical facts, diagnosis, or symptoms should be
  present. If entirely blank → clarification required.

Rule 5 — CAREGIVING / ADL's (Q4): Required ONLY when leave reason is for a FAMILY
  MEMBER's health condition. Activities of Daily Living (ADLs) must be described.
  Blank when required → clarification required.

Rule 6 — TREATMENT DATES (Q5): Required unless Part A Q1 is Inpatient Care (in that
  case hospitalisation dates in Q1a substitute). If Q5 is blank and Q1 is NOT
  inpatient → clarification required.

PART B — OTHER MEDICAL FACTS:
Rule 7 — SPECIALIST REFERRAL: If referral to another provider/specialist is indicated,
  the specialist type AND contact information must be provided. Missing when referral
  is indicated → clarification required.

PART C — LEAVE PERIOD:
Rule 8 — DATES REQUIRED: Continuous, intermittent, or reduced-schedule leave must
  have explicit start and end dates. Missing dates → clarification required.

Rule 9 — LEAVE TYPE MISMATCH: If the employee requested one leave type (e.g.,
  intermittent) but the provider certified a different type (e.g., only continuous),
  → clarification required.

Rule 10 — DATE MISMATCH: If provider-certified dates in Part C differ from the
  employee-requested leave dates → clarification required. Partial determination for
  the overlapping period is allowed; clarification is needed for remaining dates.

PART D — PROVIDER INFORMATION:
Rule 11 — SIGNATURE REQUIRED: Provider must have signed the form. Absent or not
  present → clarification required.

Rule 12 — DATE SIGNED / TIMELINESS: Form must be signed and dated. If not dated, OR
  if the signature date is more than 30 days before today's date (old paperwork) →
  clarification required. Attach a blank CHCP form with the letter.

Rule 13 — PROVIDER QUALIFICATION: Must be signed by a qualified health care provider:
  Qualified: MD, DO, NP, PA, CNM, LCSW, PhD, PsyD, etc.
  NOT qualified alone: RN (Registered Nurse) → clarification required.
  Chiropractor (DC): Requires additional verification (subluxation of spine,
    treatment dates within last 6 months, X-ray documentation).

Rule 14 — LEGIBILITY: If the health care provider section is illegible →
  clarification required.

DOCUMENT FORMAT:
Rule 15 — NON-STANDARD FORM: If the received document is NOT a standard Certification
  of Health Care Provider (CHCP) form, verify that all required information is present
  (Q1–Q5 of Part A, Part C dates, Part D signature/credentials). Any missing required
  item → clarification required.

Rule 16 — OLD PAPERWORK: If the form was signed more than 30 days before the date it
  was received (today's date) → clarification required. A blank CHCP form should be
  attached so the provider can submit a fresh document.
"""

CLARIFICATION_ASSESS_SYSTEM = (
    "You are a leave administration specialist reviewing FMLA/leave certification "
    "documents. Determine whether a clarification letter must be sent to the employee "
    "by applying the provided rules to the given employee and form data. "
    "Return ONLY valid JSON."
)

CLARIFICATION_ASSESS_PROMPT = """Review the Health Care Provider Statement and employee data below.

=== TODAY'S DATE ===
{today_str}

=== CLARIFICATION RULES ===
{rules}

=== EMPLOYEE INFORMATION (from HR API) ===
{employee_info}

=== LEAVE REQUEST (from LeavePro / leave_request_config.json) ===
{leave_request_info}

=== EXTRACTED FORM DATA (Azure Document Intelligence OCR + LLM analysis) ===
{form_analysis}

=== DATE & LEAVE-TYPE MISMATCH INSTRUCTIONS ===
Compare the "Requested Leave Type" and dates in the LEAVE REQUEST section above
against Part C of the EXTRACTED FORM DATA.
- If the requested leave type does not match what the provider certified in Part C
  → report a Rule 9 (LEAVE TYPE MISMATCH) issue.
- If the requested start date OR end date does not match the provider-certified
  dates in Part C → report a Rule 10 (DATE MISMATCH) issue. Note the exact
  discrepancy (employee requested vs. provider certified).
- Also flag any apparent typos in years (e.g. 2016 instead of 2026) as a
  Rule 10 issue requiring clarification.
- Check "Date Form Received" against the provider signature date in Part D:
  if the signed date is more than 30 days before the received date → Rule 16
  (OLD PAPERWORK) issue.

=== TASK ===
Apply every rule above to the form data and employee information. For each rule that
is triggered, record a finding. Then decide whether a clarification letter must be sent.

Return a JSON object with this exact structure (no other text):
{{
  "needs_clarification": true or false,
  "issues": [
    {{
      "rule_reference": "Rule N — SHORT TITLE",
      "section": "e.g. Part A Q1 — Serious Health Condition",
      "issue": "Concise description of the problem",
      "detail": "The specific value or absence found in the form/API data"
    }}
  ],
  "overall_assessment": "Paragraph summarising all findings and the recommendation",
  "recommended_action": "SEND_CLARIFICATION or NO_CLARIFICATION_NEEDED"
}}"""


def build_employee_info_text(
    details: dict,
    address: dict,
    contact_phone: str,
    employee_name: str,
) -> str:
    """Compose a readable employee summary for the clarification-assessment prompt."""
    lines = [f"Employee Name: {employee_name}"]
    addr_parts = filter(None, [
        address.get("line1", ""),
        address.get("line2", ""),
        address.get("city", ""),
        (address.get("state", "") + " " + address.get("zip", "")).strip(),
    ])
    lines.append("Address: " + ", ".join(addr_parts))
    if contact_phone:
        lines.append(f"Phone: {contact_phone}")

    # Include any leave-related fields returned by the API
    emp = details.get("data") or details
    if isinstance(emp, list) and emp:
        emp = emp[0]
    if isinstance(emp, dict):
        for key in [
            "leaveReason", "leaveType", "requestedStartDate", "requestedEndDate",
            "leaveStatus", "relationship", "familyMemberName",
            "leavePurpose", "leaveCategory", "employeeType",
        ]:
            val = emp.get(key)
            if val:
                lines.append(f"{key}: {val}")

    return "\n".join(lines)


def assess_clarification_needed(
    analysis: dict,
    employee_info_text: str,
    today_str: str,
    leave_cfg: dict | None = None,
) -> dict:
    """Call Bedrock to assess whether a clarification letter must be sent."""
    leave_request_info = (
        leave_config_summary(leave_cfg)
        if leave_cfg
        else "(No leave-request config provided — skipping date/type mismatch check)"
    )
    prompt = CLARIFICATION_ASSESS_PROMPT.format(
        today_str=today_str,
        rules=CLARIFICATION_RULES,
        employee_info=employee_info_text,
        leave_request_info=leave_request_info,
        form_analysis=json.dumps(analysis, indent=2),
    )
    return invoke_bedrock(prompt, CLARIFICATION_ASSESS_SYSTEM)


# ---------------------------------------------------------------------------
# Table mapping: LLM analysis → "Provider notes" column (col 1)
# ---------------------------------------------------------------------------

# Maps keywords in the "What needs your attention" column to JSON paths
TABLE_ROW_MAPPING = [
    ("factors (1a through 1g)", "part_a.question_1_serious_health_conditions"),
    ("dates for the overnight stay", "part_a.question_1a_inpatient_dates"),
    ("specific job duties", "part_a.question_2_job_duties"),
    ("specific symptoms or treatments", "part_a.question_3_icd_code_and_specifics"),
    ("need to do for your family member", "part_a.question_4_caregiving_duties"),
    ("did this health condition start", "part_a.question_5_dates_frequency"),
    ("medications medically necessary", "part_b.question_1_medications"),
    ("another provider involved", "part_b.question_2_other_provider"),
    ("who specifically", "part_b.question_3_provider_contact"),
    ("kind of specialist", "part_b.question_4_specialist_type"),
    ("requesting continuous leave", "part_c.question_1_continuous_leave_dates"),
    ("dates listed on the employee statement", "part_c.question_1_continuous_leave_dates"),
    ("certified you for continuous leave, but you requested reduced", "part_c.leave_type"),
    ("selected intermittent/reduced schedule", "part_c.leave_type"),
    ("anticipate you will need to be away", "part_c.intermittent_details"),
    ("taken time off related to this health condition prior", "part_c.intermittent_details"),
    ("only forms signed, dated", "part_d.provider_date"),
    ("health care provider section is illegible", "part_d.provider_signature"),
]


def _get_nested(data: dict, dotted_path: str):
    """Get a value from nested dict using 'part_a.question_1' path."""
    keys = dotted_path.split(".")
    val = data
    for k in keys:
        if isinstance(val, dict):
            val = val.get(k)
        else:
            return None
    return val


def fill_table_with_analysis(doc: Document, analysis: dict):
    """Fill the 'Provider notes' column (col 1) in table 0 based on LLM analysis."""
    if not doc.tables:
        print("  WARNING: No tables found in document.")
        return

    table = doc.tables[0]
    filled_count = 0

    for row in table.rows:
        cells = row.cells
        if len(cells) < 2:
            continue

        col0_text = cells[0].text.lower()

        for substring, json_path in TABLE_ROW_MAPPING:
            if substring.lower() in col0_text:
                value = _get_nested(analysis, json_path)
                if value and str(value).lower() != "null":
                    # Write into the Provider notes cell (column 1)
                    target_cell = cells[1]
                    # Clear existing placeholder runs
                    for para in target_cell.paragraphs:
                        for run in para.runs:
                            if run.font.highlight_color == WD_COLOR_INDEX.YELLOW:
                                run.text = ""
                                run.font.highlight_color = None
                    # Write value into first paragraph
                    if target_cell.paragraphs:
                        target_cell.paragraphs[0].text = str(value)
                    filled_count += 1
                break

    # Fill Part D details as a combined summary in signature rows
    part_d = analysis.get("part_d", {})
    if part_d:
        part_d_lines = []
        if part_d.get("provider_name"):
            part_d_lines.append(f"Provider: {part_d['provider_name']}")
        if part_d.get("provider_title"):
            part_d_lines.append(f"Title: {part_d['provider_title']}")
        if part_d.get("provider_signature"):
            part_d_lines.append(f"Signature: {part_d['provider_signature']}")
        if part_d.get("provider_specialty"):
            part_d_lines.append(f"Specialty: {part_d['provider_specialty']}")
        if part_d.get("provider_date"):
            part_d_lines.append(f"Dated: {part_d['provider_date']}")
        if part_d.get("provider_address"):
            part_d_lines.append(f"Address: {part_d['provider_address']}")
        if part_d.get("provider_phone_fax"):
            part_d_lines.append(f"Phone/Fax: {part_d['provider_phone_fax']}")

        if part_d_lines:
            for row in table.rows:
                cells = row.cells
                if len(cells) < 2:
                    continue
                if "signed, dated, and submitted" in cells[0].text.lower() or \
                   "illegible" in cells[0].text.lower():
                    p = cells[1].paragraphs[0]
                    p.clear()
                    r = p.add_run("\n".join(part_d_lines))
                    r.font.highlight_color = WD_COLOR_INDEX.BRIGHT_GREEN
                    filled_count += 1
                    break

    print(f"  Filled {filled_count} table rows with provider notes.")


# Maps rule numbers (from the clarification assessment) to the table row keywords
# they correspond to.  Section-header rows (PART A/B/C/D) are kept if any child
# row in that section survives pruning.
RULE_TO_TABLE_ROW_KEYWORDS = {
    1:  ["factors (1a through 1g)"],
    2:  ["dates for the overnight stay"],
    3:  ["specific job duties"],
    4:  ["specific symptoms or treatments"],
    5:  ["need to do for your family member"],
    6:  ["did this health condition start"],
    7:  ["another provider involved", "who specifically", "kind of specialist"],
    8:  ["requesting continuous leave", "dates listed on the employee statement"],
    9:  ["certified you for continuous leave, but you requested reduced",
         "selected intermittent/reduced schedule"],
    10: ["dates listed on the employee statement", "requesting continuous leave"],
    12: ["only forms signed, dated"],
    14: ["health care provider section is illegible"],
    16: ["only forms signed, dated"],
}

SECTION_HEADERS = [
    "part a: medical facts",
    "part b: treatment needed",
    "part c: amount of leave needed",
    "part d: health care provider signature",
]


def prune_table_to_triggered_rules(doc: Document, issues: list):
    """Remove table rows that don't correspond to any triggered rule."""
    if not doc.tables:
        return
    table = doc.tables[0]

    triggered_rules: set[int] = set()
    for issue in issues:
        ref = issue.get("rule_reference", "")
        m = re.match(r"Rule\s+(\d+)", ref)
        if m:
            triggered_rules.add(int(m.group(1)))

    if not triggered_rules:
        return

    keep_keywords: set[str] = set()
    for rule_num in triggered_rules:
        for kw in RULE_TO_TABLE_ROW_KEYWORDS.get(rule_num, []):
            keep_keywords.add(kw.lower())

    rows_to_remove: list[int] = []
    kept_sections: set[str] = set()

    for ri in range(len(table.rows) - 1, 0, -1):  # skip header row 0
        cell0_text = table.rows[ri].cells[0].text.lower().strip()

        is_header = any(sh in cell0_text for sh in SECTION_HEADERS)
        if is_header:
            if not any(sh in cell0_text for sh in kept_sections):
                rows_to_remove.append(ri)
            continue

        keep = any(kw in cell0_text for kw in keep_keywords)
        if keep:
            for check_ri in range(ri - 1, -1, -1):
                check_text = table.rows[check_ri].cells[0].text.lower().strip()
                if any(s in check_text for s in SECTION_HEADERS):
                    kept_sections.add(next(s for s in SECTION_HEADERS if s in check_text))
                    break
        else:
            rows_to_remove.append(ri)

    tbl_element = table._tbl
    for ri in sorted(rows_to_remove, reverse=True):
        row_element = table.rows[ri]._tr
        tbl_element.remove(row_element)

    print(f"  Pruned table: removed {len(rows_to_remove)} irrelevant rows, "
          f"kept {len(table.rows)} rows.")


# ---------------------------------------------------------------------------
# Document filling (employee info in yellow fields)
# ---------------------------------------------------------------------------

def fill_document(
    template_path: str,
    employee_name: str,
    address: dict,
    client_name: str = "",
    leave_id: str = "",
    client_phone: str = "",
    due_date: str = "",
    submission_date: str = "",
    upload_url: str = "",
    fax_number: str = "",
    mailing_address: str = "",
) -> Document:
    """
    Fill yellow-highlighted placeholders in the Clarification Letter template.

    Dates:
      due_date        — determination due date shown in the DUE banner (today + 10)
      submission_date — 'resubmit by' deadline throughout the letter  (today + 9)
    """
    # Copy template to a temp file so it works even when Word has it open
    with tempfile.NamedTemporaryFile(suffix=".docx", delete=False) as tmp:
        tmp_path = tmp.name
    shutil.copy2(template_path, tmp_path)
    doc = Document(tmp_path)
    os.unlink(tmp_path)

    city_state_zip = ", ".join(
        filter(None, [address["city"], address["state"]])
    )
    if address["zip"]:
        city_state_zip += f" {address['zip']}"

    # ── Simple single-run replacements ─────────────────────────────────────
    replacements: dict = {}

    if employee_name:
        replacements["Employee Name"] = employee_name
    if address["line1"]:
        replacements["Employee Address Line 1"] = address["line1"]
    replacements["Employee Address Line 2"] = address["line2"]  # blank if empty
    if city_state_zip:
        replacements["City, State Zip Code"] = city_state_zip
    if client_name:
        replacements["[Client Name]"] = client_name
    if leave_id:
        replacements["[Leave ID]"] = leave_id
    if client_phone:
        replacements["1.XXX.XXX.XXXX"] = client_phone

    # ── URL, Fax, and Address placeholders (bottom of letter) ──────────
    if upload_url:
        replacements["[URL"] = upload_url       # P31 R2 (first run of [URL.com])
        replacements["URL"] = upload_url         # P37 R2 (standalone URL run)
        replacements[".com"] = ""               # continuation run — absorbed into URL
    if mailing_address:
        replacements["[Address]"] = mailing_address

    # ── [Alight or another program name] — appears as 1, 3, or 4 yellow runs ─
    # Hardcoded to "Alight"; continuation runs are blanked out.
    replacements["[Alight or another program name]"] = "Alight"
    replacements["[Alight or another "] = "Alight"  # P30 first run
    replacements["program name"] = ""               # P30 continuation
    replacements["[Alight or "] = "Alight"           # P40 first run
    replacements["Another"] = ""                     # P40 continuation
    replacements[" Program"] = ""                    # P40 continuation
    replacements[" name]"] = ""                      # P40 continuation

    def process_runs(runs, para_text: str = ""):
        for run in runs:
            if run.font.highlight_color != WD_COLOR_INDEX.YELLOW:
                continue
            raw = run.text

            # ── Date placeholders — context decides which date to use ──────
            if raw.strip() == "Month XX, year":
                run.text = due_date if ("DUE" in para_text and due_date) else (submission_date or due_date)
                run.font.highlight_color = WD_COLOR_INDEX.BRIGHT_GREEN
                continue

            # ── Fax number — same placeholder as phone but may differ ────────
            if raw.strip() == "1.XXX.XXX.XXXX" and "Fax:" in para_text and fax_number:
                run.text = fax_number
                run.font.highlight_color = WD_COLOR_INDEX.BRIGHT_GREEN
                continue

            # Try exact match first (preserves trailing spaces in run text)
            # then fall back to stripped match
            key = raw if raw in replacements else raw.strip()
            if key in replacements:
                run.text = replacements[key]
                run.font.highlight_color = WD_COLOR_INDEX.BRIGHT_GREEN if replacements[key] else None
            # Bracket-only runs ([ or ]) — strip them out
            elif raw.strip() in ("[", "]"):
                run.text = ""
                run.font.highlight_color = None

    # Delete CM instruction paragraph (P22: "[CM: Update areas in yellow…]")
    for para in doc.paragraphs:
        if para.text.startswith("[CM:"):
            p_element = para._element
            p_element.getparent().remove(p_element)

    # Process body paragraphs (page 1 and beyond)
    for para in doc.paragraphs:
        process_runs(para.runs, para_text=para.text)

    # Process table cells as well
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                for para in cell.paragraphs:
                    process_runs(para.runs, para_text=para.text)

    return doc


# ---------------------------------------------------------------------------
# Dry-run sample data (previously verified — mirrors real API response shape)
# ---------------------------------------------------------------------------
_DRY_RUN_DETAILS   = {"firstName": "John", "lastName": "Reed"}
_DRY_RUN_ADDRESSES = {
    "data": [{
        "addressType": "HOME",
        "addressLine1": "123 Main Street",
        "addressLine2": "Apt 4B",
        "city": "Chicago",
        "state": "IL",
        "zipCode": "60601",
    }]
}
_DRY_RUN_CONTACTS  = {"data": [{"phoneNumber": "1.800.555.1234"}]}


# ---------------------------------------------------------------------------
# Email — send the filled clarification letter
# ---------------------------------------------------------------------------

def _load_email_settings() -> dict:
    """Load email config from settings.yaml."""
    p = Path(SETTINGS_FILE)
    if not p.exists():
        return {}
    with p.open(encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    return cfg.get("email", {})


def send_clarification_email(
    docx_path: str,
    employee_name: str,
    leave_id: str,
    to_addresses: list[str] | None = None,
) -> None:
    """Email the filled clarification letter as an attachment.

    SMTP config is read from settings.yaml → email section.
    If smtp_host is blank, the email is logged but not sent (dry-run).
    """
    email_cfg = _load_email_settings()
    smtp_host = email_cfg.get("smtp_host", "")
    smtp_port = int(email_cfg.get("smtp_port", 25))
    from_addr = email_cfg.get("from_address", "leave-automation@alight.com")

    # Recipients: explicit arg > settings.yaml
    if not to_addresses:
        raw = email_cfg.get("to_addresses", "")
        to_addresses = [a.strip() for a in raw.split(",") if a.strip()] if raw else []
    if not to_addresses:
        print("  No email recipients configured — skipping.")
        return

    subject = f"Clarification Letter — {employee_name} (Leave ID {leave_id})"
    body = (
        f"Please find the attached Clarification Letter for {employee_name} "
        f"(Leave ID: {leave_id}).\n\n"
        f"This letter was auto-generated and requires review before sending "
        f"to the employee.\n"
    )

    msg = MIMEMultipart()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = ", ".join(to_addresses)
    msg.attach(MIMEText(body, "plain"))

    # Attach the DOCX
    docx_bytes = Path(docx_path).read_bytes()
    part = MIMEBase("application", "vnd.openxmlformats-officedocument.wordprocessingml.document")
    part.set_payload(docx_bytes)
    encoders.encode_base64(part)
    part.add_header(
        "Content-Disposition",
        f'attachment; filename="{Path(docx_path).name}"',
    )
    msg.attach(part)

    if not smtp_host:
        print(f"  [DRY RUN] Email not sent (smtp_host is blank).")
        print(f"    To      : {', '.join(to_addresses)}")
        print(f"    Subject : {subject}")
        print(f"    Attach  : {Path(docx_path).name}")
        return

    try:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as server:
            server.ehlo()
            if server.has_extn("STARTTLS"):
                server.starttls()
                server.ehlo()
            server.sendmail(from_addr, to_addresses, msg.as_string())
        print(f"  Email sent to {', '.join(to_addresses)}")
    except (OSError, smtplib.SMTPException) as exc:
        print(f"  WARNING: Email sending failed — {exc}")
        print(f"    SMTP host: {smtp_host}:{smtp_port}")
        print(f"    To       : {', '.join(to_addresses)}")
        print(f"    The DOCX was saved successfully; email can be sent manually.")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def parse_config(config_str: str) -> dict:
    """Parse 'tenant=xx,employerId=xx,employeeId=xx' into a dict."""
    result = {}
    for part in config_str.split(","):
        part = part.strip()
        if "=" not in part:
            raise ValueError(f"Invalid config entry (expected key=value): '{part}'")
        key, _, value = part.partition("=")
        result[key.strip()] = value.strip()
    return result


def main():
    parser = argparse.ArgumentParser(
        description="Fetch employee data and fill the Clarification Letter template."
    )
    parser.add_argument(
        "--config",
        default="",
        metavar="tenant=xx,employerId=xx,employeeId=xx",
        help="Employee identifiers as comma-separated key=value pairs",
    )
    parser.add_argument(
        "--env",
        default="qa",
        choices=["qa", "qc"],
        help="Environment to target: qa (default) or qc",
    )
    parser.add_argument(
        "--leave-id",
        default="",
        metavar="LEAVE_ID",
        help="Leave ID (external or internal). If provided, leave details will be queried from Leave Service.",
    )
    parser.add_argument(
        "--tenant",
        default="",
        metavar="TENANT",
        help="Tenant name (defaults to FISERV or tenant in --config)",
    )
    parser.add_argument(
        "--pdf",
        default="",
        metavar="PATH",
        help="Path to scanned Health Care Provider Statement PDF (triggers OCR + LLM analysis)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Skip employee API calls and use previously-verified sample data (no token needed)",
    )
    parser.add_argument(
        "--leave-config",
        default="",
        metavar="PATH",
        help=(
            "Path to a JSON leave-request config file (leave_request_config.json). "
            "Supplies employee-requested dates and leave type from LeavePro so that "
            "date/type mismatches with the provider form trigger clarification."
        ),
    )
    args = parser.parse_args()

    # Parse the config flag if provided
    cfg = {}
    if args.config:
        try:
            cfg = parse_config(args.config)
        except ValueError as exc:
            parser.error(str(exc))

    tenant = cfg.get("tenant") or cfg.get("Tenant") or args.tenant or ""
    employer_id = cfg.get("employerId") or cfg.get("employerid", "")
    employee_id = cfg.get("employeeId") or cfg.get("employeeid", "")
    leave_id = args.leave_id or cfg.get("leaveId") or cfg.get("leave_id", "")

    # Read Bearer token — from env var first, then OAuth2 via Secrets Manager, then SSM
    token = fetch_alight_token(args.env) if not args.dry_run else ""
    if not token and not args.dry_run:
        parser.error(
            "Bearer token not found.\n"
            "\n"
            "Option 1 — Automated OAuth2 token generation (requires AWS SSO login):\n"
            "  aws sso login --profile SG-alight-dv\n"
            "\n"
            "Option 2 — Set manually for this session:\n"
            "  $env:ALIGHT_TOKEN = 'eyJ...paste_your_token_here'\n"
            "\n"
            "Option 3 — Run the helper script:\n"
            "  .\\get_token.ps1\n"
            "\n"
            "Tip: add --dry-run to skip API calls and test with sample data."
        )

    # If leave_id is provided and we are missing employer_id/employee_id, resolve from Leave Service
    leave_data = None
    if leave_id and token:
        try:
            lookup_tenant = tenant or "LIFESPAN"
            print(f"Fetching leave details for leave ID {leave_id} (tenant {lookup_tenant}, env {args.env}) …")
            leave_data = get_leave_details(token, lookup_tenant, leave_id, env=args.env)
            if not employer_id and leave_data.get("employerId"):
                employer_id = str(leave_data["employerId"])
            if not employee_id and leave_data.get("employeeId"):
                employee_id = str(leave_data["employeeId"])
            if leave_data.get("tenant"):
                tenant = leave_data["tenant"]
            elif not tenant:
                tenant = lookup_tenant
            print(f"  Resolved from Leave API: employerId={employer_id}, employeeId={employee_id}, tenant={tenant}")
        except Exception as exc:
            print(f"  Warning: could not query leave details from {args.env}: {exc}")

    if not tenant:
        tenant = "LIFESPAN"

    if not all([tenant, employer_id, employee_id]):
        parser.error(
            "Missing employee identifiers. Must provide --config 'tenant=xx,employerId=xx,employeeId=xx' "
            "or --leave-id with a valid leave that can be resolved via the Leave Service."
        )

    # --- Step 0: Load optional leave-request config ---
    leave_cfg: dict = {}
    if args.leave_config:
        try:
            leave_cfg = load_leave_config(args.leave_config)
            print(f"Loaded leave config: {args.leave_config}")
        except FileNotFoundError as exc:
            parser.error(str(exc))

    # Enrich leave_cfg with live leave API data if available
    if leave_data:
        meta = leave_cfg.setdefault("leave_metadata", {})
        meta["leave_id"] = str(leave_id)
        if leave_data.get("employerDisplayName") and not meta.get("client_name"):
            meta["client_name"] = leave_data.get("employerDisplayName")
        lr = leave_cfg.setdefault("leave_request", {})
        if leave_data.get("leaveStartDate") and not lr.get("requested_start_date"):
            lr["requested_start_date"] = leave_data["leaveStartDate"]
        if leave_data.get("leaveEndDate") and not lr.get("requested_end_date"):
            lr["requested_end_date"] = leave_data["leaveEndDate"]
        if leave_data.get("leaveReason") and not lr.get("leave_type"):
            lr["leave_type"] = leave_data["leaveReason"]

    # --- Step 1: Fetch employee data from APIs (or use sample data) ---
    emp_base_url = ENV_CONFIGS.get(args.env, ENV_CONFIGS["qa"])["employee_base_url"]
    if args.dry_run:
        print("[DRY RUN] Using previously-verified sample employee data (no API calls).")
        details   = _DRY_RUN_DETAILS
        addresses = _DRY_RUN_ADDRESSES
        contacts  = _DRY_RUN_CONTACTS
    else:
        print(f"Fetching details for employee {employee_id} (employer {employer_id}, tenant {tenant}, env {args.env}) …")
        details   = get_employee_details(token, tenant, employer_id, employee_id, base_url=emp_base_url)
        addresses = get_employee_addresses(token, tenant, employer_id, employee_id, base_url=emp_base_url)
        contacts  = get_employee_contacts(token, tenant, employer_id, employee_id, base_url=emp_base_url)

    employee_name = extract_employee_name(details)
    address = extract_address(addresses)
    contact_phone = extract_contact_phone(contacts)

    # Employer / client name: prefer API response, fall back to leave_cfg
    employer_name = extract_employer_name(details)
    if not employer_name:
        employer_name = (leave_cfg.get("leave_metadata", {}).get("client_name") or
                         leave_cfg.get("employee", {}).get("employer_name") or "")

    # Leave ID and client phone from the leave-request config or args
    if not leave_id:
        leave_id = leave_cfg.get("leave_metadata", {}).get("leave_id", "") if leave_cfg else ""
    cc = leave_cfg.get("client_configuration", {}) if leave_cfg else {}
    client_phone = cc.get("client_phone_number", "") or contact_phone
    upload_url = cc.get("upload_url", "")
    fax_number = cc.get("fax_number", "")
    mailing_address = cc.get("mailing_address", "")

    # Compute dates
    from datetime import date as _date, timedelta as _td
    _today = _date.today()
    due_date        = (_today + _td(days=10)).strftime("%B %d, %Y")  # DUE banner
    submission_date = (_today + _td(days=9)).strftime("%B %d, %Y")   # resubmit-by

    print(f"  Employee : {employee_name}")
    print(f"  Employer : {employer_name}")
    print(f"  Address  : {address['line1']}, {address['line2']}, {address['city']}, {address['state']} {address['zip']}")
    if leave_id:
        print(f"  Leave ID : {leave_id}")
    if client_phone:
        print(f"  Client Phone: {client_phone}")
    if fax_number:
        print(f"  Fax      : {fax_number}")
    if upload_url:
        print(f"  Upload URL: {upload_url}")
    if mailing_address:
        print(f"  Mail Addr: {mailing_address}")
    print(f"  DUE date : {due_date}  |  Submission deadline: {submission_date}")

    # --- Step 2: Fill employee info into template ---
    print("\nFilling employee info into template …")
    doc = fill_document(
        template_path=TEMPLATE_FILE,
        employee_name=employee_name,
        address=address,
        client_name=employer_name,
        leave_id=leave_id,
        client_phone=client_phone,
        due_date=due_date,
        submission_date=submission_date,
        upload_url=upload_url,
        fax_number=fax_number,
        mailing_address=mailing_address,
    )

    # --- Step 3: If --pdf provided, OCR + Bedrock → fill table ---
    ocr_text: str = ""
    analysis: dict = {}
    if args.pdf:
        pdf_path = Path(args.pdf).resolve()
        if not pdf_path.exists():
            parser.error(f"PDF file not found: {pdf_path}")

        print(f"\nExtracting text from PDF: {pdf_path.name} …")

        # Use cached OCR text if already extracted (skip re-OCR)
        txt_path = pdf_path.with_suffix(".txt")
        if txt_path.exists():
            ocr_text = txt_path.read_text(encoding="utf-8")
            print(f"  Using cached OCR text from {txt_path.name} ({len(ocr_text):,} chars)")
        else:
            ocr_text = extract_text_from_pdf(str(pdf_path))
            if not ocr_text:
                print("  ERROR: No text extracted from PDF.")
                ocr_text = ""
            else:
                txt_path.write_text(ocr_text, encoding="utf-8")
                print(f"  Saved OCR text → {txt_path.name} ({len(ocr_text):,} chars)")

        if ocr_text:
            # Re-use cached analysis JSON if it already exists (saves a Bedrock call)
            json_path = pdf_path.with_name(pdf_path.stem + ".analysis.json")
            if json_path.exists():
                analysis = json.loads(json_path.read_text(encoding="utf-8"))
                print(f"  Using cached analysis from {json_path.name}")
            else:
                print("\nAnalyzing form via Bedrock LLM …")
                analysis = analyze_medical_form(ocr_text)
                json_path.write_text(json.dumps(analysis, indent=2), encoding="utf-8")
                print(f"  Saved analysis → {json_path.name}")
                print(f"  Analysis preview: {json.dumps(analysis, indent=2)[:600]}")

            print("\nFilling table with provider notes …")
            fill_table_with_analysis(doc, analysis)

    # --- Step 4: Clarification assessment via LLM ---
    clarif_result = None
    if args.pdf and ocr_text and analysis:
        print("\nRunning clarification assessment …")
        from datetime import date as _date
        today_str = _date.today().strftime("%B %d, %Y")

        employee_info_text = build_employee_info_text(
            details=details,
            address=address,
            contact_phone=contact_phone,
            employee_name=employee_name,
        )

        # Re-use cached clarification assessment if it already exists
        pdf_path_obj = Path(args.pdf).resolve()
        clarif_json_path = pdf_path_obj.with_name(pdf_path_obj.stem + ".clarification_assessment.json")
        if clarif_json_path.exists():
            clarif_result = json.loads(clarif_json_path.read_text(encoding="utf-8"))
            print(f"  Using cached assessment from {clarif_json_path.name}")
        else:
            clarif_result = assess_clarification_needed(analysis, employee_info_text, today_str, leave_cfg or None)
            clarif_json_path.write_text(json.dumps(clarif_result, indent=2), encoding="utf-8")
            print(f"  Saved assessment → {clarif_json_path.name}")

        # ── Print human-readable summary ──────────────────────────────────
        needs = clarif_result.get("needs_clarification", False)
        action = clarif_result.get("recommended_action", "UNKNOWN")
        issues = clarif_result.get("issues", [])
        assessment_text = clarif_result.get("overall_assessment", "")

        separator = "=" * 65
        print(f"\n{separator}")
        print("  CLARIFICATION ASSESSMENT RESULT")
        print(separator)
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

        if assessment_text:
            print(f"\n  Overall Assessment:")
            words = assessment_text.split()
            line, lines_out = [], []
            for w in words:
                line.append(w)
                if len(" ".join(line)) > 70:
                    lines_out.append("    " + " ".join(line))
                    line = []
            if line:
                lines_out.append("    " + " ".join(line))
            print("\n".join(lines_out))

        print(f"{separator}\n")

        # --- Step 4b: Prune table rows to only triggered rules ---
        if needs and issues:
            print("Pruning table to triggered rules …")
            prune_table_to_triggered_rules(doc, issues)

    # --- Step 5: Save DOCX ---
    try:
        doc.save(OUTPUT_FILE)
    except PermissionError:
        alt_path = OUTPUT_FILE.replace(".docx", "_new.docx")
        doc.save(alt_path)
        print(f"\n  NOTE: {OUTPUT_FILE} is locked (open in Word?).")
        print(f"  Saved to {alt_path} instead.")
        OUTPUT_FILE_USED = alt_path
    else:
        OUTPUT_FILE_USED = OUTPUT_FILE
    print(f"\nSaved DOCX → {OUTPUT_FILE_USED}")

    # --- Step 6: Email the clarification letter ---
    print("\nEmailing clarification letter …")

    # Recipients: env var (from UI) > hardcoded defaults
    _email_env = os.environ.get("LEAVESPRO_EMAIL_TO", "").strip()
    _email_to = (
        [a.strip() for a in _email_env.split(",") if a.strip()]
        if _email_env
        else ["sahil.gandhi@alight.com", "sashikumar.mamidanna@alight.com"]
    )
    send_clarification_email(
        docx_path=OUTPUT_FILE_USED,
        employee_name=employee_name,
        leave_id=leave_id or "N/A",
        to_addresses=_email_to,
    )


if __name__ == "__main__":
    main()
