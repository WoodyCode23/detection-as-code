"""Write a replay page and film it headless to an H.264 MP4. Nothing opens a window: Chromium runs headless and
ffmpeg is started without a console."""

from __future__ import annotations

import json
import subprocess
import tempfile
import time
from pathlib import Path

TEMPLATE = Path(__file__).with_name("video_page.html")
SIZES = {"portrait": (1080, 1920), "wide": (1920, 1080)}
MARK_START, MARK_END = "/*EPISODE*/", "/*END*/"


def write_page(data: dict, out: Path) -> Path:
    """The page with the episode data embedded; '</' is escaped so a summary can never close the script tag."""
    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    html = TEMPLATE.read_text(encoding="utf-8")
    start, end = html.index(MARK_START) + len(MARK_START), html.index(MARK_END)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html[:start] + blob + html[end:], encoding="utf-8")
    return out


def to_mp4(webm: Path, mp4: Path) -> Path:
    mp4 = Path(mp4)
    mp4.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(webm), "-c:v", "libx264", "-preset", "medium",
                    "-crf", "20", "-pix_fmt", "yuv420p", "-r", "30", "-movflags", "+faststart", str(mp4)],
                   check=True, shell=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return mp4


def record(page: Path, mp4: Path, layout: str = "portrait", speed: float = 1.0, sound: bool = True) -> Path:
    """Play the page headless, film it, convert the film to MP4. With sound, the page's logged effects are
    synthesized and laid under the film at their times (video time = page time + when the page started)."""
    from playwright.sync_api import sync_playwright
    w, h = SIZES[layout]
    page = Path(page).resolve()
    with tempfile.TemporaryDirectory() as tmp:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            ctx = browser.new_context(viewport={"width": w, "height": h}, record_video_dir=tmp,
                                      record_video_size={"width": w, "height": h})
            filmed_from = time.time() * 1000
            tab = ctx.new_page()
            tab.goto(f"{page.as_uri()}?speed={speed}&layout={layout}")
            tab.wait_for_function("window.episodeDone === true", timeout=10 * 60 * 1000, polling=250)
            tab.wait_for_timeout(1200)
            shift = tab.evaluate("performance.timeOrigin") - filmed_from
            events = [dict(e, t=e["t"] + shift) for e in tab.evaluate("window.sfx || []")]
            video = tab.video
            ctx.close()
            browser.close()
            webm = Path(video.path())
        if not sound:
            return to_mp4(webm, mp4)
        from .video_sound import mix, mux, write_wav
        silent = to_mp4(webm, Path(tmp) / "silent.mp4")
        seconds = max([e["t"] for e in events] + [0]) / 1000 + 4
        wav = write_wav(mix(events, seconds), Path(tmp) / "fx.wav")
        Path(mp4).parent.mkdir(parents=True, exist_ok=True)
        return mux(silent, wav, mp4)
