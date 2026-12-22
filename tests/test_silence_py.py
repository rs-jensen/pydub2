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


def test_a_subclass_with_its_own_rms_gets_pydubs_ranges():
    # those take the slow path
    class Sub(AudioSegment):
        rms = property(lambda self: AudioSegment.rms.fget(self))

    r = np.random.default_rng(3)
    for i in range(60):
        loud = np.repeat(r.random(25) < 0.3, 10)  # 250 ms with blips of 10
        data = (loud * r.integers(2000, 9000, 250)).astype("<i2").tobytes()
        args = int(r.integers(1, 40)), -30, int(r.integers(1, 15))
        kw = dict(sample_width=2, frame_rate=1000, channels=1)
        assert silence.detect_silence(Sub(data, **kw), *args) == old_silence.detect_silence(OldSegment(data, **kw), *args), args


def check_packed(seg, speech, max_len, keep_silence):
    got = silence.split_on_speech(seg, keep_silence, return_ranges=True, max_len=max_len)
    covered, at = set(), 0
    for chunk, (start, end) in got:
        assert at <= start < end <= len(seg) and end - start <= max_len and len(chunk) <= max_len
        assert chunk == seg[start:end]
        covered.update(range(start, end))
        at = end
    assert covered >= {ms for s, e in speech for ms in range(s, e)}
    assert silence.split_on_speech(seg, keep_silence, max_len=max_len) == [c for c, _ in got]
    return [r for _, r in got]


@pytest.mark.parametrize("seed", range(40))
def test_split_on_speech_max_len_random(seed, monkeypatch):
    r = np.random.default_rng(seed)
    rate = int(r.choice([8000, 11025, 16000, 44100]))
    channels, width = int(r.integers(1, 3)), int(r.integers(1, 5))
    frames = int(r.integers(1, 20 * rate))
    seg = AudioSegment(r.bytes(frames * channels * width), sample_width=width, frame_rate=rate, channels=channels)
    edges = np.sort(r.choice(len(seg) + 1, min(2 * int(r.integers(1, 30)), len(seg) // 2 * 2), replace=False))
    speech = [[int(s), int(e)] for s, e in edges.reshape(-1, 2)]
    monkeypatch.setattr(silence, "detect_speech", lambda *a: speech)
    for max_len in (int(r.integers(1, 200)), int(r.integers(200, 25000))):
        keep_silence = [False, True, 0, 100, int(r.integers(0, 3000))][int(r.integers(5))]
        check_packed(seg, speech, max_len, keep_silence)


def test_split_on_speech_max_len_breaks_at_the_longest_pause(monkeypatch):
    seg = AudioSegment.silent(20000, 8000)
    speech = [[0, 3000], [3100, 7000], [8000, 9000], [9100, 12000], [19000, 20000]]
    monkeypatch.setattr(silence, "detect_speech", lambda *a: speech)
    # 9100-12000 would be the first not to fit in 10 s, the pause of 1 s before 8000 is longer than that of 100 ms
    assert check_packed(seg, speech, 10000, 0) == [(0, 7000), (8000, 12000), (19000, 20000)]
    # everything fits, so it is one chunk, the long silence in it too
    assert check_packed(seg, speech, 30000, 100) == [(0, 20000)]
    # speech too long by itself keeps the padding, the soft start and end of it are there
    speech[:] = [[1000, 4000]]
    ranges = check_packed(seg, speech, 1000, 100)
    assert (ranges[0][0], ranges[-1][1]) == (900, 4100)
    # speech that fits without its padding is not cut for it, each side gets half of what is left
    speech[:] = [[1000, 1900]]
    assert check_packed(seg, speech, 1000, 100) == [(950, 1950)]


def test_split_on_speech_max_len():
    one = voice()
    seg = one * 4
    speech = silence.detect_speech(seg)
    assert len(speech) == 4
    assert len(check_packed(seg, speech, 30000, 100)) == 1
    assert len(check_packed(seg, speech, 9000, 100)) == 2
    # one stretch of speech longer than max_len, and max_len under keep_silence and min_speech_len
    for max_len in (700, 90):
        ranges = check_packed(one, silence.detect_speech(one), max_len, 100)
        assert len(ranges) > 2
    assert silence.split_on_speech(AudioSegment.silent(3000), max_len=1000) == []
    for bad in (0, -1):
        with pytest.raises(ValueError):
            silence.split_on_speech(seg, max_len=bad)
