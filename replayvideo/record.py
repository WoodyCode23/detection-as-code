"""Write a replay page and film it headless to an H.264 MP4. Chromium runs headless (Playwright starts it, on our own
page only); the film is converted in-process with PyAV, so this code starts no program of its own."""

from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path

TEMPLATE = Path(__file__).with_name("page.html")
SIZES = {"portrait": (1080, 1920), "wide": (1920, 1080)}
MARK_START, MARK_END = "/*EPISODE*/", "/*END*/"


def write_page(data: dict, out: Path) -> Path:
    """The page with the episode data embedded; '</' is escaped so a summary can never close the script tag."""
    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    yard = data.get("style") == "yard"  # the literal-sandbox page: same data, drawn as a walled yard
    if yard:
        data = {**data, "style": "blobs"}
    html = (TEMPLATE.with_name("yard.html") if yard else TEMPLATE).read_text(encoding="utf-8")
    start, end = html.index(MARK_START) + len(MARK_START), html.index(MARK_END)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html[:start] + blob + html[end:], encoding="utf-8")
    return out


def to_mp4(webm: Path, mp4: Path, track: list[float] | None = None, rate: int = 44100) -> Path:
    """Re-encode the film to constant 30 fps H.264 (yuv420p, web-ready) in-process; with a sound track (mono floats
    in -1..1), add it as AAC."""
    import struct

    import av
    mp4 = Path(mp4)
    mp4.parent.mkdir(parents=True, exist_ok=True)
    with av.open(str(webm)) as src, av.open(str(mp4), "w", options={"movflags": "+faststart"}) as dst:
        vin = src.streams.video[0]
        vout = dst.add_stream("libx264", rate=30, options={"crf": "20", "preset": "medium"})
        vout.codec_context.width, vout.codec_context.height, vout.codec_context.pix_fmt = vin.codec_context.width, vin.codec_context.height, "yuv420p"
        aout = dst.add_stream("aac", rate=rate, layout="mono") if track else None
        graph = av.filter.Graph()
        nodes = [graph.add_buffer(template=vin), graph.add("fps", "30"), graph.add("format", "yuv420p"),
                 graph.add("buffersink")]
        for a, b in zip(nodes, nodes[1:]):
            a.link_to(b)
        graph.configure()

        frames = 0

        def drain():
            nonlocal frames
            while True:
                try:
                    f = nodes[-1].pull()
                except (av.error.BlockingIOError, av.error.EOFError):
                    return
                f.pict_type = av.video.frame.PictureType.NONE
                frames += 1
                dst.mux(vout.encode(f))

        for frame in src.decode(vin):
            graph.push(frame)
            drain()
        graph.push(None)
        drain()
        dst.mux(vout.encode(None))
        if aout:
            n = round(frames / 30 * rate)  # exactly as long as the picture
            track = (list(track) + [0.0] * n)[:n]
            chunk = 1024
            for i in range(0, len(track), chunk):
                part = track[i:i + chunk]
                frame = av.AudioFrame(format="s16", layout="mono", samples=len(part))
                frame.planes[0].update(b"".join(struct.pack("<h", int(max(-1.0, min(1.0, x)) * 32767)) for x in part))
                frame.sample_rate, frame.pts = rate, i
                dst.mux(aout.encode(frame))
            dst.mux(aout.encode(None))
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
        from .sound import RATE, mix
        seconds = max([e["t"] for e in events] + [time.time() * 1000 - filmed_from]) / 1000 + 1  # the whole film
        return to_mp4(webm, mp4, track=mix(events, seconds), rate=RATE)
