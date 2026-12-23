"""
Various functions for finding/manipulating silence in AudioSegments
"""
from __future__ import annotations

import itertools
import operator

import _pydub2

from .utils import check_rate, db_to_float, overrides
from typing import TYPE_CHECKING, Any, Iterable, List, cast, Literal, Optional, Tuple, TypeVar, Union, overload

if TYPE_CHECKING:
    from .audio_segment import AudioSegment

# a subclass of AudioSegment gets its own type back
_S = TypeVar("_S", bound="AudioSegment")


def _detect_silence_slow(audio_segment, min_silence_len, silence_thresh, seek_step):
    # the odd arguments the core refuses, done like pydub does
    seg_len = len(audio_segment)
    silence_thresh = db_to_float(silence_thresh) * audio_segment.max_possible_amplitude
    last_slice_start = seg_len - min_silence_len
    slice_starts = range(0, last_slice_start + 1, seek_step)
    if last_slice_start % seek_step:
        slice_starts = itertools.chain(slice_starts, [last_slice_start])

    silence_starts = [i for i in slice_starts if audio_segment[i:i + min_silence_len].rms <= silence_thresh]
    if not silence_starts:
        return []

    silent_ranges = []
    prev_i = silence_starts.pop(0)
    current_range_start = prev_i
    for silence_start_i in silence_starts:
        continuous = (silence_start_i == prev_i + seek_step)
        silence_has_gap = silence_start_i > (prev_i + min_silence_len)
        if not continuous and silence_has_gap:
            silent_ranges.append([current_range_start, prev_i + min_silence_len])
            current_range_start = silence_start_i
        prev_i = silence_start_i
    silent_ranges.append([current_range_start, prev_i + min_silence_len])
    return silent_ranges


def detect_silence(audio_segment: AudioSegment, min_silence_len: int = 1000, silence_thresh: float = -16,
                   seek_step: int = 1) -> List[List[int]]:
    """
    Returns a list of all silent sections [start, end] in milliseconds of audio_segment.
    Inverse of detect_nonsilent()

    audio_segment - the segment to find silence in
    min_silence_len - the minimum length for any silent section
    silence_thresh - the upper bound for how quiet is silent in dFBS
    seek_step - step size for interating over the segment in ms
    """
    seg_len = len(audio_segment)
    if seg_len < min_silence_len:
        return []
    seek_step = operator.index(seek_step)
    if seek_step == 0:
        raise ValueError("seek_step cant be 0")
    rate = audio_segment.frame_rate
    # pydub reads a partial last frame in the last window and audioop refuses it, the slow path does the same
    if seek_step < 0 or min_silence_len < 0 or not 0 <= rate < 2 ** 31 or not float(rate).is_integer() or overrides(
            audio_segment, "rms", "max_possible_amplitude", "__getitem__", "__init__", "_spawn") or \
            len(audio_segment.raw_data) % audio_segment.frame_width:
        return _detect_silence_slow(audio_segment, min_silence_len, silence_thresh, seek_step)
    whole = int(audio_segment.frame_count()) * audio_segment.frame_width
    # a step past the last start gives the same ranges and the core takes an int
    seek_step = min(seek_step, seg_len - min_silence_len + 1)
    return _pydub2.detect_silence(audio_segment.raw_data[:whole], int(rate),
                                  audio_segment.channels, audio_segment.sample_width,
                                  min_silence_len, float(silence_thresh), seek_step)


def detect_nonsilent(audio_segment: AudioSegment, min_silence_len: int = 1000, silence_thresh: float = -16,
                     seek_step: int = 1) -> List[List[int]]:
    """
    Returns a list of all nonsilent sections [start, end] in milliseconds of audio_segment.
    Inverse of detect_silence()

    audio_segment - the segment to find silence in
    min_silence_len - the minimum length for any silent section
    silence_thresh - the upper bound for how quiet is silent in dFBS
    seek_step - step size for interating over the segment in ms
    """
    silent_ranges = detect_silence(audio_segment, min_silence_len, silence_thresh, seek_step)
    len_seg = len(audio_segment)

    # if there is no silence, the whole thing is nonsilent
    if not silent_ranges:
        return [[0, len_seg]]

    # short circuit when the whole audio segment is silent
    if silent_ranges[0][0] == 0 and silent_ranges[0][1] == len_seg:
        return []

    prev_end_i = 0
    nonsilent_ranges = []
    for start_i, end_i in silent_ranges:
        nonsilent_ranges.append([prev_end_i, start_i])
        prev_end_i = end_i

    if end_i != len_seg:
        nonsilent_ranges.append([prev_end_i, len_seg])

    if nonsilent_ranges[0] == [0, 0]:
        nonsilent_ranges.pop(0)

    return nonsilent_ranges


@overload
def split_on_silence(audio_segment: _S, min_silence_len: int = ..., silence_thresh: float = ...,
                     keep_silence: Union[int, bool] = ..., seek_step: int = ...,
                     return_ranges: Literal[False] = ...) -> List[_S]: ...


@overload
def split_on_silence(audio_segment: _S, min_silence_len: int = ..., silence_thresh: float = ...,
                     keep_silence: Union[int, bool] = ..., seek_step: int = ..., *,
                     return_ranges: Literal[True]) -> List[Tuple[_S, Tuple[int, int]]]: ...


def split_on_silence(audio_segment: _S, min_silence_len: int = 1000, silence_thresh: float = -16,
                     keep_silence: Union[int, bool] = 100, seek_step: int = 1, return_ranges: bool = False) -> List[Any]:
    """
    Returns list of audio segments from splitting audio_segment on silent sections

    audio_segment - original pydub.AudioSegment() object

    min_silence_len - (in ms) minimum length of a silence to be used for
        a split. default: 1000ms

    silence_thresh - (in dBFS) anything quieter than this will be
        considered silence. default: -16dBFS

    keep_silence - (in ms or True/False) leave some silence at the beginning
        and end of the chunks. Keeps the sound from sounding like it
        is abruptly cut off.
        When the length of the silence is less than the keep_silence duration
        it is split evenly between the preceding and following non-silent
        segments.
        If True is specified, all the silence is kept, if False none is kept.
        default: 100ms

    seek_step - step size for interating over the segment in ms

    return_ranges - when True the list holds (chunk, (start, end)) with the
        position of the chunk in audio_segment in ms
    """

    output = detect_nonsilent(audio_segment, min_silence_len, silence_thresh, seek_step)
    return _cut_ranges(audio_segment, output, keep_silence, return_ranges)


def detect_speech(audio_segment: Union[AudioSegment, Iterable[AudioSegment]], threshold: float = 0.5,
                  min_speech_len: int = 250, min_silence_len: int = 100) -> List[List[int]]:
    """
    Returns a list of [start, end] in milliseconds where somebody is talking.
    audio_segment can also be the pieces of AudioSegment.stream(path), so a recording of any length is gone through
    in little memory. The pieces have to have the same rate, channels and sample width.
    """
    if hasattr(audio_segment, "raw_data"):
        seg = cast("AudioSegment", audio_segment)
        if not seg.raw_data:
            return []  # AudioSegment.empty() has a rate of 1
        rate = check_rate(seg.frame_rate, "detect speech")
        return _pydub2.detect_speech(seg.raw_data, rate, seg.channels, seg.sample_width,
                                     threshold, min_speech_len, min_silence_len)
    speech, kind = None, None
    for seg in audio_segment:
        if not seg.raw_data:
            continue
        if speech is None:
            kind = (check_rate(seg.frame_rate, "detect speech"), seg.channels, seg.sample_width)
            speech = _pydub2.Speech(*kind)
        elif (check_rate(seg.frame_rate, "detect speech"), seg.channels, seg.sample_width) != kind:
            raise ValueError("the pieces differ in rate, channels or sample width")
        speech.feed(seg.raw_data)
    return [] if speech is None else speech.finish(threshold, min_speech_len, min_silence_len)


@overload
def split_on_speech(audio_segment: _S, keep_silence: Union[int, bool] = ..., threshold: float = ...,
                    min_speech_len: int = ..., min_silence_len: int = ...,
                    return_ranges: Literal[False] = ..., max_len: Optional[int] = ...) -> List[_S]: ...


@overload
def split_on_speech(audio_segment: _S, keep_silence: Union[int, bool] = ..., threshold: float = ...,
                    min_speech_len: int = ..., min_silence_len: int = ..., *,
                    return_ranges: Literal[True], max_len: Optional[int] = ...) -> List[Tuple[_S, Tuple[int, int]]]: ...


def split_on_speech(audio_segment: _S, keep_silence: Union[int, bool] = 100, threshold: float = 0.5,
                    min_speech_len: int = 250, min_silence_len: int = 100, return_ranges: bool = False,
                    max_len: Optional[int] = None) -> List[Any]:
    """
    Like split_on_silence but the chunks are the parts where somebody is talking

    max_len - when given, neighbouring parts are packed into chunks of at most this many ms, keep_silence included,
        for speech-to-text. A full chunk ends at the longest pause that leaves it two thirds full or more. Speech that
        is longer by itself is cut where it is quietest, like in split_to_length. Padding that does not fit is shortened
    """
    if max_len is not None:
        max_len = operator.index(max_len)
        if max_len < 1:
            raise ValueError("max_len has to be 1 or more")
    if not hasattr(audio_segment, "raw_data"):
        raise TypeError("split_on_speech takes an AudioSegment and not %s, only detect_speech takes the pieces of a stream"
                        % type(audio_segment).__name__)
    output = detect_speech(audio_segment, threshold, min_speech_len, min_silence_len)
    return _cut_ranges(audio_segment, output, keep_silence, return_ranges, max_len)


@overload
def split_to_length(audio_segment: _S, max_len: int, min_len: Optional[int] = ...,
                    return_ranges: Literal[False] = ...) -> List[_S]: ...


@overload
def split_to_length(audio_segment: _S, max_len: int, min_len: Optional[int] = ..., *,
                    return_ranges: Literal[True]) -> List[Tuple[_S, Tuple[int, int]]]: ...


def split_to_length(audio_segment: _S, max_len: int, min_len: Optional[int] = None, return_ranges: bool = False) -> List[Any]:
    """
    Cuts the audio into pieces of min_len to max_len ms, for a model or a service that takes so much at a time. Each
    cut is where it is quietest, so in a pause when there is one. Nothing is left out, the pieces add up to the audio.

    max_len - the longest a piece can be, in ms
    min_len - the shortest, half of max_len when it is left out and at most that. No piece is under 200 ms (or half of
        max_len), so one pause is not cut twice. Only audio that is shorter itself gives a shorter piece
    return_ranges - when True the list holds (chunk, (start, end)) like in split_on_silence
    """
    max_len = operator.index(max_len)
    min_len = max_len // 2 if min_len is None else operator.index(min_len)
    if max_len < 1 or not 0 <= min_len <= max_len // 2:
        raise ValueError("max_len has to be 1 or more and min_len from 0 to half of it")
    min_len = max(min_len, min(200, max_len // 2))
    rate = round(check_rate(audio_segment.frame_rate, "split audio"))
    whole = audio_segment.raw_data[:len(audio_segment.raw_data) // audio_segment.frame_width * audio_segment.frame_width]
    total, at, ranges = len(audio_segment), 0, []
    while total - at > max_len:
        # the 200 ms around a cut have to be quiet, the stop in the middle of a word is shorter
        cut = _pydub2.quietest(whole, rate, audio_segment.channels, audio_segment.sample_width,
                               at + max(min_len, 1), min(at + max_len, total - min_len), 200)
        ranges.append((at, cut))
        at = cut
    # under half a ms len is 0 and there is still audio
    if total > at or (whole and not ranges):
        ranges.append((at, total))
    chunks = [audio_segment[start:end] for start, end in ranges]
    if chunks:
        # len is rounded to whole ms, the last piece has every frame that is left
        done = sum(len(chunk.raw_data) for chunk in chunks[:-1])
        chunks[-1] = audio_segment._spawn(whole[done:])
    return list(zip(chunks, ranges)) if return_ranges else chunks


def _cut_ranges(audio_segment, ranges, keep_silence, return_ranges=False, max_len=None):
    # from the itertools documentation
    def pairwise(iterable):
        "s -> (s0,s1), (s1,s2), (s2, s3), ..."
        a, b = itertools.tee(iterable)
        next(b, None)
        return zip(a, b)

    if isinstance(keep_silence, bool):
        keep_silence = len(audio_segment) if keep_silence else 0

    output_ranges = [
        [ start - keep_silence, end + keep_silence ]
        for (start,end) in ranges
    ]

    for range_i, range_ii in pairwise(output_ranges):
        last_end = range_i[1]
        next_start = range_ii[0]
        if next_start < last_end:
            range_i[1] = (last_end+next_start)//2
            range_ii[0] = range_i[1]

    output_ranges = [(max(start, 0), min(end, len(audio_segment))) for start, end in output_ranges]
    if max_len is not None:
        parts, spoken = [], 0  # (start, end, pause before it)
        for (speech_start, speech_end), (start, end) in zip(ranges, output_ranges):
            # padding goes when it does not fit, speech that is too long by itself keeps some for its soft ends
            spare = max_len - (speech_end - speech_start)
            spare = (spare if spare >= 0 else max_len) // 2
            start, end = max(start, speech_start - spare), min(end, speech_end + spare)
            pause, spoken = speech_start - spoken, speech_end
            if end - start > max_len:
                for _, (a, b) in split_to_length(audio_segment[start:end], max_len, return_ranges=True):
                    parts.append((start + a, start + b, pause))
                    pause = 0
            elif end > start:
                parts.append((start, end, pause))
        output_ranges, i = [], 0
        while i < len(parts):
            j = i + 1
            while j < len(parts) and parts[j][1] - parts[i][0] <= max_len:
                j += 1
            if j < len(parts):
                full = [k for k in range(i + 1, j + 1) if 3 * (parts[k - 1][1] - parts[i][0]) >= 2 * max_len]
                j = max(full, key=lambda k: (parts[k][2], k), default=j)
            output_ranges.append((parts[i][0], parts[j - 1][1]))
            i = j
    chunks = [audio_segment[start:end] for start, end in output_ranges]
    return list(zip(chunks, output_ranges)) if return_ranges else chunks


def detect_leading_silence(sound: AudioSegment, silence_threshold: float = -50.0, chunk_size: int = 10) -> int:
    """
    Returns the millisecond/index that the leading silence ends.

    audio_segment - the segment to find silence in
    silence_threshold - the upper bound for how quiet is silent in dFBS
    chunk_size - chunk size for interating over the segment in ms
    """
    trim_ms = 0 # ms
    assert chunk_size > 0 # to avoid infinite loop
    while sound[trim_ms:trim_ms+chunk_size].dBFS < silence_threshold and trim_ms < len(sound):
        trim_ms += chunk_size

    # if there is no end it should return the length of the segment
    return min(trim_ms, len(sound))


