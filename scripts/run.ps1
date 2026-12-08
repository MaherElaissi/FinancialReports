# Wrapper used by Task Scheduler. Usage: .\scripts\run.ps1 -Session AM
#   AM / PM: the regular weekday runs (scripts/register_tasks.ps1)
#   Retry:   the one-time run the job schedules for when NotebookLM usage resets
param([ValidateSet("AM","PM","Retry")][string]$Session = "AM")
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$env:PYTHONPATH = "$root\src"
New-Item -ItemType Directory -Force -Path "$root\data\logs" | Out-Null
$log = "$root\data\logs\$(Get-Date -Format yyyy-MM-dd)_$Session.log"
$py = "$root\.venv\Scripts\python.exe"
if ($Session -eq "Retry") {
  & $py -m e2v.pipeline run --retry *>> $log
} else {
  & $py -m e2v.pipeline run --session $Session *>> $log
}
