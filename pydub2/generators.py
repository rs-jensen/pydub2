"""
Each generator will return float samples from -1.0 to 1.0, which can be 
converted to actual audio with 8, 16, 24, or 32 bit depth using the
SiganlGenerator.to_audio_segment() method (on any of it's subclasses).

See Wikipedia's "waveform" page for info on some of the generators included 
here: http://en.wikipedia.org/wiki/Waveform
"""

from __future__ import annotations

import io
import math
import array
import itertools
import random

import _pydub2
from typing import Any, Iterator
from .audio_segment import AudioSegment
from .utils import (
    db_to_float,
    get_frame_width,
    get_array_type,
    get_min_max_value
)



class SignalGenerator(object):
    def __init__(self, sample_rate: int = 44100, bit_depth: int = 16) -> None:
        self.sample_rate = sample_rate
        self.bit_depth = bit_depth

    def to_audio_segment(self, duration: float = 1000.0, volume: float = 0.0) -> AudioSegment:
        """
        Duration in milliseconds
            (default: 1 second)
        Volume in DB relative to maximum amplitude
            (default 0.0 dBFS, which is the maximum value)
        """
        minval, maxval = get_min_max_value(self.bit_depth)
        sample_width = get_frame_width(self.bit_depth)
        array_type = get_array_type(self.bit_depth)

        gain = db_to_float(volume)
        sample_count = int(self.sample_rate * (duration / 1000.0))

        data = _wave(self, sample_count, maxval, gain, sample_width)
        if data is None:
            sample_data = itertools.islice((int(val * maxval * gain) for val in self.generate()), 0, sample_count)

            data = array.array(array_type, sample_data).tobytes()

        return AudioSegment(data=data, metadata={
            "channels": 1,
            "sample_width": sample_width,
            "frame_rate": self.sample_rate,
            "frame_width": sample_width,
        })

    def generate(self) -> Iterator[float]:
        raise NotImplementedError("SignalGenerator subclasses must implement the generate() method, and *should not* call the superclass implementation.")



def _wave(gen, count, top, gain, width):
    # the waves below in the core, the same samples as their loops in python. None when the loop has to run, also to raise
    kind = type(gen).generate
    if type(count) is not int or count < 0 or type(top) is not int or type(gain) is not float or width not in (1, 2, 4) \
            or array.array(get_array_type(width * 8)).itemsize != width:
        return None
    try:
        if kind is Sine.generate:
            args = (0, (gen.freq * 2 * math.pi) / gen.sample_rate, 0.0, 0.0)
        elif kind is Pulse.generate:
            cycle = gen.sample_rate / float(gen.freq)
            args = (1, cycle, cycle * gen.duty_cycle, 0.0)
        elif kind is Sawtooth.generate:
            cycle = gen.sample_rate / float(gen.freq)
            mid = cycle * gen.duty_cycle
            args = (2, cycle, mid, cycle - mid)
        elif kind is WhiteNoise.generate and gain <= 1.0 and random.random == random._inst.random \
                and random.getrandbits == random._inst.getrandbits:
            # random.random() takes two 32 bit words, getrandbits gives the same words in order. Below 1.0 no sample
            # is out of range, so the state is only used when the samples are made
            out = io.BytesIO()  # gives its buffer away, joining a list held the noise twice
            for at in range(0, count, 1 << 16):
                k = min(1 << 16, count - at)
                out.write(_pydub2.wave(3, k, 0.0, 0.0, 0.0, top, gain, width, random.getrandbits(64 * k).to_bytes(8 * k, "little")))
            return out.getvalue()
        else:
            return None
    except Exception:
        return None
    if not all(type(a) is float for a in args[1:]):
        return None
    return _pydub2.wave(args[0], count, *args[1:], top, gain, width, b"")


class Sine(SignalGenerator):
    def __init__(self, freq: float, **kwargs: Any) -> None:
        super(Sine, self).__init__(**kwargs)
        self.freq = freq

    def generate(self) -> Iterator[float]:
        sine_of = (self.freq * 2 * math.pi) / self.sample_rate
        sample_n = 0
        while True:
            yield math.sin(sine_of * sample_n)
            sample_n += 1



class Pulse(SignalGenerator):
    def __init__(self, freq: float, duty_cycle: float = 0.5, **kwargs: Any) -> None:
        super(Pulse, self).__init__(**kwargs)
        self.freq = freq
        self.duty_cycle = duty_cycle

    def generate(self) -> Iterator[float]:
        sample_n = 0

        # in samples
        cycle_length = self.sample_rate / float(self.freq)
        pulse_length = cycle_length * self.duty_cycle

        while True:
            if (sample_n % cycle_length) < pulse_length:
                yield 1.0
            else:
                yield -1.0
            sample_n += 1



class Square(Pulse):
    def __init__(self, freq: float, **kwargs: Any) -> None:
        kwargs['duty_cycle'] = 0.5
        super(Square, self).__init__(freq, **kwargs)



class Sawtooth(SignalGenerator):
    def __init__(self, freq: float, duty_cycle: float = 1.0, **kwargs: Any) -> None:
        super(Sawtooth, self).__init__(**kwargs)
        self.freq = freq
        self.duty_cycle = duty_cycle

    def generate(self) -> Iterator[float]:
        sample_n = 0

        # in samples
        cycle_length = self.sample_rate / float(self.freq)
        midpoint = cycle_length * self.duty_cycle
        ascend_length = midpoint
        descend_length = cycle_length - ascend_length

        while True:
            cycle_position = sample_n % cycle_length
            if cycle_position < midpoint:
                yield (2 * cycle_position / ascend_length) - 1.0
            else:
                yield 1.0 - (2 * (cycle_position - midpoint) / descend_length)
            sample_n += 1



class Triangle(Sawtooth):
    def __init__(self, freq: float, **kwargs: Any) -> None:
        kwargs['duty_cycle'] = 0.5
        super(Triangle, self).__init__(freq, **kwargs)


class WhiteNoise(SignalGenerator):
    def generate(self) -> Iterator[float]:
        while True:
            yield (random.random() * 2) - 1.0
