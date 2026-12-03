"""
AWS Lambda main handler for Clarification Letter Extractor & Processor.
Supports SQS records, S3 triggers, and direct test JSON events.
Features:
  - Appian Pre-Extracted Text Fast-Path (skips Azure DI OCR if text already provided)
  - Pulls Client Facts from client_details.txt instead of API
  - Formats and prunes Clarification Letter DOCX with dynamic employee and client details
  - Dispatches distinct Email Responses back to requester via Microsoft Graph API
"""
import base64
import json
import logging
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path
import boto3

import api_client
import azure_ocr
import bedrock_evaluator
import ccr_parser
import client_info
import letter_generator
import email_sender

logger = logging.getLogger()
logger.setLevel(logging.INFO)

S3_BUCKET = os.environ.get("S3_BUCKET_NAME", "auto-idp-leave-documents-dv-us-east-1-w8gbrsu")
s3_client = boto3.client("s3", region_name=os.environ.get("AWS_REGION", "us-east-1"))


def evaluate_email_notes_sufficiency(text: str) -> tuple:
    """
    Reason whether the text in the email body contains clinical notes for Parts A to D.
    As per requirements, if even one section (Part A, B, C, or D) is present in the email,
    it should look at and use the email notes.
    
    Returns:
        (is_sufficient: bool, rationale: str, parsed_notes: dict)
    """
    if not text or len(text.strip()) < 30:
        return False, "Email body text is empty or too short (< 30 characters) to contain clinical notes.", {}

    clean = text.strip()
    
    # 1. Check structured Appian notes
    parsed = letter_generator.parse_appian_notes(clean)
    has_part_a = bool(parsed.get("part_a_factors") or parsed.get("part_a_job_duties") or parsed.get("part_a_symptoms_diagnosis"))
    has_part_b = bool(parsed.get("part_b_medications") or parsed.get("part_b_other_provider"))
    has_part_c = bool(parsed.get("part_c_intermittent_details") or parsed.get("part_c_leave_type"))
    has_part_d = bool(parsed.get("part_d_signature_details"))
    
    found_names = []
    if has_part_a: found_names.append("Part A (Medical Facts/Diagnosis)")
    if has_part_b: found_names.append("Part B (Treatment/Medications)")
    if has_part_c: found_names.append("Part C (Leave Schedule)")
    if has_part_d: found_names.append("Part D (Provider/Signature)")
    
    if len(found_names) >= 1:
        return True, f"Email body contains clinical notes covering {len(found_names)} section(s): {', '.join(found_names)}.", parsed

    # 2. Check semi-structured or narrative clinical notes across Parts A-D
    lower = clean.lower()
    kw_part_a = any(w in lower for w in ["part a", "diagnosis", "symptom", "condition", "medical facts", "impairment", "inability"])
    kw_part_b = any(w in lower for w in ["part b", "treatment", "medication", "prescrib", "regimen", "refer"])
    kw_part_c = any(w in lower for w in ["part c", "intermittent", "continuous", "leave needed", "frequency", "duration", "hours per", "days per"])
    kw_part_d = any(w in lower for w in ["part d", "provider signature", "physician", "doctor", "health care provider", "signed by", "signature date"])
    
    found_semantic = []
    if kw_part_a: found_semantic.append("Part A (Condition/Facts)")
    if kw_part_b: found_semantic.append("Part B (Treatment)")
    if kw_part_c: found_semantic.append("Part C (Leave Schedule)")
    if kw_part_d: found_semantic.append("Part D (Provider/Signature)")

    if len(clean) >= 60 and len(found_semantic) >= 1:
        return True, f"Clinical narrative contains details for {len(found_semantic)} section(s): {', '.join(found_semantic)}.", parsed

    return False, "No clinical sections (Part A, B, C, or D) detected in email body text.", parsed


def process_single_leave_record(record_data: dict) -> dict:
    """Process a single leave certification record end-to-end."""
    leave_id = str(record_data.get("leave_id") or "UNKNOWN_LEAVE")
    tenant = record_data.get("tenant") or ""
    emp_name = record_data.get("employee_name") or ""
    employer_id = record_data.get("employer_id") or ""
    employee_id = record_data.get("employee_id") or ""
    email_meta = record_data.get("email_metadata") or {}
    sender_email = email_meta.get("sender") or ""
    original_subject = email_meta.get("subject") or ""
    cc_recipients = email_meta.get("cc_recipients") or []

    logger.info(f"=== Processing Leave ID: {leave_id} (Tenant: {tenant} | Employee: {emp_name}) ===")

    # -------------------------------------------------------------------------
    # TIER 1: LeavePro Core API Master Data Enrichment (Authoritative Source)
    # -------------------------------------------------------------------------
    api_data = {}
    if leave_id and leave_id != "UNKNOWN_LEAVE":
        logger.info(f"[Tier 1: LeavePro API] Querying LeavePro Core for Leave ID {leave_id}...")
        try:
            api_data = api_client.enrich_leave_record(tenant, leave_id)
            if api_data.get("tenant"):
                tenant = api_data["tenant"]
            if api_data.get("employer_id"):
                employer_id = api_data["employer_id"]
            if api_data.get("employee_id"):
                employee_id = api_data["employee_id"]
            if api_data.get("employee_name"):
                # LeavePro Core API is the single authoritative source for employee name
                emp_name = api_data["employee_name"]
            logger.info(
                f"[Tier 1: LeavePro API] Enriched master data: EmployerID={employer_id}, "
                f"EmployeeID={employee_id}, Name='{emp_name[:1]}***' if emp_name else '', "
                f"Employer='{api_data.get('employer_name')}', Tenant='{tenant}', "
                f"City='{api_data.get('address', {}).get('city', '')}'"
            )
        except Exception as api_err:
            logger.warning(f"[Tier 1: LeavePro API] Enrichment encountered an error (continuing): {api_err}")

    # Client contact configuration: resolve using employer name or tenant from API
    resolved_org = api_data.get("employer_name") or tenant
    c_info = client_info.get_client_info(resolved_org)
    client_display_name = (
        c_info.get("display_name")
        or api_data.get("employer_name")
        or tenant
        or "Alight Leave Solutions"
    )
    tenant = c_info.get("key", tenant)
    logger.info(f"Client facts resolved: '{client_display_name}' (Tenant: '{tenant}', Phone: {c_info.get('phone')}, Fax: {c_info.get('fax')})")

    # -------------------------------------------------------------------------
    # TIER 2 & 3: Clinical & Certification Details Sourcing
    # Primary: Email Body (Appian Notes)
    # Fallback: PDF Attachment via Azure Document Intelligence OCR
    # Step 1: Reason if email body notes are sufficient to populate Part A to D.
    #         If YES, use email body text directly and skip PDF OCR.
    # Step 2: If NOT, check if a PDF is attached.
    #         If YES, run Azure Document Intelligence OCR on the PDF + Bedrock.
    #         If NO, fall back to LeavePro API metadata only.
    # -------------------------------------------------------------------------
    pdf_bytes = None
    s3_bucket = record_data.get("s3_bucket") or S3_BUCKET
    s3_key = record_data.get("s3_key")

    if s3_key:
        logger.info(f"Downloading PDF from S3: s3://{s3_bucket}/{s3_key}")
        logger.info(f"Checking for PDF in S3: s3://{s3_bucket}/{s3_key}")
        try:
            obj = s3_client.get_object(Bucket=s3_bucket, Key=s3_key)
            pdf_bytes = obj["Body"].read()
            logger.info(f"Downloaded PDF from S3 ({len(pdf_bytes):,} bytes)")
        except Exception as s3_err:
            logger.warning(f"Could not download S3 key {s3_key}: {s3_err}")
    elif "pdf_base64" in record_data:
        pdf_bytes = base64.b64decode(record_data["pdf_base64"])

    extracted_text = (
        record_data.get("extracted_text")
        or record_data.get("ocr_text")
        or record_data.get("notes")
        or record_data.get("email_body")
        or record_data.get("claim_notes")
        or ""
    ).strip()
    if extracted_text and len(extracted_text) > 50:
        logger.info(f"[Tier 2: Email Body] Using Appian claim notes from email body as PRIMARY clinical source ({len(extracted_text):,} chars). Skipping PDF OCR.")
    is_sufficient, sufficiency_reason, parsed_email_notes = evaluate_email_notes_sufficiency(extracted_text)
    logger.info(f"Email body clinical evaluation: sufficient={is_sufficient} - {sufficiency_reason}")

    # If email notes are NOT sufficient and no PDF was passed directly:
    force_pdf = record_data.get("force_pdf_extract", False)
    if (not is_sufficient or force_pdf) and not pdf_bytes and leave_id and leave_id != "UNKNOWN_LEAVE":
        logger.info(f"[Clinical Source: CHCP Doc Extraction] Only Leave ID provided or notes insufficient ({leave_id}). Extracting CHCP document from API / S3...")
        try:
            tok = None
            try:
                tok = api_client.get_bearer_token()
            except Exception:
                try:
                    tok = api_client.get_qa_bearer_token()
                except Exception:
                    pass
            doc_bytes, doc_source = api_client.extract_chcp_document(
                tenant=tenant,
                leave_id=leave_id,
                token=tok,
                s3_bucket=s3_bucket,
                s3_client=s3_client,
                employer_id=employer_id,
                internal_leave_id=api_data.get("internal_leave_id") or api_data.get("leave_api_data", {}).get("leaveId")
            )
            if doc_bytes:
                pdf_bytes = doc_bytes
                logger.info(f"[Clinical Source: CHCP Doc Extraction] Successfully extracted CHCP doc for leave {leave_id} from {doc_source} ({len(pdf_bytes):,} bytes)")
        except Exception as doc_err:
            logger.warning(f"[Clinical Source: CHCP Doc Extraction] Failed to extract CHCP doc for leave {leave_id}: {doc_err}")

    extracted_form = {}
    ocr_text = ""

    if is_sufficient:
        logger.info(f"[Clinical Source: Email Body] {sufficiency_reason}. Using email body text directly. Skipping Azure DI OCR.")
        ocr_text = extracted_text
        if len(ocr_text) > 80:
            try:
                extracted_form = bedrock_evaluator.analyze_medical_form(ocr_text)
            except Exception as b_err:
                logger.warning(f"Bedrock medical form analysis error on email body: {b_err}")
                extracted_form = {}
    elif pdf_bytes:
        logger.info("[Tier 3: PDF Fallback] No clinical notes found in email body. Falling back to Azure Document Intelligence OCR on PDF...")
        logger.info(f"[Clinical Source: PDF Fallback] Email body notes not sufficient ({sufficiency_reason}). Attached PDF found ({len(pdf_bytes):,} bytes). Running Azure Document Intelligence OCR...")
        ocr_text = azure_ocr.extract_text_from_pdf_bytes(pdf_bytes)
        logger.info(f"[Tier 3: PDF Fallback] Azure DI OCR complete ({len(ocr_text):,} chars)")
        logger.info(f"[Clinical Source: PDF Fallback] Azure DI OCR complete ({len(ocr_text):,} chars). Extracting clinical parameters with Bedrock Claude Sonnet 4.5...")
        try:
            extracted_form = bedrock_evaluator.analyze_medical_form(ocr_text)
        except Exception as b_err:
            logger.warning(f"Bedrock medical form analysis error on PDF OCR: {b_err}")
            extracted_form = {}
    else:
        logger.warning("No clinical notes or attached PDF provided in email. Proceeding with LeavePro API metadata filling.")
        logger.warning(f"[Clinical Source: Metadata Only] Email body notes not sufficient ({sufficiency_reason}) and no PDF attachment provided. Proceeding with LeavePro API metadata filling.")
        ocr_text = extracted_text or ""
        extracted_form = {}

    # -------------------------------------------------------------------------
    # Build Unified Leave Configuration Context
    # -------------------------------------------------------------------------
    emp_address = api_data.get("address") or record_data.get("address") or {}
    leave_config = record_data.get("leave_config", {})
    if not leave_config:
        leave_config = {
            "leave_metadata": {
                "leave_id": leave_id,
                "tenant": tenant,
                "client_name": client_display_name,
                "application_start_date": api_data.get("start_date") or "",
                "application_end_date": api_data.get("end_date") or ""
            },
            "employee": {
                "employee_id": employee_id,
                "employer_id": employer_id,
                "name": emp_name,
                "employer_name": client_display_name,
                "address": emp_address
            },
            "client_configuration": {
                "client_name": client_display_name,
                "client_phone_number": c_info.get("phone"),
                "client_fax_number": c_info.get("fax"),
                "portal_url": c_info.get("portal_url"),
                "mailing_address": c_info.get("mailing_address"),
                "service_hours": c_info.get("service_hours")
            },
            "leavepro_data": {
                "leave_api_data": api_data.get("leave_api_data", {}),
                "employee_api_data": api_data.get("employee_api_data", {})
            }
        }
    else:
        if not leave_config.get("employee", {}).get("address") and emp_address:
            leave_config.setdefault("employee", {})["address"] = emp_address
        if not leave_config.get("employee", {}).get("name") and emp_name:
            leave_config.setdefault("employee", {})["name"] = emp_name

    # -------------------------------------------------------------------------
    # Bedrock Claude Sonnet 4.5 Clinical Extraction & Clarification Assessment
    # -------------------------------------------------------------------------
    if ocr_text and len(ocr_text.strip()) > 30:
        logger.info("Extracting clinical parameters with Claude Sonnet 4.5...")
        try:
            extracted_form = bedrock_evaluator.analyze_medical_form(ocr_text)
        except Exception as bed_err:
            logger.warning(f"Bedrock medical form analysis error: {bed_err}. Using empty form.")
            extracted_form = {}
    else:
        logger.info("No clinical text to extract form parameters from. Using empty form.")
        extracted_form = {}
    leave_config["extracted_form"] = extracted_form
    leave_config["raw_text"] = ocr_text

    # Fallback for employee name if still missing from API and email body
    if not emp_name or emp_name.lower() in ("", "employee"):
        clin_emp_name = (extracted_form.get("employee", {}) or {}).get("name")
        if clin_emp_name and clin_emp_name.lower() not in ("not specified", "unknown", "none", "employee"):
            emp_name = clin_emp_name
            leave_config.setdefault("employee", {})["name"] = emp_name

    # Fallback for employee address if still missing from API
    if not emp_address or not emp_address.get("line1"):
        clin_emp_addr = (extracted_form.get("employee", {}) or {}).get("address")
        if clin_emp_addr and isinstance(clin_emp_addr, dict) and clin_emp_addr.get("line1"):
            emp_address = clin_emp_addr
            leave_config.setdefault("employee", {})["address"] = emp_address
            logger.info("Enriched employee address from extracted form: [REDACTED]")

    # Fallback for employer / client name if still missing from API
    if not api_data.get("employer_name") and (not tenant or tenant in ("UNKNOWN", "")):
        clin_employer = (extracted_form.get("employee", {}) or {}).get("employer")
        if clin_employer and clin_employer.lower() not in ("not specified", "unknown", "none"):
            c_info = client_info.get_client_info(clin_employer)
            client_display_name = c_info.get("display_name") or clin_employer
            tenant = c_info.get("key", tenant)
            leave_config.setdefault("employee", {})["employer_name"] = client_display_name
            leave_config.setdefault("leave_metadata", {})["client_name"] = client_display_name
            leave_config.setdefault("leave_metadata", {})["tenant"] = tenant
            logger.info(f"Enriched client details from form fallback: '{client_display_name}' (Tenant: {tenant})")

    # -------------------------------------------------------------------------
    # Bedrock Clarification Rules Assessment
    # (Commented out: Rules evaluation bypassed, only filling is performed;
    #  clarification letter is always generated directly)
    # -------------------------------------------------------------------------
    # leave_summary_str = json.dumps(leave_config, indent=2)
    # logger.info("Assessing clarification rules with Claude Sonnet 4.5...")
    # assessment = bedrock_evaluator.assess_clarification_needed(extracted_form, leave_summary_str)
    #
    # decision = assessment.get("decision", "NO_CLARIFICATION_NEEDED")
    # clarification_needed = assessment.get("clarification_needed", False)
    # summary_rationale = assessment.get("summary_rationale", "")
    # triggered_rules = assessment.get("triggered_rules", [])
    #
    # logger.info(f"Assessment Decision: {decision} (clarification_needed={clarification_needed})")

    logger.info("Clarification rules assessment commented out - proceeding directly to filling.")
    decision = "SEND_CLARIFICATION"
    clarification_needed = True
    summary_rationale = "Rules evaluation disabled. Direct clarification letter generation active."
    triggered_rules = []
    assessment = {
        "decision": decision,
        "clarification_needed": clarification_needed,
        "summary_rationale": summary_rationale,
        "triggered_rules": triggered_rules
    }
    logger.info(f"Assessment Decision: {decision} (clarification_needed={clarification_needed})")

    # 4.5 Extract Table Clarifications using CCR Parser (Dynamic Table Pruning)
    clarification_data = None
    ccr_source_text = f"{extracted_text}\n\n{ocr_text}" if (extracted_text and extracted_text != ocr_text) else (ocr_text or extracted_text)
    if ccr_source_text and len(ccr_source_text) > 20:
        try:
            logger.info("Extracting clarification table items and due dates using deterministic CCR parser...")
            clarification_data = ccr_parser.parse_ccr_data(ccr_source_text)
            num_items = len(clarification_data.get("clarifications", []))
            logger.info(f"CCR parser extraction completed: {num_items} deficient items found.")
        except Exception as ccr_err:
            logger.warning(f"CCR parser clarification extraction failed ({ccr_err}). Proceeding without pruning.")
            clarification_data = None

    # 5. Generate Clarification Letter if needed
    output_s3_key = None
    output_s3_uri = None
    generated_docx_bytes = None

    if clarification_needed or decision == "SEND_CLARIFICATION":
        with tempfile.NamedTemporaryFile(suffix=".docx", delete=False) as tmp_docx:
            tmp_path = tmp_docx.name

        try:
            letter_generator.fill_clarification_letter(
                leave_id=leave_id,
                assessment=assessment,
                leave_config=leave_config,
                output_path=tmp_path,
                clarification_data=clarification_data
            )
            with open(tmp_path, "rb") as f:
                generated_docx_bytes = f.read()

            output_s3_key = f"clarification_letters/{leave_id}/Clarification_Letter_{leave_id}.docx"
            try:
                s3_client.upload_file(
                    Filename=tmp_path,
                    Bucket=S3_BUCKET,
                    Key=output_s3_key
                )
                output_s3_uri = f"s3://{S3_BUCKET}/{output_s3_key}"
                logger.info(f"Staged ephemeral clarification letter at {output_s3_uri}")
            except Exception as s3_err:
                logger.warning(f"Could not upload generated docx to S3 ({s3_err}). Proceeding with in-memory docx bytes.")
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    # 6. Send Email Response back to Requester / Sender
    email_sent = False
    if sender_email:
        try:
            logger.info(f"Dispatching result email response back to {sender_email} (CC: {cc_recipients})...")
            email_sent = email_sender.send_clarification_result_email(
                recipient_email=sender_email,
                leave_id=leave_id,
                decision=decision,
                summary_rationale=summary_rationale,
                triggered_rules=triggered_rules,
                docx_bytes=generated_docx_bytes,
                original_subject=original_subject,
                employee_name=emp_name,
                tenant=tenant or client_display_name,
                client_info=c_info,
                cc_recipients=cc_recipients
            )
            logger.info(f"Result email sent status: {email_sent}")
        except Exception as mail_err:
            logger.error(f"Failed to send result email to {sender_email}: {mail_err}")

    # 7. Save Processing Log to S3
    # 6.5. Ephemeral S3 Cleanup (Option 1)
    # Clean up input PDF from S3 immediately after extraction
    if s3_key and s3_bucket:
        try:
            s3_client.delete_object(Bucket=s3_bucket, Key=s3_key)
            logger.info(f"[Option 1 Ephemeral S3] Cleaned up input document from s3://{s3_bucket}/{s3_key}")
        except Exception as del_err:
            logger.warning(f"Failed to delete ephemeral input document s3://{s3_bucket}/{s3_key}: {del_err}")

    # Clean up generated clarification letter docx from S3 immediately after email dispatch (unless requested to keep)
    keep_letter = record_data.get("preserve_s3_letter") or record_data.get("keep_s3_letter", False)
    if not keep_letter and output_s3_key and S3_BUCKET:
        try:
            s3_client.delete_object(Bucket=S3_BUCKET, Key=output_s3_key)
            logger.info(f"[Option 1 Ephemeral S3] Cleaned up clarification letter from s3://{S3_BUCKET}/{output_s3_key}")
        except Exception as del_err:
            logger.warning(f"Failed to delete ephemeral clarification letter s3://{S3_BUCKET}/{output_s3_key}: {del_err}")

    # 7. Save Processing Log to S3 (Option 1: Stripped PHI Compliance)
    # Strip employee_name, extracted_form, and clinical answers before saving
    stripped_questions = []
    for q in assessment.get("clarification_questions", []):
        if isinstance(q, dict):
            clean_q = {}
            for field in ("rule_id", "category", "question", "description"):
                if field in q:
                    clean_q[field] = q[field]
            stripped_questions.append(clean_q)
        elif isinstance(q, str):
            stripped_questions.append(q)

    num_clarifications = len(clarification_data.get("clarifications", [])) if clarification_data else 0
    p_due = clarification_data.get("paperwork_due_date") if clarification_data else None
    d_due = clarification_data.get("determination_due_date") if clarification_data else None

    timestamp = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    log_key = f"processing_logs/{leave_id}_{timestamp}.json"
    log_payload = {
        "leave_id": leave_id,
        "tenant": tenant,
        "employee_name": "[REDACTED]",
        "client_info": {
            "display_name": client_display_name,
            "phone": c_info.get("phone"),
            "fax": c_info.get("fax"),
            "portal_url": c_info.get("portal_url")
        },
        "timestamp": timestamp,
        "decision": decision,
        "clarification_needed": clarification_needed,
        "clarification_items_count": num_clarifications,
        "paperwork_due_date": p_due,
        "determination_due_date": d_due,
        "triggered_rules": triggered_rules,
        "clarification_questions": stripped_questions,
        "summary_rationale": summary_rationale,
        "output_s3_uri": output_s3_uri,
        "input_s3_key": s3_key,
        "email_response_sent": email_sent,
        "recipient_email": sender_email,
        "used_pre_extracted_text": bool(extracted_text),
        "ocr_length": len(ocr_text),
        "extracted_form": {"status": "STRIPPED_PHI_COMPLIANT"}
    }
    try:
        s3_client.put_object(
            Bucket=S3_BUCKET,
            Key=log_key,
            Body=json.dumps(log_payload, indent=2).encode("utf-8"),
            ContentType="application/json"
        )
        logger.info(f"Saved processing log (PHI-stripped) to s3://{S3_BUCKET}/{log_key}")
    except Exception as log_err:
        logger.warning(f"Could not save processing log to s3://{S3_BUCKET}/{log_key}: {log_err}")

    return {
        "leave_id": leave_id,
        "tenant": tenant,
        "employee_name": emp_name,
        "client_name": client_display_name,
        "decision": decision,
        "clarification_needed": clarification_needed,
        "clarification_items_count": num_clarifications,
        "paperwork_due_date": p_due,
        "determination_due_date": d_due,
        "triggered_rules_count": len(triggered_rules),
        "output_s3_uri": output_s3_uri,
        "email_response_sent": email_sent,
        "docx_bytes_length": len(generated_docx_bytes) if generated_docx_bytes else 0
    }


def sanitize_log_event(event_obj):
    """Sanitize sensitive fields like extracted_text, pdf_base64, and raw clinical details before logging."""
    if not isinstance(event_obj, dict):
        return event_obj
    clean = dict(event_obj)
    if clean.get("extracted_text"):
        clean["extracted_text"] = f"<redacted_clinical_notes: {len(str(clean['extracted_text']))} chars>"
    if "pdf_base64" in clean:
        clean["pdf_base64"] = f"<redacted_pdf_base64: {len(str(clean['pdf_base64']))} chars>"
    if "Records" in clean and isinstance(clean["Records"], list):
        sanitized_records = []
        for r in clean["Records"]:
            if isinstance(r, dict) and "body" in r and isinstance(r["body"], str):
                try:
                    body_json = json.loads(r["body"])
                    if body_json.get("extracted_text"):
                        body_json["extracted_text"] = f"<redacted_clinical_notes: {len(str(body_json['extracted_text']))} chars>"
                    if "pdf_base64" in body_json:
                        body_json["pdf_base64"] = f"<redacted_pdf_base64: {len(str(body_json['pdf_base64']))} chars>"
                    r_copy = dict(r)
                    r_copy["body"] = json.dumps(body_json)
                    sanitized_records.append(r_copy)
                except Exception:
                    sanitized_records.append(r)
            else:
                sanitized_records.append(r)
        clean["Records"] = sanitized_records
    return clean


def lambda_handler(event, context):
    logger.info(f"Received Lambda event: {json.dumps(sanitize_log_event(event), default=str)}")

    # Case A: SQS Event Trigger
    if "Records" in event and event["Records"] and event["Records"][0].get("eventSource") == "aws:sqs":
        records = event["Records"]
        logger.info(f"Processing batch of {len(records)} SQS records...")
        results = []
        for rec in records:
            try:
                body = json.loads(rec["body"])
                res = process_single_leave_record(body)
                results.append({"status": "SUCCESS", "data": res})
            except Exception as e:
                logger.error(f"Error processing SQS record {rec.get('messageId')}: {e}", exc_info=True)
                try:
                    raw_body = json.loads(rec.get("body", "{}"))
                    sender = raw_body.get("email_metadata", {}).get("sender")
                    if sender:
                        email_sender.send_failure_email(
                            error_type="BUSINESS",
                            error_message=str(e),
                            leave_id=raw_body.get("leave_id", "Unknown"),
                            recipient_email=sender,
                            cc_recipients=raw_body.get("email_metadata", {}).get("cc_recipients", [])
                        )
                except Exception as mail_err:
                    logger.warning(f"Could not dispatch error notification email: {mail_err}")
                results.append({"status": "ERROR", "error": str(e), "messageId": rec.get("messageId")})
        return {"statusCode": 200, "processed_count": len(results), "results": results}

    # Case B: S3 Event Trigger
    elif "Records" in event and event["Records"] and event["Records"][0].get("eventSource") == "aws:s3":
        results = []
        for rec in event["Records"]:
            bucket = rec["s3"]["bucket"]["name"]
            key = rec["s3"]["object"]["key"]
            logger.info(f"S3 trigger received: s3://{bucket}/{key}")
            # Try to extract leave ID from key name
            filename = Path(key).name
            import re
            m = re.search(r"(\d{10,14})", filename)
            leave_id = m.group(1) if m else "UNKNOWN_LEAVE"
            payload = {
                "leave_id": leave_id,
                "s3_bucket": bucket,
                "s3_key": key
            }
            res = process_single_leave_record(payload)
            results.append(res)
        return {"statusCode": 200, "processed_s3_count": len(results), "results": results}

    # Case C: Direct JSON Invocation
    else:
        logger.info("Direct JSON payload invocation received.")
        res = process_single_leave_record(event)
        return {"statusCode": 200, "result": res}
