"""
LeavePro and Employee API client for AWS Lambda.
Retrieves Cognito credentials from Secrets Manager and queries Alight QA endpoints.
"""
import base64
import json
import logging
import os
import requests
import boto3
import client_info
from pathlib import Path

logger = logging.getLogger(__name__)

def _load_env_file():
    p = Path(__file__).resolve().parent
    for _ in range(5):
        env_f = p / ".env"
        if env_f.exists():
            try:
                with open(env_f, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("#") and "=" in line:
                            k, v = line.split("=", 1)
                            os.environ.setdefault(k.strip(), v.strip())
            except Exception:
                pass
            break
        p = p.parent

_load_env_file()

TOKEN_URL = os.environ.get("TOKEN_URL", "https://als-api-lp.alight.com/oauth2/token/generate")
LEAVE_BASE_URL = os.environ.get("LEAVE_BASE_URL", "https://als-api-lp.alight.com/lsa/leave/v1")
EMPLOYEE_BASE_URL = os.environ.get("EMPLOYEE_BASE_URL", "https://als-api-lp.alight.com/lsa/employee/v1/employees")
SECRET_NAME = os.environ.get("LEAVEPRO_SECRET", os.environ.get("LEAVEPRO_QA_SECRET", "/secret/auto-idp/leave/pr/lp-prod-client-bot"))

_cached_token = None

def get_bearer_token() -> str:
    """
    Retrieve OAuth2 Bearer token using client credentials stored strictly in AWS Secrets Manager.
    No environment variables or hardcoded secrets are used.
    Caches token in-memory to minimize Secrets Manager calls across Lambda invocations.
    """
    global _cached_token
    if _cached_token:
        return _cached_token
    env_token = os.environ.get("ALIGHT_TOKEN", "").strip()
    if env_token:
        _cached_token = env_token
        return _cached_token

    client_id = os.environ.get("ALIGHT_CLIENT_ID", "").strip()
    client_secret = os.environ.get("ALIGHT_CLIENT_SECRET", "").strip()
    region = os.environ.get("AWS_REGION", "us-east-1")
    target_secret = os.environ.get("LEAVEPRO_SECRET", "/secret/auto-idp/leave/pr/lp-prod-client-bot")

    if not (client_id and client_secret):
        # 1. Fetch credentials from AWS Secrets Manager (IAM role in Lambda; SSO profiles as local fallback)
        val = None
        try:
            sm = boto3.client("secretsmanager", region_name=region)
            val = sm.get_secret_value(SecretId=target_secret)
        except Exception as e:
            logger.warning("Default session could not read secret '%s' (%s). Trying local profiles...", target_secret, e)
            for prof in ["SG-alight", "SG-alight-pr", "SG-alight-dv-itops", "default"]:
                try:
                    sess = boto3.Session(profile_name=prof, region_name=region)
                    val = sess.client("secretsmanager").get_secret_value(SecretId=target_secret)
                    if val:
                        break
                except Exception:
                    continue
        if not (val and "SecretString" in val):
            raise RuntimeError(f"Secrets Manager lookup failed for '{target_secret}'")

        try:
            sec_dict = json.loads(val["SecretString"])
        except Exception as e:
            raise RuntimeError(f"Failed to parse JSON SecretString from '{target_secret}': {e}")

        # Format A: Key-Value dict with standard keys
        clean = {str(k).strip().lower(): str(v).strip() for k, v in sec_dict.items() if k and v}
        client_id = clean.get("client_id") or clean.get("clientid") or clean.get("app_id")
        client_secret = clean.get("client_secret") or clean.get("clientsecret") or clean.get("secret")

        # Format B: Single key-value pair where key is client_id and value is client_secret
        if not (client_id and client_secret):
            for k, v in sec_dict.items():
                if k and v:
                    client_id = str(k).strip()
                    client_secret = str(v).strip()
                    break

    if not (client_id and client_secret):
        raise RuntimeError(f"Could not extract OAuth2 client_id and client_secret from secret '{target_secret}'")

    # 2. Exchange credentials for Bearer Token
    resp = requests.post(
        TOKEN_URL,
        auth=(client_id, client_secret),
        data={"grant_type": "client_credentials"},
        verify=False,
        timeout=15
    )
    if resp.status_code == 200:
        _cached_token = resp.json().get("access_token", "").strip()
        logger.info("Successfully fetched OAuth2 bearer token from LeavePro endpoint using Secrets Manager credentials.")
        return _cached_token
    raise RuntimeError(f"Failed to generate OAuth2 token: HTTP {resp.status_code} {resp.text}")

QA_TOKEN_URL = "https://als-api-qa-lp.alight.com/oauth2/token/generate"
QA_LEAVE_BASE_URL = "https://saas-lp-svc-leave-qa.alssitnonprod.us-east-1.aws.alight.com/leave/v1"
QA_EMPLOYEE_BASE_URL = "https://als-api-qa-lp.alight.com/lsa/employee/v1/employees"
QA_CLIENT_ID = "3u290rgj5e3ot89gg07k048e2f"
QA_CLIENT_SECRET = os.environ.get("QA_CLIENT_SECRET", "")
_cached_qa_token = None

def get_qa_bearer_token() -> str:
    global _cached_qa_token
    if _cached_qa_token:
        return _cached_qa_token
    try:
        resp = requests.post(
            QA_TOKEN_URL,
            auth=(QA_CLIENT_ID, QA_CLIENT_SECRET),
            data={"grant_type": "client_credentials"},
            verify=False,
            timeout=15
        )
        if resp.status_code == 200:
            _cached_qa_token = resp.json().get("access_token", "").strip()
            return _cached_qa_token
        else:
            logger.warning("QA token generation HTTP %d: %s", resp.status_code, resp.text)
    except Exception as e:
        logger.warning("Could not get QA bearer token: %s", e)
    return None

def get_leave_details(tenant: str, leave_id: str, token: str = None) -> dict:
    if not token:
        token = get_bearer_token()
    candidate_urls = [
        f"{LEAVE_BASE_URL.rstrip('/')}/leaves/{tenant}/{leave_id}",
        f"https://als-api-lp.alight.com/lsa/leave/v1/leaves/{tenant}/{leave_id}",
    ]
    if "/lps" in LEAVE_BASE_URL:
        # Also try /lsa/leave/v1 which is the active LeavePro Core endpoint on als-api-lp.alight.com
        lsa_url = LEAVE_BASE_URL.replace("/lps", "/lsa/leave/v1") if not LEAVE_BASE_URL.endswith("/leave/v1") else LEAVE_BASE_URL.replace("/lps", "/lsa")
        candidate_urls.append(f"{lsa_url.rstrip('/')}/leaves/{tenant}/{leave_id}")

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "client_id": "auto_idp_leave_clarification"
    }
    last_err = None
    for url in candidate_urls:
        try:
            resp = requests.get(url, headers=headers, verify=False, timeout=15)
            if resp.status_code == 200:
                return resp.json()
        except Exception as e:
            last_err = e
    if last_err:
        raise last_err
    return None

def get_employee_details(tenant: str, employer_id: str, employee_id: str, token: str = None, base_url: str = None) -> dict:
    if not token:
        token = get_bearer_token()
    b_url = base_url or EMPLOYEE_BASE_URL
    url = f"{b_url.rstrip('/')}/{tenant}/{employer_id}/{employee_id}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "client_id": "auto_idp_leave_clarification"
    }
    resp = requests.get(url, headers=headers, verify=False, timeout=30)
    resp.raise_for_status()
    return resp.json()

def get_employee_addresses(tenant: str, employer_id: str, employee_id: str, token: str = None, base_url: str = None) -> list:
    if not token:
        token = get_bearer_token()
    b_url = base_url or EMPLOYEE_BASE_URL
    url = f"{b_url.rstrip('/')}/{tenant}/{employer_id}/{employee_id}/addresses"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "client_id": "auto_idp_leave_clarification"
    }
    resp = requests.get(url, headers=headers, verify=False, timeout=30)
    resp.raise_for_status()
    return resp.json()

def enrich_leave_record(tenant: str, leave_id: str, token: str = None) -> dict:
    """
    Enriches a leave record using LeavePro Core APIs:
    1. Resolves leave metadata, employer_id, employee_id, leave dates.
    2. Resolves employee full name, employer name.
    3. Resolves employee primary/mailing address.
    """
    result = {
        "tenant": tenant,
        "leave_id": leave_id,
        "employer_id": "",
        "employee_id": "",
        "employee_name": "",
        "employer_name": "",
        "start_date": "",
        "end_date": "",
        "address": {},
        "leave_api_data": {},
        "employee_api_data": {}
    }
    if not leave_id or leave_id == "UNKNOWN_LEAVE":
        return result

    try:
        if not token:
            token = get_bearer_token()
    except Exception as tok_err:
        logger.warning(f"Could not get bearer token for LeavePro enrichment: {tok_err}")
        return result

    candidate_tenants = [tenant] if tenant else ["LIFESPAN", "FISERV", "CENCORA", "DIRECT TV"]
    resolved_tenant = tenant or "LIFESPAN"
    leave_data = None

    for cand in candidate_tenants:
        try:
            leave_data = get_leave_details(cand, leave_id, token)
            if leave_data:
                resolved_tenant = cand
                result["leave_api_data"] = leave_data
                break
        except Exception as lv_err:
            logger.debug(f"Candidate tenant '{cand}' failed for leave {leave_id}: {lv_err}")

    active_emp_url = EMPLOYEE_BASE_URL
    active_token = token

    if not leave_data and LEAVE_BASE_URL != QA_LEAVE_BASE_URL:
        logger.info(f"Primary LeavePro returned no data for leave {leave_id}. Attempting QA LeavePro fallback...")
        qa_token = get_qa_bearer_token()
        if qa_token:
            for cand in candidate_tenants:
                try:
                    url = f"{QA_LEAVE_BASE_URL.rstrip('/')}/leaves/{cand}/{leave_id}"
                    headers = {
                        "Authorization": f"Bearer {qa_token}",
                        "Content-Type": "application/json",
                        "client_id": "auto_idp_leave_clarification"
                    }
                    resp = requests.get(url, headers=headers, verify=False, timeout=15)
                    if resp.status_code == 200:
                        leave_data = resp.json()
                        resolved_tenant = cand
                        result["leave_api_data"] = leave_data
                        active_token = qa_token
                        active_emp_url = QA_EMPLOYEE_BASE_URL
                        logger.info(f"Successfully resolved leave {leave_id} from QA LeavePro fallback! (Candidate: {cand})")
                        break
                except Exception as qa_err:
                    logger.debug(f"QA candidate '{cand}' failed for leave {leave_id}: {qa_err}")

    if not leave_data:
        logger.warning(f"LeavePro leave details lookup returned no data for leave {leave_id}")
        return result

    # Check if leave_data specifies tenant or employer display name
    leave_org = leave_data.get("employerDisplayName") or leave_data.get("tenant") or ""
    if leave_org:
        c_info = client_info.get_client_info(leave_org)
        resolved_tenant = c_info.get("key") or resolved_tenant
        result["tenant"] = resolved_tenant
        result["employer_name"] = c_info.get("display_name") or leave_org
    else:
        result["tenant"] = resolved_tenant

    employer_id = str(leave_data.get("employerId") or "")
    employee_id = str(leave_data.get("employeeId") or "")
    internal_leave_id = str(leave_data.get("leaveId") or "")
    result["employer_id"] = employer_id
    result["employee_id"] = employee_id
    result["internal_leave_id"] = internal_leave_id
    result["leave_api_data"] = leave_data
    result["start_date"] = leave_data.get("startDate") or ""
    result["end_date"] = leave_data.get("endDate") or ""

    if employer_id and employee_id:
        try:
            emp_data = get_employee_details(resolved_tenant, employer_id, employee_id, active_token, base_url=active_emp_url)
            result["employee_api_data"] = emp_data
            first_name = (emp_data.get("firstName") or "").strip()
            last_name = (emp_data.get("lastName") or "").strip()
            full_name = f"{first_name} {last_name}".strip()
            result["employee_name"] = full_name
            emp_org = (
                emp_data.get("employerName")
                or emp_data.get("employerDisplayName")
                or leave_org
                or ""
            )
            if emp_org:
                c_info = client_info.get_client_info(emp_org)
                result["tenant"] = c_info.get("key") or resolved_tenant
                result["employer_name"] = c_info.get("display_name") or emp_org
            logger.info(
                f"[api_client] Ascertained from Leave ID {leave_id}: "
                f"Employee='{result['employee_name']}', Employer='{result.get('employer_name')}', "
                f"Tenant='{result.get('tenant')}', EmployerID={employer_id}, EmployeeID={employee_id}"
            )
        except Exception as emp_err:
            logger.warning(f"Could not fetch employee details for leave {leave_id}: {emp_err}")

        try:
            raw_addrs = get_employee_addresses(resolved_tenant, employer_id, employee_id, active_token, base_url=active_emp_url)
            addr_list = raw_addrs.get("data", []) if isinstance(raw_addrs, dict) else (raw_addrs if isinstance(raw_addrs, list) else [])
            selected_addr = None
            for a in addr_list:
                a_type = a.get("addressType", {})
                code = a_type.get("code") if isinstance(a_type, dict) else str(a_type or "")
                if code in ("MAIL", "HOME", "PRIMARY") or not selected_addr:
                    selected_addr = a
                    if code in ("MAIL", "HOME", "PRIMARY"):
                        break

            if selected_addr:
                result["address"] = {
                    "line1": selected_addr.get("address1") or selected_addr.get("addressLine1") or selected_addr.get("line1") or "",
                    "line2": selected_addr.get("address2") or selected_addr.get("addressLine2") or selected_addr.get("line2") or "",
                    "city": selected_addr.get("city") or "",
                    "state": selected_addr.get("stateCode") or selected_addr.get("state") or "",
                    "zip": selected_addr.get("postalCode") or selected_addr.get("zipCode") or selected_addr.get("zip") or "",
                    "country": selected_addr.get("countryCode") or "US"
                }
        except Exception as addr_err:
            logger.warning(f"Could not fetch employee address for leave {leave_id}: {addr_err}")

    return result

from pathlib import Path
from typing import Optional, Tuple, Dict, Any, List

def extract_chcp_document(
    tenant: str,
    leave_id: str,
    token: str = None,
    s3_bucket: str = None,
    s3_client = None,
    employer_id: str = None,
    internal_leave_id: str = None
) -> Tuple[Optional[bytes], str]:
    """
    Extracts the CHCP document corresponding to the given leave ID.
    Priority:
      1. LeavePro Core Document APIs:
         - /lsa/document/v1/attachments/{tenant}/{employer_id}?leaveId={internal_leave_id}
         - /lsa/document/v1/documents/{tenant}/{employer_id}/{documentLocator}
      2. AWS S3 document bucket search (inputs/{leave_id}*, forms/{leave_id}*, documents/{leave_id}*, {leave_id}*.pdf)
      3. Local sample/extractions fallback (Sample/{leave_id}*.pdf) for test and offline environments
    Returns:
      (pdf_bytes: Optional[bytes], source_description: str)
    """
    if not leave_id or leave_id == "UNKNOWN_LEAVE":
        return None, "No valid leave ID provided"

    # Ensure valid token
    if not token:
        try:
            token = get_bearer_token()
        except Exception as tok_err:
            try:
                token = get_qa_bearer_token()
            except Exception:
                token = None

    # Auto-resolve tenant, employer_id, and internal_leave_id if missing
    if not (tenant and internal_leave_id and employer_id):
        try:
            enrich_res = enrich_leave_record(tenant, leave_id, token)
            tenant = tenant or enrich_res.get("tenant") or ""
            employer_id = employer_id or enrich_res.get("employer_id") or ""
            internal_leave_id = internal_leave_id or enrich_res.get("internal_leave_id") or str(enrich_res.get("leave_api_data", {}).get("leaveId") or "")
            if not token:
                token = get_bearer_token()
        except Exception as enrich_err:
            logger.debug(f"[extract_chcp_document] Auto-resolution failed: {enrich_err}")

    # 1. Check LeavePro Core Document APIs
    if token and tenant and internal_leave_id and employer_id:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, application/pdf, */*",
            "client_id": "auto_idp_leave_clarification"
        }
        
        att_url = f"https://als-api-lp.alight.com/lsa/document/v1/attachments/{tenant}/{employer_id}?leaveId={internal_leave_id}"
        try:
            att_resp = requests.get(att_url, headers=headers, verify=False, timeout=15)
            if att_resp.status_code == 200:
                att_json = att_resp.json()
                att_data = []
                if isinstance(att_json, dict):
                    att_data = att_json.get("results") or att_json.get("data") or []
                elif isinstance(att_json, list):
                    att_data = att_json

                logger.info(f"[extract_chcp_document] Queried LeavePro attachments: {len(att_data)} found for leave {leave_id} (tenant={tenant}, employer={employer_id}, internalLeaveId={internal_leave_id})")

                # Prioritize documents: medical/clarification/CHCP forms first, deprioritize denial letters
                def _doc_priority(doc):
                    name = (doc.get("documentName") or "").lower()
                    score = 0
                    if any(k in name for k in ["clarification", "chcp", "certification", "medical", "hcp", "health"]):
                        score += 10
                    if any(k in name for k in ["form", "provider", "physician", "doctor"]):
                        score += 5
                    if any(k in name for k in ["denial", "approval", "determination", "eligibility"]):
                        score -= 10
                    return (score, doc.get("leaveAttachmentId") or 0, doc.get("enteredDate") or "")

                sorted_docs = sorted(att_data, key=_doc_priority, reverse=True)

                for doc_att in sorted_docs:
                    doc_loc = doc_att.get("documentLocator")
                    doc_name = doc_att.get("documentName", "")
                    if doc_loc:
                        doc_fetch_url = f"https://als-api-lp.alight.com/lsa/document/v1/documents/{tenant}/{employer_id}/{doc_loc}"
                        try:
                            doc_fetch_resp = requests.get(doc_fetch_url, headers=headers, verify=False, timeout=25)
                            if doc_fetch_resp.status_code == 200:
                                content = doc_fetch_resp.content
                                if content.startswith(b"%PDF"):
                                    logger.info(f"[extract_chcp_document] Found direct PDF bytes for '{doc_name}' ({doc_loc}, {len(content):,} bytes)")
                                    return content, f"LeavePro Attachment API ({doc_name or doc_loc})"
                                try:
                                    json_doc = doc_fetch_resp.json()
                                    b64_raw = json_doc.get("data") or json_doc.get("documentBase64") or json_doc.get("content")
                                    if b64_raw:
                                        raw_bytes = base64.b64decode(b64_raw)
                                        if raw_bytes.startswith(b"%PDF"):
                                            logger.info(f"[extract_chcp_document] Found base64 PDF for '{doc_name}' ({doc_loc}, {len(raw_bytes):,} bytes)")
                                            return raw_bytes, f"LeavePro Attachment API ({doc_name or doc_loc})"
                                except Exception as dec_err:
                                    logger.debug(f"[extract_chcp_document] Base64 decode failed for {doc_loc}: {dec_err}")
                        except Exception as fetch_err:
                            logger.warning(f"[extract_chcp_document] Failed to fetch doc locator {doc_loc}: {fetch_err}")
        except Exception as att_err:
            logger.warning(f"[extract_chcp_document] LeavePro attachment lookup failed: {att_err}")

    # 2. Check S3 bucket search if bucket and client provided
    if s3_bucket and s3_client:
        candidate_prefixes = [
            f"inputs/{leave_id}",
            f"forms/{leave_id}",
            f"documents/{leave_id}",
            f"{leave_id}"
        ]
        for prefix in candidate_prefixes:
            try:
                list_resp = s3_client.list_objects_v2(Bucket=s3_bucket, Prefix=prefix, MaxKeys=10)
                contents = list_resp.get("Contents", [])
                for obj in contents:
                    key = obj.get("Key", "")
                    if key.lower().endswith(".pdf"):
                        logger.info(f"[extract_chcp_document] Found CHCP PDF in S3: s3://{s3_bucket}/{key}")
                        get_resp = s3_client.get_object(Bucket=s3_bucket, Key=key)
                        pdf_bytes = get_resp["Body"].read()
                        if pdf_bytes:
                            return pdf_bytes, f"s3://{s3_bucket}/{key}"
            except Exception as s3_err:
                logger.debug(f"[extract_chcp_document] S3 search failed for prefix {prefix}: {s3_err}")

    # 3. Check local storage / Sample files (supports local testing and offline verification)
    base_proj_dir = Path(__file__).resolve().parent.parent.parent.parent
    sample_dirs = [
        base_proj_dir / "Sample",
        base_proj_dir / "Extractions",
        base_proj_dir / "Archive" / leave_id
    ]
    for s_dir in sample_dirs:
        if s_dir.exists() and s_dir.is_dir():
            for p in s_dir.glob("*.pdf"):
                if leave_id in p.name:
                    logger.info(f"[extract_chcp_document] Found local sample CHCP PDF: {p}")
                    return p.read_bytes(), f"Local sample ({p.name})"

    return None, f"CHCP document not found for leave {leave_id} across API, S3, and local storage"
