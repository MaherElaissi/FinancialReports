@echo off
rem Double-click to open the dashboard (same as the desktop shortcut).
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0dashboard.ps1" %*
