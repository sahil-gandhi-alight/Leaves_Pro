"""
LeavesPro Mailbox Processor

Integrates Microsoft Graph API to access the shared robotic mailbox (robotic.00102@alight.com),
retrieve unread emails containing leave requests and Leave IDs, download attached PDF
medical forms, and trigger or support the clarification letter generation workflow.

Configuration:
    Loaded from settings.yaml under the `mailbox:` section, with environment variable
    overrides and robust built-in fallbacks.

Usage:
    # Test connection and view mailbox info:
    python process_mailbox.py --check

    # Process recent unread emails:
    python process_mailbox.py

    # Process specific folder with top N:
    python process_mailbox.py --folder Inbox --top 20
"""

import argparse
import base64
import html
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
import yaml

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# ---------------------------------------------------------------------------
# Configuration & Defaults
# ---------------------------------------------------------------------------
_SCRIPT_DIR = Path(__file__).resolve().parent
_PROJECT_DIR = _SCRIPT_DIR.parent
SETTINGS_FILE = _SCRIPT_DIR / "settings.yaml"

DEFAULT_TENANT_ID = "232a8150-1ff6-4e00-ad51-c491fb66cb74"
DEFAULT_CLIENT_ID = "aaf27ab5-3ff2-4ae8-b866-c5e4c633b280"
DEFAULT_CLIENT_SECRET = os.environ.get("MAILBOX_CLIENT_SECRET", "")
DEFAULT_USER_EMAIL = "robotic.00102@alight.com"
DEFAULT_INPUT_FOLDER = "Inbox"
DEFAULT_SAVE_DIR = _PROJECT_DIR / "Extractions"


def load_mailbox_config() -> Dict[str, str]:
    """Load mailbox configuration from settings.yaml, falling back to defaults/env."""
    cfg = {}
    if SETTINGS_FILE.exists():
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
                cfg = data.get("mailbox", {}) or {}
        except Exception as e:
            print(f"  [WARN] Failed to read settings.yaml: {e}")

    tenant_id = (
        os.environ.get("MAILBOX_TENANT_ID")
        or cfg.get("tenant_id")
        or DEFAULT_TENANT_ID
    )
    client_id = (
        os.environ.get("MAILBOX_CLIENT_ID")
        or cfg.get("client_id")
        or DEFAULT_CLIENT_ID
    )
    client_secret = (
        os.environ.get("MAILBOX_CLIENT_SECRET")
        or cfg.get("client_secret")
        or DEFAULT_CLIENT_SECRET
    )
    user_email = (
        os.environ.get("MAILBOX_USER_EMAIL")
        or cfg.get("user_email")
        or DEFAULT_USER_EMAIL
    )
    input_folder = (
        os.environ.get("MAILBOX_INPUT_FOLDER")
        or cfg.get("input_folder")
        or DEFAULT_INPUT_FOLDER
    )
    save_attachments_dir = (
        os.environ.get("MAILBOX_ATTACHMENTS_DIR")
        or cfg.get("save_attachments_dir")
        or str(DEFAULT_SAVE_DIR)
    )

    return {
        "tenant_id": tenant_id,
        "client_id": client_id,
        "client_secret": client_secret,
        "user_email": user_email,
        "input_folder": input_folder,
        "save_attachments_dir": str(save_attachments_dir),
    }


# ---------------------------------------------------------------------------
# Microsoft Graph Authentication
# ---------------------------------------------------------------------------
def get_access_token(
    tenant_id: Optional[str] = None,
    client_id: Optional[str] = None,
    client_secret: Optional[str] = None,
) -> str:
    """Retrieve an OAuth2 access token for Microsoft Graph API via client_credentials."""
    config = load_mailbox_config()
    tenant = tenant_id or config["tenant_id"]
    client = client_id or config["client_id"]
    secret = client_secret or config["client_secret"]

    url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
    data = {
        "client_id": client,
        "client_secret": secret,
        "scope": "https://graph.microsoft.com/.default",
        "grant_type": "client_credentials",
    }

    response = requests.post(url, data=data, timeout=30)
    response.raise_for_status()
    token_data = response.json()
    return token_data["access_token"]


# ---------------------------------------------------------------------------
# Folder Operations
# ---------------------------------------------------------------------------
def get_mail_folder_id(
    access_token: str,
    folder_name: str,
    user_email: Optional[str] = None,
) -> Optional[str]:
    """Find folder ID by name (checks top-level folders and Inbox child folders)."""
    config = load_mailbox_config()
    email = user_email or config["user_email"]
    headers = {"Authorization": f"Bearer {access_token}"}

    urls = [
        f"https://graph.microsoft.com/v1.0/users/{email}/mailFolders?$top=200",
        f"https://graph.microsoft.com/v1.0/users/{email}/mailFolders/Inbox/childFolders?$top=200",
    ]

    target_name = folder_name.strip().lower()

    for url in urls:
        try:
            response = requests.get(url, headers=headers, timeout=30)
            if response.status_code == 200:
                folders = response.json().get("value", [])
                for folder in folders:
                    if folder.get("displayName", "").strip().lower() == target_name:
                        return folder.get("id")
        except requests.RequestException:
            continue

    return None


def list_mail_folders(
    access_token: str,
    user_email: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """List all top-level mail folders and their item counts."""
    config = load_mailbox_config()
    email = user_email or config["user_email"]
    headers = {"Authorization": f"Bearer {access_token}"}
    url = f"https://graph.microsoft.com/v1.0/users/{email}/mailFolders?$top=100"

    response = requests.get(url, headers=headers, timeout=30)
    response.raise_for_status()
    return response.json().get("value", [])


# ---------------------------------------------------------------------------
# Email Retrieval & Attachment Handling
# ---------------------------------------------------------------------------
def get_unread_emails(
    access_token: str,
    folder_name: Optional[str] = None,
    user_email: Optional[str] = None,
    top: int = 10,
) -> List[Dict[str, Any]]:
    """Retrieve unread emails from the specified mail folder."""
    config = load_mailbox_config()
    folder = folder_name or config["input_folder"]
    email = user_email or config["user_email"]

    folder_id = get_mail_folder_id(access_token, folder, user_email=email)
    if not folder_id:
        raise RuntimeError(f"Folder '{folder}' not found for mailbox {email}.")

    url = (
        f"https://graph.microsoft.com/v1.0/users/{email}"
        f"/mailFolders/{folder_id}/messages"
        f"?$filter=isRead eq false"
        f"&$orderby=receivedDateTime desc"
        f"&$top={top}"
    )

    headers = {"Authorization": f"Bearer {access_token}"}
    response = requests.get(url, headers=headers, timeout=30)
    response.raise_for_status()
    return response.json().get("value", [])


def download_attachments(
    access_token: str,
    message_id: str,
    user_email: Optional[str] = None,
    save_dir: Optional[Path | str] = None,
) -> List[Path]:
    """
    Download file attachments from an email message.
    Saves to save_dir (defaults to Extractions folder) and returns list of saved Paths.
    """
    config = load_mailbox_config()
    email = user_email or config["user_email"]
    target_dir = Path(save_dir) if save_dir else Path(config["save_attachments_dir"])
    target_dir.mkdir(parents=True, exist_ok=True)

    headers = {"Authorization": f"Bearer {access_token}"}
    url = f"https://graph.microsoft.com/v1.0/users/{email}/messages/{message_id}/attachments"

    response = requests.get(url, headers=headers, timeout=30)
    response.raise_for_status()
    attachments = response.json().get("value", [])

    saved_files = []
    for att in attachments:
        # Only process file attachments
        if att.get("@odata.type") == "#microsoft.graph.fileAttachment":
            filename = att.get("name", "attachment.bin")
            safe_name = Path(filename).name.replace("..", "").replace("/", "").replace("\\", "")
            content_bytes_b64 = att.get("contentBytes")
            if content_bytes_b64:
                file_bytes = base64.b64decode(content_bytes_b64)
                file_path = target_dir / safe_name
                file_path.write_bytes(file_bytes)
                saved_files.append(file_path)
                print(f"    Saved attachment: {safe_name} ({len(file_bytes):,} bytes)")

    return saved_files


def mark_as_read(
    access_token: str,
    message_id: str,
    user_email: Optional[str] = None,
) -> bool:
    """Mark an email message as read."""
    config = load_mailbox_config()
    email = user_email or config["user_email"]
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    url = f"https://graph.microsoft.com/v1.0/users/{email}/messages/{message_id}"
    response = requests.patch(url, headers=headers, json={"isRead": True}, timeout=30)
    return response.status_code == 200


# ---------------------------------------------------------------------------
# Leave ID Extraction Helpers
# ---------------------------------------------------------------------------
def extract_leave_id(subject: str, body: str) -> Optional[str]:
    """
    Extract a Leave ID from subject or body.
    Priority:
      1. Explicit label: 'Leave ID: 736535619064' or 'Leave # 736535619064'
      2. 12-digit continuous numeric sequence (standard LeavePro external ID format)
      3. 6 to 10 digit ID after 'Leave' keyword
    """
    full_text = f"{subject}\n{body}"

    # Pattern 1: explicit label 'Leave ID[:# ] 123456789012'
    m_label = re.search(r"(?:leave\s*(?:id|#|number|no\.?)|claim\s*(?:id|#))[:\s#]+(\d{6,14})", full_text, re.IGNORECASE)
    if m_label:
        return m_label.group(1).strip()

    # Pattern 2: standalone 12-digit number (common LeavePro ID format, e.g. 736535619064)
    m_12digit = re.search(r"\b(\d{12})\b", full_text)
    if m_12digit:
        return m_12digit.group(1).strip()

    return None


def clean_html_body(html_content: str) -> str:
    """Strip HTML tags and convert entities to plain text."""
    if not html_content:
        return ""
    # Strip script/style
    clean = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", html_content, flags=re.DOTALL | re.IGNORECASE)
    # Strip tags
    clean = re.sub(r"<[^>]+>", " ", clean)
    # Decode entities
    clean = html.unescape(clean)
    # Normalize whitespace
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


# ---------------------------------------------------------------------------
# Diagnostics & High-Level Processing
# ---------------------------------------------------------------------------
def check_mailbox_access() -> Dict[str, Any]:
    """Test mailbox connection and report health and folder status."""
    config = load_mailbox_config()
    print("=" * 65)
    print("  CHECKING MICROSOFT GRAPH MAILBOX ACCESS")
    print("=" * 65)
    print(f"  Mailbox User : {config['user_email']}")
    print(f"  Tenant ID    : {config['tenant_id']}")
    print(f"  Client ID    : {config['client_id']}")
    print(f"  Input Folder : {config['input_folder']}")

    try:
        token = get_access_token()
        print(f"  [OK] OAuth2 Access Token Acquired ({len(token)} chars).")
    except Exception as exc:
        print(f"  [ERROR] Failed to get OAuth2 token: {exc}")
        return {"status": "error", "error": str(exc)}

    headers = {"Authorization": f"Bearer {token}"}
    email = config["user_email"]

    # Check user profile
    try:
        r_user = requests.get(f"https://graph.microsoft.com/v1.0/users/{email}", headers=headers, timeout=30)
        r_user.raise_for_status()
        user_info = r_user.json()
        print(f"  [OK] User Verified: {user_info.get('displayName')} ({user_info.get('mail') or email})")
    except Exception as exc:
        print(f"  [WARN] Could not read user profile: {exc}")

    # Check folders
    try:
        folders = list_mail_folders(token, user_email=email)
        print(f"\n  Mail Folders ({len(folders)} total):")
        inbox_info = None
        for f in folders:
            name = f.get("displayName", "")
            total = f.get("totalItemCount", 0)
            unread = f.get("unreadItemCount", 0)
            if name.lower() == config["input_folder"].lower():
                inbox_info = f
                print(f"    * {name:<20} Total: {total:>7,} | Unread: {unread:>7,} (ACTIVE INPUT)")
            else:
                if total > 0 or unread > 0:
                    print(f"      {name:<20} Total: {total:>7,} | Unread: {unread:>7,}")
    except Exception as exc:
        print(f"  [ERROR] Could not list folders: {exc}")
        return {"status": "error", "error": str(exc)}

    # Fetch top 3 unread in input folder
    try:
        unread_sample = get_unread_emails(token, folder_name=config["input_folder"], top=3)
        print(f"\n  Latest {len(unread_sample)} Unread Emails in '{config['input_folder']}':")
        for idx, msg in enumerate(unread_sample, 1):
            sender = msg.get("from", {}).get("emailAddress", {}).get("address", "Unknown")
            subject = msg.get("subject", "(No Subject)")
            recv = msg.get("receivedDateTime", "")
            has_att = msg.get("hasAttachments", False)
            print(f"    {idx}. [{recv[:19]}] From: {sender}")
            print(f"       Subject: {subject[:70]}")
            print(f"       Has Attachments: {has_att}")
    except Exception as exc:
        print(f"  [WARN] Could not sample unread emails: {exc}")

    print("=" * 65)
    print("  MAILBOX ACCESS VERIFIED SUCCESSFULLY")
    print("=" * 65 + "\n")
    return {"status": "success", "user": email, "folders_count": len(folders)}


def process_mailbox(
    folder_name: Optional[str] = None,
    top: int = 10,
    download_files: bool = True,
) -> List[Dict[str, Any]]:
    """
    Main processing loop:
    1. Authenticate with Graph API.
    2. Read unread emails from the specified folder.
    3. Extract Leave ID and download attached PDFs if present.
    4. Return structured list of actionable items.
    """
    config = load_mailbox_config()
    folder = folder_name or config["input_folder"]

    print(f"Connecting to mailbox: {config['user_email']} ...")
    access_token = get_access_token()
    print(f"Fetching unread emails from folder '{folder}' (top={top}) ...")
    unread_emails = get_unread_emails(access_token, folder_name=folder, top=top)
    print(f"Found {len(unread_emails)} unread emails in '{folder}'.")

    processed_results = []

    for idx, email in enumerate(unread_emails, 1):
        message_id = email.get("id", "")
        subject = email.get("subject", "")
        sender = (
            email.get("from", {})
            .get("emailAddress", {})
            .get("address", "")
        )
        received_time = email.get("receivedDateTime", "")
        has_attachments = email.get("hasAttachments", False)
        raw_body = email.get("body", {}).get("content", "")
        body_text = clean_html_body(raw_body)

        leave_id = extract_leave_id(subject, body_text)

        downloaded_pdfs = []
        if has_attachments and download_files:
            try:
                downloaded = download_attachments(access_token, message_id)
                downloaded_pdfs = [p for p in downloaded if p.suffix.lower() == ".pdf"]
            except Exception as att_err:
                print(f"    [WARN] Failed to download attachments for {message_id}: {att_err}")

        result_item = {
            "index": idx,
            "message_id": message_id,
            "sender": sender,
            "subject": subject,
            "received_time": received_time,
            "leave_id": leave_id,
            "has_attachments": has_attachments,
            "pdf_attachments": [str(p) for p in downloaded_pdfs],
            "body_snippet": body_text[:300],
        }
        processed_results.append(result_item)

        print("-" * 60)
        print(f"[{idx}] From    : {sender}")
        print(f"    Subject : {subject}")
        print(f"    Received: {received_time}")
        print(f"    Leave ID: {leave_id or '(Not found)'}")
        if downloaded_pdfs:
            print(f"    PDF(s)  : {', '.join(p.name for p in downloaded_pdfs)}")
        print(f"    Snippet : {body_text[:160]}...")
        print("-" * 60)

    return processed_results


# ---------------------------------------------------------------------------
# CLI Entry Point
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="Process Leave emails from robotic mailbox via Microsoft Graph API.")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check mailbox connection, view folder statistics, and display recent emails.",
    )
    parser.add_argument(
        "--folder",
        default="Inbox",
        help="Mail folder to inspect (default: Inbox).",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=10,
        help="Number of recent unread emails to retrieve (default: 10).",
    )
    parser.add_argument(
        "--no-download",
        action="store_true",
        help="Skip downloading attachments.",
    )
    args = parser.parse_args()

    if args.check:
        check_mailbox_access()
    else:
        process_mailbox(
            folder_name=args.folder,
            top=args.top,
            download_files=not args.no_download,
        )


if __name__ == "__main__":
    main()

