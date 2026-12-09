# Registers FinancialReports-Every5h: runs the job every 5 hours, every day, matching
# NotebookLM's five-hour usage window. Each run continues every unfinished report and only
# takes today's reports once released (selection.release_times in config.yaml).
# Re-run this script after changing it. It also removes the old AM/PM tasks.
$root = Split-Path -Parent $PSScriptRoot
foreach ($old in "FinancialReports-AM", "FinancialReports-PM") {
  if (Get-ScheduledTask -TaskName $old -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $old -Confirm:$false
    Write-Host "Removed $old"
  }
}
$action  = New-ScheduledTaskAction -Execute "powershell.exe" `
           -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$root\scripts\run.ps1`" -Session Every5h"
# First run at the next full hour, then every 5 hours for as long as the task exists.
$start   = (Get-Date).Date.AddHours((Get-Date).Hour + 1)
$trigger = New-ScheduledTaskTrigger -Once -At $start -RepetitionInterval (New-TimeSpan -Hours 5)
# Windows skips tasks on battery by default: an unplugged laptop would silently miss runs.
# StartWhenAvailable: a run missed while the PC was off or asleep starts when it is back.
# WakeToRun: wake the PC from sleep for each run (needs "Allow wake timers" in the power plan:
#   powercfg /setacvalueindex SCHEME_CURRENT SUB_SLEEP RTCWAKE 1; powercfg /setactive SCHEME_CURRENT).
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries -WakeToRun -ExecutionTimeLimit (New-TimeSpan -Hours 3)
Register-ScheduledTask -TaskName "FinancialReports-Every5h" -Action $action -Trigger $trigger `
                       -Settings $settings -Force | Out-Null
Write-Host "Registered FinancialReports-Every5h: first run $start, then every 5 hours"
