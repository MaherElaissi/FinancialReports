"""One-time Windows scheduled task that runs the job again when NotebookLM usage resets.

The regular every-5-hours task comes from scripts/register_tasks.ps1. When a run ends with reports
still waiting for NotebookLM quota, it (re)registers the task `FinancialReports-Retry` to
start shortly after the five-hour usage window resets. That run does the same, so retries
chain until the daily limit is reached or nothing is left to make.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import subprocess

from .config import ROOT

log = logging.getLogger(__name__)
TASK_NAME = "FinancialReports-Retry"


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
        "-DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 3)\n"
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
    log.info("Scheduled %s for %s", TASK_NAME, f"{at:%Y-%m-%d %H:%M}")
    return True
