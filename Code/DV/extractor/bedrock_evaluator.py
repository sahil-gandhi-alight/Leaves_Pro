"""
Bedrock Claude Sonnet 4.5 form analyzer and clarification assessment engine for AWS Lambda.
"""
import json
import logging
import os
import re
import boto3

logger = logging.getLogger(__name__)

BEDROCK_MODEL_ID = os.environ.get("BEDROCK_MODEL_ID", "us.anthropic.claude-sonnet-4-5-20250929-v1:0")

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

def call_bedrock(system_prompt: str, user_prompt: str) -> str:
    region = os.environ.get("AWS_REGION", "us-east-1")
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
            modelId=BEDROCK_MODEL_ID,
            body=json.dumps(body)
        )
    except Exception:
        sess = boto3.Session(profile_name="SG-alight-dv-itops", region_name=region)
        bedrock = sess.client("bedrock-runtime")
        resp = bedrock.invoke_model(
            modelId=BEDROCK_MODEL_ID,
            body=json.dumps(body)
        )
    res_json = json.loads(resp["body"].read().decode("utf-8"))
    raw_text = res_json["content"][0]["text"].strip()
    # Strip ```json ... ``` markdown fences if present
    cleaned = re.sub(r"^```(?:json)?\s*", "", raw_text, flags=re.MULTILINE)
    cleaned = re.sub(r"\s*```$", "", cleaned, flags=re.MULTILINE)
    return cleaned.strip()

def analyze_medical_form(form_text: str) -> dict:
    prompt = f"Analyze this OCR text of a medical certification form:\n\n{form_text}"
    out = call_bedrock(EXTRACTION_SYSTEM_PROMPT, prompt)
    return json.loads(out)

def assess_clarification_needed(extracted_form: dict, leave_config_summary: str) -> dict:
    prompt = f"Leave Request Parameters & Expectations:\n{leave_config_summary}\n\nExtracted Form Details:\n{json.dumps(extracted_form, indent=2)}"
    out = call_bedrock(ASSESSMENT_SYSTEM_PROMPT, prompt)
    return json.loads(out)