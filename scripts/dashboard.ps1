# Opens the dashboard: starts its local server (python -m e2v.pipeline dashboard) in this
# window, or, if it is already running, just opens it in the browser.
# The desktop shortcut runs this. Close the window to stop the dashboard.
# Create the shortcut: .\scripts\dashboard.ps1 -CreateShortcut
param([int]$Port = 8765, [switch]$CreateShortcut)
$root = Split-Path -Parent $PSScriptRoot
$url = "http://127.0.0.1:$Port/"

if ($CreateShortcut) {
    $desktop = [Environment]::GetFolderPath("Desktop")
    $shell = New-Object -ComObject WScript.Shell
    $lnk = $shell.CreateShortcut("$desktop\Financial Reports Dashboard.lnk")
    $lnk.TargetPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
    $lnk.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`""
    $lnk.WorkingDirectory = $root
    $lnk.IconLocation = "$env:SystemRoot\System32\imageres.dll,144"
    $lnk.Description = "Start the FinancialReports dashboard"
    $lnk.WindowStyle = 7   # minimized: the browser is what you look at
    $lnk.Save()
    Write-Host "Shortcut created: $desktop\Financial Reports Dashboard.lnk"
    exit 0
}

try {
    Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 2 | Out-Null
    Start-Process $url   # already running: just show it
    exit 0
} catch { }

$Host.UI.RawUI.WindowTitle = "Financial Reports dashboard - close to stop"
Set-Location $root
$env:PYTHONPATH = "$root\src"
$env:PYTHONIOENCODING = "utf-8"
& "$root\.venv\Scripts\python.exe" -m e2v.pipeline dashboard --port $Port
if ($LASTEXITCODE) { Read-Host "The dashboard stopped with an error. Press Enter to close" }
