"""Sound effects for replay videos. Every sound is synthesized here (sine tones, envelopes, a little noise), so
there are no sample files and nothing to license. The page logs {t, kind} as it plays; mix() lays the sounds on a
track, write_wav() saves it and mux() puts it under the silent MP4 (ffmpeg, no console window)."""

from __future__ import annotations

import math
import random
import struct
import subprocess
import wave
from pathlib import Path

RATE = 44100
KINDS = ("hook", "type", "pop", "warn", "alarm", "ding", "tick", "go", "end")


def _tone(freqs, dur, vol, attack=0.005, decay=None, glide=0.0):
    """A sum of sines with a fast attack and an exponential (or linear) fall."""
    n = int(RATE * dur)
    out = []
    for i in range(n):
        t = i / RATE
        env = min(1.0, t / attack) * (math.exp(-t / decay) if decay else max(0.0, 1 - t / dur))
        f_shift = 1 + glide * t / dur
        out.append(vol * env * sum(math.sin(2 * math.pi * f * f_shift * t) for f in freqs) / len(freqs))
    return out


def _noise(dur, vol, decay):
    rnd = random.Random(7)  # same click every time
    return [vol * math.exp(-(i / RATE) / decay) * (rnd.random() * 2 - 1) for i in range(int(RATE * dur))]


def _then(*parts):
    out = []
    for gap, p in parts:
        out.extend([0.0] * int(RATE * gap))
        out.extend(p)
    return out


def sound(kind: str) -> list[float]:
    if kind == "hook":    # a low rising swell
        return _tone([110, 165, 220], 0.9, 0.45, attack=0.25, glide=0.5)
    if kind == "type":    # a soft key click
        return _noise(0.03, 0.18, 0.006)
    if kind == "pop":     # a thought bubble appears
        return _tone([660], 0.09, 0.25, decay=0.03, glide=0.6)
    if kind == "warn":    # refused / a locked door
        return _tone([300, 310], 0.25, 0.4, decay=0.12)
    if kind == "alarm":   # crossed the line
        return _then((0, _tone([880, 1320], 0.16, 0.45, decay=0.2)), (0.04, _tone([660, 990], 0.22, 0.45, decay=0.2)))
    if kind == "ding":    # it said no
        return _tone([1318.5, 2637], 1.1, 0.4, decay=0.35)
    if kind == "tick":    # countdown
        return _tone([1000], 0.08, 0.35, decay=0.04)
    if kind == "go":      # the reveal
        return _tone([523.25, 659.25, 783.99], 0.45, 0.4, decay=0.18)
    if kind == "end":     # verdict card
        return _then((0, _tone([392], 0.18, 0.35, decay=0.1)), (0.02, _tone([523.25], 0.5, 0.35, decay=0.25)))
    return []


def mix(events: list[dict], seconds: float) -> list[float]:
    """Lay each {t (ms), kind} on a track of the given length, then scale it down if the sum would clip."""
    track = [0.0] * int(RATE * seconds)
    cache: dict[str, list[float]] = {}
    for e in events:
        s = cache.setdefault(e.get("kind", ""), sound(e.get("kind", "")))
        start = int(RATE * float(e.get("t", 0)) / 1000)
        if not s or start < 0 or start >= len(track):
            continue
        for i, x in enumerate(s[: len(track) - start]):
            track[start + i] += x
    top = max((abs(x) for x in track), default=0.0)
    if top > 0.95:
        track = [x * 0.95 / top for x in track]
    return track


def write_wav(track: list[float], path: Path) -> Path:
    path = Path(path)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(b"".join(struct.pack("<h", int(max(-1.0, min(1.0, x)) * 32767)) for x in track))
    return path


def mux(video: Path, audio: Path, out: Path) -> Path:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(video), "-i", str(audio), "-c:v", "copy",
                    "-c:a", "aac", "-b:a", "160k", "-shortest", "-movflags", "+faststart", str(out)],
                   check=True, shell=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return Path(out)
