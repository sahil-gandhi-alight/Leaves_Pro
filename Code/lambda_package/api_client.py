"""
LeavePro and Employee API client for AWS Lambda.
Retrieves Cognito credentials from Secrets Manager and queries Alight QA endpoints.
"""
import json
import logging
import os
import requests
import boto3
import client_info

logger = logging.getLogger(__name__)

TOKEN_URL = os.environ.get("TOKEN_URL", "https://als-api-qa-lp.alight.com/oauth2/token/generate")
LEAVE_BASE_URL = os.environ.get("LEAVE_BASE_URL", "https://saas-lp-svc-leave-qa.alssitnonprod.us-east-1.aws.alight.com/leave/v1")
EMPLOYEE_BASE_URL = os.environ.get("EMPLOYEE_BASE_URL", "https://als-api-qa-lp.alight.com/lsa/employee/v1/employees")
SECRET_NAME = os.environ.get("LEAVEPRO_SECRET", os.environ.get("LEAVEPRO_QA_SECRET", "/secret/auto-idp/leavepro/qa/lp-user-pool-qa"))

_cached_token = None

def get_bearer_token() -> str:
    global _cached_token
    if _cached_token:
        return _cached_token
    env_token = os.environ.get("ALIGHT_TOKEN", "").strip()
    if env_token:
        _cached_token = env_token
        return _cached_token

    client_id = os.environ.get("ALIGHT_CLIENT_ID", "").strip()
    client_secret = os.environ.get("ALIGHT_CLIENT_SECRET", "").strip()

    if not (client_id and client_secret):
        region = os.environ.get("AWS_REGION", "us-east-1")
        val = None
        try:
            sm = boto3.client("secretsmanager", region_name=region)
            val = sm.get_secret_value(SecretId=SECRET_NAME)
        except Exception:
            for prof in ["SG-alight", "SG-alight-pr", "SG-alight-dv-itops", "default"]:
                try:
                    sess = boto3.Session(profile_name=prof, region_name=region)
                    sm = sess.client("secretsmanager")
                    val = sm.get_secret_value(SecretId=SECRET_NAME)
                    if val:
                        break
                except Exception:
                    continue

        if val and "SecretString" in val:
            sec_dict = json.loads(val["SecretString"])
            for k, v in sec_dict.items():
                if k and v:
                    client_id = k.strip()
                    client_secret = str(v).strip()
                    break

    if client_id and client_secret:
        resp = requests.post(
            TOKEN_URL,
            auth=(client_id, client_secret),
            data={"grant_type": "client_credentials"},
            verify=False,
            timeout=15
        )
        if resp.status_code == 200:
            tok_data = resp.json()
            _cached_token = tok_data.get("access_token", "").strip()
            return _cached_token
        else:
            raise RuntimeError(f"Failed to generate OAuth2 token: HTTP {resp.status_code} {resp.text}")

    raise RuntimeError("Could not obtain OAuth2 client credentials from Secrets Manager")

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
    candidate_urls = [f"{LEAVE_BASE_URL.rstrip('/')}/leaves/{tenant}/{leave_id}"]
    if "/lps" in LEAVE_BASE_URL:
        # Also try /lsa/leave/v1 which is the active LeavePro Core endpoint on als-api-lp.alight.com
        lsa_url = LEAVE_BASE_URL.replace("/lps", "/lsa/leave/v1") if not LEAVE_BASE_URL.endswith("/leave/v1") else LEAVE_BASE_URL.replace("/lps", "/lsa")
        candidate_urls.append(f"{lsa_url.rstrip('/')}/leaves/{tenant}/{leave_id}")
        candidate_urls.append(f"https://als-api-lp.alight.com/lsa/leave/v1/leaves/{tenant}/{leave_id}")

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
    result["employer_id"] = employer_id
    result["employee_id"] = employee_id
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