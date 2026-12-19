"""Creative inspection: what viewers actually saw in each image or video.

`describe_media(ad)` returns a cached, structured description of the ad's media:
- images are downscaled and sent as one image;
- videos: with Gemini the whole MP4 is sent (the model sees motion, timing and audio); with
  Anthropic they are sampled at one frame per second (up to 60 frames), each labelled with its
  timestamp from the start of the original video, so the model can cite "00:03-00:04".
Descriptions are built on demand (only for ads a case needs) and cached per media file, so each
file costs one model call across all runs. Without model access the description is None and the
pipeline falls back to the ad copy, CTA and segment metrics.

`segment_highlights(evidence, ad_id)` is deterministic: playback retention and CTA clicks per 100
playbacks for each recorded segment of the ad's deliveries at the cutoff.
"""
from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import tempfile
import threading
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

from . import config, llm

MAX_FRAMES = 60
_file_locks: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)
_locks_guard = threading.Lock()
_logged: set[str] = set()  # media files whose description tokens are already counted this run

DESCRIBE_SYSTEM = (
    "You describe advertising creatives for a media-planning analyst. Report only what is visible or "
    "legible in the supplied image or frames; do not guess brand claims, prices or results. For videos, "
    "give times from the start of the original video (frames, when supplied, are labelled with them) for "
    "every scene and on-screen line. Quote on-screen text exactly as written."
)

DESCRIBE_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string", "description": "Two sentences: what the creative shows and its message."},
        "visual_details": {"type": "array", "items": {"type": "string"},
                           "description": "Concrete details a buyer could cite: product, people, setting, framing, colours, counts."},
        "on_screen_text": {"type": "array", "items": {
            "type": "object",
            "properties": {"text": {"type": "string"},
                           "start_s": {"type": ["number", "null"]},
                           "end_s": {"type": ["number", "null"]}},
            "required": ["text", "start_s", "end_s"], "additionalProperties": False}},
        "scenes": {"type": "array", "items": {
            "type": "object",
            "properties": {"start_s": {"type": "number"}, "end_s": {"type": "number"},
                           "description": {"type": "string"}},
            "required": ["start_s", "end_s", "description"], "additionalProperties": False},
            "description": "Video scenes in order; empty for an image."},
        "product_first_shown_s": {"type": ["number", "null"],
                                  "description": "Video: first time the advertised product or app is clearly shown."},
        "next_step_shown_s": {"type": ["number", "null"],
                              "description": "Video: first time the call to action or next step appears on screen."},
    },
    "required": ["summary", "visual_details", "on_screen_text", "scenes", "product_first_shown_s", "next_step_shown_s"],
    "additionalProperties": False,
}


def _ffmpeg() -> str | None:
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg")


def media_file(ad: dict) -> Path | None:
    p = (ad.get("media_path") or "").strip()
    if not p:
        return None
    path = config.DATASET_DIR / p
    return path if path.exists() else None


def _jpeg_b64(path: Path) -> str:
    return base64.standard_b64encode(path.read_bytes()).decode("ascii")


def _image_blocks(path: Path) -> list[dict]:
    ff = _ffmpeg()
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "img.jpg"
        if ff:
            subprocess.run([ff, "-loglevel", "error", "-y", "-i", str(path), "-vf", "scale='min(1024,iw)':-2",
                            "-q:v", "4", str(out)], check=True)
        else:
            shutil.copy(path, out)
        data = _jpeg_b64(out)
    return [{"type": "image", "media_type": "image/jpeg", "data": data}]


def _video_blocks(path: Path) -> list[dict]:
    ff = _ffmpeg()
    if not ff:
        raise RuntimeError("ffmpeg not available for frame extraction")
    blocks: list[dict] = []
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run([ff, "-loglevel", "error", "-y", "-i", str(path), "-vf", "fps=1,scale=480:-2",
                        "-frames:v", str(MAX_FRAMES), "-q:v", "5", str(Path(tmp) / "f_%03d.jpg")], check=True)
        for i, frame in enumerate(sorted(Path(tmp).glob("f_*.jpg"))):
            blocks.append({"type": "text", "text": f"Frame at {i // 60:02d}:{i % 60:02d} ({i} s)"})
            blocks.append({"type": "image", "media_type": "image/jpeg", "data": _jpeg_b64(frame)})
    return blocks


def describe_media(ad: dict) -> dict | None:
    """Structured description of an ad's media, cached per file. None if unavailable."""
    path = media_file(ad)
    if path is None:
        return None
    with _locks_guard:
        lock = _file_locks[str(path)]
    with lock:  # parallel cases sharing a creative wait for one description instead of paying twice
        return _describe(ad, path)


def _describe(ad: dict, path: Path) -> dict | None:
    config.CREATIVE_INDEX_DIR.mkdir(parents=True, exist_ok=True)
    rel = path.relative_to(config.DATASET_DIR).as_posix()
    out = config.CREATIVE_INDEX_DIR / (rel.replace("/", "__") + ".json")
    if out.exists():
        entry = json.loads(out.read_text(encoding="utf-8"))
        gen = entry.pop("_generation", None)
        if gen and rel not in _logged:  # count each description's tokens once per run
            _logged.add(rel)
            llm.log_replay("describe_creative", None, gen["model"], gen["usage"])
        return entry
    if not llm.available():
        return None

    is_video = path.suffix.lower() == ".mp4"
    if is_video and llm.supports_video():
        blocks, kind = [{"type": "video", "media_type": "video/mp4", "path": str(path)}], "full video"
    elif is_video:
        blocks, kind = _video_blocks(path), "video frames sampled once per second"
    else:
        blocks, kind = _image_blocks(path), "image"
    content = blocks + [{"type": "text", "text": (
        f"Creative file: {rel} ({kind}).\nAd copy: {ad.get('ad_copy') or '(none)'}\n"
        f"CTA label: {ad.get('cta') or '(none)'}\nDescribe the creative.")}]
    result = llm.call_json("describe_creative", DESCRIBE_SYSTEM, content, DESCRIBE_SCHEMA,
                           case_id=None, max_tokens=8000, effort="low")
    if result is None:
        return None
    result["media_path"] = rel
    result["kind"] = "video" if is_video else "image"
    _logged.add(rel)
    out.write_text(json.dumps({**result, "_generation": llm.last_call()}, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    return result


def _fmt_ts(ms: int) -> str:
    s = ms / 1000
    whole = int(s)
    frac = s - whole
    return f"{whole // 60:02d}:{whole % 60:02d}" + (f".{int(round(frac * 10))}" if frac >= 0.05 else "")


def segment_highlights(evidence: dict, ad_id: str) -> list[dict]:
    """Per-segment engagement for the ad's deliveries in this case, visible at the cutoff."""
    rows = []
    for did, pd in evidence["per_delivery"].items():
        if pd["delivery"]["ad_id"] != ad_id:
            continue
        for seg in pd["segments"]:
            start = seg["playbacks_at_start"] or 0
            clicks = seg["cta_clicks"]
            rows.append({
                "source_id": seg["segment_report_id"],
                "delivery_id": did,
                "window": f"{_fmt_ts(seg['segment_start_ms'])}–{_fmt_ts(seg['segment_end_ms'])}",
                "start_ms": seg["segment_start_ms"],
                "end_ms": seg["segment_end_ms"],
                "playbacks_at_start": start,
                "playbacks_at_end": seg["playbacks_at_end"],
                "retention_pct": round(seg["playbacks_at_end"] / start * 100, 1) if start else None,
                "cta_clicks": clicks,
                "cta_clicks_per_100_starts": round(clicks / start * 100, 2) if start and clicks is not None else None,
            })
    rows.sort(key=lambda r: (r["delivery_id"], r["start_ms"]))
    return rows


@lru_cache(maxsize=None)
def video_duration_s(ad_id: str) -> float | None:
    """Length of the ad's video in seconds (None for images, missing files or no ffmpeg)."""
    from .data import load_dataset
    ad = load_dataset().ads.get(ad_id)
    path = media_file(ad) if ad else None
    ff = _ffmpeg()
    if path is None or path.suffix.lower() != ".mp4" or not ff:
        return None
    err = subprocess.run([ff, "-i", str(path)], capture_output=True, text=True).stderr
    m = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", err)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else None


_TS = re.compile(r"(?<![\d:])(\d{1,2}):(\d{2}(?:\.\d+)?)(?![\d:])")
_TS_PHRASE = re.compile(r"\s*(?:from|at|between)?\s*\d{1,2}:\d{2}(?:\.\d+)?"
                        r"(?:\s*(?:–|-|to|and)\s*\d{1,2}:\d{2}(?:\.\d+)?)?", re.I)


def fix_timestamps(text: str | None, duration_s: float) -> tuple[str | None, bool]:
    """Check MM:SS times against the video length.

    A time past the end that fits when read as seconds (06:00 -> 6.00 s, 11:02 -> 11.02 s) is
    rewritten as 00:06 / 00:11. Returns (text, ok); ok is False if some time still does not fit.
    """
    if not text:
        return text, True
    ok = True

    def repl(m):
        nonlocal ok
        minutes, seconds = int(m.group(1)), float(m.group(2))
        if minutes * 60 + seconds <= duration_s + 0.5:
            return m.group(0)
        as_seconds = minutes + seconds / 100  # only "06:00"-style slips, where minutes hold the seconds
        if minutes >= 1 and as_seconds <= duration_s + 0.5:
            return _fmt_ts(int(round(as_seconds * 1000)))
        ok = False
        return m.group(0)

    return _TS.sub(repl, text), ok
