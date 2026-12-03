"""
Client details loader and parser.
Reads client contact facts directly from client_details.txt.
"""
import logging
import os
import re
from pathlib import Path

logger = logging.getLogger(__name__)

CLIENT_TXT_PATH = os.environ.get(
    "CLIENT_DETAILS_TXT_PATH",
    str(Path(__file__).parent / "client_details.txt")
)


def format_phone_number(raw_num: str) -> str:
    """Format phone or fax number to +1.XXX.XXX.XXXX format with dots instead of hyphens."""
    if not raw_num or raw_num == "<<Not Found>>":
        return raw_num
    digits = re.sub(r"\D", "", raw_num)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) == 10:
        return f"+1.{digits[:3]}.{digits[3:6]}.{digits[6:]}"
    clean = re.sub(r"[\s\(\)\-]+", ".", raw_num.strip()).strip(".")
    if not clean.startswith("+1"):
        if clean.startswith("1."):
            clean = f"+{clean}"
        else:
            clean = f"+1.{clean}"
    return clean


def load_all_client_facts(txt_path: str = None) -> dict:
    target_path = txt_path or CLIENT_TXT_PATH
    if not os.path.exists(target_path):
        logger.warning(f"Client details text file not found at: {target_path}")
        return {}

    with open(target_path, "r", encoding="utf-8") as f:
        content = f.read()

    sections = re.split(r"===\s*([^=]+?)\s*===", content)
    clients = {}

    # sections: ['', header1, content1, header2, content2, ...]
    for i in range(1, len(sections), 2):
        header = sections[i].strip()
        sec_text = sections[i + 1].strip()

        # Parse fields from sec_text
        phone_m = re.search(r"Alight Phone:\s*([^\n\r]+)", sec_text, re.IGNORECASE)
        fax_m = re.search(r"Alight Fax:\s*([^\n\r]+)", sec_text, re.IGNORECASE)
        email_m = re.search(r"Alight Email:\s*([^\n\r]+)", sec_text, re.IGNORECASE)
        hours_m = re.search(r"Service Hours:\s*([^\n\r]+)", sec_text, re.IGNORECASE)
        mail_m = re.search(r"Alight Mailing Address:\s*([^\n\r]+)", sec_text, re.IGNORECASE)
        overnight_m = re.search(r"overnight requests send to\s*([^\n\r]+)", sec_text, re.IGNORECASE)
        portal_m = re.search(r"(?:Self Service Portal|DIRECTV URL)[^\n\r]*?:\s*(https?://[^\s\n\r]+|[^\n\r]+)", sec_text, re.IGNORECASE)
        due_days_m = re.search(r"(?:Determination|Clarification)\s*Due\s*(?:Days|Date)?[:\s]+(\d+)", sec_text, re.IGNORECASE)

        phone = format_phone_number(phone_m.group(1).strip() if phone_m else "844-391-6675")
        fax = format_phone_number(fax_m.group(1).strip() if fax_m else "847-554-1023")
        email = email_m.group(1).strip() if email_m else "LeaveCenter@Alight.com"
        hours = hours_m.group(1).strip() if hours_m else "7:00A.M.-7:00 P.M. CST"
        mail_addr = mail_m.group(1).strip() if mail_m else "P.O Box 299093 Lewisville, TX 75029-9093"
        overnight = overnight_m.group(1).strip() if overnight_m else "DEPT 00058 2671 Edmonds Ln STE 200 Lewisville TX 75067"
        due_days = int(due_days_m.group(1)) if due_days_m else 10

        portal_url = ""
        if portal_m:
            raw_p = portal_m.group(1).strip()
            url_search = re.search(r"(https?://[^\s\)\>]+)", raw_p)
            if url_search:
                portal_url = url_search.group(1)
            elif raw_p:
                portal_url = raw_p
            else:
                portal_url = "https://myleaveproservice.com"
        else:
            portal_url = "https://myleaveproservice.com"

        # Determine canonical client name
        header_upper = header.upper()
        if "BROWN" in header_upper or "LIFESPAN" in header_upper:
            display_name = "Brown University Health"
            key = "LIFESPAN"
        elif "FISERV" in header_upper:
            display_name = "Fiserv"
            key = "FISERV"
        elif "DIRECT" in header_upper:
            display_name = "DIRECTV"
            key = "DIRECT TV"
        elif "CENCORA" in header_upper:
            display_name = "Cencora"
            key = "CENCORA"
        else:
            display_name = header
            key = header_upper

        client_info = {
            "key": key,
            "display_name": display_name,
            "phone": phone,
            "fax": fax,
            "email": email,
            "service_hours": hours,
            "mailing_address": mail_addr,
            "overnight_address": overnight,
            "portal_url": portal_url,
            "determination_due_days": due_days,
            "raw_facts": sec_text
        }
        clients[key] = client_info
        if "BROWN" in header_upper:
            clients["BROWN UNIVERSITY"] = client_info
            clients["BROWN UNIVERSITY HEALTH"] = client_info
        if "DIRECT" in header_upper:
            clients["DIRECTV"] = client_info

    return clients


def get_client_info(tenant_or_name: str) -> dict:
    """Retrieve structured client details for a tenant or client name."""
    clients = load_all_client_facts()
    if not tenant_or_name:
        return clients.get("LIFESPAN", {
            "display_name": "Alight Leave Solutions",
            "phone": "+1.844.391.6675",
            "fax": "+1.847.554.1023",
            "email": "LeaveCenter@Alight.com",
            "mailing_address": "P.O Box 299093 Lewisville, TX 75029-9093",
            "portal_url": "<<Not Found>>",
            "service_hours": "7:00A.M.-7:00 P.M. CST",
            "determination_due_days": 10
        })

    key = tenant_or_name.upper().strip()
    if "BROWN" in key or "LIFESPAN" in key:
        return clients.get("LIFESPAN") or clients.get("BROWN UNIVERSITY HEALTH")
    if "FISERV" in key:
        return clients.get("FISERV")
    if "DIRECT" in key:
        return clients.get("DIRECT TV") or clients.get("DIRECTV")
    if "CENCORA" in key:
        return clients.get("CENCORA")

    # Fallback to direct lookup or first match
    for k, v in clients.items():
        if k in key or key in k:
            return v

    return {
        "display_name": tenant_or_name,
        "phone": "+1.844.391.6675",
        "fax": "+1.847.554.1023",
        "email": "LeaveCenter@Alight.com",
        "mailing_address": "P.O Box 299093 Lewisville, TX 75029-9093",
        "portal_url": "<<Not Found>>",
        "service_hours": "7:00A.M.-7:00 P.M. CST",
        "determination_due_days": 10
    }

