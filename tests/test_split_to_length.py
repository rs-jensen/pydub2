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


def test_a_small_min_len_does_not_cut_a_pause_twice():
    seg = AudioSegment.from_numpy(0.3 * np.random.default_rng(4).standard_normal(441000), 44100)
    quiet = seg[:600] + AudioSegment.silent(100, 44100) + seg[700:]
    for s in (seg, quiet):
        ranges = [r for _, r in split_to_length(s, 1000, 0, return_ranges=True)]
        assert all(200 <= b - a <= 1000 for a, b in ranges)
    assert split_to_length(quiet, 1000, 0, return_ranges=True)[0][1][1] in range(600, 701)


@pytest.mark.parametrize("frames,rate", [(220750, 44100), (66157, 22050), (44101, 44100.5), (9999, 11025)])
def test_every_frame_is_in_a_piece(frames, rate):
    seg = AudioSegment(np.random.default_rng(5).bytes(frames * 2), sample_width=2, channels=1, frame_rate=rate)
    pieces = split_to_length(seg, 300)
    assert b"".join(p.raw_data for p in pieces) == seg.raw_data


def test_a_loud_recording_without_pauses_and_silence():
    seg = AudioSegment.silent(10000, 8000)
    assert [len(p) for p in split_to_length(seg, 4000)][0] == 3000  # the middle of what is allowed
    seg = AudioSegment.from_numpy(np.full(80000, 9000, np.int16), 8000)
    assert sum(map(len, split_to_length(seg, 4000))) == 10000


def test_audio_too_short_to_round_to_a_ms_is_a_piece():
    assert split_to_length(AudioSegment.empty(), 1000) == []
    seg = AudioSegment(b"\x01\x02" * 3, sample_width=2, channels=1, frame_rate=48000)
    assert len(seg) == 0
    assert [p.raw_data for p in split_to_length(seg, 1000)] == [seg.raw_data]


@pytest.mark.parametrize("args", [(0,), (-5,), (100, 51), (100, -1)])
def test_bad_lengths(args):
    with pytest.raises(ValueError):
        split_to_length(AudioSegment.silent(1000), *args)
