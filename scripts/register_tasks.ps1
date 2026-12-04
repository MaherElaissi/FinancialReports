# Registers two weekday tasks. Times are LOCAL to this PC - adjust if you are not on Eastern time.
#   AM run: after pre-market releases (most banks publish ~6-7am ET)
#   PM run: after after-close releases (~4-5pm ET)
$root = Split-Path -Parent $PSScriptRoot
$runs = @{ "AM" = "08:00"; "PM" = "18:00" }
foreach ($s in $runs.Keys) {
  $action  = New-ScheduledTaskAction -Execute "powershell.exe" `
             -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$root\scripts\run.ps1`" -Session $s"
  $trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At $runs[$s]
  $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 3)
  Register-ScheduledTask -TaskName "FinancialReports-$s" -Action $action -Trigger $trigger `
                         -Settings $settings -Force | Out-Null
  Write-Host "Registered FinancialReports-$s at $($runs[$s])"
}
