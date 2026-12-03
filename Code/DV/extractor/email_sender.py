"""
Email sender module for LeavesPro Clarification Lambda.
Sends automated notification and generated DOCX attachments back to the sender via Microsoft Graph API.
Includes robust error notification handlers for Business and Technical failures.
"""
import base64
import html
import json
import logging
import os
from datetime import datetime
from pathlib import Path
import boto3
import requests
import client_info

logger = logging.getLogger(__name__)

TENANT_ID = os.environ.get("MAILBOX_TENANT_ID", "232a8150-1ff6-4e00-ad51-c491fb66cb74")
CLIENT_ID = os.environ.get("MAILBOX_CLIENT_ID", "aaf27ab5-3ff2-4ae8-b866-c5e4c633b280")
CLIENT_SECRET = os.environ.get("MAILBOX_CLIENT_SECRET", "")
USER_EMAIL = os.environ.get("MAILBOX_USER_EMAIL", "robotic.00102@alight.com")

DEFAULT_DEVELOPER_EMAILS = ["sahil.gandhi@alight.com", "ranjan.thakur@alight.com"]
DEFAULT_BUSINESS_ALERT_EMAILS = ["sashikumar.mamidanna@alight.com"]

DEVELOPER_EMAILS = [
    e.strip() for e in os.environ.get(
        "DEVELOPER_EMAILS",
        ",".join(DEFAULT_DEVELOPER_EMAILS)
    ).split(",") if e.strip()
]
BUSINESS_ALERT_EMAILS = [
    e.strip() for e in os.environ.get(
        "BUSINESS_ALERT_EMAILS",
        ",".join(DEFAULT_BUSINESS_ALERT_EMAILS)
    ).split(",") if e.strip()
]

_cached_token = None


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
    """Obtain or reuse Microsoft Graph OAuth2 token."""
    global _cached_token, CLIENT_SECRET
    if _cached_token:
        return _cached_token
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
    _cached_token = resp.json()["access_token"]
    return _cached_token


def render_field_html(val: str, is_link: bool = False) -> str:
    """Format fields for HTML emails: wrap <<Not Found>> in bold red pill."""
    if not val or val == "<<Not Found>>" or "<<Not Found>>" in val:
        return '<span style="color: #dc3545; font-weight: bold; background-color: #f8d7da; padding: 2px 6px; border-radius: 3px;">&lt;&lt;Not Found&gt;&gt;</span>'
    if is_link and val.startswith("http"):
        return f'<a href="{val}" style="color: #0d6efd; text-decoration: underline;">{val}</a>'
    return val


def _send_graph_message(
    to_recipients: list,
    cc_recipients: list,
    subject: str,
    html_content: str,
    attachments: list = None
) -> bool:
    """Internal helper to dispatch email via Microsoft Graph API sendMail endpoint."""
    if not to_recipients:
        logger.warning("No recipient email provided; skipping email dispatch.")
        return False

    token = get_graph_token()
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }

    # Filter out empty or bot mailbox addresses
    valid_to = []
    for addr in to_recipients:
        if not addr or not isinstance(addr, str):
            continue
        clean = addr.strip()
        if clean.lower() != USER_EMAIL.lower() and not any(r["emailAddress"]["address"].lower() == clean.lower() for r in valid_to):
            valid_to.append({"emailAddress": {"address": clean}})

    if not valid_to:
        logger.warning("No valid recipient addresses after filtering bot email.")
        return False

    valid_cc = []
    to_addrs_lower = {r["emailAddress"]["address"].lower() for r in valid_to}
    if cc_recipients:
        for addr in cc_recipients:
            if not addr or not isinstance(addr, str):
                continue
            clean = addr.strip()
            if clean.lower() != USER_EMAIL.lower() and clean.lower() not in to_addrs_lower:
                if not any(r["emailAddress"]["address"].lower() == clean.lower() for r in valid_cc):
                    valid_cc.append({"emailAddress": {"address": clean}})

    message_payload = {
        "message": {
            "subject": subject,
            "body": {
                "contentType": "HTML",
                "content": html_content
            },
            "toRecipients": valid_to
        },
        "saveToSentItems": True
    }

    if valid_cc:
        message_payload["message"]["ccRecipients"] = valid_cc
        logger.info("Including %d CC recipients: %s", len(valid_cc), [c["emailAddress"]["address"] for c in valid_cc])

    if attachments:
        message_payload["message"]["attachments"] = attachments

    send_url = f"https://graph.microsoft.com/v1.0/users/{USER_EMAIL}/sendMail"
    logger.info("Dispatching email '%s' to %s via Graph API (sender: %s)...", subject, [r["emailAddress"]["address"] for r in valid_to], USER_EMAIL)
    resp = requests.post(send_url, headers=headers, json=message_payload, timeout=20)
    if resp.status_code == 202:
        logger.info("Successfully dispatched email via Graph API (Status 202)")
        return True
    elif resp.status_code == 403 and USER_EMAIL != "robotic.00102@alight.com":
        fallback_url = "https://graph.microsoft.com/v1.0/users/robotic.00102@alight.com/sendMail"
        logger.warning("Sender %s returned 403 AccessDenied; attempting fallback sender robotic.00102@alight.com", USER_EMAIL)
        fallback_resp = requests.post(fallback_url, headers=headers, json=message_payload, timeout=20)
        if fallback_resp.status_code == 202:
            logger.info("Successfully dispatched email via fallback sender robotic.00102@alight.com (Status 202)")
            return True
        else:
            logger.error("Fallback sender failed: %d - %s", fallback_resp.status_code, fallback_resp.text)
            return False
    else:
        logger.error("Failed to send email via Graph API: %d - %s", resp.status_code, resp.text)
        return False


def send_clarification_result_email(
    recipient_email: str,
    leave_id: str,
    decision: str,
    summary_rationale: str,
    triggered_rules: list,
    docx_bytes: bytes = None,
    original_subject: str = "",
    employee_name: str = "",
    tenant: str = "",
    client_info: dict = None,
    cc_recipients: list = None
) -> bool:
    """Send result email back to the requester, attaching the generated DOCX if clarification was needed."""
    if not recipient_email:
        logger.warning("No recipient email provided; skipping email notification.")
        return False

    client_display = (client_info.get("display_name") if client_info else "") or tenant or "Alight Leave Solutions"
    emp_display = employee_name or "Employee"

    # Distinct subject line so Outlook does not collapse different claims into one thread
    if emp_display and tenant:
        subj = f"Clarification Assessment: {tenant} - Leave ID: {leave_id} ({emp_display}) - [{decision}]"
    elif tenant:
        subj = f"Clarification Assessment: {tenant} - Leave ID: {leave_id} - [{decision}]"
    else:
        subj = f"Clarification Assessment: Leave ID: {leave_id} ({emp_display}) - [{decision}]"

    # Format phone and fax with +1.XXX.XXX.XXXX
    raw_phone = client_info.get("phone", "+1.844.391.6675") if client_info else "+1.844.391.6675"
    raw_fax = client_info.get("fax", "+1.847.554.1023") if client_info else "+1.847.554.1023"
    import client_info as client_info_module
    phone = client_info_module.format_phone_number(raw_phone)
    fax = client_info_module.format_phone_number(raw_fax)
    portal_url = (client_info.get("portal_url") if client_info else "") or "<<Not Found>>"
    mail_addr = client_info.get("mailing_address", "P.O Box 299093 Lewisville, TX 75029-9093") if client_info else "P.O Box 299093 Lewisville, TX 75029-9093"

    # Style fields with red <<Not Found>> if missing
    phone_html = render_field_html(phone)
    fax_html = render_field_html(fax)
    portal_html = render_field_html(portal_url, is_link=True)
    mail_html = render_field_html(mail_addr)
    emp_html = render_field_html(emp_display)
    client_html = render_field_html(client_display)
    leave_id_html = render_field_html(leave_id)

    if decision == "SEND_CLARIFICATION":
        formatted_items = []
        for r in triggered_rules:
            if isinstance(r, dict):
                r_num = r.get("rule_number")
                r_prefix = f"<b>Rule {r_num} ({r.get('rule_name', '')}):</b> " if r_num else f"<b>{r.get('rule_name', 'Item')}:</b> "
                q_text = f"<br/><span style='color: #0d6efd; font-size: 13px;'><i>Clarification Question:</i> {r.get('clarification_question', '')}</span>" if r.get("clarification_question") else ""
                formatted_items.append(f"<li style='margin-bottom: 6px;'>{r_prefix}{r.get('description', '')}{q_text}</li>")
            elif isinstance(r, str):
                formatted_items.append(f"<li style='margin-bottom: 6px;'>{r}</li>")
        rules_html = "".join(formatted_items)
        content_html = f"""
        <div style="font-family: Arial, sans-serif; font-size: 14px; color: #333; line-height: 1.5;">
            <p>Hello,</p>
            <p>The medical certification for <b>Leave ID: {leave_id}</b> has been evaluated.</p>
            
            <table style="border-collapse: collapse; margin-bottom: 15px; font-size: 13px;">
                <tr><td style="padding: 4px 8px; font-weight: bold; background: #f1f3f5;">Employee Name:</td><td style="padding: 4px 8px;">{emp_html}</td></tr>
                <tr><td style="padding: 4px 8px; font-weight: bold; background: #f1f3f5;">Client / Tenant:</td><td style="padding: 4px 8px;">{client_html}</td></tr>
                <tr><td style="padding: 4px 8px; font-weight: bold; background: #f1f3f5;">Leave ID:</td><td style="padding: 4px 8px;">{leave_id_html}</td></tr>
            </table>

            <p style="padding: 8px 12px; background-color: #fff3cd; border-left: 4px solid #ffc107; display: inline-block;">
                <b>Assessment Decision:</b> <span style="color: #856404; font-weight: bold;">SEND CLARIFICATION</span>
            </p>

            <p><b>Identified Deficiencies & Specific Clarifications:</b></p>
            <ul>
                {rules_html}
            </ul>

            <p><b>Clinical Rationale:</b></p>
            <p style="background-color: #f8f9fa; padding: 10px; border-radius: 4px; border: 1px solid #e9ecef;">{summary_rationale}</p>
            
            <p>The formal <b>Clarification Letter</b> has been populated with these questions and client contact details, and is attached to this email (<code>Clarification_Letter_{leave_id}.docx</code>).</p>
            
            <div style="background: #f8f9fa; padding: 12px; border-radius: 4px; border: 1px solid #dee2e6; margin-top: 15px; font-size: 12px;">
                <b>Configured Client Details ({client_html}):</b><br/>
                • Phone: {phone_html}<br/>
                • Fax: {fax_html}<br/>
                • Self-Service Portal: {portal_html}<br/>
                • Mailing Address: {mail_html}
            </div>

            <hr style="border: 0; border-top: 1px solid #eee; margin: 20px 0;">
            <p style="font-size: 12px; color: #777;">LeavesPro Automated Clarification Engine | Alight IDP</p>
        </div>
        """
    else:
        content_html = f"""
        <div style="font-family: Arial, sans-serif; font-size: 14px; color: #333; line-height: 1.5;">
            <p>Hello,</p>
            <p>The medical certification for <b>Leave ID: {leave_id}</b> has been evaluated and is <b>COMPLIANT</b>.</p>
            
            <table style="border-collapse: collapse; margin-bottom: 15px; font-size: 13px;">
                <tr><td style="padding: 4px 8px; font-weight: bold; background: #f1f3f5;">Employee Name:</td><td style="padding: 4px 8px;">{emp_html}</td></tr>
                <tr><td style="padding: 4px 8px; font-weight: bold; background: #f1f3f5;">Client / Tenant:</td><td style="padding: 4px 8px;">{client_html}</td></tr>
                <tr><td style="padding: 4px 8px; font-weight: bold; background: #f1f3f5;">Leave ID:</td><td style="padding: 4px 8px;">{leave_id_html}</td></tr>
            </table>

            <p style="padding: 8px 12px; background-color: #d4edda; border-left: 4px solid #28a745; display: inline-block;">
                <b>Assessment Decision:</b> <span style="color: #155724; font-weight: bold;">NO CLARIFICATION NEEDED</span>
            </p>

            <p><b>Assessment Rationale:</b></p>
            <p style="background-color: #f8f9fa; padding: 10px; border-radius: 4px; border: 1px solid #e9ecef;">{summary_rationale}</p>
            <p>No clarification letter is required for this claim.</p>
            
            <hr style="border: 0; border-top: 1px solid #eee; margin: 20px 0;">
            <p style="font-size: 12px; color: #777;">LeavesPro Automated Clarification Engine | Alight IDP</p>
        </div>
        """

    attachments = []
    if docx_bytes:
        filename = f"Clarification_Letter_{leave_id}.docx"
        attachments.append({
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": filename,
            "contentType": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "contentBytes": base64.b64encode(docx_bytes).decode("utf-8")
        })

    to_addrs = [recipient_email]
    return _send_graph_message(
        to_recipients=to_addrs,
        cc_recipients=cc_recipients,
        subject=subj,
        html_content=content_html,
        attachments=attachments
    )


def send_failure_email(
    error_type: str,
    error_message: str,
    leave_id: str = "Unknown",
    recipient_email: str = None,
    cc_recipients: list = None,
    stack_trace: str = None,
    context_details: dict = None
) -> bool:
    """
    Send error notification email:
    - BUSINESS: Sent to requester (and CCs) plus business alert list (Sashi Kumar).
    - TECHNICAL: Sent to developers (Sahil Gandhi, Ranjan Thakur) with stack trace.
    - BOTH: Dispatches both notifications.
    """
    error_type_upper = (error_type or "TECHNICAL").upper()
    now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
    overall_success = True

    # Handle TECHNICAL error dispatch
    if error_type_upper in ("TECHNICAL", "BOTH"):
        tech_subj = f"LeavesPro Clarification ALERT: [TECHNICAL ERROR] Leave ID: {leave_id}"
        ctx_rows = ""
        if context_details and isinstance(context_details, dict):
            ctx_rows = "".join(
                f"<tr><td style='padding: 3px 8px; font-weight: bold; background: #2b3035;'>{html.escape(str(k))}:</td>"
                f"<td style='padding: 3px 8px;'>{html.escape(str(v))}</td></tr>"
                for k, v in context_details.items()
            )

        trace_block = ""
        if stack_trace:
            trace_block = f"""
            <h4 style="margin-top: 15px; margin-bottom: 5px; color: #dc3545;">Stack Trace:</h4>
            <pre style="background: #1e1e1e; color: #f8f9fa; padding: 12px; border-radius: 4px; overflow-x: auto; font-family: Consolas, monospace; font-size: 12px; line-height: 1.4;">{html.escape(stack_trace)}</pre>
            """

        tech_html = f"""
        <div style="font-family: Arial, sans-serif; font-size: 14px; color: #333; line-height: 1.5;">
            <div style="background-color: #f8d7da; border-left: 4px solid #dc3545; padding: 12px; margin-bottom: 15px;">
                <h3 style="margin: 0 0 6px 0; color: #721c24;">[SYSTEM ALERT] LeavesPro Technical Processing Exception</h3>
                <p style="margin: 0; font-size: 13px; color: #721c24;">A technical error occurred during automated clarification processing.</p>
            </div>

            <table style="border-collapse: collapse; margin-bottom: 15px; font-size: 13px; width: 100%;">
                <tr><td style="padding: 4px 8px; font-weight: bold; background: #f1f3f5; width: 140px;">Leave ID:</td><td style="padding: 4px 8px;">{html.escape(str(leave_id))}</td></tr>
                <tr><td style="padding: 4px 8px; font-weight: bold; background: #f1f3f5;">Timestamp:</td><td style="padding: 4px 8px;">{now_str}</td></tr>
                <tr><td style="padding: 4px 8px; font-weight: bold; background: #f1f3f5;">Requester:</td><td style="padding: 4px 8px;">{html.escape(str(recipient_email or 'N/A'))}</td></tr>
                <tr><td style="padding: 4px 8px; font-weight: bold; background: #f1f3f5;">Error Message:</td><td style="padding: 4px 8px; color: #dc3545; font-weight: bold;">{html.escape(str(error_message))}</td></tr>
            </table>

            {f'<table style="border-collapse: collapse; margin-bottom: 15px; font-size: 12px; background: #343a40; color: #fff; width: 100%;">{ctx_rows}</table>' if ctx_rows else ''}

            {trace_block}

            <hr style="border: 0; border-top: 1px solid #eee; margin: 20px 0;">
            <p style="font-size: 12px; color: #777;">LeavesPro Clarification Technical Monitor | Alight IDP</p>
        </div>
        """
        logger.info("Sending technical alert email to developers: %s", DEVELOPER_EMAILS)
        tech_sent = _send_graph_message(
            to_recipients=DEVELOPER_EMAILS,
            cc_recipients=[],
            subject=tech_subj,
            html_content=tech_html
        )
        overall_success = overall_success and tech_sent

    # Handle BUSINESS error dispatch
    if error_type_upper in ("BUSINESS", "BOTH"):
        biz_subj = f"LeavesPro Clarification Alert: [Action Required] Processing Incomplete for Leave ID: {leave_id}"
        
        # Primary recipient: requester or business alert list
        biz_to = [recipient_email] if recipient_email else list(BUSINESS_ALERT_EMAILS)
        
        # CC list: business alert list + original CCs
        biz_cc = list(BUSINESS_ALERT_EMAILS)
        if cc_recipients:
            for c in cc_recipients:
                if c not in biz_cc and c != recipient_email:
                    biz_cc.append(c)

        biz_html = f"""
        <div style="font-family: Arial, sans-serif; font-size: 14px; color: #333; line-height: 1.5;">
            <p>Hello,</p>
            <p>We received your request for automated clarification assessment regarding <b>Leave ID: {html.escape(str(leave_id))}</b>.</p>

            <div style="background-color: #fff3cd; border-left: 4px solid #ffc107; padding: 12px; margin-bottom: 15px;">
                <h4 style="margin: 0 0 6px 0; color: #856404;">Processing Could Not Be Completed</h4>
                <p style="margin: 0; font-size: 13px; color: #856404;"><b>Reason:</b> {html.escape(str(error_message))}</p>
            </div>

            <p><b>What This Means:</b></p>
            <p>The automated clarification engine was unable to extract or evaluate the medical certification because required claim details or attachments were missing or unreadable.</p>

            <p><b>Recommended Next Steps:</b></p>
            <ul>
                <li>Ensure the email body includes the <b>Appian Claim Notes</b> with the employee medical details.</li>
                <li>Or, ensure a valid <b>Medical Certification PDF</b> is attached to the email.</li>
                <li>Verify that the <b>Leave ID</b> ({html.escape(str(leave_id))}) is active in LeavePro.</li>
                <li>Once corrected, please reply to this email or send a new request to <code>{USER_EMAIL}</code>.</li>
            </ul>

            <p>If you believe this is an error, please contact the IDP Support Team.</p>

            <hr style="border: 0; border-top: 1px solid #eee; margin: 20px 0;">
            <p style="font-size: 12px; color: #777;">LeavesPro Automated Clarification Engine | Alight IDP</p>
        </div>
        """
        logger.info("Sending business failure email to %s (CC: %s)", biz_to, biz_cc)
        biz_sent = _send_graph_message(
            to_recipients=biz_to,
            cc_recipients=biz_cc,
            subject=biz_subj,
            html_content=biz_html
        )
        overall_success = overall_success and biz_sent

    return overall_success

