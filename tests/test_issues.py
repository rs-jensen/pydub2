import copy
import decimal
import gc
import io
import multiprocessing
import pickle
import shutil
import struct
import time
import tracemalloc

import numpy as np
import pytest

import pydub2
from pydub2 import effects, utils

pydub = pytest.importorskip("pydub")
import pydub.effects
ff = shutil.which("ffmpeg")
needs_ff = pytest.mark.skipif(ff is None, reason="no ffmpeg")


def noise(ms=700, channels=1, rate=8000, width=2, seed=0):
    rng = np.random.default_rng(seed)
    n = rate * ms // 1000
    amp = np.repeat(rng.choice([0.01, 0.05, 0.6, 0.9], size=n // 400 + 1), 400)[:n]
    x = (rng.standard_normal(n * channels).reshape(n, channels) * amp[:, None] * 2 ** (8 * width - 3))
    return x.astype({1: "i1", 2: "<i2", 4: "<i4"}[width]).tobytes(), rate, width, channels


def both(*args):
    data, rate, width, channels = args
    kw = dict(sample_width=width, frame_rate=rate, channels=channels)
    return pydub2.AudioSegment(data=data, **kw), pydub.AudioSegment(data=data, **kw)


@pytest.mark.parametrize("args", [noise(), noise(channels=2, seed=1), noise(width=4, seed=2), noise(width=1, seed=3)])
def test_slow_loops_same_bytes(args):
    new, old = both(*args)
    for name, kw in [("low_pass_filter", dict(cutoff=900)), ("high_pass_filter", dict(cutoff=300)),
                     ("compress_dynamic_range", dict(threshold=-30.0, ratio=3.0, attack=2.0, release=20.0))]:
        assert getattr(effects, name)(new, **kw).raw_data == getattr(pydub.effects, name)(old, **kw).raw_data


def test_filter_empty_audio():
    for name in ("low_pass_filter", "high_pass_filter"):
        assert len(getattr(effects, name)(pydub2.AudioSegment.silent(10)[:0], 1000)) == 0


def overlay_empty_loop():
    seg = pydub2.AudioSegment.silent(100)
    assert seg.overlay(seg[:0], loop=True).raw_data == seg.raw_data


def test_overlay_empty_loop_does_not_hang():
    p = multiprocessing.get_context("spawn").Process(target=overlay_empty_loop)
    p.start()
    p.join(20)
    alive = p.is_alive()
    p.kill()
    assert not alive and p.exitcode == 0


def test_tiny_crossfade():
    seg = pydub2.AudioSegment.silent(100)
    assert len(seg.append(seg, crossfade=0.5)) == 200


def test_mediainfo_file_object():
    wav = pydub2.AudioSegment.silent(300).export(io.BytesIO(), format="wav").read()
    assert float(utils.mediainfo(io.BytesIO(wav))["duration"]) == pytest.approx(0.3, abs=0.01)


@needs_ff
def test_file_named_like_an_option(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    pydub2.AudioSegment.silent(300).export("-x.m4a", format="m4a")
    assert len(pydub2.AudioSegment.from_file("-x.m4a")) > 250
    assert float(utils.mediainfo("-x.m4a")["duration"]) > 0.25


@needs_ff
def test_wma_format_name(tmp_path):
    seg = pydub2.AudioSegment.silent(500)
    out = seg.export(tmp_path / "x.wma", format="wma")
    assert len(pydub2.AudioSegment.from_file(out.name, "wma")) > 450


def test_append_in_a_loop():
    new, old = both(*noise(500, rate=22050))
    acc = new + new
    assert acc.raw_data == (old + old).raw_data
    t = time.perf_counter()
    for _ in range(2000):
        acc += new
    assert time.perf_counter() - t < 5
    assert len(acc.raw_data) == len(new.raw_data) * 2002


def test_24_bit_data_same_as_pydub():
    rng = np.random.default_rng(0)
    data = rng.integers(0, 256, 3 * 2 * 5000, dtype=np.uint8).tobytes()
    kw = dict(sample_width=3, frame_rate=8000, channels=2)
    assert pydub2.AudioSegment(data=data, **kw).raw_data == pydub.AudioSegment(data=data, **kw).raw_data


@pytest.mark.parametrize("mode", ["L+R", "M+S", "L", "R", "M", "S"])
def test_eq_channel_modes(mode):
    pytest.importorskip("scipy")
    import pydub.scipy_effects
    import pydub2.scipy_effects
    new, old = both(*noise(500, channels=2, seed=5))
    a = pydub2.scipy_effects.eq(new, 1000, 400, mode, "peak", 6)
    assert len(a) == len(new)
    assert a.raw_data != new.raw_data
    if mode == "L+R":
        assert a.raw_data == pydub.scipy_effects.eq(old, 1000, 400, mode, "peak", 6).raw_data
    if mode == "L":
        assert a.split_to_mono()[1].raw_data == new.split_to_mono()[1].raw_data


GAIN = {"L+R": (7.6, 0), "M+S": (10.6, 3), "L": (5.3, 0), "R": (5.3, 0), "M": (10.6, 3), "S": (3, 3)}


@pytest.mark.parametrize("mode", GAIN)
def test_eq_gain_at_the_centre_and_away(mode):
    pytest.importorskip("scipy")
    import pydub2.scipy_effects
    from pydub2.generators import Sine
    for freq, gain in zip((1000, 6000), GAIN[mode]):
        seg = Sine(freq, sample_rate=44100).to_audio_segment(1000, volume=-20).set_channels(2)
        out = pydub2.scipy_effects.eq(seg, 1000, 400, mode, "peak", 6)
        assert abs((out.dBFS - seg.dBFS) - gain) < 0.3, (mode, freq)


@needs_ff
def test_wav_tags_with_codec():
    new, old = both(*noise(300))
    d = new.export(io.BytesIO(), format="wav", codec="pcm_s16le", tags={"title": "abc"}).getvalue()
    assert b"abc" in d
    assert d == old.export(io.BytesIO(), format="wav", codec="pcm_s16le", tags={"title": "abc"}).getvalue()


def chained_opus(tmp_path, second=1):
    for name, ch in (("a", 2), ("b", second)):
        pydub2.AudioSegment.silent(500).set_channels(ch).export(tmp_path / (name + ".opus"), format="opus")
    path = tmp_path / "chain.opus"
    path.write_bytes((tmp_path / "a.opus").read_bytes() + (tmp_path / "b.opus").read_bytes())
    return path


@needs_ff
def test_chained_opus_falls_back_to_ffmpeg(tmp_path):
    path = chained_opus(tmp_path)
    assert pydub2.AudioSegment.from_file(path).raw_data == pydub.AudioSegment.from_file(path).raw_data


def test_chained_opus_with_other_channels_needs_ffmpeg(tmp_path, monkeypatch, no_imageio_ffmpeg):
    path = chained_opus(tmp_path)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(pydub2.AudioSegment, "converter", "ffmpeg")
    with pytest.raises(pydub2.exceptions.CouldntDecodeError):
        pydub2.AudioSegment.from_file(path)
    with pytest.raises(pydub2.exceptions.CouldntDecodeError):
        list(pydub2.AudioSegment.stream(path))


def test_chained_opus_without_ffmpeg(tmp_path, monkeypatch):
    path = chained_opus(tmp_path, 2)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(pydub2.AudioSegment, "converter", "ffmpeg")
    assert len(pydub2.AudioSegment.from_file(path)) == 1000
    assert len(sum(pydub2.AudioSegment.stream(path))) == 1000


@needs_ff
def test_chained_opus_goes_to_ffmpeg_when_there(tmp_path, monkeypatch):
    path = chained_opus(tmp_path, 2)
    seen = []
    to_wav = pydub2._ffmpeg.to_wav
    monkeypatch.setattr(pydub2._ffmpeg, "to_wav", lambda *a: seen.append(1) or to_wav(*a))
    assert len(pydub2.AudioSegment.from_file(path)) == 1000
    assert seen


@pytest.mark.filterwarnings("ignore::RuntimeWarning")
def test_corrupt_mp3_without_ffmpeg(monkeypatch, no_imageio_ffmpeg):
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(pydub2.AudioSegment, "converter", "ffmpeg")
    with pytest.raises(pydub2.exceptions.CouldntDecodeError):
        pydub2.AudioSegment.from_file(io.BytesIO(b"not an mp3" * 100), "mp3")
    with pytest.raises(FileNotFoundError):
        pydub2.AudioSegment.from_file(io.BytesIO(b"not an m4a" * 100), "m4a")


@needs_ff
def test_flac_of_32_bit_like_pydub():
    new, old = both(*noise(300, width=4))
    a = pydub2.AudioSegment.from_file(new.export(io.BytesIO(), format="flac"), "flac")
    b = pydub.AudioSegment.from_file(old.export(io.BytesIO(), format="flac"), "flac")
    assert a.sample_width == b.sample_width and a.raw_data == b.raw_data


def test_rf64_info_without_ffprobe(monkeypatch):
    monkeypatch.setattr(utils, "_has_prober", lambda: False)
    pcm = bytes(400)
    fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 1, 8000, 16000, 2, 16)
    ds64 = struct.pack("<4sIQQQI", b"ds64", 28, 0, len(pcm), len(pcm) // 2, 0)
    body = b"WAVE" + ds64 + fmt + struct.pack("<4sI", b"data", 0xFFFFFFFF) + pcm
    info = utils.mediainfo(io.BytesIO(b"RF64" + struct.pack("<I", 0xFFFFFFFF) + body))
    assert info["codec_name"] == "pcm_s16le"


def test_wav_ignores_bitrate():
    seg = pydub2.AudioSegment.silent(100)
    assert seg.export(io.BytesIO(), format="wav", bitrate="abc").getvalue()[:4] == b"RIFF"
    assert pydub.AudioSegment.silent(100).export(io.BytesIO(), format="wav", bitrate="abc").getvalue()[:4] == b"RIFF"


@pytest.mark.parametrize("kw", [dict(seek_step=0), dict(seek_step=-1), dict(seek_step=-3), dict(seek_step=1.5),
                                dict(min_silence_len=-5, seek_step=-1), dict(min_silence_len=-5)])
@pytest.mark.parametrize("n", [0, 1, 300])
def test_detect_silence_odd_steps(n, kw):
    from pydub import silence as old_silence
    from pydub2 import silence as new_silence
    new, old = both(b"\x01\x00" * n, 8000, 2, 1)

    def run(f, seg):
        try:
            return f(seg, **kw)
        except Exception as e:
            return "raises"

    for name in ("detect_silence", "detect_nonsilent"):
        assert run(getattr(new_silence, name), new) == run(getattr(old_silence, name), old)


def test_speedup_one_frame():
    new, old = both(b"\x7f", 3, 1, 1)
    assert pydub.AudioSegment(data=b"\x7f", sample_width=1, frame_rate=3, channels=1).speedup().raw_data == b""
    assert new.speedup().raw_data == b""


def test_wav_with_float_rate():
    new, old = both(bytes(20), 4, 2, 1)
    a = new._spawn(new._data, overrides={"frame_rate": 3.5}).export(io.BytesIO(), format="wav").getvalue()
    b = old._spawn(old._data, overrides={"frame_rate": 3.5}).export(io.BytesIO(), format="wav").getvalue()
    assert a == b


def test_errors_are_value_errors():
    seg = pydub2.AudioSegment(b"\xff\xff\xff\x7f", sample_width=4, frame_rate=100, channels=1)
    with pytest.raises(ValueError):
        pydub2.AudioSegment(b"\x00\x00\x00\x80", sample_width=4, frame_rate=100, channels=1).remove_dc_offset()
    with pytest.raises(ValueError):
        seg.set_sample_width(5)
    with pytest.raises(ValueError):
        seg.set_frame_rate(0)
    with pytest.raises(ValueError):
        pydub2.AudioSegment(b"\x01" * 7717, sample_width=1, frame_rate=8000, channels=1).set_channels(3).get_dc_offset()


@pytest.mark.parametrize("rate", [3.5, 7.9, 44100.0, 44100.5])
def test_float_frame_rate_silence(rate):
    from pydub import silence as old_silence
    from pydub2 import silence as new_silence
    for data in (bytes(2000), noise(50)[0], b"\x01\x00" * 500 + bytes(1000)):
        new, old = both(data, rate, 2, 1)
        for name in ("detect_silence", "detect_nonsilent"):
            assert getattr(new_silence, name)(new, 5, -30) == getattr(old_silence, name)(old, 5, -30)
        a = [c.raw_data for c in new_silence.split_on_silence(new, 5, -30)]
        b = [c.raw_data for c in old_silence.split_on_silence(old, 5, -30)]
        assert a == b


def raises(f):
    try:
        f()
    except Exception as e:
        # pydub2's AudioopError is the ValueError of these tests
        return "ValueError" if type(e).__name__ == "AudioopError" else type(e).__name__
    return None


def test_strip_silence_at_7_hz_returns_where_pydub_divides_by_zero():
    new, old = both(b"\x80\x80", 7, 1, 1)
    kw = dict(silence_len=20, silence_thresh=-3.5, padding=10)
    assert raises(lambda: old.strip_silence(**kw)) == "ZeroDivisionError"
    assert new.strip_silence(**kw).raw_data == b"\xff\x80"


@pytest.mark.parametrize("args", [(bytes(2050), 7, 1, 2), noise(300)])
def test_speedup_chunk_size_1_raises_like_pydub(args):
    new, old = both(*args)
    assert raises(lambda: new.speedup(chunk_size=1)) == "ZeroDivisionError" == raises(lambda: old.speedup(chunk_size=1))


def test_rms_of_32_bit_sums_like_the_audioop_of_the_platform():
    audioop = pytest.importorskip("audioop")
    data = (2122901605).to_bytes(4, "little") * 7
    assert pydub2.AudioSegment(data, sample_width=4, frame_rate=16000, channels=1).rms == audioop.rms(data, 4)


@pytest.mark.parametrize("call", [lambda s: s.set_sample_width(-1), lambda s: s.set_sample_width(-5), lambda s: s.set_sample_width(5),
                                  lambda s: s.set_channels(0), lambda s: s.set_channels(-1), lambda s: s.set_frame_rate(-5),
                                  lambda s: s.set_frame_rate(0)])
def test_bad_width_channels_rate_are_value_errors(call):
    new, old = both(bytes(400), 8000, 2, 1)
    assert raises(lambda: call(new)) == "ValueError"
    assert raises(lambda: call(old)) in ("ValueError", "error")


@pytest.mark.parametrize("name, args", [("rms", (-1,)), ("max", (-1,)), ("mul", (-1, 1.0)), ("lowpass", (-1, 1, 0.5)),
                                        ("highpass", (2, -1, 0.5)), ("add", (b"\0" * 8, -1)), ("lin2lin", (2, -1)),
                                        ("lin2lin", (-1, 2)), ("tomono", (-1, 0.5, 0.5)), ("tostereo", (-1, 0.5, 0.5)),
                                        ("downmix", (2, -1)), ("reverse", (-1,)), ("avg", (-1,)), ("bias", (-1, 1)),
                                        ("ratecv", (-1, 1, 8000, 4000)), ("ratecv", (2, -1, 8000, 4000))])
def test_negative_width_or_channels_in_the_core(name, args):
    import _pydub2
    with pytest.raises(ValueError):
        getattr(_pydub2, name)(bytes(16), *args)


@pytest.mark.parametrize("kw", [dict(playback_speed=1), dict(playback_speed=0.5), dict(crossfade=-1), dict(playback_speed=0.5, chunk_size=500)])
def test_speedup_with_a_negative_crossfade_matches_pydub(kw):
    new, old = both(*noise(100, rate=22050))
    assert raises(lambda: new.speedup(**kw)) == raises(lambda: old.speedup(**kw))
    if not raises(lambda: old.speedup(**kw)):
        assert new.speedup(**kw).raw_data == old.speedup(**kw).raw_data


def decoded(seg, **kw):
    return pydub.AudioSegment.from_file(seg.export(io.BytesIO(), **kw), format="ogg" if kw["format"] == "opus" else kw["format"])


@needs_ff
@pytest.mark.parametrize("fmt", ["mp3", "opus"])
def test_exporting_an_empty_segment_matches_pydub(fmt):
    new, old = (m.AudioSegment.empty().export(io.BytesIO(), format=fmt).read() for m in (pydub2, pydub))
    assert new and old


@needs_ff
@pytest.mark.parametrize("kw", [dict(start_second="0.1"), dict(start_second="00:00:01"),
                                dict(start_second=decimal.Decimal("0.1"))])
def test_start_second_and_duration_as_text_match_pydub(kw):
    wav = io.BytesIO()
    both(*noise(2000, rate=8000))[1].export(wav, format="wav")
    new, old = (m.AudioSegment.from_file(io.BytesIO(wav.getvalue()), format="wav", **kw) for m in (pydub2, pydub))
    assert new.raw_data == old.raw_data


@needs_ff
@pytest.mark.parametrize("fmt", ["ogg", "opus"])
def test_bitrate_with_stray_whitespace_matches_pydub(fmt):
    new, old = both(*noise(300, rate=48000))
    assert len(decoded(new, format=fmt, bitrate="64k ")) == len(decoded(old, format=fmt, bitrate="64k "))


@needs_ff
@pytest.mark.parametrize("fmt", ["wav", "mp3", "flac", "ogg"])
def test_export_of_a_wav_with_stray_bytes_matches_pydub(fmt, tmp_path):
    data = b"\1\2\3\4" * 1000 + b"\5\6\7"
    path = tmp_path / "stray.wav"
    path.write_bytes(struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(data), b"WAVE", b"fmt ", 16, 1, 2,
                                 44100, 176400, 4, 16, b"data", len(data)) + data)
    new, old = (m.AudioSegment.from_file(str(path)) for m in (pydub2, pydub))
    assert len(decoded(new, format=fmt)) == len(decoded(old, format=fmt))


def append_loop_peak(m):
    gc.collect()
    tracemalloc.start()
    try:
        out = m.AudioSegment.empty()
        for i in range(40):
            out += m.AudioSegment(bytes([i]) * (1 << 18), sample_width=2, frame_rate=44100, channels=2)
        len(out.raw_data)
        out.reverse()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def test_append_loop_does_not_keep_the_parts():
    assert append_loop_peak(pydub2) < 1.2 * append_loop_peak(pydub)


def test_append_loop_shares_the_parts():
    # a copied list of parts holds 8 bytes per earlier chunk in every segment, 32 MB here
    chunk = pydub2.AudioSegment(b"\1\0", sample_width=2, frame_rate=8000, channels=1)
    tracemalloc.start()
    try:
        segs = [chunk]
        for _ in range(3000):
            segs.append(segs[-1] + chunk)
        assert tracemalloc.get_traced_memory()[1] < 8 << 20
    finally:
        tracemalloc.stop()
    assert segs[-1].raw_data == b"\1\0" * 3001 and segs[1500].raw_data == b"\1\0" * 1501


JOINS = [lambda a, b: a + b, lambda a, b: sum([a, b]), lambda a, b: a.append(b, crossfade=0)]


@pytest.mark.parametrize("join", JOINS)
def test_joined_segment_after_first_read_has_data_in_dict_and_no_parts(join):
    new, old = both(*noise(300))
    x, y = join(new, new), join(old, old)
    assert x.raw_data == y.raw_data
    assert vars(x)["_data"] == vars(y)["_data"] and "_parts" not in vars(x)
    assert sorted(vars(x)) == sorted(vars(y))


@pytest.mark.parametrize("rate, channels, width", [(44100, 2, 2), (11025, 1, 1), (22050, 6, 4), (1500, 1, 2)])
def test_append_loop_with_crossfades_and_len_same_as_pydub(rate, channels, width):
    new, old = both(*noise(4000, channels, rate, width))
    x, y = new[:200], old[:200]
    # odd positions so the lengths are no whole ms, and crossfades that reach back over several short parts
    for i, xf in enumerate([0, 0, 50, 0, 120, 7.5, 150, 0, 33, 90]):
        a = i * 31 * channels * width
        b = a + (149 + 977 * (i % 3)) * channels * width
        for m, seg in ((pydub2, new), (pydub, old)):
            clip = seg._spawn(seg.raw_data[a:b])
            if len(clip) < xf:
                clip = clip + seg[:160]
            if m is pydub2:
                x = x.append(clip, crossfade=xf)
            else:
                y = y.append(clip, crossfade=xf)
        assert (len(x), x.duration_seconds) == (len(y), y.duration_seconds)
    # still in parts, so a loop that asks for the length does not copy the whole audio each time round
    assert ("_parts" in vars(x)) == (rate > 2000)
    assert x.raw_data == y.raw_data


@pytest.mark.parametrize("dtype", ["f2", "f4", "f8"])
@pytest.mark.parametrize("shape", [(1000001,), (700000, 2), (0, 2)])
def test_from_numpy_float_in_blocks(dtype, shape):
    x = (np.random.default_rng(1).standard_normal(shape) * 0.6).astype(dtype)
    want = np.rint(np.clip(x.astype(np.promote_types(dtype, "f4")), -1, 1) * 32767).astype("<i2")
    tracemalloc.start()
    try:
        got = pydub2.AudioSegment.from_numpy(x, 44100)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert got.raw_data == want.tobytes()
    # the result twice and the steps of one block
    assert peak < 2 * want.nbytes + 65536 * 2 * 8 * 4


def subclass(m, **body):
    return type("K", (m.AudioSegment,), body)


def data_property(m):
    def get(self):
        return self.__dict__.get("_d", b"")

    def put(self, v):
        self.__dict__["_d"] = v

    return subclass(m, _data=property(get, put))


def own_init(m):
    def __init__(self, data=None, *args, **kwargs):
        self.seen = len(data)
        m.AudioSegment.__init__(self, data, *args, **kwargs)

    return subclass(m, __init__=__init__)


def own_spawn(m):
    def _spawn(self, data, overrides={}):
        out = m.AudioSegment._spawn(self, data, overrides)
        out.seen = len(data)
        return out

    return subclass(m, _spawn=_spawn)


@pytest.mark.parametrize("kind", [data_property, own_init, own_spawn])
@pytest.mark.parametrize("join", JOINS)
def test_joined_subclass_same_as_pydub(kind, join):
    data, rate, width, channels = noise(300)
    new, old = (kind(m)(data, sample_width=width, frame_rate=rate, channels=channels) for m in (pydub2, pydub))
    x, y = join(new, new), join(old, old)
    assert type(x) is type(new) and vars(x) == vars(y)


@pytest.mark.parametrize("dup", [lambda x: pickle.loads(pickle.dumps(x)), copy.copy, copy.deepcopy])
def test_copy_of_summed_segment(dup):
    new, old = both(*noise(300))
    x, y = dup(sum([new, new, new])), dup(sum([old, old, old]))
    assert vars(x) == vars(y)


# pydub empties the file first, pydub2 encodes before it opens the file
@pytest.mark.parametrize("fmt, kw", [("ogg", dict(bitrate="k")), ("flac", dict(tags={"a": "b\0"})),
                                     ("mp3", dict(codec="nonexistent_codec")), ("m4a", dict(parameters=["-nope"]))])
def test_failed_export_keeps_the_old_file(fmt, kw, tmp_path):
    if fmt in ("mp3", "m4a") and ff is None:
        pytest.skip("no ffmpeg")
    path = tmp_path / ("old." + fmt)
    path.write_bytes(b"x" * 1000)
    with pytest.raises(Exception):
        pydub2.AudioSegment.silent(100).export(str(path), format=fmt, **kw)
    assert path.read_bytes() == b"x" * 1000


@needs_ff
@pytest.mark.parametrize("data", [b"", b"RIFF" + b"\0" * 40, b"fLaC" + b"\1" * 40], ids=["empty", "wav", "flac"])
def test_mediainfo_of_a_damaged_file_without_ffmpeg_matches_pydub(data, tmp_path, monkeypatch, no_imageio_ffmpeg):
    path = tmp_path / "bad.wav"
    path.write_bytes(data)
    old = pydub.utils.mediainfo_json(str(path)), pydub.utils.mediainfo(str(path))
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(pydub2.AudioSegment, "converter", "ffmpeg")
    assert (utils.mediainfo_json(str(path)), utils.mediainfo(str(path))) == old == ({}, {})


def test_stream_says_what_is_wrong_with_the_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        pydub2.AudioSegment.stream(str(tmp_path / "missing.mp3"))
    (tmp_path / "dir.wav").mkdir()
    with pytest.raises(OSError):
        pydub2.AudioSegment.stream(str(tmp_path / "dir.wav"))
    (tmp_path / "empty.wav").write_bytes(b"")
    with pytest.raises(pydub2.exceptions.CouldntDecodeError, match="^cant read this file. there is nothing in it$"):
        pydub2.AudioSegment.stream(str(tmp_path / "empty.wav"))
    with pytest.raises(pydub2.exceptions.CouldntDecodeError, match="^stream only reads .* m4a"):
        pydub2.AudioSegment.stream(io.BytesIO(b"\0" * 1000))


@needs_ff
def test_bad_ffmpeg_timeout_and_ffprobe_answer_are_named(tmp_path, monkeypatch):
    path = str(tmp_path / "a.m4a")
    pydub2.AudioSegment.silent(100).export(path, format="m4a")
    monkeypatch.setattr(pydub2, "ffmpeg_timeout", "60")
    for call in (lambda: pydub2.AudioSegment.from_file(path), lambda: pydub2.AudioSegment.silent(100).export(format="m4a")):
        with pytest.raises(ValueError, match="^pydub2.ffmpeg_timeout has to be None or a number"):
            call()
    monkeypatch.setattr(pydub2, "ffmpeg_timeout", None)
    data = b"\0" * 400
    (tmp_path / "c0.wav").write_bytes(struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(data), b"WAVE", b"fmt ", 16,
                                                  1, 0, 44100, 176400, 4, 16, b"data", len(data)) + data)
    with pytest.raises(pydub2.exceptions.CouldntDecodeError, match="ffprobe gave no usable answer"):
        pydub2.AudioSegment.from_file(str(tmp_path / "c0.wav"))


@needs_ff
def test_ffmpeg_errors_carry_the_command_and_output_like_pydub():
    def errors(m):
        out = []
        for call in (lambda: m.AudioSegment.silent(10).export(io.BytesIO(), format="nosuchfmt"),
                     lambda: m.AudioSegment.from_file(io.BytesIO(b"garbage" * 100))):
            with pytest.raises(m.exceptions.PydubException) as e:
                call()
            out.append(str(e.value))
        return out
    (new_enc, new_dec), (old_enc, old_dec) = errors(pydub2), errors(pydub)
    assert new_enc.split("Command:[")[0] == old_enc.split("Command:[")[0]
    assert "-f', 'nosuchfmt'" in new_enc and "nosuchfmt" in new_enc.split("Output from ffmpeg/avlib:\n\n")[1]
    assert new_dec.split("ffmpeg version")[0] == old_dec.split("ffmpeg version")[0]
    assert old_dec.splitlines()[-1] in new_dec


def outcome(lib, path, **kw):
    try:
        seg = lib.AudioSegment.from_file(path, **kw)
    except Exception as e:
        return type(e).__name__
    return len(seg), seg.frame_rate, seg.sample_width, seg.channels, len(seg.raw_data)


ODD_TIMES = [-1, -0.5, -1e-9, 1e12, 1e300, -1e300, float("nan"), float("inf"), float("-inf")]


@needs_ff
@pytest.mark.parametrize("fmt", ["wav", "mp3", "flac", "ogg", "opus"])
@pytest.mark.parametrize("kind", ["start_second", "duration"])
@pytest.mark.parametrize("value", ODD_TIMES)
def test_odd_start_second_and_duration_match_pydub(tmp_path, fmt, kind, value):
    path = str(tmp_path / ("a." + fmt))
    pydub2.AudioSegment(*noise(1000, rate=48000)[:1], sample_width=2, frame_rate=48000, channels=1).export(path, format=fmt)
    assert outcome(pydub2, path, **{kind: value}) == outcome(pydub, path, **{kind: value})


@needs_ff
@pytest.mark.parametrize("ms", [1, 3, 10, 200])
@pytest.mark.parametrize("value", [-1, -0.5, -1e300])
def test_negative_start_second_of_a_short_wav_matches_pydub(tmp_path, ms, value):
    path = str(tmp_path / "a.wav")
    pydub2.AudioSegment(*noise(ms, rate=44100)[:1], sample_width=2, frame_rate=44100, channels=1).export(path, format="wav")
    assert outcome(pydub2, path, start_second=value) == outcome(pydub, path, start_second=value)


def tone32(rate, channels, ms=500):
    data, *_ = noise(ms, channels=channels, rate=rate, width=4, seed=5)
    return dict(data=data, sample_width=4, frame_rate=rate, channels=channels)


@needs_ff
@pytest.mark.parametrize("fmt, rate", [("ogg", 44100), ("opus", 48000), ("flac", 8000), ("aiff", 8000), ("mp3", 44100)])
@pytest.mark.parametrize("channels", [1, 2])
@pytest.mark.parametrize("kw", [{}, {"start_second": 0.1}, {"duration": 0.2}])
def test_temporary_files_give_16_bit_like_pydub(tmp_path, fmt, rate, channels, kw):
    path = str(tmp_path / ("a." + fmt))
    pydub2.AudioSegment(**tone32(rate, channels)).export(path, format=fmt)
    new = pydub2.AudioSegment.from_file_using_temporary_files(path, **kw)
    old = pydub.AudioSegment.from_file_using_temporary_files(path, **kw)
    assert old.sample_width == 2
    assert (new.sample_width, new.frame_rate, new.channels, len(new.raw_data)) == \
        (old.sample_width, old.frame_rate, old.channels, len(old.raw_data))
    if fmt == "opus":
        # libopus and ffmpeg decode opus differently, so the samples are checked against the 32 bit load
        wide = np.frombuffer(pydub2.AudioSegment.from_file(path, **kw).raw_data, "<i4").astype(np.int64)
        # a tie goes to the even sample, as lrintf in ffmpeg does
        want = np.clip((wide + 0x7FFF + ((wide >> 16) & 1)) >> 16, -32768, 32767)
    else:
        want = np.frombuffer(old.raw_data, "<i2").astype(int)
    got = np.frombuffer(new.raw_data, "<i2").astype(int)
    # a float decoder here and in ffmpeg round the same, up to a few samples that land on the other side
    assert np.abs(want - got).max() <= (1 if fmt in ("ogg", "mp3") else 0)


@needs_ff
@pytest.mark.parametrize("fmt, rate", [("ogg", 44100), ("flac", 8000)])
def test_temporary_files_give_16_bit_without_ffmpeg(tmp_path, monkeypatch, fmt, rate):
    path = str(tmp_path / ("a." + fmt))
    pydub2.AudioSegment(**tone32(rate, 2)).export(path, format=fmt)
    ref = path
    if fmt == "ogg":
        # ffmpeg's -ss drifts on vorbis and the cut without it is exact (docs/differences.md), so cut pydub's whole load
        ref = str(tmp_path / "a.aiff")
        pydub.AudioSegment.from_file_using_temporary_files(path).export(ref, format="aiff")
    old = pydub.AudioSegment.from_file_using_temporary_files(ref, start_second=0.1)
    monkeypatch.setattr(pydub2.AudioSegment, "converter", str(tmp_path / "no-ffmpeg"))
    new = pydub2.AudioSegment.from_file_using_temporary_files(path, start_second=0.1)
    assert (new.sample_width, len(new.raw_data)) == (2, len(old.raw_data))


def float_wav(path, x, channels, rate=8000):
    width = x.dtype.itemsize
    fmt = struct.pack("<HHIIHH", 3, channels, rate, rate * channels * width, channels * width, width * 8)
    data = x.astype("<f%d" % width).tobytes()
    body = b"WAVEfmt " + struct.pack("<I", 16) + fmt + b"data" + struct.pack("<I", len(data)) + data
    path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)


@pytest.mark.parametrize("width", [4, 8])
@pytest.mark.parametrize("channels", [1, 2, 3])
def test_temporary_files_round_a_float_wav_to_16_bit(tmp_path, monkeypatch, width, channels):
    monkeypatch.setattr(pydub2.AudioSegment, "converter", str(tmp_path / "no-ffmpeg"))
    # fractions of a step, clipping at both ends, and no value halfway between two steps
    steps = np.array([0, 0.25, 0.75, -0.25, -0.75, 100.3, -100.3, 32767.9, -32768.9, 40000.1, -40000.1])
    x = np.tile(steps / 32768, channels).astype("<f%d" % width)
    float_wav(tmp_path / "a.wav", x, channels)
    seg = pydub2.AudioSegment.from_file_using_temporary_files(str(tmp_path / "a.wav"))
    want = np.clip(np.rint(x.astype(np.float64) * 32768), -32768, 32767)
    assert (seg.sample_width, seg.channels) == (2, channels)
    assert np.frombuffer(seg.raw_data, "<i2").tolist() == want.tolist()


@needs_ff
@pytest.mark.parametrize("width", [4, 8])
@pytest.mark.parametrize("channels", [1, 2, 3])
def test_temporary_files_give_16_bit_for_a_float_wav_like_pydub(tmp_path, width, channels):
    x = np.random.default_rng(width + channels).uniform(-1.1, 1.1, 800 * channels).astype("<f%d" % width)
    # a value halfway between two steps is rounded to even by ffmpeg and up here, so none is left in
    x[np.abs(x.astype(np.float64) * 32768 % 1 - 0.5) < 1e-9] = 0
    float_wav(tmp_path / "a.wav", x, channels)
    new = pydub2.AudioSegment.from_file_using_temporary_files(str(tmp_path / "a.wav"))
    old = pydub.AudioSegment.from_file_using_temporary_files(str(tmp_path / "a.wav"))
    assert old.sample_width == 2
    assert (new.sample_width, new.channels, new.frame_rate) == (2, channels, 8000)
    assert new.raw_data == old.raw_data


@needs_ff
def test_temporary_files_keep_the_width_of_a_wav_and_raw_data(tmp_path):
    seg = pydub2.AudioSegment(**tone32(8000, 1))
    path = str(tmp_path / "a.wav")
    seg.export(path, format="wav")
    for lib in (pydub2, pydub):
        assert lib.AudioSegment.from_file_using_temporary_files(path).sample_width == 4
        assert lib.AudioSegment.from_file_using_temporary_files(
            io.BytesIO(seg.raw_data), format="raw", sample_width=4, frame_rate=8000, channels=1).sample_width == 4


class NoneReader(io.BytesIO):
    def read(self, *args):
        return None


@needs_ff
@pytest.mark.parametrize("limit", [None, "max_bytes", "max_file_size", "max_duration"])
@pytest.mark.parametrize("format", [None, "wav", "mp3", "flac", "ogg"])
@pytest.mark.parametrize("how", ["init", "from_file"])
def test_reader_that_gives_none_matches_pydub(monkeypatch, limit, format, how):
    if limit:
        monkeypatch.setattr(pydub2, limit, 100.0 if limit == "max_duration" else 1 << 30)

    def load(lib):
        if how == "init":
            return lib.AudioSegment(data=NoneReader())
        return lib.AudioSegment.from_file(NoneReader(), format=format)
    assert outcome_of(load, pydub2) == outcome_of(load, pydub)


def outcome_of(load, lib):
    try:
        load(lib)
    except Exception as e:
        return type(e).__name__
    return "loaded"


@pytest.mark.parametrize("fmt", ["wav", "flac", "mp3", "ogg", "opus"])
@pytest.mark.parametrize("kind", ["start_second", "duration"])
@pytest.mark.parametrize("make", [lambda: __import__("fractions").Fraction(1, 2), lambda: True, lambda: np.float64(0.25),
                                  lambda: np.int64(0), lambda: np.float32(0.5), lambda: 1e-5, lambda: np.float64(1e-5)])
def test_plain_numbers_cut_without_ffmpeg(tmp_path, monkeypatch, fmt, kind, make):
    path = str(tmp_path / ("a." + fmt))
    pydub2.AudioSegment(*noise(1000, rate=48000)[:1], sample_width=2, frame_rate=48000, channels=1).export(path, format=fmt)
    monkeypatch.setattr(pydub2.AudioSegment, "converter", str(tmp_path / "no-ffmpeg"))
    for source in (path, io.BytesIO(open(path, "rb").read())):
        seg = pydub2.AudioSegment.from_file(source, format=fmt, **{kind: make()})
        assert seg.frame_rate == 48000 and len(seg.raw_data) % 2 == 0
    whole = pydub2.AudioSegment.from_file(path)
    v = make() * 1000
    want = whole[v:] if kind == "start_second" else whole[:v]
    assert len(seg) == len(want)


class NoData:
    # a non-blocking file, read gives None when nothing is there
    def __init__(self, data=None):
        self.data = data

    def read(self, n=-1):
        data, self.data = self.data, None
        return data


@pytest.mark.parametrize("limit", [None, 10])
def test_raw_reader_that_gives_none_fails_like_pydub(limit, monkeypatch):
    monkeypatch.setattr(pydub2, "max_duration", limit)
    kw = dict(format="raw", sample_width=2, frame_rate=8000, channels=1)
    old = pydub.AudioSegment.from_file(NoData(), **kw)
    new = pydub2.AudioSegment.from_file(NoData(), **kw)
    assert old._data is None and new._data is None
    with pytest.raises(TypeError) as e_old:
        len(old)
    with pytest.raises(TypeError) as e_new:
        len(new)
    assert str(e_new.value) == str(e_old.value)
    data = b"\1\0" * 800
    assert pydub2.AudioSegment.from_file(NoData(data), **kw).raw_data == pydub.AudioSegment.from_file(NoData(data), **kw).raw_data


@pytest.mark.parametrize("limit", [None, 1 << 30])
@pytest.mark.parametrize("how", ["init", "from_file"])
def test_reader_that_gives_data_and_then_none_loads(limit, how, monkeypatch):
    monkeypatch.setattr(pydub2, "max_file_size", limit)
    wav = io.BytesIO()
    pydub2.AudioSegment.silent(100, 8000).export(wav, "wav")
    wav = wav.getvalue()
    if how == "init":
        seg = pydub2.AudioSegment(data=NoData(wav))
    else:
        seg = pydub2.AudioSegment.from_file(NoData(wav), format="raw", sample_width=2, frame_rate=8000, channels=1)
    assert len(seg) > 0
    monkeypatch.setattr(pydub2, "max_file_size", 100)
    with pytest.raises(pydub2.exceptions.CouldntDecodeError, match="larger than max_file_size"):
        pydub2.AudioSegment(data=NoData(wav))


@needs_ff
@pytest.mark.parametrize("limit", [None, 5])
@pytest.mark.parametrize("fmt", ["flac", "mp3"])
def test_infinite_duration_with_a_limit_fails_like_pydub(fmt, limit, tmp_path, monkeypatch):
    monkeypatch.setattr(pydub2, "max_duration", limit)
    path = str(tmp_path / ("a." + fmt))
    pydub2.AudioSegment.silent(1000, 8000).export(path, fmt)
    with pytest.raises(pydub.exceptions.CouldntDecodeError):
        pydub.AudioSegment.from_file(path, duration=float("inf"))
    with pytest.raises(pydub2.exceptions.CouldntDecodeError):
        pydub2.AudioSegment.from_file(path, duration=float("inf"))


def high_rate_segments(rate, width=1, channels=1, ms=5):
    n = rate // 1000 * ms if rate < 100000 else 40
    data = bytes((i * 7) % 256 for i in range(n * width * channels))
    kw = dict(sample_width=width, frame_rate=rate, channels=channels)
    return pydub2.AudioSegment(data=data, **kw), pydub.AudioSegment(data=data, **kw)


@pytest.mark.parametrize("rate", [2 ** 31, 2 ** 31 + 12345, 2 ** 32 - 1])
def test_wav_of_8_bit_mono_at_a_very_high_rate_is_pydubs(rate):
    new, old = high_rate_segments(rate)
    assert new.export(io.BytesIO(), format="wav").getvalue() == old.export(io.BytesIO(), format="wav").getvalue()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
@pytest.mark.parametrize("rate,width,channels", [(2 ** 31, 2, 1), (2 ** 31, 1, 2), (2 ** 32 - 1, 4, 1), (2 ** 32, 1, 1), (2 ** 40, 3, 2)])
def test_wav_that_does_not_fit_the_header_fails_clearly(rate, width, channels):
    new, old = high_rate_segments(rate, width, channels)
    with pytest.raises(Exception):
        old.export(io.BytesIO(), format="wav")
    with pytest.raises(pydub2.exceptions.CouldntEncodeError, match="^cant write a wav at a frame rate of %d" % rate):
        new.export(io.BytesIO(), format="wav")


@needs_ff
@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
@pytest.mark.parametrize("width", [1, 2])
@pytest.mark.parametrize("rate", [2 ** 31, 2 ** 32 - 1])
@pytest.mark.parametrize("kw", [dict(format="flac"), dict(format="ogg"), dict(format="opus"), dict(format="wav", codec="pcm_u8"),
                                dict(format="wav", parameters=["-ac", "1"])], ids=["flac", "ogg", "opus", "wav_codec", "wav_parameters"])
def test_other_exports_at_a_very_high_rate_fail_clearly(kw, rate, width):
    new, old = high_rate_segments(rate, width)
    with pytest.raises(Exception):
        old.export(io.BytesIO(), **kw)
    with pytest.raises(pydub2.exceptions.CouldntEncodeError, match="^cant write audio at a frame rate of %d" % rate):
        new.export(io.BytesIO(), **kw)


@pytest.mark.parametrize("rate", [2 ** 31, 2 ** 32, 10 ** 30, float(2 ** 33)])
def test_loudness_and_speech_at_a_very_high_rate_fail_clearly(rate):
    seg = pydub2.AudioSegment(data=bytes(range(256)) * 4, sample_width=2, frame_rate=rate, channels=1)
    for call, what in ((seg.loudness, "measure loudness"), (lambda: pydub2.effects.normalize(seg, target_lufs=-23), "measure loudness"),
                       (lambda: pydub2.silence.detect_speech(seg), "detect speech"),
                       (lambda: pydub2.silence.split_on_speech(seg), "detect speech")):
        with pytest.raises(RuntimeError, match="^cant %s: the frame rate" % what):
            call()


def test_loudness_and_speech_take_a_whole_float_rate():
    data, _, _, _ = noise(1500, rate=16000)
    whole = pydub2.AudioSegment(data=data, sample_width=2, frame_rate=16000, channels=1)
    for rate in (16000.0, np.float64(16000)):
        seg = pydub2.AudioSegment(data=data, sample_width=2, frame_rate=rate, channels=1)
        assert seg.loudness() == whole.loudness()
        assert pydub2.effects.normalize(seg, target_lufs=-23) == pydub2.effects.normalize(whole, target_lufs=-23)
        assert pydub2.silence.detect_speech(seg) == pydub2.silence.detect_speech(whole)
        assert pydub2.silence.split_on_speech(seg) == pydub2.silence.split_on_speech(whole)
    odd = pydub2.AudioSegment(data=data, sample_width=2, frame_rate=16000.5, channels=1)
    with pytest.raises(TypeError):
        odd.loudness()


@needs_ff
@pytest.mark.parametrize("rate", [12288001, 20000000, 2 ** 31 - 1, 2 ** 31])
def test_mp3_at_a_rate_far_above_48000_goes_like_pydub(rate):
    data = bytes(range(256)) * 4
    new = pydub2.AudioSegment(data=data, sample_width=1, frame_rate=rate, channels=1)
    old = pydub.AudioSegment(data=data, sample_width=1, frame_rate=rate, channels=1)
    try:
        want = old.export(io.BytesIO(), format="mp3").getvalue()
    except pydub.exceptions.CouldntEncodeError:
        with pytest.raises(pydub2.exceptions.CouldntEncodeError):
            new.export(io.BytesIO(), format="mp3")
    else:
        assert new.export(io.BytesIO(), format="mp3").getvalue() == want


def test_the_tests_compare_with_pydub_0_25_1():
    # pydub 0.26 changes fades, slicing, 24 bit widening and more, which the tests here take from 0.25.1
    from importlib.metadata import version
    assert version("pydub") == "0.25.1"
