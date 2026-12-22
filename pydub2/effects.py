from __future__ import annotations

import sys
import math
import array
from .utils import (
    _audioop_for,
    db_to_float,
    ratio_to_db,
    register_pydub_effect,
    make_chunks,
    get_min_max_value,
    overrides,
    check_rate
)
import _pydub2
from .silence import split_on_silence
from .exceptions import TooManyMissingFrames, InvalidDuration
from typing import TYPE_CHECKING, Any, Callable, Optional, Tuple, TypeVar

if TYPE_CHECKING:
    from .audio_segment import AudioSegment

# a subclass of AudioSegment gets its own type back
_S = TypeVar("_S", bound="AudioSegment")

if sys.version_info >= (3, 0):
    xrange = range


@register_pydub_effect
def apply_mono_filter_to_each_channel(seg: _S, filter_fn: Callable[[AudioSegment], AudioSegment]) -> _S:
    """Runs filter_fn on each channel as a mono segment and puts the channels back together."""
    n_channels = seg.channels

    channel_segs = [filter_fn(channel_seg) for channel_seg in seg.split_to_mono()]

    out_data = seg.get_array_of_samples()
    for channel_i, channel_seg in enumerate(channel_segs):
        samples = channel_seg.get_array_of_samples()
        # one slice assignment does what the loop below does when the lengths and types match
        if type(samples) is type(out_data) is array.array and samples.typecode == out_data.typecode and \
                type(n_channels) is int and n_channels > 0 and \
                len(samples) == len(range(channel_i, len(out_data), n_channels)):
            out_data[channel_i::n_channels] = samples
            continue
        for sample_i, sample in enumerate(samples):
            index = (sample_i * n_channels) + channel_i
            out_data[index] = sample

    return seg._spawn(out_data)


@register_pydub_effect
def normalize(seg: _S, headroom: float = 0.1, target_lufs: Optional[float] = None) -> _S:
    """
    headroom is how close to the maximum volume to boost the signal up to (specified in dB)
    target_lufs, when given, sets the integrated loudness instead of the peak
    """
    peak_sample_val = seg.max
    
    # if the max is 0, this audio segment is silent, and can't be normalized
    if peak_sample_val == 0:
        return seg

    target_peak = seg.max_possible_amplitude * db_to_float(-headroom)

    needed_boost = ratio_to_db(target_peak / peak_sample_val)
    if target_lufs is not None:
        rate = check_rate(seg.frame_rate, "measure loudness")
        current = _pydub2.loudness(seg.raw_data, rate, seg.channels, seg.sample_width)
        if current == -math.inf:
            # under 400 ms or -70 LUFS there is no integrated loudness. The clip in a loop, lifted to the peak, has one
            loud = seg.apply_gain(needed_boost)
            loops = -(-2 * rate * seg.frame_width // (5 * len(seg._data)))
            current = _pydub2.loudness(bytes(loud._data) * loops, rate, seg.channels, seg.sample_width) - needed_boost
        # like loudness tools, never lift the peak past full scale minus headroom
        needed_boost = min(target_lufs - current, needed_boost)
    return seg.apply_gain(needed_boost)


@register_pydub_effect
def speedup(seg: _S, playback_speed: float = 1.5, chunk_size: int = 150, crossfade: int = 25) -> _S:
    """
    Plays playback_speed times faster at the same pitch by cutting a piece out after every chunk_size ms and
    crossfading the cuts. time_stretch sounds smoother.
    """
    # we will keep audio in 150ms chunks since one waveform at 20Hz is 50ms long
    # (20 Hz is the lowest frequency audible to humans)

    # portion of AUDIO TO KEEP. if playback speed is 1.25 we keep 80% (0.8) and
    # discard 20% (0.2)
    atk = 1.0 / playback_speed

    if playback_speed < 2.0:
        # throwing out more than half the audio - keep 50ms chunks
        ms_to_remove_per_chunk = int(chunk_size * (1 - atk) / atk)
    else:
        # throwing out less than half the audio - throw out 50ms chunks
        ms_to_remove_per_chunk = int(chunk_size)
        chunk_size = int(atk * chunk_size / (1 - atk))

    # the crossfade cannot be longer than the amount of audio we're removing
    crossfade = min(crossfade, ms_to_remove_per_chunk - 1)

    # DEBUG
    #print("chunk: {0}, rm: {1}".format(chunk_size, ms_to_remove_per_chunk))

    length = chunk_size + ms_to_remove_per_chunk
    # the same number of chunks make_chunks cuts
    count = int(math.ceil(len(seg) / float(length)))
    if count < 2:
        raise Exception("Could not speed up AudioSegment, it was too short {2:0.2f}s for the current settings:\n{0}ms chunks at {1:0.1f}x speedup".format(
            chunk_size, playback_speed, seg.duration_seconds))

    # we'll actually truncate a bit less than we calculated to make up for the
    # crossfade between chunks
    ms_to_remove_per_chunk -= crossfade

    # we don't want to truncate the last chunk since it is not guaranteed to be
    # the full chunk length
    out = seg[:length][:-ms_to_remove_per_chunk]
    if crossfade < 0 or overrides(out, "append", "__add__"):
        chunks = [out] + [seg[i * length:(i + 1) * length][:-ms_to_remove_per_chunk] for i in range(1, count - 1)]
        last_chunk = seg[(count - 1) * length:count * length]
        # pydub fades 0 ms at the first append and divides by zero
        if crossfade < 0 and len(chunks) > 1 and (not len(out[-crossfade:]) or not len(chunks[1][:crossfade])):
            raise ZeroDivisionError("division by zero")
        for chunk in chunks[1:]:
            out = out.append(chunk, crossfade=crossfade)
        return out + last_chunk

    # same as chaining out.append(chunk, crossfade) but only the tail of the
    # output is touched each time, appending to a growing copy is quadratic
    if crossfade > len(out) and count > 2:
        raise ValueError("Crossfade is longer than the original AudioSegment ({}ms > {}ms)".format(
            crossfade, len(out)))
    width = out.frame_width
    rate = out.frame_rate / 1000.0
    pieces = [out._data]
    size = len(out._data)
    for i in range(1, count - 1):
        # a chunk is a view of seg, so the pieces are the only copy of what is kept
        chunk = seg._view(i * length, (i + 1) * length)._view(None, -ms_to_remove_per_chunk)
        if crossfade > len(chunk):
            raise ValueError("Crossfade is longer than the appended AudioSegment ({}ms > {}ms)".format(
                crossfade, len(chunk)))
        if not crossfade:
            pieces.append(chunk._data)
            size += len(chunk._data)
            continue
        ms = round(1000 * (size // width / out.frame_rate))
        start = int((ms - crossfade) * rate) * width
        end = int(ms * rate) * width
        tail: Any = []
        while size > start:
            piece = pieces.pop()
            size -= len(piece)
            tail.insert(0, piece)
        tail = tail[0] if len(tail) == 1 else b"".join(tail)
        pieces.append(tail[:start - size])
        tail = bytes(tail[start - size:end - size])
        size = start
        # slicing pads with silence when the output is a frame short
        tail += b"\0" * (end - start - len(tail))
        xf = out._spawn(tail).fade(to_gain=-120, start=0, end=float('inf'))
        xf *= chunk[:crossfade].fade(from_gain=-120, start=0, end=float('inf'))
        for data in (xf._data, chunk._piece(crossfade, None)):
            pieces.append(data)
            size += len(data)

    pieces.append(seg._view((count - 1) * length, count * length)._data)
    return out._spawn(pieces)


@register_pydub_effect
def time_stretch(seg: _S, rate: float) -> _S:
    """
    rate 2.0 plays twice as fast and 0.5 at half speed, the pitch stays the same
    """
    # not x <= rate <= y is also true for nan
    if not 0.25 <= rate <= 4:
        raise ValueError("rate must be between 0.25 and 4")
    if rate == 1 or not seg._data:
        return seg
    return seg._spawn(_pydub2.stretch(seg._data, round(seg.frame_rate), seg.channels, seg.sample_width, float(rate)))


_MAX_FRAMES = 2 ** 31 - 1


@register_pydub_effect
def pitch_shift(seg: _S, semitones: float) -> _S:
    """
    moves the pitch by semitones (12 is an octave up), the length stays the same
    """
    if not -24 <= semitones <= 24:
        raise ValueError("semitones must be between -24 and 24")
    if semitones == 0 or not seg._data:
        return seg
    ratio = 2 ** (semitones / 12.0)
    # the resampler below takes frame counts as int rates
    if max(1, ratio) * len(seg._data) // seg.frame_width + 2 > _MAX_FRAMES:
        raise ValueError("the audio is too long for pitch_shift")
    data = _pydub2.stretch(seg._data, round(seg.frame_rate), seg.channels, seg.sample_width, 1 / ratio)
    n, m = len(seg._data) // seg.frame_width, len(data) // seg.frame_width
    if not m:
        # one or two frames stretched to nothing, there is no pitch to move
        return seg
    # frame counts as rates bring it back to n frames. one frame more and cut, the resampler can leave the last one at 0
    data = _pydub2.resample(data, m, seg.channels, seg.sample_width, n + 1)
    return seg._spawn(data[:n * seg.frame_width])


def _shelf(seg, gain_db, freq, high):
    rate = check_rate(seg.frame_rate, "change the bass or treble")
    if not -60 <= gain_db <= 60:
        raise ValueError("gain_db must be between -60 and 60")
    if not seg._data:
        return seg  # AudioSegment.empty() has a rate of 1
    if not 0 < freq < rate / 2:
        raise ValueError("freq must be between 0 and half the frame rate")
    if gain_db == 0 or not seg._data:
        return seg
    # the shelf of the audio eq cookbook by Robert Bristow-Johnson with a slope of 1, turned around for the treble
    a, w = 10 ** (gain_db / 40), 2 * math.pi * freq / rate
    c, alpha, s = math.cos(w) * (-1 if high else 1), math.sin(w) / math.sqrt(2), -1 if high else 1
    r = 2 * math.sqrt(a) * alpha
    b0, b1, b2 = a * (a + 1 - (a - 1) * c + r), s * 2 * a * (a - 1 - (a + 1) * c), a * (a + 1 - (a - 1) * c - r)
    a0, a1, a2 = a + 1 + (a - 1) * c + r, s * -2 * (a - 1 + (a + 1) * c), a + 1 + (a - 1) * c - r
    data = seg._data[:len(seg._data) // seg.frame_width * seg.frame_width]
    return seg._spawn(_pydub2.biquad(data, seg.sample_width, seg.channels, [b0 / a0, b1 / a0, b2 / a0], [a1 / a0, a2 / a0]))


@register_pydub_effect
def bass(seg: _S, gain_db: float, freq: float = 100) -> _S:
    """
    Turns everything below about freq Hz up by gain_db, or down when it is negative. What gets louder than full scale
    clips, seg.apply_gain(-gain_db) first makes room.
    """
    return _shelf(seg, gain_db, freq, False)


@register_pydub_effect
def treble(seg: _S, gain_db: float, freq: float = 3000) -> _S:
    """Turns everything above about freq Hz up by gain_db, or down when it is negative. It can clip like bass."""
    return _shelf(seg, gain_db, freq, True)


@register_pydub_effect
def strip_silence(seg: _S, silence_len: int = 1000, silence_thresh: float = -16, padding: int = 100) -> _S:
    """
    Cuts silence longer than silence_len ms out of the audio. What is left keeps padding ms of silence on each side
    and is joined with a crossfade of padding / 2 ms. silence_thresh is in dBFS.
    """
    if padding > silence_len:
        raise InvalidDuration("padding cannot be longer than silence_len")

    chunks = split_on_silence(seg, silence_len, silence_thresh, padding)
    crossfade = padding / 2

    if not len(chunks):
        return seg[0:0]

    seg = chunks[0]
    for chunk in chunks[1:]:
        seg = seg.append(chunk, crossfade=crossfade)

    return seg


@register_pydub_effect
def compress_dynamic_range(seg: _S, threshold: float = -20.0, ratio: float = 4.0, attack: float = 5.0,
                           release: float = 50.0) -> _S:
    """
    Keyword Arguments:
        
        threshold - default: -20.0
            Threshold in dBFS. default of -20.0 means -20dB relative to the
            maximum possible volume. 0dBFS is the maximum possible value so
            all values for this argument sould be negative.

        ratio - default: 4.0
            Compression ratio. Audio louder than the threshold will be 
            reduced to 1/ratio the volume. A ratio of 4.0 is equivalent to
            a setting of 4:1 in a pro-audio compressor like the Waves C1.
        
        attack - default: 5.0
            Attack in milliseconds. How long it should take for the compressor
            to kick in once the audio has exceeded the threshold.

        release - default: 50.0
            Release in milliseconds. How long it should take for the compressor
            to stop compressing after the audio has falled below the threshold.

    
    For an overview of Dynamic Range Compression, and more detailed explanation
    of the related terminology, see: 

        http://en.wikipedia.org/wiki/Dynamic_range_compression
    """

    thresh_rms = seg.max_possible_amplitude * db_to_float(threshold)
    
    look_frames = int(seg.frame_count(ms=attack))
    attack_frames = seg.frame_count(ms=attack)
    release_frames = seg.frame_count(ms=release)
    if overrides(seg, "frame_count", "get_sample_slice", "get_frame", "rms"):
        output = []
        attenuation = 0.0
        for i in xrange(int(seg.frame_count())):
            rms_now = seg.get_sample_slice(i - look_frames, i).rms
            max_attenuation = (1 - (1.0 / ratio)) * (0.0 if rms_now == 0 else max(ratio_to_db(rms_now / thresh_rms), 0))
            attenuation_inc = max_attenuation / attack_frames
            attenuation_dec = max_attenuation / release_frames
            if rms_now > thresh_rms and attenuation <= max_attenuation:
                attenuation = min(attenuation + attenuation_inc, max_attenuation)
            else:
                attenuation = max(attenuation - attenuation_dec, 0)
            frame = seg.get_frame(i)
            if attenuation != 0.0:
                frame = _pydub2.mul(frame, seg.sample_width, db_to_float(-attenuation))
            output.append(frame)
        return seg._spawn(data=b''.join(output))
    n = int(seg.frame_count())
    if not n:
        return seg._spawn(data=b"")
    # pydub raises on a zero in these
    (1.0 / ratio, 0 / attack_frames, 0 / release_frames)
    data = _pydub2.compress(seg._data[:n * seg.frame_width], seg.sample_width, seg.channels, thresh_rms, ratio,
                            attack_frames, release_frames, max(-1, min(look_frames, n)))
    return seg._spawn(data=data)


# Invert the phase of the signal.

@register_pydub_effect

def invert_phase(seg: _S, channels: Tuple[int, int] = (1, 1)) -> _S:
    """
    channels- specifies which channel (left or right) to reverse the phase of.
    Note that mono AudioSegments will become stereo.
    """
    if channels == (1, 1):
        inverted = _pydub2.mul(seg._data, seg.sample_width, -1.0)  
        return seg._spawn(data=inverted)
    
    else:
        if seg.channels == 2:
            left, right = seg.split_to_mono()
        else:
            raise Exception("Can't implicitly convert an AudioSegment with " + str(seg.channels) + " channels to stereo.")
            
        if channels == (1, 0):    
            left = left.invert_phase()
        else:
            right = right.invert_phase()
        
        return seg.from_mono_audiosegments(left, right)
        


# High and low pass filters based on implementation found on Stack Overflow:
#   http://stackoverflow.com/questions/13882038/implementing-simple-high-and-low-pass-filters-in-c

@register_pydub_effect
def low_pass_filter(seg: _S, cutoff: float) -> _S:
    """
        cutoff - Frequency (in Hz) where higher frequency signal will begin to
            be reduced by 6dB per octave (doubling in frequency) above this point
    """
    RC = 1.0 / (cutoff * 2 * math.pi)
    dt = 1.0 / seg.frame_rate

    alpha = dt / (RC + dt)

    if overrides(seg, "get_array_of_samples", "frame_count"):
        original = seg.get_array_of_samples()
        filtered = array.array(seg.array_type, original)
        last_val = [0] * seg.channels
        for i in range(seg.channels):
            last_val[i] = filtered[i] = original[i]
        for i in range(1, int(seg.frame_count())):
            for j in range(seg.channels):
                offset = (i * seg.channels) + j
                last_val[j] = last_val[j] + (alpha * (original[offset] - last_val[j]))
                filtered[offset] = int(last_val[j])
        return seg._spawn(data=filtered)

    return seg._spawn(data=_pydub2.lowpass(seg._data, seg.sample_width, seg.channels, alpha))


@register_pydub_effect
def high_pass_filter(seg: _S, cutoff: float) -> _S:
    """
        cutoff - Frequency (in Hz) where lower frequency signal will begin to
            be reduced by 6dB per octave (doubling in frequency) below this point
    """
    RC = 1.0 / (cutoff * 2 * math.pi)
    dt = 1.0 / seg.frame_rate

    alpha = RC / (RC + dt)

    if overrides(seg, "get_array_of_samples", "frame_count"):
        minval, maxval = get_min_max_value(seg.sample_width * 8)
        original = seg.get_array_of_samples()
        filtered = array.array(seg.array_type, original)
        last_val = [0] * seg.channels
        for i in range(seg.channels):
            last_val[i] = filtered[i] = original[i]
        for i in range(1, int(seg.frame_count())):
            for j in range(seg.channels):
                offset = (i * seg.channels) + j
                offset_minus_1 = ((i - 1) * seg.channels) + j
                last_val[j] = alpha * (last_val[j] + original[offset] - original[offset_minus_1])
                filtered[offset] = int(min(max(last_val[j], minval), maxval))
        return seg._spawn(data=filtered)

    return seg._spawn(data=_pydub2.highpass(seg._data, seg.sample_width, seg.channels, alpha))


@register_pydub_effect
def pan(seg: _S, pan_amount: float) -> _S:
    """
    pan_amount should be between -1.0 (100% left) and +1.0 (100% right)
    
    When pan_amount == 0.0 the left/right balance is not changed.
    
    Panning does not alter the *perceived* loundness, but since loudness
    is decreasing on one side, the other side needs to get louder to
    compensate. When panned hard left, the left channel will be 3dB louder.
    """
    if not -1.0 <= pan_amount <= 1.0:
        raise ValueError("pan_amount should be between -1.0 (100% left) and +1.0 (100% right)")
    
    max_boost_db = ratio_to_db(2.0)
    boost_db = abs(pan_amount) * max_boost_db
    
    boost_factor = db_to_float(boost_db)
    reduce_factor = db_to_float(max_boost_db) - boost_factor
    
    reduce_db = ratio_to_db(reduce_factor)
    
    # Cut boost in half (max boost== 3dB) - in reality 2 speakers
    #   do not sum to a full 6 dB.
    boost_db = boost_db / 2.0
    
    if pan_amount < 0:
        return seg.apply_gain_stereo(boost_db, reduce_db)
    else:
        return seg.apply_gain_stereo(reduce_db, boost_db)
        
    
@register_pydub_effect
def apply_gain_stereo(seg: _S, left_gain: float = 0.0, right_gain: float = 0.0) -> _S:
    """
    left_gain - amount of gain to apply to the left channel (in dB)
    right_gain - amount of gain to apply to the right channel (in dB)
    
    note: mono audio segments will be converted to stereo
    """
    w = seg.sample_width
    stereo = {'channels': 2, 'frame_width': 2 * w}
    # one pass per channel gives the bytes of the steps below
    if seg.channels == 1:
        return seg._spawn(data=_pydub2.tostereo(seg._data, w, db_to_float(left_gain), db_to_float(right_gain)),
                          overrides=stereo)
    if seg.channels == 2 and len(seg._data) % (2 * w) == 0 and not overrides(seg, "split_to_mono"):
        parts = [_pydub2.mul(_pydub2.channel(seg._data, w, 2, c), w, db_to_float(g))
                 for c, g in ((0, left_gain), (1, right_gain))]
        return seg._spawn(data=_pydub2.interleave(parts, w, len(seg._data) // (2 * w)), overrides=stereo)

    if seg.channels == 2:
        left, right = seg.split_to_mono()

    l_mult_factor = db_to_float(left_gain)
    r_mult_factor = db_to_float(right_gain)

    left_data = _pydub2.mul(left._data, left.sample_width, l_mult_factor)
    left_data = _pydub2.tostereo(left_data, left.sample_width, 1, 0)
    
    right_data = _pydub2.mul(right._data, right.sample_width, r_mult_factor)
    right_data = _pydub2.tostereo(right_data, right.sample_width, 0, 1)
    
    output = _pydub2.add(left_data, right_data, seg.sample_width)
    
    return seg._spawn(data=output,
                overrides={'channels': 2,
                           'frame_width': 2 * seg.sample_width})


if not TYPE_CHECKING:
    __getattr__ = _audioop_for(__name__)
