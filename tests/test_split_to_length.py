import numpy as np
import pytest

from pydub2 import AudioSegment
from pydub2.silence import split_to_length


def talk(*lengths, rate=16000, noise=0.0):
    # bursts of a tone of each length with 400 ms of pause between them
    r = np.random.default_rng(1)
    parts = []
    for ms in lengths:
        parts += [0.5 * np.sin(np.arange(rate * ms // 1000) * 0.2), np.zeros(rate * 400 // 1000)]
    x = np.concatenate(parts)
    return AudioSegment.from_numpy(x + noise * r.standard_normal(len(x)), rate)


@pytest.mark.parametrize("noise", [0.0, 0.02])
def test_cuts_in_the_pauses(noise):
    seg = talk(1900, 2500, 1200, 3000, 2200, 900, noise=noise)
    pauses, at = [], 0
    for ms in (1900, 2500, 1200, 3000, 2200, 900):
        pauses.append((at + ms, at + ms + 400))
        at += ms + 400
    got = split_to_length(seg, 6000, return_ranges=True)
    ranges = [r for _, r in got]
    assert len(ranges) > 2
    for start, end in ranges[:-1]:
        assert any(a + 50 <= end <= b - 50 for a, b in pauses), (end, pauses)
        assert 3000 <= end - start <= 6000
    # nothing is lost
    assert sum((c for c, _ in got), seg[:0]) == seg


@pytest.mark.parametrize("ms,max_len,min_len", [(0, 100, None), (99, 100, None), (100, 100, 50), (101, 100, 50), (1501, 500, 250),
                                                (10000, 333, 0), (7, 1, 0), (1000, 30000, None)])
def test_lengths(ms, max_len, min_len):
    seg = AudioSegment.from_numpy(np.random.default_rng(2).integers(-9000, 9000, (ms * 44100 // 1000, 2), np.int16), 44100)
    pieces = split_to_length(seg, max_len, min_len)
    low = max_len // 2 if min_len is None else min_len
    assert b"".join(p.raw_data for p in pieces) == seg.raw_data
    assert all(len(p) <= max_len for p in pieces)
    if len(seg) >= low:
        assert all(len(p) >= low for p in pieces)


def test_a_loud_recording_without_pauses_and_silence():
    seg = AudioSegment.silent(10000, 8000)
    assert [len(p) for p in split_to_length(seg, 4000)][0] == 3000  # the middle of what is allowed
    seg = AudioSegment.from_numpy(np.full(80000, 9000, np.int16), 8000)
    assert sum(map(len, split_to_length(seg, 4000))) == 10000


@pytest.mark.parametrize("args", [(0,), (-5,), (100, 51), (100, -1)])
def test_bad_lengths(args):
    with pytest.raises(ValueError):
        split_to_length(AudioSegment.silent(1000), *args)
