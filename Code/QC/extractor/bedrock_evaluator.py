"""
Bedrock Claude Sonnet 4.5 form analyzer and clarification assessment engine for AWS Lambda.
"""
import json
import logging
import os
import re
import boto3

logger = logging.getLogger(__name__)
BEDROCK_MODEL_ID = os.environ.get("BEDROCK_MODEL_ID", "us.amazon.nova-2-lite-v1:0")
if "claude" in BEDROCK_MODEL_ID.lower():
    BEDROCK_MODEL_ID = "us.amazon.nova-2-lite-v1:0"

EXTRACTION_SYSTEM_PROMPT = """You are an expert medical document analyst specialized in evaluating healthcare provider certifications for employee leave requests (FMLA, short-term disability, ADA accommodations).
Extract all clinical and administrative details from the OCR text into clean JSON format.

JSON schema:
{
  "form_type": "CHCP_EMPLOYEE" | "CHCP_FAMILY" | "GENERIC_MEDICAL" | "UNKNOWN",
  "employee": {
    "name": "...",
    "employer": "...",
    "job_title": "...",
    "address": {
      "line1": "...",
      "line2": "...",
      "city": "...",
      "state": "...",
      "zip": "..."
    }
  },
  "patient": {
    "name": "...",
    "relationship_to_employee": "Self" | "Child" | "Spouse" | "Parent" | "Other",
    "date_of_birth": "..."
  },
  "health_condition": {
    "condition_name": "...",
    "icd_codes": ["..."],
    "approximate_date_condition_began": "YYYY-MM-DD or string",
    "probable_duration": "...",
    "is_serious_health_condition": true | false,
    "serious_condition_category": "A" | "B" | "C" | "D" | "E" | "F" | "G (None of above)" | "NOT_SPECIFIED"
  },
  "leave_certification": {
    "continuous_leave": {
      "certified": true | false,
      "start_date": "YYYY-MM-DD",
      "end_date": "YYYY-MM-DD"
    },
    "intermittent_leave": {
      "certified": true | false,
      "start_date": "YYYY-MM-DD",
      "end_date": "YYYY-MM-DD",
      "frequency_episodes": "...",
      "frequency_period": "week" | "month" | "year" | "...",
      "duration_per_episode": "..."
    },
    "reduced_schedule": {
      "certified": true | false,
      "hours_per_day": "...",
      "days_per_week": "...",
      "start_date": "YYYY-MM-DD",
      "end_date": "YYYY-MM-DD"
    }
  },
  "treatment_and_referrals": {
    "treatment_dates": ["..."],
    "next_appointment_date": "...",
    "referred_to_specialist": true | false,
    "specialist_name": "...",
    "specialist_contact": "..."
  },
  "health_care_provider": {
    "name": "...",
    "medical_specialty": "...",
    "practice_name_address": "...",
    "phone": "...",
    "fax": "...",
    "state_license_number": "...",
    "signature_present": true | false,
    "date_signed": "YYYY-MM-DD or string"
  },
  "potential_discrepancies": [
    "List any noticeable typos, past-year errors (e.g. 2024 when leave is 2025), missing items, or ambiguous entries"
  ],
  "table_row_notes": {
    "part_a_factors": "Exact provider notes for Part A Q1 serious health condition factors (e.g. '• Incapacity Plus Treatment\\n• Chronic Condition') or null",
    "part_a_inpatient_dates": "Admission and discharge dates if overnight stay or null",
    "part_a_job_duties": "Exact provider notes for Part A Q2 job duties / condition (e.g. 'Employees own condition\\nDuring episodic flare ups of anxiety, Abraham reports impaired task completion, focus, and multi-tasking.') or null",
    "part_a_symptoms_diagnosis": "Exact provider notes for Part A Q3 diagnosis and symptoms (e.g. 'Medical Diagnosis: Abraham has been diagnosed with Generalized Anxiety Disorder, Major Depressive Disorder, and attention deficit hyperactivity disorder.') or null",
    "part_a_caregiving": "Medically necessary caregiving duties if family leave or null",
    "part_a_start_date_frequency": "When condition started and frequency of treatments or null",
    "part_b_medications": "Exact provider notes for Part B Q1 medications (e.g. 'Medication Prescribed: Yes') or null",
    "part_b_other_provider": "Exact provider notes for Part B Q2 specialist referral (e.g. 'Refered to othe healthcare provider: NO') or null",
    "part_b_provider_contact": "Specialist name and contact info if referred or null",
    "part_b_specialist_type": "Specialist type/field if referred or null",
    "part_c_continuous_dates": "Continuous leave start and end dates or null",
    "part_c_leave_type": "Certified leave type (e.g. 'Intermittent Leave') or null",
    "part_c_intermittent_details": "Exact provider notes for Part C intermittent leave (e.g. 'Incapacity: Start Date: 08/29/2029 End Date: 08/27/2024 Frequency: 6 times every 30 days lasting up to 12 hours\\nOffice Visits: Start Date: 08/28/2029 End Date: 08/27/2024 Frequency: 1 time every 30 days lasting up to 0.5 hours') or null",
    "part_d_signature_details": "Exact provider signature details for Part D (e.g. 'Name: Andrea Hatch\\nSpecialty: Psychiatry\\nSignature: Signed\\nSignature Date: 09/08/2026') or null"
  }
}
Return ONLY valid JSON.
"""

ASSESSMENT_SYSTEM_PROMPT = """You are a senior clinical leave compliance specialist assessing whether an employee's medical certification form requires a Clarification Letter.
Evaluate the 16 standard LeavePro medical clarification rules:

Rule 1: Continuous start date missing or ambiguous
Rule 2: Continuous end date missing or ambiguous
Rule 3: Continuous duration ambiguous
Rule 4: Intermittent frequency missing (episodes per period)
Rule 5: Intermittent duration missing (hours or days per episode)
Rule 6: Intermittent episodes per period not specified or ranges missing
Rule 7: Incomplete specialist referral (referred checked Yes but specialist name/contact missing)
Rule 8: Inconsistent dates (e.g. continuous vs intermittent conflicting dates)
Rule 9: Serious health condition category G ('None of the above' checked)
Rule 10: Year typo or past-year discrepancy (e.g. 9/2/24 written for a 2025 leave claim)
Rule 11: Provider signature missing
Rule 12: Provider signature date missing
Rule 13: Illegible handwriting on essential clinical entries
Rule 14: Date mismatch against requested leave period (e.g. form certifies different dates than application)
Rule 15: Leave type mismatch (continuous requested vs intermittent certified)
Rule 16: Reduced schedule details incomplete

JSON response schema:
{
  "clarification_needed": true | false,
  "decision": "SEND_CLARIFICATION" | "NO_CLARIFICATION_NEEDED",
  "confidence_score": 0.0 to 1.0,
  "triggered_rules": [
    {
      "rule_number": 1 to 16,
      "rule_name": "...",
      "description": "...",
      "clarification_question": "..."
    }
  ],
  "clarification_questions": ["..."],
  "summary_rationale": "..."
}
Return ONLY valid JSON.
"""

NOVA_MODEL_ID = os.environ.get("NOVA_MODEL_ID", "us.amazon.nova-2-lite-v1:0")

CLARIFICATION_TABLE_SYSTEM_PROMPT = """You are an expert leave management assistant for LeavePro.
Analyze the claim notes and determination to generate the clarification letter table.

IMPORTANT INSTRUCTIONS:
1. ONLY return rows for items where clarification is explicitly needed (e.g. from 'Clarification is needed for:' or CCR Notes).
2. If a part is marked 'Completed' (e.g. 'Part A: Completed', 'Part B: Completed', 'Part C: Completed', 'Part D: Completed'), do NOT include ANY rows for that part. Those sections must be completely PRUNED.
3. For each clarification item, specify:
   - section: The section header in uppercase (e.g. "PART A: MEDICAL FACTS", "PART C: AMOUNT OF LEAVE NEEDED", "PART D: HEALTH CARE PROVIDER SIGNATURE")
   - what_needs_attention: The clear question or description of the deficiency
   - provider_notes: The exact explanatory note to the healthcare provider explaining the discrepancy or missing information
   - find_it_on_form: The form question reference (e.g. "Question 1", "Question 3a, 3b", "Part D - Health Care Provider Signature")
4. Extract paperwork_due_date and determination_due_date (formatted as MM/DD/YYYY).

Return strictly valid JSON with this schema:
{
  "paperwork_due_date": "MM/DD/YYYY",
  "determination_due_date": "MM/DD/YYYY",
  "clarifications": [
    {
      "section": "...",
      "what_needs_attention": "...",
      "provider_notes": "...",
      "find_it_on_form": "..."
    }
  ]
}
"""


def call_bedrock(system_prompt: str, user_prompt: str, model_id: str = None) -> str:
    region = os.environ.get("AWS_REGION", "us-east-1")
    target_model = model_id or BEDROCK_MODEL_ID

    if "nova" in target_model.lower():
        body = {
            "system": [{"text": system_prompt}],
            "messages": [{"role": "user", "content": [{"text": user_prompt}]}],
            "inferenceConfig": {"temperature": 0.0, "max_new_tokens": 4096}
        }
    else:
        body = {
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": 4096,
            "temperature": 0.0,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}]
        }

    try:
        bedrock = boto3.client("bedrock-runtime", region_name=region)
        resp = bedrock.invoke_model(
            modelId=target_model,
            body=json.dumps(body)
        )
    except Exception:
        sess = None
        for prof in ["SG-alight-pr-dev", "SG-alight-dv-itops"]:
            try:
                sess = boto3.Session(profile_name=prof, region_name=region)
                break
            except Exception:
                continue
        if sess is None:
            sess = boto3.Session(region_name=region)
        bedrock = sess.client("bedrock-runtime")
        resp = bedrock.invoke_model(
            modelId=target_model,
            body=json.dumps(body)
        )

    res_json = json.loads(resp["body"].read().decode("utf-8"))
    if "nova" in target_model.lower():
        raw_text = res_json["output"]["message"]["content"][0]["text"].strip()
    else:
        raw_text = res_json["content"][0]["text"].strip()

    # Extract valid JSON object
    m = re.search(r"\{[\s\S]*\}", raw_text)
    if m:
        return m.group(0).strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", raw_text, flags=re.MULTILINE)
    cleaned = re.sub(r"\s*```$", "", cleaned, flags=re.MULTILINE)
    return cleaned.strip()


def extract_clarification_with_nova(claim_notes_text: str) -> dict:
    """Use Amazon Nova Lite to extract table clarification items and due dates with 100% pruning."""
    if not claim_notes_text or len(claim_notes_text.strip()) < 20:
        return {"clarifications": [], "paperwork_due_date": "", "determination_due_date": ""}

    logger.info("Extracting clarification table items using Amazon Nova Lite (amazon.nova-lite-v1:0)...")
    prompt = f"Claim Notes:\n{claim_notes_text}"
    try:
        raw_out = call_bedrock(CLARIFICATION_TABLE_SYSTEM_PROMPT, prompt, model_id=NOVA_MODEL_ID)
        parsed = json.loads(raw_out)
        logger.info(
            "Nova Lite extracted %d clarification items (Paperwork Due: %s, Determination Due: %s)",
            len(parsed.get("clarifications", [])),
            parsed.get("paperwork_due_date"),
            parsed.get("determination_due_date")
        )
        return parsed
    except Exception as e:
        logger.warning(f"Nova Lite clarification extraction failed ({e}). Returning empty clarifications.")
        return {"clarifications": [], "paperwork_due_date": "", "determination_due_date": ""}


def analyze_medical_form(form_text: str) -> dict:
    prompt = f"Analyze this OCR text of a medical certification form:\n\n{form_text}"
    out = call_bedrock(EXTRACTION_SYSTEM_PROMPT, prompt)
    return json.loads(out)


def assess_clarification_needed(extracted_form: dict, leave_config_summary: str) -> dict:
    prompt = f"Leave Request Parameters & Expectations:\n{leave_config_summary}\n\nExtracted Form Details:\n{json.dumps(extracted_form, indent=2)}"
    out = call_bedrock(ASSESSMENT_SYSTEM_PROMPT, prompt)
    return json.loads(out)