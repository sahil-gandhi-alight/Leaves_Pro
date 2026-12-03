"""
Azure Document Intelligence OCR client for AWS Lambda.
Runs pure REST API calls to process PDFs with prebuilt-layout.
"""
import json
import logging
import os
import time
import urllib.error
import urllib.request
import boto3

logger = logging.getLogger(__name__)

AZURE_DI_ENDPOINT = os.environ.get("AZURE_DI_ENDPOINT", "https://testdevnprclaims.cognitiveservices.azure.com/")
SSM_KEY_PATH = os.environ.get("AZURE_DI_SSM_KEY", "/deploymentconfig/auto-idp-ysa-claims/s3/dv/di_key")

_cached_key = None

def get_azure_di_key() -> str:
    global _cached_key
    if _cached_key:
        return _cached_key
    env_key = os.environ.get("AZURE_DI_KEY", "").strip()
    if env_key:
        _cached_key = env_key
        return _cached_key
    region = os.environ.get("AWS_REGION", "us-east-1")
    try:
        ssm = boto3.client("ssm", region_name=region)
        resp = ssm.get_parameter(Name=SSM_KEY_PATH, WithDecryption=True)
        _cached_key = resp["Parameter"]["Value"].strip()
        return _cached_key
    except Exception:
        for prof in ["SG-alight-dv", "SG-alight-dv-itops", "SG-alight-pr", "SG-alight", "default"]:
            try:
                sess = boto3.Session(profile_name=prof, region_name=region)
                ssm = sess.client("ssm")
                resp = ssm.get_parameter(Name=SSM_KEY_PATH, WithDecryption=True)
                _cached_key = resp["Parameter"]["Value"].strip()
                return _cached_key
            except Exception:
                continue
    raise RuntimeError(f"Could not retrieve Azure DI key from SSM path {SSM_KEY_PATH}")

def extract_text_from_pdf_bytes(pdf_bytes: bytes, max_wait_seconds: int = 90) -> str:
    key = get_azure_di_key()
    endpoint = AZURE_DI_ENDPOINT.rstrip("/")
    analyze_url = f"{endpoint}/documentintelligence/documentModels/prebuilt-layout:analyze?api-version=2024-11-30"
    headers = {
        "Ocp-Apim-Subscription-Key": key,
        "Content-Type": "application/pdf"
    }
    logger.info(f"Submitting {len(pdf_bytes):,} bytes to Azure Document Intelligence...")
    req = urllib.request.Request(analyze_url, data=pdf_bytes, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            op_location = resp.headers.get("Operation-Location")
    except urllib.error.HTTPError as err:
        err_msg = err.read().decode("utf-8", errors="ignore")
        logger.error(f"Azure DI submit failed HTTP {err.code}: {err_msg}")
        raise RuntimeError(f"Azure DI submit failed HTTP {err.code}: {err_msg}")

    if not op_location:
        raise RuntimeError("Azure DI response missing Operation-Location header")

    poll_headers = {"Ocp-Apim-Subscription-Key": key}
    start = time.time()
    while (time.time() - start) < max_wait_seconds:
        time.sleep(2)
        poll_req = urllib.request.Request(op_location, headers=poll_headers, method="GET")
        with urllib.request.urlopen(poll_req) as resp:
            result = json.loads(resp.read().decode("utf-8"))
        status = result.get("status")
        if status == "succeeded":
            ar = result.get("analyzeResult", {})
            content = ar.get("content", "")
            if content:
                logger.info(f"Azure DI extracted {len(content):,} chars")
                return content
            paragraphs = ar.get("paragraphs", [])
            if paragraphs:
                return "\n\n".join(p.get("content", "") for p in paragraphs if p.get("content"))
            pages = ar.get("pages", [])
            page_blocks = []
            for i, p in enumerate(pages, 1):
                page_blocks.append(f"--- Page {i} ---\n" + "\n".join(ln.get("content", "") for ln in p.get("lines", []) if ln.get("content")))
            return "\n\n".join(page_blocks)
        elif status == "failed":
            raise RuntimeError(f"Azure DI failed: {result.get('error')}")

    raise TimeoutError(f"Azure DI timed out after {max_wait_seconds}s")