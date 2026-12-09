"""One-time Windows scheduled task that runs the job again when NotebookLM usage resets.

The regular every-5-hours task comes from scripts/register_tasks.ps1. When a run ends with reports
still waiting for NotebookLM quota, it (re)registers the task `FinancialReports-Retry` to
start shortly after the five-hour usage window resets. That run does the same, so retries
chain until the daily limit is reached or nothing is left to make.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import subprocess
import time

from .config import ROOT

log = logging.getLogger(__name__)
TASK_NAME = "FinancialReports-Retry"
TASK_LABELS = {"FinancialReports-Every5h": "every 5 hours", TASK_NAME: "retry after NotebookLM reset"}
_RUNS_CACHE: tuple[float, list[dict]] | None = None
CACHE_SECONDS = 60  # asking Task Scheduler takes a few seconds; the dashboard is rebuilt often


def task_runs(max_age: float = CACHE_SECONDS) -> list[dict] | None:
    """The FinancialReports-* scheduled tasks: name, label, state, next / last run (local
    datetimes or None) and last result. None if Task Scheduler can't be asked (not Windows)."""
    global _RUNS_CACHE
    if os.name != "nt":
        return None
    if _RUNS_CACHE and time.monotonic() - _RUNS_CACHE[0] < max_age:
        return _RUNS_CACHE[1]
    ps = ("@(Get-ScheduledTask -TaskName 'FinancialReports-*' -ErrorAction SilentlyContinue | "
          "ForEach-Object { $i = $_ | Get-ScheduledTaskInfo; [pscustomobject]@{ "
          "name = $_.TaskName; state = [string]$_.State; "
          "next = if ($i.NextRunTime) { $i.NextRunTime.ToString('s') } else { $null }; "
          "last = if ($i.LastRunTime -and $i.LastRunTime.Year -gt 2000) "
          "{ $i.LastRunTime.ToString('s') } else { $null }; result = $i.LastTaskResult } }) "
          "| ConvertTo-Json -Compress")
    try:
        out = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
                             check=True, capture_output=True, text=True, timeout=30).stdout
        data = json.loads(out or "[]")
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        log.warning("Could not read the scheduled tasks: %s", exc)
        return None
    data = [data] if isinstance(data, dict) else data  # one task -> an object, not a list
    runs = [{"name": t["name"], "label": TASK_LABELS.get(t["name"], t["name"]),
             "state": t.get("state") or "",
             "next": dt.datetime.fromisoformat(t["next"]) if t.get("next") else None,
             "last": dt.datetime.fromisoformat(t["last"]) if t.get("last") else None,
             "result": t.get("result")} for t in data]
    _RUNS_CACHE = (time.monotonic(), runs)
    return runs


def schedule_retry(at: dt.datetime) -> bool:
    """Register (or move) the retry task to start at `at` (local time). True if registered."""
    if os.name != "nt":
        log.warning("Automatic retry scheduling needs Windows Task Scheduler; not scheduled")
        return False
    script = ROOT / "scripts" / "run.ps1"
    ps = (
        "$a = New-ScheduledTaskAction -Execute 'powershell.exe' "
        f"-Argument '-NoProfile -ExecutionPolicy Bypass -File \"{script}\" -Session Retry'\n"
        f"$t = New-ScheduledTaskTrigger -Once -At ([datetime]'{at:%Y-%m-%dT%H:%M:%S}')\n"
        "$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries "
        "-DontStopIfGoingOnBatteries -WakeToRun -ExecutionTimeLimit (New-TimeSpan -Hours 3)\n"
        f"Register-ScheduledTask -TaskName '{TASK_NAME}' -Action $a -Trigger $t -Settings $s "
        "-Description 'Runs FinancialReports when NotebookLM usage resets (set by the job)' "
        "-Force | Out-Null"
    )
    try:
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
                       check=True, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        err = getattr(exc, "stderr", "") or exc
        log.warning("Could not schedule the retry task: %s", str(err).strip()[:500])
        return False
    global _RUNS_CACHE
    _RUNS_CACHE = None  # the dashboard shows the new time right away
    log.info("Scheduled %s for %s", TASK_NAME, f"{at:%Y-%m-%d %H:%M}")
    return True
