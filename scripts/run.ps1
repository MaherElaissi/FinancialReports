# Wrapper used by Task Scheduler. Usage: .\scripts\run.ps1 -Session AM
param([ValidateSet("AM","PM")][string]$Session = "AM")
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$env:PYTHONPATH = "$root\src"
New-Item -ItemType Directory -Force -Path "$root\data\logs" | Out-Null
$log = "$root\data\logs\$(Get-Date -Format yyyy-MM-dd)_$Session.log"
& "$root\.venv\Scripts\python.exe" -m e2v.pipeline run --session $Session *>> $log
