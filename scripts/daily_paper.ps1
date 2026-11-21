# Run one step of daily swing paper trading and append its output to
# logs\daily_<command>_YYYYMMDD.log. Called by the StockDailyPlan /
# StockDailyExecute scheduled tasks (scripts\register_daily_paper.ps1).
#
#   powershell -ExecutionPolicy Bypass -File scripts\daily_paper.ps1 plan
param([Parameter(Mandatory = $true)][ValidateSet("plan", "execute", "report")][string]$Command)

Set-Location (Split-Path -Parent $PSScriptRoot)
$date = Get-Date -Format "yyyyMMdd"
$logFile = "logs\daily_${Command}_$date.log"
New-Item -ItemType Directory -Force logs | Out-Null
# cmd.exe redirection keeps python stderr as plain text (see record_market_open.ps1).
$env:PYTHONIOENCODING = "utf-8"
cmd.exe /c ".venv\Scripts\python.exe scripts\daily_paper.py $Command >> $logFile 2>&1"
if ($Command -eq "plan") {
    # refresh the local trading dashboard (dashboard\index.html) from the new data
    cmd.exe /c ".venv\Scripts\python.exe scripts\build_dashboard.py >> $logFile 2>&1"
}
