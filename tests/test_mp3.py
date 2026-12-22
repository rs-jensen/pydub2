import importlib.metadata
import io
import json
import math
import os
import runpy
import shutil
import subprocess
import threading
import wave

import numpy as np
import pytest

from ffmpeg_quirks import ffmpeg_lsf_extra, fix_ffmpeg_lsf_delay, lame_snr_floor
from pydub2 import AudioSegment, _ffmpeg, _mp3

pydub = pytest.importorskip("pydub")
# with pydub2-compat installed, import pydub gives pydub2, and then it cannot be the reference
real_pydub = pydub.__name__ != "pydub2"
has_mp3 = pytest.mark.skipif(not _mp3.available(), reason="pydub2-mp3 not installed")
has_ff = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="no ffmpeg")


def chirp(rate=44100, channels=2, width=2, secs=2.0):
    t = np.arange(int(rate * secs)) / rate
    x = 0.4 * np.sin(2 * np.pi * (200 + 2000 * t) * t) + 0.05 * np.random.default_rng(1).standard_normal(len(t))
    x = np.repeat(x[:, None], channels, 1)
    if channels == 2:
        x[:, 1] *= 0.7
    peak = 2 ** (width * 8 - 1) - 1
    s = (x * peak).astype(np.int32)
    if width == 3:
        raw = s.astype("<i4").tobytes()
        raw = b"".join(raw[i:i + 3] for i in range(0, len(raw), 4))
    else:
        raw = s.astype({1: "i1", 2: "<i2", 4: "<i4"}[width]).tobytes()
    return AudioSegment(raw, frame_rate=rate, channels=channels, sample_width=width)


def oracle(seg):
    return pydub.AudioSegment(seg.raw_data, frame_rate=seg.frame_rate, channels=seg.channels,
                              sample_width=seg.sample_width)


def decode(mp3):
    s = pydub.AudioSegment.from_file(io.BytesIO(mp3), format="mp3")
    return s, np.frombuffer(s.set_sample_width(2).raw_data, np.int16)[ffmpeg_lsf_extra(mp3) * s.channels:].astype(float)


def snr(a, b):
    assert len(a) == len(b)
    return 10 * math.log10((a ** 2).sum() / max(((a - b) ** 2).sum(), 1e-9))


def ours(seg, **kw):
    return _mp3.encode(seg.raw_data, seg.frame_rate, seg.channels, seg.sample_width, **kw)


cases = [
    ("default", {}, {}),
    ("128k", {}, {"bitrate": "128k"}),
    ("320k", {}, {"bitrate": "320k"}),
    ("b:a", {}, {"parameters": ["-b:a", "192k"]}),
    ("q:a 2", {}, {"parameters": ["-q:a", "2"]}),
    ("qscale:a 0", {}, {"parameters": ["-qscale:a", "0"]}),
    ("mono", {"channels": 1}, {}),
    ("mono 22050", {"channels": 1, "rate": 22050}, {"bitrate": "64k"}),
    ("48000", {"rate": 48000}, {}),
    ("8 bit", {"width": 1}, {}),
    ("24 bit", {"width": 3}, {}),
    ("32 bit", {"width": 4}, {}),
]


@has_mp3
@has_ff
@pytest.mark.parametrize("name,make,kw", cases, ids=[c[0] for c in cases])
def test_same_as_ffmpeg(name, make, kw):
    seg = chirp(**make)
    theirs = oracle(seg).export(format="mp3", **kw).read()
    ref, a = decode(theirs)
    got, b = decode(ours(seg, **kw))
    assert (got.frame_rate, got.channels) == (ref.frame_rate, ref.channels)
    assert len(b) == len(a) == len(seg.raw_data) // seg.sample_width
    assert snr(a, b) > lame_snr_floor(theirs, 60)


@has_mp3
def test_versions():
    import pydub2_mp3
    assert pydub2_mp3.lame_version == "3.100"
    assert pydub2_mp3.__version__ == importlib.metadata.version("pydub2-mp3")


@has_mp3
def test_pyinstaller_hook():
    # a packed app has to hold the library, PyInstaller does not see what ctypes loads by path
    import pydub2_mp3
    found = importlib.metadata.distribution("pydub2-mp3").entry_points
    folder = next(e for e in found if e.group == "pyinstaller40").load()()[0]
    got = runpy.run_path(os.path.join(folder, "hook-pydub2_mp3.py"))["binaries"]
    assert got == ([(pydub2_mp3.path(), "pydub2_mp3")] if pydub2_mp3.patched else [])


@has_mp3
@has_ff
def test_five_seconds_same_as_ffmpeg():
    seg = chirp(secs=5.0)
    theirs = oracle(seg).export(format="mp3", bitrate="192k").read()
    _, a = decode(theirs)
    _, b = decode(seg.export(format="mp3", bitrate="192k").read())
    assert snr(a, b) > lame_snr_floor(theirs, 60)


# resamplers differ per ffmpeg build
conversions = [
    ("ac 1", {}, ["-ac", "1"], 20),
    ("ac 2", {"channels": 1}, ["-ac", "2"], 25),
    ("ar 22050", {}, ["-ar", "22050"], 12),
    ("96k input", {"rate": 96000}, None, 17),
    ("ar with q:a", {"rate": 32000}, ["-ar", "48000", "-q:a", "2"], 20),
]


@has_mp3
@has_ff
@pytest.mark.parametrize("name,make,params,least", conversions, ids=[c[0] for c in conversions])
def test_conversions_like_ffmpeg(name, make, params, least):
    seg = chirp(**make)
    theirs = oracle(seg).export(format="mp3", parameters=params).read()
    ref, a = decode(theirs)
    got, b = decode(ours(seg, parameters=params))
    assert (got.frame_rate, got.channels) == (ref.frame_rate, ref.channels)
    # different resamplers, a frame or two either way
    assert abs(len(a) - len(b)) <= 2 * got.channels
    n = min(len(a), len(b))
    # two encodes of a slightly different input differ by the coding noise, so only check it is the same sound
    assert snr(a[:n], b[:n]) > lame_snr_floor(theirs, least)


# the chirp stays below the new nyquist, so the snr above passes a resampler without a low-pass too
# no ffmpeg needed, so this also runs in the wheel check
@has_mp3
@pytest.mark.parametrize("rate,tone,params", [(44100, 15000, ["-ar", "22050"]), (48000, 15000, ["-ar", "22050"]),
                                              (96000, 40000, None)])
def test_downsampling_filters_out_the_alias(rate, tone, params):
    t = np.arange(rate) / rate
    # 1 khz must come through, the tone above the new nyquist must not
    x = 0.25 * np.sin(2 * np.pi * 1000 * t) + 0.25 * np.sin(2 * np.pi * tone * t)
    seg = AudioSegment((x * 32767).astype("<i2").tobytes(), frame_rate=rate, channels=1, sample_width=2)
    got = AudioSegment.from_file(io.BytesIO(ours(seg, parameters=params)), format="mp3")
    assert got.frame_rate < 2 * tone
    b = np.frombuffer(got.raw_data, np.int16).astype(float)
    spec = np.abs(np.fft.rfft(b * np.hanning(len(b)))) / (len(b) / 4)
    f = np.fft.rfftfreq(len(b), 1 / got.frame_rate)
    kept = spec[abs(f - 1000) < 50].max()
    alias = spec[abs(f - (got.frame_rate - tone)) < 50].max()
    assert kept > 0.5 * 0.25 * 32767
    # without a low-pass the alias is about as loud as the 1 khz tone, with it more than 90 db below
    assert alias < kept * 1e-3


@has_mp3
@pytest.mark.parametrize("v", ["3", "4"])
def test_tags(v):
    tags = {"title": "Tïtle", "artist": "Ärtist 日本", "album": "Alb", "date": "2020", "genre": "Rock",
            "track": "3/9", "comment": "hi", "foo": "bar"}
    out = chirp(secs=0.5).export(format="mp3", tags=tags, id3v2_version=v).read()
    assert out[:3] == b"ID3"
    if shutil.which("ffprobe"):
        p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags", "-of", "json", "-"],
                           input=out, capture_output=True, check=True)
        got = json.loads(p.stdout)["format"]["tags"]
        for k, val in tags.items():
            assert got[k] == val


@has_mp3
def test_does_not_use_ffmpeg(monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("ffmpeg was called")
    monkeypatch.setattr(_ffmpeg, "from_wav", boom)
    seg = chirp(secs=1)
    out = seg.export(format="mp3", parameters=["-q:a", "2"]).read()
    back = AudioSegment.from_file(io.BytesIO(out), format="mp3")
    assert len(back.raw_data) == len(seg.raw_data)


gapless = [(r, c, b) for r in (8000, 11025, 16000, 22050, 24000, 32000, 44100, 48000) for c in (1, 2)
           for b in (None, "32k", "64k", "128k", "192k")]


@has_mp3
@pytest.mark.parametrize("rate,channels,bitrate", gapless)
def test_length_survives_low_bitrates(rate, channels, bitrate, monkeypatch, tmp_path):
    monkeypatch.setattr(_ffmpeg, "find", lambda converter: None)
    seg = chirp(rate, channels, secs=0.5)
    mp3 = ours(seg, bitrate=bitrate)
    assert len(AudioSegment.from_file(io.BytesIO(mp3), format="mp3").raw_data) == len(seg.raw_data)
    if shutil.which("ffmpeg"):
        # from a file, ffmpeg 5 and older keep the padding at the end of any mp3 on a pipe
        (tmp_path / "a.mp3").write_bytes(mp3)
        p = subprocess.run(["ffmpeg", "-v", "error", "-i", str(tmp_path / "a.mp3"), "-f", "s16le", "-"],
                           capture_output=True, check=True)
        assert len(p.stdout) == len(seg.raw_data)


@has_mp3
def test_empty():
    # only the info frame, ffmpeg cant read its own empty mp3 either
    out = AudioSegment.silent(0, frame_rate=44100).export(format="mp3").read()
    assert out[:3] == b"ID3" and b"Info" in out


@has_mp3
def test_export_without_tags_names_the_encoder():
    # mutagen's ID3(path) raises on a file without a tag, and ffmpeg always writes one
    for kw in ({}, {"tags": {}}, {"bitrate": "64k"}):
        out = ours(chirp(secs=0.2), **kw)
        assert out[:5] == b"ID3\3\0" and b"TSSE" in out[:100] and b"LAME" in out[:100]


@has_mp3
def test_falls_back_to_ffmpeg():
    seg = chirp(secs=0.2)
    assert ours(AudioSegment.from_mono_audiosegments(*[seg.set_channels(1)] * 6)) is None
    assert ours(seg, parameters=["-compression_level", "2"]) is None
    assert ours(seg, parameters=["-ac", "6"]) is None


def test_error_says_what_to_install(monkeypatch):
    monkeypatch.setattr(_mp3, "available", lambda: False)
    monkeypatch.setattr(_ffmpeg, "find", lambda converter: None)
    with pytest.raises(FileNotFoundError, match="pip install pydub2-mp3"):
        AudioSegment.silent(100).export(format="mp3")


def mp3_tags(tags):
    # version 3 keeps the export in the built in writer even when ffmpeg is there
    return chirp(secs=0.2).export(format="mp3", tags=tags, id3v2_version="3").read()


@has_mp3
@pytest.mark.parametrize("tags", [{"a": "b\0c"}, {"a\0": "b"}, {"title": "a\0"}])
def test_mp3_tag_with_a_null_byte(tags):
    with pytest.raises(ValueError):
        mp3_tags(tags)


@has_mp3
@pytest.mark.parametrize("tags", [{"title": "a\udc80b"}, {"x": "é\udc80"}, {5: "x"}, {None: "x"}])
def test_mp3_tag_with_odd_text_or_key(tags):
    assert mp3_tags(tags)[:3] == b"ID3"


@has_mp3
def test_mp3_tag_with_a_lone_surrogate_that_is_not_a_byte():
    with pytest.raises(UnicodeEncodeError):
        mp3_tags({"title": "a\ud800"})


@has_mp3
def test_a_width_the_wave_module_refuses_is_not_written():
    seg = AudioSegment.from_file(io.BytesIO(b""), format="raw", sample_width=5, frame_rate=16000, channels=1)
    if real_pydub:
        old = pydub.AudioSegment.from_file(io.BytesIO(b""), format="raw", sample_width=5, frame_rate=16000, channels=1)
        with pytest.raises(wave.Error):
            old.export(io.BytesIO(), format="mp3")
    with pytest.raises(ValueError):
        seg.export(io.BytesIO(), format="mp3")


@pytest.mark.parametrize("change", [{"frame_rate": np.int32(22050)}, {"channels": np.int64(2)}, {"sample_width": np.int64(2)},
                                    {"frame_rate": 22050.0}, {"frame_rate": 22050.4}])
def test_numpy_ints_and_float_rate(change):
    if not (_mp3.available() or shutil.which("ffmpeg")):
        pytest.skip("mp3 export needs pydub2-mp3 or ffmpeg")
    seg = chirp(22050, 2, secs=0.5)
    kw = dict(frame_rate=22050, channels=2, sample_width=2)
    plain = AudioSegment(seg.raw_data, **kw).export(format="mp3").read()
    kw.update(change)
    # pydub writes the wav for ffmpeg with the wave module, which rounds the rate
    assert AudioSegment(seg.raw_data, **kw).export(format="mp3").read() == plain


@has_ff
def test_ffmpeg_lsf_delay_is_found_and_fixed(tmp_path):
    # ffmpeg 9.1 writes 47 for the delay below 32 kHz, older ones 576. Make the 9.1 kind and check both helpers on it
    p = str(tmp_path / "a.mp3")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=r=22050:d=1", "-ac", "1", p], check=True)
    fix_ffmpeg_lsf_delay(p)
    good = open(p, "rb").read()
    at = good.find(b"Lavc", good.find(b"Info")) + 21
    assert ffmpeg_lsf_extra(good) == 0 and good[at] << 4 | good[at + 1] >> 4 == 576
    bad = bytearray(good)
    bad[at], bad[at + 1] = 47 >> 4, (47 & 15) << 4 | good[at + 1] & 15
    assert ffmpeg_lsf_extra(bytes(bad)) == 529
    assert len(AudioSegment.from_file(io.BytesIO(bytes(bad))).get_array_of_samples()) == 22050 + 529
    open(p, "wb").write(bad)
    fix_ffmpeg_lsf_delay(p)
    assert open(p, "rb").read() == good
    assert len(AudioSegment.from_file(p).get_array_of_samples()) == 22050


@has_mp3
def test_a_system_lame_encodes_one_at_a_time(monkeypatch):
    import pydub2_mp3
    monkeypatch.setattr(pydub2_mp3, "patched", False, raising=False)
    _mp3.serial.cache_clear()
    try:
        turn = _mp3.serial()
        assert _mp3.serial() is turn
        seg, done = chirp(secs=0.5), []
        with turn:
            t = threading.Thread(target=lambda: done.append(ours(seg)))
            t.start()
            t.join(0.5)
            assert t.is_alive() and not done
        t.join()
        assert done[0] == ours(seg)
    finally:
        _mp3.serial.cache_clear()


def cover_streams(mp3):
    p = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", "-"], input=mp3,
                       capture_output=True, check=True)
    info = json.loads(p.stdout)
    return info["streams"], info["format"].get("tags", {})


@has_mp3
@has_ff
@pytest.mark.parametrize("ext,codec", [("png", "png"), ("jpg", "mjpeg")])
def test_cover_without_ffmpeg(tmp_path, monkeypatch, ext, codec):
    img = str(tmp_path / ("c." + ext))
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=32x24", "-frames:v", "1", img], check=True)
    seg = chirp(secs=0.5)
    plain = seg.export(format="mp3", tags={"title": "T"}, id3v2_version="3").read()
    monkeypatch.setattr(_ffmpeg, "find", lambda converter: None)
    out = seg.export(format="mp3", cover=img, tags={"title": "T"}).read()
    monkeypatch.undo()
    # lame keeps the image as it is, ffmpeg would make it mjpeg
    assert open(img, "rb").read() in out
    streams, tags = cover_streams(out)
    assert [s["codec_name"] for s in streams] == ["mp3", codec]
    assert streams[1]["disposition"]["attached_pic"] == 1 and (streams[1]["width"], streams[1]["height"]) == (32, 24)
    assert tags["title"] == "T"
    assert AudioSegment.from_file(io.BytesIO(out)).raw_data == AudioSegment.from_file(io.BytesIO(plain)).raw_data


@has_mp3
@has_ff
def test_cover_with_ffmpeg_goes_through_it(tmp_path):
    img = str(tmp_path / "c.png")
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=32x24", "-frames:v", "1", img], check=True)
    for tags in (None, {}, {"title": "T"}):
        out = chirp(secs=0.5).export(format="mp3", cover=img, tags=tags, id3v2_version="3").read()
        assert [s["codec_name"] for s in cover_streams(out)[0]] == ["mp3", "mjpeg"]
        # pydub gives ffmpeg the version when there is a dict of tags, also an empty one
        assert out[3] == (4 if tags is None else 3)


@has_mp3
@pytest.mark.parametrize("name,data", [("c.bmp", b"BM" + bytes(60)), ("c.png", b"not an image")])
def test_cover_lame_cant_take_needs_ffmpeg(tmp_path, monkeypatch, name, data):
    (tmp_path / name).write_bytes(data)
    monkeypatch.setattr(_ffmpeg, "find", lambda converter: None)
    with pytest.raises(FileNotFoundError, match="for the cover"):
        chirp(secs=0.2).export(format="mp3", cover=str(tmp_path / name))


@has_mp3
def test_a_cover_that_is_not_there_is_named_without_ffmpeg(tmp_path, monkeypatch):
    # it said that ffmpeg was needed for the cover
    monkeypatch.setattr(AudioSegment, "converter", "no-such-ffmpeg")
    with pytest.raises(FileNotFoundError, match="c.jpg"):
        chirp(secs=0.2).export(format="mp3", cover=str(tmp_path / "c.jpg"))
