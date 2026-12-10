"""YouTube thumbnails: company name + ticker + the report's headline number.

Gemini picks the headline number from facts.md and paints a text-free background; the text
is drawn with Pillow, so names and figures are always spelled exactly right.
Files in the run folder (each made once, delete one to redo it):
  thumbnail.json              the headline: {"value", "label", "change", "direction"}
  {kind}_thumbnail_bg.png     the Gemini background (explainer 16:9, short 9:16)
  {kind}_thumbnail.jpg        the finished thumbnail that is uploaded
"""
from __future__ import annotations

import io
import json
import logging
from pathlib import Path

log = logging.getLogger(__name__)
SIZES = {"explainer": (1280, 720), "short": (720, 1280)}
MAX_BYTES = 2 * 1024 * 1024  # YouTube's thumbnail limit
COLORS = {"up": (46, 204, 113), "down": (231, 76, 60), "flat": (241, 196, 15)}
BOLD_FONTS = ["C:/Windows/Fonts/arialbd.ttf", "C:/Windows/Fonts/segoeuib.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
              "/Library/Fonts/Arial Bold.ttf"]
FONTS = ["C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/segoeui.ttf",
         "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/Library/Fonts/Arial.ttf"]


def headline(model: str, company: str, period: str, facts: str) -> dict:
    """The single most important number of the report, short enough for a thumbnail."""
    from . import llm

    prompt = f"""You write YouTube thumbnails for earnings videos.
Company: {company}. Period: {period}.
From the facts below, pick the ONE number a retail investor would care about most
(usually net income, EPS, revenue or their year-over-year change; prefer the quarter's figure).
Return JSON with:
  "value": the number as it should appear, max 8 characters, e.g. "$5.8B", "$4.13", "+12%"
  "label": what it is, max 24 characters, e.g. "Q4 net income", "Adjusted EPS"
  "change": the year-over-year change if known, max 14 characters, e.g. "+6.5% YoY", else ""
  "direction": "up", "down" or "flat" (is this good or bad news vs last year)
Use only figures stated in the facts. Do not invent numbers.

FACTS:
{facts[:20000]}"""
    data = llm.generate_json(model, prompt)
    out = {k: str(data.get(k) or "").strip() for k in ("value", "label", "change", "direction")}
    if not out["value"]:
        raise RuntimeError(f"Gemini returned no headline number: {data}")
    if out["direction"] not in COLORS:
        out["direction"] = "flat"
    return out


def background(model: str, company: str, kind: str) -> bytes:
    """A text-free image for the company's industry, in the video's aspect ratio."""
    from google.genai import types

    from . import llm

    w, h = SIZES[kind]
    side = "left half" if w > h else "bottom half"
    prompt = (f"Cinematic, high-contrast background image for a YouTube thumbnail about the "
              f"quarterly earnings of {company}. Show a scene that suggests the company's "
              f"industry and finance (for example a city skyline, trading screens, rising charts "
              f"as abstract shapes), moody dark blue lighting, sharp and professional. "
              f"Keep the {side} darker and simple, it will hold text: fade it in smoothly, "
              f"with no hard edges, panels or borders. "
              f"Absolutely no text, letters, numbers, logos or people's faces.")
    resp = llm._client().models.generate_content(
        model=model, contents=prompt,
        config=types.GenerateContentConfig(
            response_modalities=["IMAGE"],
            image_config=types.ImageConfig(aspect_ratio="16:9" if w > h else "9:16")))
    for part in resp.candidates[0].content.parts:
        if part.inline_data and part.inline_data.data:
            return part.inline_data.data
    raise RuntimeError(f"{model} returned no image")


def _font(size: int, bold: bool = True):
    from PIL import ImageFont

    for f in BOLD_FONTS if bold else FONTS:
        if Path(f).exists():
            return ImageFont.truetype(f, size)
    return ImageFont.load_default(size)


def _fit(draw, text: str, max_w: int, size: int, min_size: int = 20, bold: bool = True):
    """Largest font (<= size) that fits `text` in max_w pixels."""
    while size > min_size:
        font = _font(size, bold)
        if draw.textlength(text, font=font) <= max_w:
            return font
        size -= 2
    return _font(min_size, bold)


def _wrap(draw, text: str, max_w: int, size: int, lines: int = 2):
    """Font and lines so `text` fits max_w in at most `lines` lines."""
    words = text.split()
    while size > 20:
        font, out, cur = _font(size), [], ""
        for w in words:
            nxt = f"{cur} {w}".strip()
            if draw.textlength(nxt, font=font) <= max_w or not cur:
                cur = nxt
            else:
                out.append(cur)
                cur = w
        out.append(cur)
        if len(out) <= lines and all(draw.textlength(l, font=font) <= max_w for l in out):
            return font, out
        size -= 2
    return _font(20), out


def _cover(img, w: int, h: int):
    from PIL import Image

    scale = max(w / img.width, h / img.height)
    img = img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS)
    left, top = (img.width - w) // 2, (img.height - h) // 2
    return img.crop((left, top, left + w, top + h))


def _shade(w: int, h: int, horizontal: bool):
    """Black overlay: opaque where the text goes (left, or bottom), clear on the other side."""
    from PIL import Image

    mask = Image.new("L", (w, h))
    n = w if horizontal else h
    for i in range(n):
        t = i / n if horizontal else 1 - i / n
        a = int(235 * max(0.0, min(1.0, 1.25 - 1.3 * t)))
        if horizontal:
            mask.paste(a, (i, 0, i + 1, h))
        else:
            mask.paste(a, (0, i, w, i + 1))
    shade = Image.new("RGB", (w, h), (5, 10, 25))
    return shade, mask


def render(kind: str, company: str, symbol: str, period: str, head: dict,
           bg: bytes | None, out: Path) -> Path:
    from PIL import Image, ImageDraw

    w, h = SIZES[kind]
    horizontal = w > h
    if bg:
        img = _cover(Image.open(io.BytesIO(bg)).convert("RGB"), w, h)
    else:
        img = Image.new("RGB", (w, h), (14, 30, 60))
    shade, mask = _shade(w, h, horizontal)
    img = Image.composite(shade, img, mask)
    d = ImageDraw.Draw(img)
    accent = COLORS[head["direction"]]
    pad = 60 if horizontal else 50
    text_w = int(w * 0.62) if horizontal else w - 2 * pad

    # Layout top-down (explainer) or bottom-up (short) - collect the blocks first
    badge = f"{period} RESULTS".upper().strip()
    badge_font = _font(34 if horizontal else 38)
    name_font, name_lines = _wrap(d, company, text_w, 72 if horizontal else 80)
    sym_font = _font(40 if horizontal else 46, bold=False)
    value_font = _fit(d, head["value"], text_w, 190 if horizontal else 220, 60)
    label = " ".join(filter(None, [head["label"].upper(), head["change"]]))
    label_font = _fit(d, label, text_w, 44 if horizontal else 48, 22)

    def height(font, text="Ag"):
        l, t, r, b = d.textbbox((0, 0), text, font=font)
        return b - t, t

    name_h = sum(height(name_font)[0] + 10 for _ in name_lines)
    blocks_h = (height(badge_font)[0] + 30 + name_h + 8 + height(sym_font)[0] + 30
                + height(value_font, head["value"])[0] + 26 + height(label_font)[0])
    y = (h - blocks_h) // 2 if horizontal else h - pad - 40 - blocks_h
    x = pad

    # badge
    bh, bt = height(badge_font, badge)
    bw = d.textlength(badge, font=badge_font)
    d.rounded_rectangle((x, y, x + bw + 32, y + bh + 22), radius=10, fill=accent)
    d.text((x + 16, y + 11 - bt), badge, font=badge_font, fill=(10, 10, 10))
    y += bh + 22 + 30
    # company name + ticker
    for line in name_lines:
        lh, lt = height(name_font)
        d.text((x, y - lt), line, font=name_font, fill="white",
               stroke_width=2, stroke_fill=(0, 0, 0))
        y += lh + 10
    y += 8
    sh, st = height(sym_font)
    d.text((x, y - st), symbol, font=sym_font, fill=(200, 210, 225))
    y += sh + 30
    # headline number
    vh, vt = height(value_font, head["value"])
    d.text((x, y - vt), head["value"], font=value_font, fill=accent,
           stroke_width=4, stroke_fill=(0, 0, 0))
    y += vh + 26
    lh, lt = height(label_font)
    d.text((x, y - lt), label, font=label_font, fill="white")

    out.parent.mkdir(parents=True, exist_ok=True)
    quality = 92
    while True:
        img.save(out, "JPEG", quality=quality, optimize=True)
        if out.stat().st_size <= MAX_BYTES or quality <= 50:
            return out
        quality -= 10


def make(kind: str, run_dir: Path, company: str, ticker: str, period: str, cfg) -> Path:
    """Build (or reuse) {kind}_thumbnail.jpg in run_dir from facts.md."""
    tcfg = cfg.youtube.get("thumbnail") or {}
    out = run_dir / f"{kind}_thumbnail.jpg"
    head_file = run_dir / "thumbnail.json"
    if head_file.exists():
        head = json.loads(head_file.read_text(encoding="utf-8"))
    else:
        facts = run_dir / "facts.md"
        if not facts.exists():
            raise RuntimeError(f"No facts.md in {run_dir} to pick the headline number from")
        head = headline(cfg.llm.model, company, period, facts.read_text(encoding="utf-8"))
        head_file.write_text(json.dumps(head, indent=2), encoding="utf-8")
    bg = None
    bg_file = run_dir / f"{kind}_thumbnail_bg.png"
    image_model = tcfg.get("image_model")
    if bg_file.exists():
        bg = bg_file.read_bytes()
    elif image_model:
        try:
            bg = background(image_model, company, kind)
            bg_file.write_bytes(bg)
        except Exception as exc:  # the plain background still makes a usable thumbnail
            log.warning("Thumbnail background for %s failed (%s), using a plain one", company, exc)
    symbol = (tcfg.get("symbol_template") or "TSX: {ticker}").format(ticker=ticker)
    render(kind, company, symbol, period, head, bg, out)
    log.info("Thumbnail %s: %s %s", out, head["value"], head["label"])
    return out
