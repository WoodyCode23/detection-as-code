"""Sound effects for replay videos: synthesized from scratch (no samples, no numpy) and laid on the page's event times."""
from __future__ import annotations

import subprocess
import wave

import pytest

from sandbox.video_sound import KINDS, RATE, mix, sound, write_wav


def peak(xs):
    return max((abs(x) for x in xs), default=0.0)


@pytest.mark.parametrize("kind", KINDS)
def test_every_sound_is_short_quiet_enough_and_not_silent(kind):
    s = sound(kind)
    assert 0 < len(s) <= RATE * 2 and 0.05 < peak(s) <= 0.9


def test_mix_places_sounds_at_their_times():
    track = mix([{"t": 1000, "kind": "ding"}, {"t": 3000, "kind": "alarm"}], seconds=5)
    assert len(track) == RATE * 5
    assert peak(track[: RATE // 2]) == 0
    assert peak(track[RATE: RATE + RATE // 4]) > 0.05 and peak(track[3 * RATE: 3 * RATE + RATE // 4]) > 0.05
    assert peak(track) <= 1.0


def test_mix_ignores_unknown_kinds_and_events_past_the_end():
    assert peak(mix([{"t": 500, "kind": "nope"}, {"t": 9000, "kind": "ding"}], seconds=2)) == 0


def test_many_overlapping_sounds_never_clip():
    assert peak(mix([{"t": 100, "kind": "alarm"}] * 20, seconds=2)) <= 1.0


def test_wav_is_16_bit_mono(tmp_path):
    p = write_wav(mix([{"t": 0, "kind": "pop"}], seconds=1), tmp_path / "a.wav")
    with wave.open(str(p)) as w:
        assert w.getnchannels() == 1 and w.getsampwidth() == 2 and w.getframerate() == RATE


def test_mux_runs_ffmpeg_without_a_window(monkeypatch, tmp_path):
    from sandbox import video_sound
    seen = {}
    monkeypatch.setattr(video_sound.subprocess, "run",
                        lambda argv, **kw: seen.update(kw, argv=argv) or subprocess.CompletedProcess(argv, 0))
    video_sound.mux(tmp_path / "v.mp4", tmp_path / "a.wav", tmp_path / "out.mp4")
    assert seen["shell"] is False and "copy" in seen["argv"]
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        assert seen["creationflags"] & subprocess.CREATE_NO_WINDOW
