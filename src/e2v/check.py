"""`python -m e2v.pipeline check`: can the job reach NotebookLM, Gemini and YouTube?

Each check makes one small real request with the same credentials the job uses, so a
signed-out NotebookLM, an exhausted Gemini quota or an expired YouTube token shows up here
instead of halfway through a run. Nothing is created or uploaded.
"""
from __future__ import annotations

import logging
from collections.abc import Callable

from . import llm, youtube

log = logging.getLogger(__name__)


def check_notebooklm(cfg) -> str:
    """Signed in, and the usage meter answers (the same call every run makes first)."""
    from .videogen_notebooklm import get_usage

    u = get_usage(cfg.video)
    room = "enough for a report" if u.used_percent < float(cfg.video.get("max_usage_percent", 30)) \
        else "a report waits for the reset"
    return (f"signed in; five-hour usage {u.used_percent:.0f}% (resets {u.resets_at:%a %H:%M}), "
            f"weekly {u.weekly_used_percent:.0f}%: {room}")


def check_gemini(cfg) -> str:
    """API key valid and quota left for a Google Search grounded request (news links)."""
    from google.genai import types

    client = llm._client()
    try:
        resp = client.models.generate_content(
            model=cfg.llm.model,
            contents="What is the TSX ticker symbol of Royal Bank of Canada? Answer with the ticker only.",
            config=types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())]),
        )
    except Exception as grounded_exc:
        # Tell "bad key / no quota at all" apart from "only search grounding is out of quota".
        try:
            client.models.generate_content(model=cfg.llm.model, contents="Reply with OK.")
        except Exception:
            raise grounded_exc from None
        raise RuntimeError("the key works without search, but the search-grounded request "
                           f"failed (news links, IR discovery): {grounded_exc}") from None
    answer = (resp.text or "").strip().splitlines()[0][:40] if resp.text else "(empty answer)"
    return f"model {cfg.llm.model} with search grounding answered: {answer}"


def check_youtube(cfg) -> str:
    """Token valid (refreshed if needed) and it is for youtube.channel_name."""
    svc = youtube.get_service(cfg.path(cfg.youtube.client_secrets), cfg.path(cfg.youtube.token_file))
    cid, title = youtube.channel(svc)
    expected = (cfg.youtube.get("channel_name") or "").strip()
    if expected and title.strip().casefold() != expected.casefold():
        raise RuntimeError(f"token is for channel '{title}', not '{expected}': "
                           f"run python -m e2v.pipeline auth-youtube")
    return f"channel '{title}' ({cid})"


CHECKS: list[tuple[str, Callable, str]] = [
    ("NotebookLM", check_notebooklm, "notebooklm login, then notebooklm auth check --test"),
    ("Gemini", check_gemini, "check GEMINI_API_KEY in .env and the key's quota at "
                             "https://aistudio.google.com"),
    ("YouTube", check_youtube, "python -m e2v.pipeline auth-youtube"),
]


def run_checks(cfg, only: list[str] | None = None) -> int:
    """Print one line per service; return 0 if all passed, 1 otherwise."""
    failed = 0
    for name, fn, fix in CHECKS:
        if only and name.lower() not in only:
            continue
        try:
            print(f"OK    {name:10} {fn(cfg)}")
        except Exception as exc:  # noqa: BLE001 - report every failure, keep checking the others
            failed += 1
            msg = " ".join(str(exc).split())[:300] or type(exc).__name__
            log.debug("%s check failed", name, exc_info=True)
            print(f"FAIL  {name:10} {msg}\n      fix: {fix}")
    return 1 if failed else 0
