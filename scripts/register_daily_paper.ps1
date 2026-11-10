# Register the daily swing paper-trading tasks. Run once from an elevated
# (Administrator) PowerShell, like setup_machine.ps1:
#
#   powershell -ExecutionPolicy Bypass -File scripts\register_daily_paper.ps1
#
# StockDailyPlan     weekdays 16:30  refresh bars, reconcile fills, write tomorrows plan
# StockDailyExecute  weekdays 08:40 and 09:01  send the plan to the opening auction
#                    (the 09:01 run only resends orders the 08:40 run failed to place;
#                    daily_paper.py refuses to trade outside 08:30-09:10)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$identity = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $identity.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Error "Run this from an elevated PowerShell (right-click > Run as administrator)."
    exit 1
}

$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType S4U
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1)
$weekdays = "Monday", "Tuesday", "Wednesday", "Thursday", "Friday"
$script = Join-Path $PSScriptRoot "daily_paper.ps1"

function New-Action([string]$command) {
    New-ScheduledTaskAction -Execute "powershell.exe" `
        -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$script`" $command" `
        -WorkingDirectory $root
}

Register-ScheduledTask -TaskName "StockDailyPlan" -Action (New-Action "plan") `
    -Trigger (New-ScheduledTaskTrigger -Weekly -DaysOfWeek $weekdays -At "16:30") `
    -Principal $principal -Settings $settings -Force | Out-Null
Register-ScheduledTask -TaskName "StockDailyExecute" -Action (New-Action "execute") `
    -Trigger @((New-ScheduledTaskTrigger -Weekly -DaysOfWeek $weekdays -At "08:40"),
               (New-ScheduledTaskTrigger -Weekly -DaysOfWeek $weekdays -At "09:01")) `
    -Principal $principal -Settings $settings -Force | Out-Null

Get-ScheduledTask -TaskName "StockDailyPlan", "StockDailyExecute" |
    Select-Object TaskName, State, @{ n = "Next"; e = { (Get-ScheduledTaskInfo $_).NextRunTime } }
