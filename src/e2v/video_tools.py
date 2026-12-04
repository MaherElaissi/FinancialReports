"""ffprobe / ffmpeg helpers (ffmpeg must be on PATH)."""
from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path

log = logging.getLogger(__name__)
SHORTS_MAX_SECONDS = 180


def probe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height:format=duration", "-of", "json", str(path)],
        capture_output=True, text=True, check=True).stdout
    data = json.loads(out)
    st = data["streams"][0]
    return {"width": int(st["width"]), "height": int(st["height"]),
            "duration": float(data["format"]["duration"])}


def ensure_vertical(path: Path) -> Path:
    """Shorts must be vertical (or square). Pad a landscape video onto a blurred 1080x1920 canvas."""
    info = probe(path)
    if info["height"] >= info["width"]:
        return path
    out = path.with_name(path.stem + "_vertical.mp4")
    vf = ("[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:5[bg];"
          "[0:v]scale=1080:-2[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2")
    subprocess.run(["ffmpeg", "-y", "-i", str(path), "-filter_complex", vf, "-c:a", "copy",
                    "-c:v", "libx264", "-preset", "medium", "-crf", "20", str(out)],
                   check=True, capture_output=True)
    log.info("Converted short to vertical: %s", out)
    return out
