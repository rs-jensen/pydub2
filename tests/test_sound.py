import numpy as np
import pytest

from pydub2 import AudioSegment


def noise(ms, seed, rate=44100, channels=2, width=2):
    x = np.random.default_rng(seed).integers(-2 ** 28, 2 ** 28, (rate * ms // 1000, channels), np.int32)
    return AudioSegment.from_numpy(x, rate).set_sample_width(width)


@pytest.mark.parametrize("width", [1, 2, 4])
def test_equal_power_keeps_the_loudness(width):
    a, b = noise(2000, 1, width=width), noise(2000, 2, width=width)
    both, plain = a.append(b, 1000, equal_power=True), a.append(b, 1000)
    assert len(both) == len(plain) == 3000
    assert abs(both[1450:1550].dBFS - a.dBFS) < 0.4
    assert plain[1450:1550].dBFS < a.dBFS - 2  # what it is for
    assert both[:1000] == a[:1000] and both[2000:] == b[1000:]
    # it starts as the first sound and ends as the second
    d = np.array(both[1000:1001].get_array_of_samples(), float) - np.array(a[1000:1001].get_array_of_samples())
    assert np.abs(d).max() <= 0.01 * a.max_possible_amplitude


def test_equal_power_clips_and_takes_odd_input():
    loud = AudioSegment.from_numpy(np.full((4410, 2), 32767, np.int16), 44100)
    assert max(loud.append(loud, 50, equal_power=True).get_array_of_samples()) == 32767
    a, b = noise(300, 1, 44101), noise(300, 2, 22050, 1, 1)
    assert a.append(b, 99.7, equal_power=True).frame_rate == 44101
    assert a.append(b, 0, equal_power=True) == a + b
    with pytest.raises(ValueError, match="longer"):
        a.append(b, 500, equal_power=True)


def gain_at(seg, out, freq):
    f = np.fft.rfftfreq(int(seg.frame_count()), 1 / seg.frame_rate)
    near = np.abs(f - freq) < freq * 0.05
    p = [np.mean(np.abs(np.fft.rfft(s.to_numpy()[:, 0].astype(float)))[near] ** 2) for s in (seg, out)]
    return 10 * np.log10(p[1] / p[0])


@pytest.mark.parametrize("gain", [6, -9])
@pytest.mark.parametrize("width", [2, 4])
def test_bass_and_treble(gain, width):
    seg = noise(5000, 3, width=width)
    low, high = seg.bass(gain, 200), seg.treble(gain, 4000)
    for out, at, other, mid in ((low, 30, 5000, 200), (high, 18000, 300, 4000)):
        assert abs(gain_at(seg, out, at) - gain) < 0.4
        assert abs(gain_at(seg, out, other)) < 0.2
        assert abs(gain_at(seg, out, mid) - gain / 2) < 0.5
        # an octave past the middle the slope is that of the cookbook's analog shelf with a slope of 1
        a, s = 10 ** (gain / 40), 2j
        want = 20 * np.log10(abs(a * (s * s + (2 * a) ** 0.5 * s + a) / (a * s * s + (2 * a) ** 0.5 * s + 1)))
        assert abs(gain_at(seg, out, mid * 2 if out is low else mid / 2) - want) < 0.2
        assert len(out.raw_data) == len(seg.raw_data)


def test_bass_edges():
    seg = noise(100, 3, width=1)
    assert seg.bass(0) is seg and len(seg.treble(3)) == 100
    assert seg[:0].bass(3) == seg[:0]
    for args in ((61,), (3, 0), (3, 22050), (float("nan"),), (3, float("nan"))):
        with pytest.raises(ValueError):
            seg.bass(*args)
    loud = AudioSegment.from_numpy(np.full(44100, 30000, np.int16), 44100).bass(12)
    assert max(loud.get_array_of_samples()) == 32767 and min(loud.get_array_of_samples()) > 0


@pytest.mark.parametrize("name", ["Sine", "Square", "Pulse", "Sawtooth", "Triangle", "WhiteNoise"])
def test_generators_make_pydubs_samples_in_the_core(name):
    # the same samples and the same random state after, also where pydub raises
    pydub_generators = pytest.importorskip("pydub.generators")
    import random
    from pydub2 import generators

    def run(mod, freq, depth, rate, vol, kw):
        random.seed(5)
        try:
            cls = getattr(mod, name)
            g = cls(sample_rate=rate, bit_depth=depth, **kw) if name == "WhiteNoise" else cls(freq, sample_rate=rate, bit_depth=depth, **kw)
            s = g.to_audio_segment(234.5, vol)
            return s.raw_data, s.frame_rate, s.sample_width, random.random()
        except Exception as e:
            return type(e).__name__
    for freq in (440, 1.5, 100000, -300):
        for depth in (8, 16, 32):
            for rate in (8000, 3):
                for vol in (0.0, -6.0, 3.0):
                    for kw in ({}, {"duty_cycle": 0.0}, {"duty_cycle": 1.0}) if name in ("Pulse", "Sawtooth") else ({},):
                        args = freq, depth, rate, vol, kw
                        assert run(generators, *args) == run(pydub_generators, *args), args


def test_bass_and_treble_of_empty_audio():
    seg = AudioSegment.empty()
    assert seg.bass(3) == seg == seg.treble(3)
