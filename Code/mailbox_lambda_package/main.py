"""
AWS Lambda handler for Clarification Letter Mailbox Poller & Ingestion.
Polls robotic.00102@alight.com via Microsoft Graph API.
Features:
  - Multi-claim email parsing (e.g. 1 email containing 3 claims)
  - Pre-extracted Appian summary extraction (passes text to skip Azure DI OCR)
  - Pairs each claim with its matching PDF attachment
  - Dispatches SQS task for each claim
  - Allows duplicate ingestions for sample re-testing
  - Marks emails as read after successful SQS dispatch
"""
import base64
import html
import json
import logging
import os
import re
from pathlib import Path
import boto3
import requests

logger = logging.getLogger()
logger.setLevel(logging.INFO)

TENANT_ID = os.environ.get("MAILBOX_TENANT_ID", "232a8150-1ff6-4e00-ad51-c491fb66cb74")
CLIENT_ID = os.environ.get("MAILBOX_CLIENT_ID", "aaf27ab5-3ff2-4ae8-b866-c5e4c633b280")
CLIENT_SECRET = os.environ.get("MAILBOX_CLIENT_SECRET", "")
USER_EMAIL = os.environ.get("MAILBOX_USER_EMAIL", "robotic.00102@alight.com")
INPUT_FOLDER = os.environ.get("MAILBOX_INPUT_FOLDER", "Inbox")

S3_BUCKET = os.environ.get("S3_BUCKET_NAME", "auto-idp-leave-documents-dv-us-east-1-w8gbrsu")
SQS_QUEUE_URL = os.environ.get(
    "SQS_QUEUE_URL",
    "https://sqs.us-east-1.amazonaws.com/290788636362/auto-idp-leave-clarification-dv-input-queue"
)

s3_client = boto3.client("s3", region_name=os.environ.get("AWS_REGION", "us-east-1"))
sqs_client = boto3.client("sqs", region_name=os.environ.get("AWS_REGION", "us-east-1"))


def load_mailbox_credentials():
    """Load credentials from Secrets Manager if configured or if client secret is missing."""
    global TENANT_ID, CLIENT_ID, CLIENT_SECRET, USER_EMAIL
    secret_name = os.environ.get("MAILBOX_SECRET_NAME", "")
    if secret_name or not CLIENT_SECRET:
        target_secret = secret_name or "/secret/auto-idp/leave/pr/lp-prod-azure-app"
        try:
            sm = boto3.client("secretsmanager", region_name=os.environ.get("AWS_REGION", "us-east-1"))
            res = sm.get_secret_value(SecretId=target_secret)
            data = json.loads(res["SecretString"])
            clean = {str(k).strip(): str(v).strip() for k, v in data.items()}
            if clean.get("CLIENT_ID"):
                CLIENT_ID = clean.get("CLIENT_ID")
            if clean.get("CLIENT_SECRET"):
                CLIENT_SECRET = clean.get("CLIENT_SECRET")
            if clean.get("TENANT_ID"):
                TENANT_ID = clean.get("TENANT_ID")
            if clean.get("USER_EMAIL"):
                USER_EMAIL = clean.get("USER_EMAIL")
            logger.info("Loaded mailbox credentials from Secrets Manager: %s (Client ID: %s)", target_secret, CLIENT_ID)
        except Exception as e:
            logger.warning("Could not load credentials from secret '%s': %s", target_secret, e)


def get_graph_token() -> str:
    global CLIENT_SECRET
    if not CLIENT_SECRET:
        load_mailbox_credentials()
    url = f"https://login.microsoftonline.com/{TENANT_ID}/oauth2/v2.0/token"
    data = {
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "scope": "https://graph.microsoft.com/.default",
        "grant_type": "client_credentials",
    }
    resp = requests.post(url, data=data, timeout=15)
    resp.raise_for_status()
    return resp.json()["access_token"]


_active_user_email = None

def get_effective_user_email(token: str) -> str:
    global _active_user_email
    if _active_user_email:
        return _active_user_email
    candidate = USER_EMAIL
    headers = {"Authorization": f"Bearer {token}"}
    try:
        r = requests.get(f"https://graph.microsoft.com/v1.0/users/{candidate}/mailFolders", headers=headers, timeout=10)
        if r.status_code == 200:
            _active_user_email = candidate
            return _active_user_email
        elif r.status_code == 403:
            logger.error("Mailbox %s returned 403 AccessDenied under App ID %s", candidate, CLIENT_ID)
            if "aaf27ab5" in CLIENT_ID and candidate != "robotic.00102@alight.com":
                logger.warning("Falling back to robotic.00102@alight.com for DV App ID")
                _active_user_email = "robotic.00102@alight.com"
                return _active_user_email
    except Exception as e:
        logger.warning("Error checking mailbox %s: %s", candidate, e)
    _active_user_email = candidate
    return _active_user_email


def get_mail_folder_id(token: str, folder_name: str) -> str:
    active_email = get_effective_user_email(token)
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://graph.microsoft.com/v1.0/users/{active_email}/mailFolders?$top=100"
    resp = requests.get(url, headers=headers, timeout=15)
    resp.raise_for_status()
    for f in resp.json().get("value", []):
        if f.get("displayName", "").lower() == folder_name.lower():
            return f.get("id")
    return "Inbox"


def fetch_pdf_attachments(token: str, message_id: str) -> list:
    active_email = get_effective_user_email(token)
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://graph.microsoft.com/v1.0/users/{active_email}/messages/{message_id}/attachments"
    resp = requests.get(url, headers=headers, timeout=30)
    resp.raise_for_status()
    attachments = resp.json().get("value", [])

    pdf_attachments = []
    for att in attachments:
        if att.get("@odata.type") == "#microsoft.graph.fileAttachment":
            name = att.get("name", "")
            content_type = att.get("contentType", "")
            if name.lower().endswith(".pdf") or "pdf" in content_type.lower():
                content_bytes_b64 = att.get("contentBytes", "")
                if content_bytes_b64:
                    raw_bytes = base64.b64decode(content_bytes_b64)
                    pdf_attachments.append({
                        "filename": name,
                        "bytes": raw_bytes,
                        "size": len(raw_bytes)
                    })
    return pdf_attachments


def mark_message_read(token: str, message_id: str):
    try:
        active_email = get_effective_user_email(token)
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        url = f"https://graph.microsoft.com/v1.0/users/{active_email}/messages/{message_id}"
        resp = requests.patch(url, headers=headers, json={"isRead": True}, timeout=15)
        if resp.status_code in (200, 204):
            logger.info("Successfully marked message %s as read.", message_id)
        else:
            logger.warning("Could not mark message %s as read: status %d", message_id, resp.status_code)
    except Exception as exc:
        logger.warning("Failed to mark message %s as read: %s", message_id, exc)


def send_missing_leave_id_email(token: str, recipient_email: str, original_subject: str, cc_recipients: list = None) -> bool:
    """Send an immediate Business Error notification email when no Leave ID is found in an email."""
    if not recipient_email:
        logger.warning("Cannot send missing Leave ID notification: recipient email is empty.")
        return False

    active_email = get_effective_user_email(token)
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }
    subj = f"LeavesPro Clarification Alert: [Action Required] Missing Leave ID in Email - {original_subject or 'No Subject'}"
    html_content = f"""
    <div style="font-family: Arial, sans-serif; font-size: 14px; color: #333; line-height: 1.6;">
        <div style="background-color: #fff3cd; border-left: 4px solid #ffc107; padding: 14px 18px; margin-bottom: 18px;">
            <h3 style="margin: 0 0 6px 0; color: #856404;">⚠️ Action Required: Missing Leave ID</h3>
            <p style="margin: 0; font-size: 13px; color: #856404;">
                Your leave clarification request could not be processed because no valid Leave ID was found.
            </p>
        </div>

        <p>Hello,</p>
        <p>The LeavesPro Automated Clarification system received your email but was unable to identify a valid <b>10 to 14 digit Leave ID</b> in the subject line, email body, or attached filenames.</p>

        <table style="border-collapse: collapse; margin: 15px 0; font-size: 13px; width: 100%; max-width: 600px;">
            <tr><td style="padding: 6px 10px; font-weight: bold; background: #f8f9fa; border: 1px solid #dee2e6; width: 140px;">Original Subject:</td><td style="padding: 6px 10px; border: 1px solid #dee2e6;">{html.escape(original_subject or '(empty)')}</td></tr>
            <tr><td style="padding: 6px 10px; font-weight: bold; background: #f8f9fa; border: 1px solid #dee2e6;">Required Action:</td><td style="padding: 6px 10px; border: 1px solid #dee2e6; color: #b02a37; font-weight: bold;">Provide a valid 10-14 digit Leave ID</td></tr>
        </table>

        <p><b>Next Steps:</b></p>
        <ol style="margin-top: 5px; padding-left: 20px;">
            <li>Please reply or re-send your email including the Leave ID in the subject or body (e.g. <i>"Leave ID: 286303260250"</i>).</li>
            <li>If attaching a medical certification form, ensure the Leave ID is included in the filename or notes.</li>
        </ol>

        <hr style="border: 0; border-top: 1px solid #eee; margin: 20px 0;">
        <p style="font-size: 12px; color: #777;">LeavesPro Automated Clarification Engine | Alight IDP</p>
    </div>
    """
    to_recips = [{"emailAddress": {"address": recipient_email}}]
    cc_recips = [{"emailAddress": {"address": cc}} for cc in (cc_recipients or []) if cc and cc != recipient_email]

    payload = {
        "message": {
            "subject": subj,
            "body": {
                "contentType": "HTML",
                "content": html_content
            },
            "toRecipients": to_recips,
            "ccRecipients": cc_recips
        },
        "saveToSentItems": "true"
    }

    url = f"https://graph.microsoft.com/v1.0/users/{active_email}/sendMail"
    try:
        r = requests.post(url, headers=headers, json=payload, timeout=20)
        if r.status_code in (200, 202):
            logger.info("Sent missing Leave ID business notification to %s (CC: %s)", recipient_email, cc_recipients)
            return True
        else:
            logger.warning("Failed to send missing Leave ID business notification (%d): %s", r.status_code, r.text)
            return False
    except Exception as exc:
        logger.error("Error sending missing Leave ID business notification: %s", exc)
        return False


def parse_claims_from_email(subject: str, body: str, attachments: list) -> list:
    clean_body = re.sub(r"<style[^>]*>.*?</style>", "", body, flags=re.DOTALL | re.IGNORECASE)
    clean_body = re.sub(r"<[^>]+>", " ", clean_body)
    clean_body = html.unescape(clean_body)
    clean_body = re.sub(r"[ \t]+", " ", clean_body).strip()

    # Determine tenant from subject or body
    combined_text = f"{subject}\n{clean_body}".upper()
    global_tenant = ""
    for t in ["CENCORA", "BROWN UNIVERSITY", "LIFESPAN", "FISERV", "DIRECT TV", "DIRECTV"]:
        if t in combined_text:
            global_tenant = "LIFESPAN" if ("BROWN" in t or "LIFESPAN" in t) else ("DIRECT TV" if "DIRECT" in t else t)
            break

    claims = []
    seen_ids = set()

    # 1. Matches in email body (handles multi-claim emails partitioned by 10-14 digit leave IDs)
    body_matches = list(re.finditer(r"(\d{10,14})", clean_body))
    if body_matches:
        for idx, m in enumerate(body_matches):
            leave_id = m.group(1)
            seen_ids.add(leave_id)
            start_pos = m.start()
            end_pos = body_matches[idx + 1].start() if idx + 1 < len(body_matches) else len(clean_body)
            section_text = clean_body[start_pos:end_pos].strip()

            emp_m = re.search(r"Employee\s*(?:Name)?[:\s]+([A-Za-z\s]+?)(?:\n|Part|\-|$)", section_text, re.IGNORECASE)
            emp_name = emp_m.group(1).strip() if emp_m else ""

            preceding = clean_body[max(0, start_pos - 60):start_pos].upper()
            tenant = ""
            for t in ["CENCORA", "BROWN UNIVERSITY", "LIFESPAN", "FISERV", "DIRECT TV", "DIRECTV"]:
                if t in preceding or t in section_text.upper():
                    tenant = "LIFESPAN" if ("BROWN" in t or "LIFESPAN" in t) else ("DIRECT TV" if "DIRECT" in t else t)
                    break
            tenant = tenant or global_tenant

            matching_att = None
            for att in attachments:
                fn = att["filename"].lower()
                if leave_id in fn:
                    matching_att = att
                    break
                if emp_name:
                    tokens = [tok.lower() for tok in emp_name.split() if len(tok) > 2]
                    if any(tok in fn for tok in tokens):
                        matching_att = att
                        break
                if tenant and tenant.lower() in fn:
                    matching_att = att
                    break

            if not matching_att and len(attachments) == 1:
                matching_att = attachments[0]

            claims.append({
                "leave_id": leave_id,
                "tenant": tenant,
                "employee_name": emp_name,
                "extracted_text": section_text,
                "matching_attachment": matching_att
            })

    # 2. Check Subject line for Leave ID(s)
    subj_matches = list(re.finditer(r"(\d{10,14})", subject))
    for sm in subj_matches:
        subj_leave_id = sm.group(1)
        if subj_leave_id not in seen_ids:
            seen_ids.add(subj_leave_id)
            emp_m = re.search(r"Employee\s*(?:Name)?[:\s]+([A-Za-z\s]+?)(?:\n|Part|\-|$)", clean_body, re.IGNORECASE)
            emp_name = emp_m.group(1).strip() if emp_m else ""

            matching_att = None
            for att in attachments:
                fn = att["filename"].lower()
                if subj_leave_id in fn:
                    matching_att = att
                    break
                if emp_name:
                    tokens = [tok.lower() for tok in emp_name.split() if len(tok) > 2]
                    if any(tok in fn for tok in tokens):
                        matching_att = att
                        break
                if global_tenant and global_tenant.lower() in fn:
                    matching_att = att
                    break

            if not matching_att and len(attachments) == 1:
                matching_att = attachments[0]

            claims.append({
                "leave_id": subj_leave_id,
                "tenant": global_tenant,
                "employee_name": emp_name,
                "extracted_text": clean_body,
                "matching_attachment": matching_att
            })

    # 3. Check Attachment filenames for Leave ID(s) if still not detected
    if not claims:
        for att in attachments:
            fn = att["filename"]
            fn_m = re.search(r"(\d{10,14})", fn)
            if fn_m:
                att_leave_id = fn_m.group(1)
                if att_leave_id not in seen_ids:
                    seen_ids.add(att_leave_id)
                    claims.append({
                        "leave_id": att_leave_id,
                        "tenant": global_tenant,
                        "employee_name": "",
                        "extracted_text": clean_body,
                        "matching_attachment": att
                    })

    return claims


def process_message_and_dispatch(token: str, msg: dict) -> list:
    msg_id = msg.get("id")
    subject = msg.get("subject", "")
    sender = msg.get("from", {}).get("emailAddress", {}).get("address", "")
    recv_time = msg.get("receivedDateTime", "")
    body_content = msg.get("body", {}).get("content", "") or msg.get("bodyPreview", "")

    # Extract CC recipients (excluding bot mailbox and sender)
    raw_cc = msg.get("ccRecipients", [])
    cc_recipients = []
    for item in raw_cc:
        addr = item.get("emailAddress", {}).get("address", "").strip()
        if addr and addr.lower() != USER_EMAIL.lower() and addr.lower() != sender.lower() and addr not in cc_recipients:
            cc_recipients.append(addr)

    logger.info("Processing email: [%s] '%s' from %s (CC: %s)", recv_time, subject, sender, cc_recipients)

    pdfs = fetch_pdf_attachments(token, msg_id)
    logger.info("Found %d PDF attachments in message.", len(pdfs))

    parsed_claims = parse_claims_from_email(subject, body_content, pdfs)
    logger.info("Parsed %d claim sections from email (subject + body).", len(parsed_claims))

    dispatched = []

    if parsed_claims:
        for claim in parsed_claims:
            leave_id = claim["leave_id"]
            tenant = claim["tenant"]
            emp_name = claim["employee_name"]
            extracted_text = claim["extracted_text"]
            att = claim["matching_attachment"]

            s3_key = None
            if att:
                filename = att["filename"]
                safe_name = re.sub(r"[^a-zA-Z0-9_\-\.]", "_", filename)
                s3_key = f"inputs/{leave_id}_{safe_name}"
                s3_client.put_object(
                    Bucket=S3_BUCKET,
                    Key=s3_key,
                    Body=att["bytes"],
                    ContentType="application/pdf"
                )
                logger.info("Uploaded %s to s3://%s/%s", filename, S3_BUCKET, s3_key)

            sqs_payload = {
                "leave_id": leave_id,
                "tenant": tenant,
                "employee_name": emp_name,
                "s3_bucket": S3_BUCKET,
                "s3_key": s3_key,
                "extracted_text": extracted_text,
                "email_metadata": {
                    "message_id": msg_id,
                    "subject": subject,
                    "sender": sender,
                    "cc_recipients": cc_recipients,
                    "received_datetime": recv_time
                }
            }

            logger.info("Dispatching claim %s (Tenant: %s) to SQS (Pre-extracted text: %d chars)...",
                        leave_id, tenant, len(extracted_text))
            sqs_res = sqs_client.send_message(
                QueueUrl=SQS_QUEUE_URL,
                MessageBody=json.dumps(sqs_payload)
            )
            sqs_msg_id = sqs_res.get("MessageId")
            logger.info("Pushed to SQS! MessageId: %s", sqs_msg_id)

            dispatched.append({
                "leave_id": leave_id,
                "tenant": tenant,
                "employee_name": emp_name,
                "sqs_message_id": sqs_msg_id,
                "s3_key": s3_key,
                "has_extracted_text": bool(extracted_text)
            })

    else:
        logger.warning(
            "No valid Leave ID found in email (subject, body, or attachments). Sender: %s, Subject: '%s'",
            sender, subject
        )
        send_missing_leave_id_email(
            token=token,
            recipient_email=sender,
            original_subject=subject,
            cc_recipients=cc_recipients
        )
        mark_message_read(token, msg_id)

    return dispatched


def get_candidate_messages(token: str, include_read: bool = False, max_items: int = 100, target_message_id: str = None) -> list:
    active_email = get_effective_user_email(token)
    if target_message_id:
        headers = {"Authorization": f"Bearer {token}"}
        url = f"https://graph.microsoft.com/v1.0/users/{active_email}/messages/{target_message_id}"
        resp = requests.get(url, headers=headers, timeout=15)
        if resp.status_code == 200:
            return [resp.json()]
        return []

    folder_id = get_mail_folder_id(token, INPUT_FOLDER)
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://graph.microsoft.com/v1.0/users/{active_email}/mailFolders/{folder_id}/messages"

    params = {
        "$orderby": "receivedDateTime desc",
        "$top": max_items
    }
    if not include_read:
        params["$filter"] = "isRead eq false"

    resp = requests.get(url, headers=headers, params=params, timeout=30)
    resp.raise_for_status()
    messages = resp.json().get("value", [])

    candidate_messages = []
    for m in messages:
        sender_addr = m.get("from", {}).get("emailAddress", {}).get("address", "").upper()
        subj = m.get("subject", "").upper()
        if "CONTROLM" in sender_addr or "CONTROLM" in subj:
            continue
        candidate_messages.append(m)

    return candidate_messages


def lambda_handler(event, context):
    logger.info("Starting Mailbox Scan cycle for %s (event: %s)", USER_EMAIL, json.dumps(event, default=str))

    # Allow duplicate ingestions or manual force reprocessing
    include_read = event.get("include_read", False) if isinstance(event, dict) else False
    target_msg_id = event.get("message_id") if isinstance(event, dict) else None

    token = get_graph_token()
    messages = get_candidate_messages(token, include_read=include_read, max_items=100, target_message_id=target_msg_id)
    logger.info("Found %d candidate non-automated messages in Inbox.", len(messages))

    all_dispatched = []
    for msg in messages:
        try:
            subj = msg.get("subject", "")
            body_prev = msg.get("bodyPreview", "")
            has_att = msg.get("hasAttachments", False)
            # Process if email has attachments or mentions a leave ID (10-14 digits) in subject or body preview
            has_leave_id = bool(re.search(r"\d{10,14}", f"{subj} {body_prev}"))
            if not has_att and not has_leave_id:
                continue

            dispatched = process_message_and_dispatch(token, msg)
            all_dispatched.extend(dispatched)

            # Mark message as read if processed successfully and not a test dry-run
            if dispatched and not include_read:
                mark_message_read(token, msg.get("id"))
        except Exception as msg_err:
            logger.error("Error processing email message %s ('%s'): %s", msg.get("id"), msg.get("subject"), msg_err, exc_info=True)

    return {
        "statusCode": 200,
        "scanned_messages": len(messages),
        "dispatched_count": len(all_dispatched),
        "dispatched": all_dispatched
    }
