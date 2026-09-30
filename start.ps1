<#
.SYNOPSIS
    One-click launcher: installs deps, authenticates AWS, fetches token, starts UI.

.DESCRIPTION
    Run this once.  It will:
      1.  Verify Python is installed
      2.  Install all required pip packages (if missing)
      3.  Authenticate your AWS SSO session  (SG-QC -> SG-alight-dv profile)
      4.  Fetch/cache the Alight Bearer token  (SSM -> env var)
      5.  Start the Flask web UI  on http://127.0.0.1:5000
      6.  Open the browser automatically

    After that, just fill out the form and click "Generate & Send".

.USAGE
    # Normal launch (full setup + UI):
    .\start.ps1

    # Skip AWS/token steps (e.g. using Dry Run in the UI):
    .\start.ps1 -SkipAuth

    # Force pip reinstall of all packages:
    .\start.ps1 -ReinstallDeps
#>

param(
    [switch]$SkipAuth,
    [switch]$ReinstallDeps
)

$ErrorActionPreference = "Stop"

# -- Paths ------------------------------------------------------------------
$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$CodeDir    = Join-Path $ProjectDir "Code"
$AppScript  = Join-Path $CodeDir "app.py"

$SSM_TOKEN_PATH = "/deploymentconfig/auto-idp-ysa-claims/s3/dv/alight_bearer_token"
$AWS_PROFILE    = "SG-alight-dv"
$SSO_SESSION    = "SG-QC"
$LeavePro_URL   = "https://ssoauth.alight.com/idp/startSSO.ping?PartnerSpId=https%3A%2F%2Fssoauth.alight.com%2FLeavepro&TargetResource=https://reedservices.leavepro.com/Account/SSO"

$separator = "=" * 60

function Write-Step($num, $text) {
    Write-Host ""
    Write-Host "[$num] $text" -ForegroundColor Yellow
}

function Write-OK($text)   { Write-Host "    [OK] $text" -ForegroundColor Green }
function Write-Warn($text) { Write-Host "    [WARN] $text" -ForegroundColor DarkYellow }
function Write-Err($text)  { Write-Host "    [ERROR] $text" -ForegroundColor Red }

# ==========================================================================
#  BANNER
# ==========================================================================
Clear-Host
Write-Host ""
Write-Host $separator -ForegroundColor Cyan
Write-Host "  LeavesPro - Clarification Letter  (One-Click Setup)" -ForegroundColor Cyan
Write-Host $separator -ForegroundColor Cyan

# ==========================================================================
#  STEP 1 - Python
# ==========================================================================
Write-Step 1 "Verifying Python..."
try {
    $pyVersion = python --version 2>&1
    Write-OK $pyVersion
} catch {
    Write-Err "Python not found. Install Python 3.12+ and make sure it's on PATH."
    exit 1
}

# ==========================================================================
#  STEP 2 - pip dependencies
# ==========================================================================
Write-Step 2 "Checking Python packages..."

$RequiredPackages = @(
    @{ Module = "flask";                          Pip = "flask" },
    @{ Module = "boto3";                          Pip = "boto3" },
    @{ Module = "requests";                       Pip = "requests" },
    @{ Module = "yaml";                           Pip = "pyyaml" },
    @{ Module = "docx";                           Pip = "python-docx" },
    @{ Module = "azure.ai.documentintelligence";  Pip = "azure-ai-documentintelligence" },
    @{ Module = "azure.core";                     Pip = "azure-core" }
)

$toInstall = @()

foreach ($pkg in $RequiredPackages) {
    if ($ReinstallDeps) {
        $toInstall += $pkg.Pip
        continue
    }
    $check = python -c "import $($pkg.Module)" 2>&1
    if ($LASTEXITCODE -ne 0) {
        $toInstall += $pkg.Pip
    }
}

if ($toInstall.Count -gt 0) {
    $pipList = $toInstall -join " "
    Write-Host "    Installing: $pipList" -ForegroundColor Gray
    python -m pip install --quiet --disable-pip-version-check $toInstall
    if ($LASTEXITCODE -ne 0) {
        Write-Err "pip install failed. Check output above."
        exit 1
    }
    Write-OK "All packages installed."
} else {
    Write-OK "All packages already present."
}

# ==========================================================================
#  STEP 3 - AWS SSO
# ==========================================================================
if (-not $SkipAuth) {
    Write-Step 3 "Checking AWS SSO session ($AWS_PROFILE)..."

    # Verify AWS CLI exists
    $awsCmd = Get-Command aws -ErrorAction SilentlyContinue
    if (-not $awsCmd) {
        Write-Err "AWS CLI not found. Install AWS CLI v2 and add to PATH."
        Write-Warn "You can still use the UI in Dry Run mode. Re-run with:  .\start.ps1 -SkipAuth"
        exit 1
    }

    $ssoOK = $false
    try {
        $identity = aws sts get-caller-identity --profile $AWS_PROFILE 2>&1
        if ($LASTEXITCODE -eq 0) {
            $ssoOK = $true
            Write-OK "SSO session active."
        }
    } catch {}

    if (-not $ssoOK) {
        Write-Host "    SSO session expired or not found. Logging in..." -ForegroundColor Gray
        aws sso login --sso-session $SSO_SESSION
        if ($LASTEXITCODE -ne 0) {
            Write-Err "AWS SSO login failed."
            Write-Warn "You can still use Dry Run. Re-run with:  .\start.ps1 -SkipAuth"
            exit 1
        }
        Write-OK "AWS SSO login successful."
    }

    # ======================================================================
    #  STEP 4 - Alight Bearer Token
    # ======================================================================
    Write-Step 4 "Fetching Alight Bearer token..."

    $tokenReady = $false

    # 4a. Already set in this session?
    if ($env:ALIGHT_TOKEN) {
        Write-OK "ALIGHT_TOKEN already set ($($env:ALIGHT_TOKEN.Length) chars)."
        $tokenReady = $true
    }

    # 4b. Try automated OAuth2 generation via Secrets Manager
    if (-not $tokenReady) {
        Write-Host "    Attempting automated OAuth2 token generation via Secrets Manager..." -ForegroundColor Gray
        try {
            $autoToken = python -c "from Code.fill_clarification_letter import fetch_alight_token; t = fetch_alight_token('qa'); print(t)" 2>$null
            if ($autoToken) {
                $trimmedTok = ($autoToken -split "`r?`n" | Select-Object -Last 1).Trim()
                if ($trimmedTok.Length -gt 50 -and $trimmedTok.StartsWith("eyJ")) {
                    $env:ALIGHT_TOKEN = $trimmedTok
                    Write-OK "Token generated automatically via OAuth2 ($($trimmedTok.Length) chars)."
                    $tokenReady = $true
                }
            }
        } catch {}
    }

    # 4c. Try SSM
    if (-not $tokenReady) {
        Write-Host "    Trying AWS SSM..." -ForegroundColor Gray
        try {
            $ssmToken = aws ssm get-parameter `
                --name $SSM_TOKEN_PATH `
                --with-decryption `
                --query "Parameter.Value" `
                --output text `
                --profile $AWS_PROFILE 2>$null

            if ($LASTEXITCODE -eq 0 -and $ssmToken -and $ssmToken.Trim().Length -gt 10) {
                $env:ALIGHT_TOKEN = $ssmToken.Trim()
                Write-OK "Token loaded from SSM ($($env:ALIGHT_TOKEN.Length) chars)."
                $tokenReady = $true
            }
        } catch {}
    }

    # 4d. Manual browser grab
    if (-not $tokenReady) {
        Write-Warn "No cached token found. You need to grab it from your browser."
        Write-Host ""
        Write-Host "    Opening LeavePro in your browser..." -ForegroundColor Cyan
        Start-Process $LeavePro_URL
        Write-Host ""
        Write-Host "    Once logged in:" -ForegroundColor White
        Write-Host "      1. Press F12 to open DevTools"
        Write-Host "      2. Go to Network tab > click any API request to als-api-qc-lp.alight.com"
        Write-Host "      3. Copy the Authorization header value (starts with 'eyJ')"
        Write-Host ""
        Write-Host "    OR in the Console tab, run:" -ForegroundColor White
        Write-Host "      copy(localStorage.getItem('access_token'))" -ForegroundColor DarkYellow
        Write-Host ""

        $token = Read-Host "    Paste Bearer token"
        $token = $token.Trim()

        if (-not $token) {
            Write-Warn "No token entered. The UI will start but live API calls will fail."
            Write-Warn "You can use Dry Run mode, or set `$env:ALIGHT_TOKEN manually later."
        } else {
            # Strip "Bearer " prefix if accidentally included
            if ($token -match "^Bearer\s+(.+)$") {
                $token = $Matches[1].Trim()
            }
            $env:ALIGHT_TOKEN = $token
            Write-OK "ALIGHT_TOKEN set ($($token.Length) chars)."

            # Offer to cache in SSM
            $store = Read-Host "    Save to SSM for automatic reuse next time? (y/N)"
            if ($store -eq "y" -or $store -eq "Y") {
                try {
                    aws ssm put-parameter `
                        --name $SSM_TOKEN_PATH `
                        --value $token `
                        --type SecureString `
                        --overwrite `
                        --profile $AWS_PROFILE | Out-Null
                    Write-OK "Token saved to SSM."
                } catch {
                    Write-Warn "SSM write failed: $_  (token is still set for this session)"
                }
            }
        }
    }
} else {
    Write-Step 3 "Skipping AWS/token setup (-SkipAuth)."
    Write-Warn "Live API calls won't work. Use Dry Run in the UI."
}

# ==========================================================================
#  STEP 5 - Pre-flight checks
# ==========================================================================
Write-Step 5 "Pre-flight checks..."

# Check template exists
$templatePath = Join-Path $CodeDir "Clarification Letter Template.docx"
if (Test-Path $templatePath) {
    Write-OK "Clarification Letter template found."
} else {
    Write-Warn "Template not found at: $templatePath"
    Write-Warn "The letter generation will fail unless the template is in place."
}

# Check app.py exists
if (Test-Path $AppScript) {
    Write-OK "Flask app found."
} else {
    Write-Err "app.py not found at: $AppScript"
    exit 1
}

# ==========================================================================
#  STEP 6 - Launch Flask UI + open browser
# ==========================================================================
Write-Step 6 "Starting LeavesPro UI..."

$url = "http://127.0.0.1:5000"
Write-Host ""
Write-Host $separator -ForegroundColor Cyan
Write-Host "  All set! Starting web UI at:" -ForegroundColor Cyan
Write-Host "  $url" -ForegroundColor White
Write-Host ""
Write-Host "  Fill the form, click Submit - done." -ForegroundColor Cyan
Write-Host "  Press Ctrl+C to stop the server." -ForegroundColor Gray
Write-Host $separator -ForegroundColor Cyan
Write-Host ""

# Open browser after a short delay (give Flask time to bind)
$browserJob = Start-Job -ScriptBlock {
    Start-Sleep -Seconds 2
    Start-Process $using:url
}

# Run Flask (blocking - Ctrl+C stops it)
try {
    Set-Location $CodeDir
    python app.py
} finally {
    # Clean up the browser-opener job
    $browserJob | Stop-Job -PassThru | Remove-Job -Force -ErrorAction SilentlyContinue
    Write-Host ""
    Write-Host "Server stopped." -ForegroundColor Gray
}
