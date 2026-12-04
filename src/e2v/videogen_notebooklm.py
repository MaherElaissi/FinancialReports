"""Generate the videos with NotebookLM (Gemini Notebook) via the unofficial notebooklm-py."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

FACTS_PROMPT = (
    "From the sources only, list the key facts of this quarterly report as short bullet points: "
    "reporting period, revenue, net income, adjusted and reported EPS (and vs. consensus if "
    "mentioned), year-over-year changes, segment highlights, dividend changes, guidance or "
    "outlook, and notable risks. Include the numbers with units and currency."
)


@dataclass
class VideoResult:
    notebook_id: str
    videos: dict[str, Path] = field(default_factory=dict)   # format -> mp4
    facts: str = ""


async def _generate(title: str, pdfs: list[Path], urls: list[str], prompt: str, formats: list[str],
                    style: str, language: str, timeout: int, out_dir: Path,
                    profile: str | None) -> VideoResult:
    from notebooklm import NotebookLMClient, VideoFormat, VideoStyle

    kwargs = {"profile": profile} if profile else {}
    async with NotebookLMClient.from_storage(**kwargs) as client:
        nb = await client.notebooks.create(title)
        log.info("Notebook created: %s", nb.id)
        ids: list[str] = []
        for pdf in pdfs:
            src = await client.sources.add_file(nb.id, pdf)
            ids.append(src.id)
        for url in urls:
            try:
                src = await client.sources.add_url(nb.id, url)
                ids.append(src.id)
            except Exception as exc:  # noqa: BLE001 - a bad news link must not kill the run
                log.warning("Could not add URL %s: %s", url, exc)
        if not ids:
            raise RuntimeError("No sources could be added to the notebook")
        await client.sources.wait_for_sources(nb.id, ids, timeout=900)

        result = VideoResult(notebook_id=nb.id)
        try:
            result.facts = (await client.chat.ask(nb.id, FACTS_PROMPT)).answer
        except Exception as exc:  # noqa: BLE001
            log.warning("Facts extraction failed: %s", exc)

        tasks = {}
        for fmt in formats:
            status = await client.artifacts.generate_video(
                nb.id, instructions=prompt, video_format=VideoFormat[fmt],
                video_style=VideoStyle[style], language=language)
            if status.is_failed or status.is_rate_limited:
                raise RuntimeError(f"NotebookLM refused {fmt} generation (quota/rate limit?): {status.error}")
            tasks[fmt] = status.task_id
            log.info("Started %s video, task %s", fmt, status.task_id)

        finals = await asyncio.gather(*(
            client.artifacts.wait_for_completion(nb.id, tid, timeout=timeout) for tid in tasks.values()))
        for (fmt, tid), final in zip(tasks.items(), finals):
            if not final.is_complete:
                raise RuntimeError(f"{fmt} video generation did not complete: {final.error}")
            path = out_dir / f"{fmt.lower()}.mp4"
            await client.artifacts.download_video(nb.id, str(path), artifact_id=tid)
            result.videos[fmt] = path
            log.info("Downloaded %s -> %s", fmt, path)
        return result


def generate_videos(title, pdfs, urls, prompt, vcfg, out_dir: Path) -> VideoResult:
    return asyncio.run(_generate(
        title, pdfs, urls, prompt, list(vcfg.formats), vcfg.get("style", "AUTO_SELECT"),
        vcfg.get("language", "en"), int(vcfg.get("timeout_seconds", 3600)), out_dir,
        vcfg.get("notebooklm_profile")))
