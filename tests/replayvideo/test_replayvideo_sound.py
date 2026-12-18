"""Sound effects for replay videos: synthesized from scratch (no samples, no numpy) and laid on the page's event times."""
from __future__ import annotations

import subprocess
import wave

import pytest

from replayvideo.sound import KINDS, RATE, mix, sound, write_wav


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


def _webm(path, seconds=1, size=(64, 48)):
    import av
    with av.open(str(path), "w") as out:
        st = out.add_stream("libvpx", rate=25)
        st.codec_context.width, st.codec_context.height, st.codec_context.pix_fmt = size[0], size[1], "yuv420p"
        for i in range(25 * seconds):
            f = av.VideoFrame(size[0], size[1], "yuv420p")
            for plane in f.planes:
                plane.update(bytes([i * 9 % 256]) * plane.buffer_size)
            f.pts = i
            out.mux(st.encode(f))
        out.mux(st.encode(None))
    return path


def test_the_film_becomes_30fps_h264_with_the_sound_track(tmp_path):
    av = pytest.importorskip("av")
    from replayvideo.record import to_mp4
    mp4 = to_mp4(_webm(tmp_path / "f.webm", seconds=2), tmp_path / "f.mp4",
                 track=mix([{"t": 200, "kind": "ding"}], seconds=5), rate=RATE)
    with av.open(str(mp4)) as c:
        v, a = c.streams.video[0], c.streams.audio[0]
        assert v.codec_context.name == "h264" and v.codec_context.pix_fmt == "yuv420p" and v.average_rate == 30
        assert a.codec_context.name == "aac" and a.rate == RATE
        assert 1.8 < float(c.duration / 1_000_000) < 2.3
        assert abs(float(a.duration * a.time_base) - float(v.duration * v.time_base)) < 0.1  # sound runs as long as the picture


def test_without_a_track_the_mp4_is_silent(tmp_path):
    av = pytest.importorskip("av")
    from replayvideo.record import to_mp4
    with av.open(str(to_mp4(_webm(tmp_path / "f.webm"), tmp_path / "f.mp4"))) as c:
        assert len(c.streams.audio) == 0 and len(c.streams.video) == 1
