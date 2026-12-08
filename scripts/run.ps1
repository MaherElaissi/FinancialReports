# Wrapper used by Task Scheduler. Usage: .\scripts\run.ps1 -Session Every5h
#   Every5h: the regular run, every 5 hours (scripts/register_tasks.ps1)
#   Retry:   the one-time run the job schedules for when NotebookLM usage resets
#   Manual:  started from the dashboard's "Run job now" button (same run as Every5h)
#   AM / PM: only today's before-open / after-close reports (manual use)
param([ValidateSet("Every5h","Retry","Manual","AM","PM")][string]$Session = "Every5h")
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$env:PYTHONPATH = "$root\src"
$env:PYTHONIOENCODING = "utf-8"   # log file in UTF-8
$env:PYTHONUNBUFFERED = "1"       # lines reach the log as they happen
New-Item -ItemType Directory -Force -Path "$root\data\logs" | Out-Null
$log = "$root\data\logs\$(Get-Date -Format yyyy-MM-dd)_$Session.log"
$py = "$root\.venv\Scripts\python.exe"
$cmdArgs = if ($Session -in "AM", "PM") { "run --session $Session" } else { "run --label $Session" }
# cmd.exe does the redirection: Windows PowerShell 5.1 would wrap every line Python logs to
# stderr in a NativeCommandError record and write the log as UTF-16.
cmd.exe /c "`"$py`" -m e2v.pipeline $cmdArgs >> `"$log`" 2>&1"
exit $LASTEXITCODE
