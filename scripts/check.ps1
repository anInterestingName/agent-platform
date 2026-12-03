$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)

$SummaryRows = @()

function Invoke-QualityStep {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Name,
        [Parameter(Mandatory = $true)]
        [string[]]$CommandArgs
    )

    Write-Host "`n==> Running $Name..." -ForegroundColor Cyan
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $global:LASTEXITCODE = 0

    & uv @CommandArgs
    $exitCode = $LASTEXITCODE
    $sw.Stop()

    if ($exitCode -ne 0) {
        Write-Host "$Name failed with exit code $exitCode." -ForegroundColor Red
        exit $exitCode
    }

    Write-Host "$Name passed ($([math]::Round($sw.Elapsed.TotalSeconds, 2))s)." -ForegroundColor Green
    $script:SummaryRows += [PSCustomObject]@{
        Step     = $Name
        Status   = "PASS"
        Duration = "$([math]::Round($sw.Elapsed.TotalSeconds, 2))s"
    }
}

# 1. Ruff 格式检查
Invoke-QualityStep -Name "ruff format --check" -CommandArgs @("run", "ruff", "format", "--check", ".")

# 2. Ruff 静态检查
Invoke-QualityStep -Name "ruff check" -CommandArgs @("run", "ruff", "check", ".")

# 3. Pyright 静态类型检查
Invoke-QualityStep -Name "pyright" -CommandArgs @("run", "pyright")

# 4. Pytest 单元测试与覆盖率报告
Invoke-QualityStep -Name "pytest (with coverage)" -CommandArgs @(
    "run", "pytest", "-v",
    "--cov=core", "--cov=apps", "--cov=channels", "--cov=agents",
    "--cov-report=term-missing"
)

Write-Host "`n============================================================" -ForegroundColor Cyan
Write-Host "           agent-platform Local Quality Summary             " -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan
$SummaryRows | Format-Table -AutoSize
Write-Host "All checks passed successfully!" -ForegroundColor Green
