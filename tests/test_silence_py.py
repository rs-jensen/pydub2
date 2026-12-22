import array
import math

import numpy as np
import pytest

pydub = pytest.importorskip("pydub")
import pydub.silence as old_silence
from pydub import AudioSegment as OldSegment

from pydub2 import AudioSegment
from pydub2 import silence
from test_vad import rate, talk


def make(rate=8000, channels=1):
    out = array.array("h")
    for ms, loud in [(700, 0), (500, 1), (1200, 0), (300, 1), (900, 0), (400, 1), (150, 0)]:
        for i in range(rate * ms // 1000):
            v = int(12000 * math.sin(i * 2 * math.pi * 440 / rate)) if loud else 0
            out.extend([v] * channels)
    return out.tobytes()


def pair(rate=8000, channels=1):
    kw = dict(data=make(rate, channels), sample_width=2, frame_rate=rate, channels=channels)
    return AudioSegment(**kw), OldSegment(**kw)


@pytest.mark.parametrize("channels", [1, 2])
@pytest.mark.parametrize("args", [
    dict(),
    dict(min_silence_len=300, silence_thresh=-30),
    dict(min_silence_len=250, silence_thresh=-40, seek_step=7),
    dict(min_silence_len=100, silence_thresh=-20, seek_step=50),
    dict(min_silence_len=100000),
])
def test_detect(channels, args):
    new, old = pair(channels=channels)
    assert silence.detect_silence(new, **args) == old_silence.detect_silence(old, **args)
    assert silence.detect_nonsilent(new, **args) == old_silence.detect_nonsilent(old, **args)


@pytest.mark.parametrize("keep", [0, 100, 5000, True, False])
def test_split_on_silence(keep):
    new, old = pair()
    a = silence.split_on_silence(new, 300, -30, keep)
    b = old_silence.split_on_silence(old, 300, -30, keep)
    assert len(a) == len(b) > 1
    for x, y in zip(a, b):
        assert x.raw_data == y.raw_data


def test_leading_silence():
    new, old = pair()
    assert silence.detect_leading_silence(new) == old_silence.detect_leading_silence(old)
    assert silence.detect_leading_silence(new, -20, 25) == old_silence.detect_leading_silence(old, -20, 25)


def test_all_silent():
    new = AudioSegment(data=b"\0\0" * 8000, sample_width=2, frame_rate=8000, channels=1)
    assert silence.detect_nonsilent(new, 100) == []
    assert silence.detect_speech(new) == []
    assert silence.split_on_speech(new) == []


def voice(frame_rate=16000, channels=1):
    x = np.concatenate([np.zeros(rate * 2), talk(2), np.zeros(rate * 2)])
    seg = AudioSegment((x * 32767).astype("<i2").tobytes(), sample_width=2, frame_rate=rate, channels=1)
    return seg.set_frame_rate(frame_rate).set_channels(channels)


def test_detect_speech():
    seg = voice()
    r = silence.detect_speech(seg)
    assert len(r) == 1
    assert all(0 <= s < e <= len(seg) for s, e in r)
    assert abs(r[0][0] - 2000) < 100
    assert abs(r[0][1] - 4000) < 300


def test_detect_speech_44100_stereo():
    a = silence.detect_speech(voice())
    b = silence.detect_speech(voice(44100, 2))
    assert len(a) == len(b) == 1
    assert abs(a[0][0] - b[0][0]) < 100
    assert abs(a[0][1] - b[0][1]) < 100


def test_split_on_speech():
    seg = voice()
    parts = silence.split_on_speech(seg, keep_silence=0)
    assert len(parts) == len(silence.detect_speech(seg))


def test_split_on_speech_keep_silence():
    seg = voice()
    (a, ra), = silence.split_on_speech(seg, return_ranges=True)
    (b, rb), = silence.split_on_speech(seg, keep_silence=500, return_ranges=True)
    (c, rc), = silence.split_on_speech(seg, keep_silence=0, return_ranges=True)
    assert (ra, rb, rc) == ((1916, 4100), (1516, 4500), (2016, 4000))
    assert (len(a), len(b), len(c)) == (2184, 2984, 1984)


@pytest.mark.parametrize("wrap", [bytearray, memoryview])
def test_bytearray_and_memoryview_data(wrap):
    raw = b"\x01\x00\x02\x00" * 100
    seg = AudioSegment(wrap(raw), sample_width=2, frame_rate=8000, channels=1)
    assert seg.raw_data == raw
    assert (seg + seg).raw_data == raw * 2
    assert seg.max == 2


def test_empty_segment_with_negative_rate():
    kw = dict(sample_width=2, frame_rate=-1, channels=1)
    assert silence.detect_silence(AudioSegment(b"", **kw), 0, -16.5) == old_silence.detect_silence(OldSegment(b"", **kw), 0, -16.5)


@pytest.mark.parametrize("frame_rate", [2 ** 31, 2 ** 63])
def test_silence_of_an_empty_segment_with_a_huge_rate(frame_rate):
    new = AudioSegment(data=b"", sample_width=2, frame_rate=frame_rate, channels=1)
    old = OldSegment(data=b"", sample_width=2, frame_rate=frame_rate, channels=1)
    for name in ("detect_silence", "detect_nonsilent", "split_on_silence"):
        assert getattr(silence, name)(new, min_silence_len=0, silence_thresh=5) == \
            getattr(old_silence, name)(old, min_silence_len=0, silence_thresh=5)


@pytest.mark.parametrize("frames, extra", [(1329, 3), (2000, 3), (1006, 1)])
def test_silence_with_a_partial_last_frame(frames, extra):
    data = bytes(range(256)) * (frames // 64) + bytes(frames % 64 * 4 + extra)

    def run(cls, mod):
        seg = cls(b"", sample_width=4, frame_rate=21891, channels=1)._spawn(data)
        out = []
        for thresh in (-16, -100, float("inf")):
            try:
                out.append(mod.detect_silence(seg, 5, thresh))
            except Exception:
                out.append("error")
        return out
    assert run(AudioSegment, silence) == run(OldSegment, old_silence)


@pytest.mark.parametrize("chunk_size", [0, -10])
def test_leading_silence_refuses_a_chunk_size_of_zero_or_less(chunk_size):
    # pydub asserts it, which python -O takes out, and then it loops for ever
    with pytest.raises(ValueError):
        silence.detect_leading_silence(AudioSegment.silent(100), chunk_size=chunk_size)
