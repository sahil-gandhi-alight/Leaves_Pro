<#
.SYNOPSIS
    Gets the Alight Bearer token and sets $env:ALIGHT_TOKEN for the current session.

.DESCRIPTION
    The LeavePro API (als-api-qc-lp.alight.com) uses Bearer token auth issued
    by Ping SSO (ssoauth.alight.com). This token is tied to your LeavePro
    browser session and needs to be refreshed whenever it expires (typically every
    8–12 hours).

    This script gives you two ways to get it:
      Method 1 (Manual — always works):
        Open LeavePro in Chrome/Edge, log in, open DevTools, copy the token.
      Method 2 (Stored in AWS SSM — one-time setup, then automatic):
        Store the token in SSM Parameter Store once; the main script fetches it
        automatically on every run.

.USAGE
    Run from the LeavesPro folder:
        .\get_token.ps1
    Then run the main pipeline — $env:ALIGHT_TOKEN will already be set.
#>

$LeavePro_SSO_URL = "https://ssoauth.alight.com/idp/startSSO.ping?PartnerSpId=https%3A%2F%2Fssoauth.alight.com%2FLeavepro&TargetResource=https://reedservices.leavepro.com/Account/SSO"
$SSM_TOKEN_PATH   = "/deploymentconfig/auto-idp-ysa-claims/s3/dv/alight_bearer_token"
$AWS_PROFILE      = "SG-alight-dv"

Write-Host ""
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  Alight Bearer Token Setup" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan

# ── Option A: Try AWS SSM first (if a stored token exists) ────────────────
Write-Host ""
Write-Host "[1/2] Checking AWS SSM for a cached token..." -ForegroundColor Yellow
try {
    $ssmToken = aws ssm get-parameter `
        --name $SSM_TOKEN_PATH `
        --with-decryption `
        --query "Parameter.Value" `
        --output text `
        --profile $AWS_PROFILE 2>$null
    if ($ssmToken -and $ssmToken -notmatch "^An error") {
        $env:ALIGHT_TOKEN = $ssmToken.Trim()
        Write-Host "  Token loaded from SSM ($($ssmToken.Length) chars)." -ForegroundColor Green
        Write-Host "  ALIGHT_TOKEN is now set for this session." -ForegroundColor Green
        Write-Host ""
        exit 0
    }
} catch {}
Write-Host "  No cached token in SSM (or SSM path not configured yet)." -ForegroundColor Gray

# ── Option B: Manual browser grab ─────────────────────────────────────────
Write-Host ""
Write-Host "[2/2] Manual method — follow these steps:" -ForegroundColor Yellow
Write-Host ""
Write-Host "  STEP 1: Log into LeavePro in Chrome or Edge"
Write-Host "          URL: $LeavePro_SSO_URL" -ForegroundColor DarkCyan
Write-Host ""
Write-Host "  Opening browser now..."
Start-Process $LeavePro_SSO_URL

Write-Host ""
Write-Host "  STEP 2: Once logged in, open DevTools:" -ForegroundColor White
Write-Host "          Press F12  (or Ctrl+Shift+I)"
Write-Host ""
Write-Host "  STEP 3: Go to the Network tab"
Write-Host "          > Click 'Fetch/XHR' filter"
Write-Host "          > Reload the LeavePro page (F5)"
Write-Host "          > Click any request going to: als-api-qc-lp.alight.com"
Write-Host "          > Open the 'Headers' section"
Write-Host "          > Find:  Authorization: Bearer <long-string>"
Write-Host "          > Right-click the value → Copy value"
Write-Host ""
Write-Host "  ALTERNATIVE (quicker): Open the browser Console tab and run:"  -ForegroundColor White
Write-Host "          copy(document.cookie)" -ForegroundColor DarkYellow
Write-Host "          — or —"
Write-Host "          copy(localStorage.getItem('access_token'))" -ForegroundColor DarkYellow
Write-Host ""
Write-Host "  STEP 4: Paste the token below (it starts with 'eyJ' or similar)" -ForegroundColor White
Write-Host ""

$token = Read-Host "  Paste Bearer token"
$token = $token.Trim()

if (-not $token) {
    Write-Host "  No token entered. Exiting." -ForegroundColor Red
    exit 1
}

# Strip "Bearer " prefix if the user accidentally copied the full header value
if ($token -match "^Bearer\s+(.+)$") {
    $token = $Matches[1].Trim()
}

$env:ALIGHT_TOKEN = $token
Write-Host ""
Write-Host "  ALIGHT_TOKEN set for this PowerShell session ($($token.Length) chars)." -ForegroundColor Green

# ── Optionally store in SSM for future sessions ───────────────────────────
Write-Host ""
$store = Read-Host "  Store token in AWS SSM for automatic reuse? (y/N)"
if ($store -eq "y" -or $store -eq "Y") {
    Write-Host "  Storing in SSM: $SSM_TOKEN_PATH ..." -ForegroundColor Yellow
    try {
        aws ssm put-parameter `
            --name $SSM_TOKEN_PATH `
            --value $token `
            --type SecureString `
            --overwrite `
            --profile $AWS_PROFILE | Out-Null
        Write-Host "  Stored. Next time you run this script the token will be fetched automatically." -ForegroundColor Green
    } catch {
        Write-Host "  SSM write failed: $_" -ForegroundColor Red
        Write-Host "  Token is still set for this session." -ForegroundColor Yellow
    }
}

Write-Host ""
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  Done. You can now run the pipeline:" -ForegroundColor Cyan
Write-Host ""
Write-Host "  python fill_clarification_letter.py ``" -ForegroundColor White
Write-Host "      --config `"tenant=XX,employerId=XX,employeeId=XX`" ``" -ForegroundColor White
Write-Host "      --pdf `"path\to\form.pdf`" ``" -ForegroundColor White
Write-Host "      --leave-config leave_request_config.json" -ForegroundColor White
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host ""
