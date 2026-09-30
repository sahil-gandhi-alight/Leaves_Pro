<#
.SYNOPSIS
    One-click pipeline: API call → OCR extraction → template filling → email.

.DESCRIPTION
    Runs the full Clarification Letter pipeline end-to-end:
      1. Ensures AWS SSO session is active
      2. Fetches employee data from Alight APIs (or uses --dry-run sample data)
      3. OCRs the scanned Health Care Provider Statement PDF
      4. Fills the Clarification Letter template
      5. Runs clarification assessment via Bedrock LLM
      6. Prunes the table to only triggered rules
      7. Saves the DOCX and emails it

.USAGE
    # Full run (live API + PDF extraction):
    .\run_pipeline.ps1

    # Dry-run (sample data, no API calls):
    .\run_pipeline.ps1 -DryRun

    # Custom PDF path:
    .\run_pipeline.ps1 -PdfPath "C:\path\to\other.pdf"

    # Force fresh extraction (delete cached OCR/analysis/assessment):
    .\run_pipeline.ps1 -Fresh
#>

param(
    [switch]$DryRun,
    [switch]$Fresh,
    [string]$Tenant       = "FISERV",
    [string]$EmployerId   = "001",
    [string]$EmployeeId   = "10193629",
    [string]$PdfPath      = "Extractions\Acrobat Document.pdf",
    [string]$LeaveConfig  = "Archive\leave_request_config.json"
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
Set-Location $ScriptDir

Write-Host ""
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  Clarification Letter Pipeline" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host ""

# ── Step 0: Verify Python is available ─────────────────────────────────────
try {
    $pyVersion = python --version 2>&1
    Write-Host "[OK] $pyVersion" -ForegroundColor Green
} catch {
    Write-Host "[ERROR] Python not found. Please install Python 3.12+." -ForegroundColor Red
    exit 1
}

# ── Step 1: Ensure AWS SSO session is active ───────────────────────────────
if (-not $DryRun) {
    Write-Host ""
    Write-Host "Checking AWS SSO session..." -ForegroundColor Yellow
    try {
        $callerIdentity = aws sts get-caller-identity --profile SG-alight-dv 2>&1
        if ($LASTEXITCODE -ne 0) {
            throw "SSO session expired"
        }
        Write-Host "[OK] AWS SSO session is active." -ForegroundColor Green
    } catch {
        Write-Host "AWS SSO session expired. Logging in..." -ForegroundColor Yellow
        aws sso login --sso-session SG-QC
        if ($LASTEXITCODE -ne 0) {
            Write-Host "[ERROR] AWS SSO login failed." -ForegroundColor Red
            exit 1
        }
        Write-Host "[OK] AWS SSO login successful." -ForegroundColor Green
    }
}

# ── Step 2: Verify input files exist ──────────────────────────────────────
$pdfFullPath = Join-Path $ScriptDir $PdfPath
$leaveConfigFullPath = Join-Path $ScriptDir $LeaveConfig

if (-not (Test-Path $pdfFullPath)) {
    Write-Host "[ERROR] PDF not found: $pdfFullPath" -ForegroundColor Red
    exit 1
}
Write-Host "[OK] PDF found: $PdfPath" -ForegroundColor Green

if (-not (Test-Path $leaveConfigFullPath)) {
    Write-Host "[WARN] Leave config not found: $LeaveConfig (proceeding without it)" -ForegroundColor Yellow
    $LeaveConfig = ""
}
else {
    Write-Host "[OK] Leave config found: $LeaveConfig" -ForegroundColor Green
}

$templatePath = Join-Path $ScriptDir "SME Docs\Clarification Letter Template.docx"
if (-not (Test-Path $templatePath)) {
    Write-Host "[ERROR] Template not found: $templatePath" -ForegroundColor Red
    exit 1
}
Write-Host "[OK] Template found." -ForegroundColor Green

# ── Step 3: Clear cached files if -Fresh ──────────────────────────────────
if ($Fresh) {
    Write-Host ""
    Write-Host "Clearing cached extraction files..." -ForegroundColor Yellow
    $pdfDir = Split-Path $pdfFullPath -Parent
    $pdfStem = [System.IO.Path]::GetFileNameWithoutExtension($pdfFullPath)

    $cachedFiles = @(
        (Join-Path $pdfDir "$pdfStem.txt"),
        (Join-Path $pdfDir "$pdfStem.analysis.json"),
        (Join-Path $pdfDir "$pdfStem.clarification_assessment.json")
    )
    foreach ($f in $cachedFiles) {
        if (Test-Path $f) {
            Remove-Item $f -Force
            Write-Host "  Deleted: $(Split-Path $f -Leaf)" -ForegroundColor Gray
        }
    }
    Write-Host "[OK] Cache cleared — will re-extract from PDF." -ForegroundColor Green
}

# ── Step 4: Build and run the Python command ──────────────────────────────
Write-Host ""
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  Running Pipeline" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host ""

$configStr = "tenant=$Tenant,employerId=$EmployerId,employeeId=$EmployeeId"

$pythonArgs = @(
    "fill_clarification_letter.py",
    "--config", $configStr,
    "--pdf", $PdfPath
)

if ($LeaveConfig) {
    $pythonArgs += "--leave-config"
    $pythonArgs += $LeaveConfig
}

if ($DryRun) {
    $pythonArgs += "--dry-run"
}

$cmdLine = "python " + ($pythonArgs -join " ")
Write-Host "Command: $cmdLine" -ForegroundColor Gray
Write-Host ""

# Run Python pipeline
python @pythonArgs

$exitCode = $LASTEXITCODE

Write-Host ""
Write-Host "============================================================" -ForegroundColor Cyan
if ($exitCode -eq 0) {
    Write-Host "  Pipeline completed successfully!" -ForegroundColor Green
    $outputDocx = Join-Path $ScriptDir "Clarification_Letter_Filled.docx"
    if (Test-Path $outputDocx) {
        Write-Host "  Output: $outputDocx" -ForegroundColor Green
    }
    $altDocx = Join-Path $ScriptDir "Clarification_Letter_Filled_new.docx"
    if (Test-Path $altDocx) {
        $altTime = (Get-Item $altDocx).LastWriteTime
        $now = Get-Date
        if (($now - $altTime).TotalMinutes -lt 2) {
            Write-Host "  Output: $altDocx (original was locked)" -ForegroundColor Yellow
        }
    }
} else {
    Write-Host "  Pipeline failed (exit code: $exitCode)" -ForegroundColor Red
}
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host ""

exit $exitCode
