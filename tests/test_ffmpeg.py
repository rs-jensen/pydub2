import fractions
import io
import math
import os
import shutil
import struct
import subprocess
import sys
import wave

import numpy as np
import pytest

import pathlib

from pydub2 import AudioSegment, _ffmpeg, playback, utils
from pydub2.exceptions import CouldntDecodeError, CouldntEncodeError

pydub = pytest.importorskip("pydub")

ff = shutil.which("ffmpeg") or "ffmpeg"
pytestmark = pytest.mark.skipif(_ffmpeg.find(ff) is None, reason="no ffmpeg")


def sine(rate=44100, secs=1.0):
    n = int(rate * secs)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("<hh", s, s) for s in
                               (int(8000 * math.sin(i * 0.1)) for i in range(n))))
    return buf.getvalue()


def info(wav):
    with wave.open(io.BytesIO(wav)) as w:
        return w.getframerate(), w.getnchannels(), w.getnframes() / w.getframerate()


def test_m4a_roundtrip():
    m4a = _ffmpeg.from_wav(ff, sine(), "ipod")
    rate, ch, secs = info(_ffmpeg.to_wav(ff, data=m4a, format="m4a"))
    assert (rate, ch) == (44100, 2)
    assert abs(secs - 1.0) < 0.1


def test_path_and_slice(tmp_path):
    f = tmp_path / "a.wav"
    f.write_bytes(sine())
    secs = info(_ffmpeg.to_wav(ff, path=str(f), start_second=0.25, duration=0.5))[2]
    assert abs(secs - 0.5) < 0.01


def test_mp3_tags():
    mp3 = _ffmpeg.from_wav(ff, sine(), "mp3", bitrate="64k", tags={"title": "hello"})
    assert mp3[:3] == b"ID3"
    assert b"hello" in mp3


def test_tag_with_data_in_it(tmp_path):
    f = tmp_path / "a.mp3"
    f.write_bytes(_ffmpeg.from_wav(ff, sine(), "mp3", tags={"artist": "data"}))
    wav = _ffmpeg.to_wav(ff, path=str(f), duration=0.5)
    assert b"IART" in wav
    assert abs(info(wav)[2] - 0.5) < 0.01


def test_missing_converter():
    with pytest.raises(FileNotFoundError, match="no ffmpeg at nope-not-here, pydub2 needs it for mp3$"):
        _ffmpeg.from_wav("nope-not-here", sine(), "mp3")


def test_bad_data():
    with pytest.raises(_ffmpeg.CouldntDecodeError):
        _ffmpeg.to_wav(ff, data=b"not audio at all")


real = shutil.which("ffmpeg"), shutil.which("ffprobe"), shutil.which("ffplay")
need_real = pytest.mark.skipif(not (real[0] and real[1]) or sys.platform == "win32", reason="needs ffmpeg and ffprobe on posix")


@pytest.fixture(scope="module")
def m4a(tmp_path_factory):
    path = tmp_path_factory.mktemp("m4a") / "a.m4a"
    subprocess.run([real[0], "-y", "-v", "quiet", "-f", "lavfi", "-i", "sine=duration=0.5", "-c:a", "aac", str(path)], check=True)
    return str(path)


def outcome(f):
    try:
        return f()
    except Exception as e:
        return type(e)


def private(tmp_path, monkeypatch, where, probe):
    folder = tmp_path / ("my bin" if where == "spaces" else "bin")
    folder.mkdir()
    for name, src in zip(("ffmpeg", "ffprobe", "ffplay"), real):
        if src and (probe or name != "ffprobe"):
            (folder / name).symlink_to(src)
    monkeypatch.setenv("PATH", str(folder) if where == "bare" else str(tmp_path))
    monkeypatch.chdir(tmp_path)
    conv = {"bare": "ffmpeg", "relative": "bin/ffmpeg"}.get(where, str(folder / "ffmpeg"))
    monkeypatch.setattr(AudioSegment, "converter", conv)
    monkeypatch.setattr(pydub.AudioSegment, "converter", conv)
    return folder


@need_real
@pytest.mark.parametrize("probe", [True, False])
@pytest.mark.parametrize("where", ["full", "relative", "bare", "spaces"])
def test_reading_with_a_private_converter(tmp_path, monkeypatch, m4a, where, probe):
    private(tmp_path, monkeypatch, where, probe)
    want = outcome(lambda: pydub.AudioSegment.from_file(m4a).raw_data)
    # pydub only finds ffprobe on PATH, pydub2 also next to the converter and falls back to ffmpeg -i
    assert (want is FileNotFoundError) != (where == "bare" and probe)
    with open(m4a, "rb") as f:
        data = f.read()
    segs = [AudioSegment.from_file(m4a), AudioSegment.from_file(open(m4a, "rb")), AudioSegment.from_file(io.BytesIO(data))]
    assert len(segs[0]) > 400
    assert all(s.raw_data == segs[0].raw_data for s in segs)
    if probe and where == "bare":
        assert segs[0].raw_data == want
    assert utils.mediainfo(m4a)["codec_name"] == "aac"
    assert utils.mediainfo_json(m4a)["streams"][0]["codec_name"] == "aac"
    for fmt in ("m4a", "mp3"):
        assert len(AudioSegment.silent(200).export(io.BytesIO(), format=fmt).getvalue()) > 100


@need_real
def test_missing_converter_raises_like_pydub(tmp_path, monkeypatch, m4a):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setitem(sys.modules, "imageio_ffmpeg", None)
    for conv in ("ffmpeg", str(tmp_path / "nope" / "ffmpeg")):
        monkeypatch.setattr(AudioSegment, "converter", conv)
        monkeypatch.setattr(pydub.AudioSegment, "converter", conv)
        assert outcome(lambda: AudioSegment.silent(100).export(io.BytesIO(), format="m4a")) is FileNotFoundError
        # macOS reads m4a itself
        got = outcome(lambda: AudioSegment.from_file(m4a))
        assert got is FileNotFoundError if sys.platform not in ("darwin", "win32") else isinstance(got, AudioSegment)
        assert outcome(lambda: pydub.AudioSegment.from_file(m4a)) is FileNotFoundError
        # pydub2 reads the boxes of an m4a itself
        assert utils.mediainfo(m4a)["codec_name"] == "aac"
        assert outcome(lambda: pydub.utils.mediainfo(m4a)) is FileNotFoundError


@need_real
@pytest.mark.parametrize("probe", [True, False])
def test_prober_and_player_lookup(tmp_path, monkeypatch, probe):
    folder = private(tmp_path, monkeypatch, "full", probe)
    want = str(folder / "ffprobe") if probe else "ffprobe"
    assert utils.get_prober_name() == want
    assert (utils.get_player_name() == str(folder / "ffplay")) == bool(real[2])


@need_real
def test_patched_prober_is_used_without_one_on_path(tmp_path, monkeypatch, m4a):
    private(tmp_path, monkeypatch, "full", False)
    monkeypatch.setattr(utils, "get_prober_name", lambda: real[1])
    monkeypatch.setattr(pydub.utils, "get_prober_name", lambda: real[1])
    want = pydub.utils.mediainfo(m4a)
    assert utils.mediainfo(m4a)["bits_per_sample"] == want["bits_per_sample"]
    assert utils.mediainfo(m4a)["duration"] == want["duration"]


@need_real
@pytest.mark.parametrize("probe", [True, False])
@pytest.mark.parametrize("kind", [str, pathlib.Path])
def test_a_subclass_converter_is_used_everywhere(tmp_path, monkeypatch, m4a, probe, kind):
    folder = private(tmp_path, monkeypatch, "full", probe)
    (folder / "ffplay").unlink(missing_ok=True)
    (folder / "ffplay").write_text("#!/bin/sh\n")
    (folder / "ffplay").chmod(0o755)
    monkeypatch.setattr(AudioSegment, "converter", "no-such-ffmpeg")

    class My(AudioSegment):
        converter = kind(folder / "ffmpeg")

    assert len(My.from_file(m4a)) > 400
    assert len(My.from_file(io.BytesIO(open(m4a, "rb").read()))) > 400
    with utils._using(My.converter):
        assert utils.mediainfo(m4a)["codec_name"] == "aac"
        assert utils.mediainfo_json(m4a)["streams"][0]["codec_name"] == "aac"
        assert "aac" in utils.get_supported_decoders()
    for fmt in ("m4a", "mp3"):
        assert len(My.silent(200).export(io.BytesIO(), format=fmt).getvalue()) > 100
    seen = []
    monkeypatch.setattr(playback.subprocess, "call", lambda cmd, **kw: seen.append(cmd))
    playback._play_with_ffplay(My.silent(100))
    assert seen[0][0] == str(folder / "ffplay")


def test_which_takes_a_path_on_windows(monkeypatch):
    monkeypatch.setattr(utils.os, "name", "nt")
    assert utils.which(pathlib.PurePath("no-such-program")) is None


FORMATS = {
    "wav": "pcm_u8 pcm_s16le pcm_s24le pcm_s32le pcm_f32le pcm_f64le pcm_mulaw pcm_alaw adpcm_ima_wav adpcm_ms",
    "aiff": "pcm_u8 pcm_s8 pcm_s16be pcm_s24be pcm_s32be pcm_f32be pcm_mulaw pcm_alaw adpcm_ima_qt",
    "caf": "pcm_s16le pcm_s24le pcm_s24be pcm_s32le pcm_f32le pcm_f64be pcm_mulaw pcm_alaw adpcm_ima_qt",
    "mov": "pcm_u8 pcm_s16be pcm_s24le pcm_s24be pcm_s32le pcm_f32be pcm_mulaw pcm_alaw adpcm_ima_qt",
    "au": "pcm_s8 pcm_s16be pcm_s24be pcm_s32be pcm_f32be pcm_f64be pcm_mulaw pcm_alaw",
    "w64": "pcm_u8 pcm_s16le pcm_s24le pcm_s32le pcm_f32le pcm_mulaw pcm_alaw adpcm_ima_wav",
}


@need_real
@pytest.mark.parametrize("fmt,codec", [(f, c) for f, cs in FORMATS.items() for c in cs.split()])
def test_reading_without_ffprobe_gives_what_ffprobe_gives(tmp_path, monkeypatch, fmt, codec):
    path = str(tmp_path / ("a." + fmt))
    made = subprocess.run([real[0], "-y", "-v", "quiet", "-f", "lavfi", "-i", "sine=d=0.2:r=11025", "-ac", "2",
                           "-c:a", codec, path])
    if made.returncode:
        pytest.skip("this ffmpeg cant write it")

    def read():
        seg = AudioSegment.from_file(path)
        return (seg.sample_width, seg.frame_rate, seg.channels, seg.raw_data,
                utils.mediainfo_json(path)["streams"][0]["bits_per_sample"])

    want = read()
    which = utils.which
    monkeypatch.setattr(utils, "which", lambda p: None if os.path.basename(p) in ("ffprobe", "avprobe") else which(p))
    assert read() == want


@pytest.mark.skipif(os.name != "nt", reason="batch files")
def test_a_batch_file_as_converter(tmp_path, monkeypatch, m4a):
    # pydub starts it as it is, here it was looked for as ffmpeg.cmd.exe
    (tmp_path / "ff.cmd").write_text('@"%s" %%*\n' % real[0])
    monkeypatch.setattr(AudioSegment, "converter", str(tmp_path / "ff.cmd"))
    assert len(AudioSegment.from_file(m4a)) >= 500
    assert len(AudioSegment.silent(200).export(io.BytesIO(), format="m4a", tags={"title": "a b"}).getvalue()) > 100


def test_last_line():
    # what is said last by ffmpeg 9 for a codec it lacks, and by one that reads a file object
    err = (b"[aist#0:0/eac3 @ 0x55] [dec:eac3 @ 0x56] Decoding requested, but no decoder found for: eac3\n"
           b"Error opening output file -.\nError opening output files: Invalid argument\n[cache @ 0x57] Statistics, cache hits:0 cache misses:2\n")
    assert utils.last_line(err) == "Decoding requested, but no decoder found for: eac3"
    assert utils.last_line(b"Error opening output files: x\n") == "Error opening output files: x"
    assert utils.last_line(b"") == "no output"


@pytest.mark.skipif(os.name != "posix", reason="shell scripts")
@pytest.mark.parametrize("says", [("%s: No such file or directory", "%s: No such file or directory"),
                                  ("[in#0 @ 0x5] Error opening input: No such file or directory\nError opening input file %s.",
                                   "[out#0 @ 0x5] Error opening output %s: No such file or directory")])
def test_an_ffmpeg_with_a_tmp_of_its_own(tmp_path, monkeypatch, says):
    # one from snap does not find the files of an export and nothing said why
    exe = tmp_path / "ffmpeg"
    exe.write_text('#!/bin/sh\nfor a; do case "$a" in */in.wav) i=$a;; esac; o=$a; done\n[ "$i" ] && f=$i m="%s" || { f=$o m="%s"; cat > /dev/null; }\n'
                   'printf "$m\\n" "$f" >&2; exit 1\n' % tuple(x.replace("\n", "\\n") for x in says))
    exe.chmod(0o755)
    monkeypatch.setattr(AudioSegment, "converter", str(exe))
    seg = AudioSegment.silent(200)
    with pytest.raises(CouldntEncodeError, match="this ffmpeg cant see .* from snap"):
        seg.export(io.BytesIO(), format="ac3")
    with pytest.raises(CouldntEncodeError, match="this ffmpeg cant see .* from snap"):
        with AudioSegment.writer(io.BytesIO(), format="ac3") as out:
            out.write(seg)
    # a cover that is not there is no fault of the ffmpeg
    assert _ffmpeg.unseen("nope.png: No such file or directory", str(tmp_path)) == ""


@pytest.mark.skipif(os.name != "posix", reason="shell scripts")
def test_an_ffprobe_that_does_not_start(tmp_path, monkeypatch, m4a):
    # it was called too old
    folder = private(tmp_path, monkeypatch, "full", False)
    exe = folder / "ffprobe"
    exe.write_text("#!/bin/sh\necho 'ffprobe: error while loading shared libraries: libavdevice.so.58' >&2\nexit 127\n")
    exe.chmod(0o755)
    with pytest.raises(CouldntDecodeError, match="demuxers of .*bin/ffprobe, .*it said: ffprobe: error while loading shared libraries"):
        AudioSegment.from_file(m4a)


@need_real
@pytest.mark.parametrize("args", [0, 1])
@pytest.mark.parametrize("name", ["get_prober_name", "get_encoder_name", "get_player_name"])
def test_replaced_lookups_still_work(tmp_path, monkeypatch, m4a, name, args):
    folder = private(tmp_path, monkeypatch, "full", False)
    path = {"get_prober_name": real[1], "get_encoder_name": real[0], "get_player_name": "/the/player"}[name]
    seen = []

    def one(converter=None):
        seen.append(converter)
        return path

    def none():
        seen.append(None)
        return path

    monkeypatch.setattr(utils, name, one if args else none)
    monkeypatch.setattr(playback, name, one if args else none, raising=False)
    assert len(AudioSegment.from_file(m4a)) > 400
    assert utils.mediainfo(m4a)["codec_name"] == "aac"
    assert len(AudioSegment.silent(200).export(io.BytesIO(), format="m4a").getvalue()) > 100
    if name == "get_encoder_name":
        utils._codecs.cache_clear()
        with utils._using("no-such-ffmpeg"):
            assert "aac" in utils.get_supported_decoders()
        utils._codecs.cache_clear()
    # Alpine has ffplay in a package of its own
    if real[2] or name == "get_player_name":
        calls = []
        monkeypatch.setattr(playback.subprocess, "call", lambda cmd, **kw: calls.append(cmd))
        playback._play_with_ffplay(AudioSegment.silent(100))
        assert calls[0][0] == (path if name == "get_player_name" else str(folder / "ffplay"))
    assert all(x is None for x in seen)


@pytest.mark.parametrize("kind", ["start_second", "duration"])
@pytest.mark.parametrize("value, plain", [(fractions.Fraction(1, 2), 0.5), (True, 1), (fractions.Fraction(1, 4), 0.25), (np.float32(0.25), 0.25)])
def test_ffmpeg_gets_seconds_as_plain_text(tmp_path, kind, value, plain):
    path = str(tmp_path / "a.flac")
    AudioSegment.silent(3000, 8000).export(path, "flac")
    got = AudioSegment.from_file(path, codec="flac", **{kind: value})
    assert got.raw_data == AudioSegment.from_file(path, codec="flac", **{kind: plain}).raw_data


@pytest.mark.parametrize("codec", [None, "flac"])
@pytest.mark.parametrize("value", [np.float16(0.1), np.float16(0.3)])
def test_seconds_go_to_ffmpeg_as_pydub_writes_them(tmp_path, codec, value):
    path = str(tmp_path / "a.flac")
    AudioSegment(np.arange(96000, dtype="<i2").tobytes(), sample_width=2, frame_rate=48000, channels=1).export(path, "flac")
    got = AudioSegment.from_file(path, codec=codec, start_second=value)
    assert got.raw_data == pydub.AudioSegment.from_file(path, codec=codec, start_second=value).raw_data


@pytest.mark.filterwarnings("error::RuntimeWarning")
@pytest.mark.parametrize("kind", ["start_second", "duration"])
def test_numpy_float16_seconds_give_no_overflow_warning(tmp_path, kind):
    # the check against 1e12 cast 1e12 to float16
    path = str(tmp_path / "a.flac")
    AudioSegment.silent(3000, 8000).export(path, "flac")
    assert len(AudioSegment.from_file(path, **{kind: np.float16(1.0)})) == (2000 if kind == "start_second" else 1000)


@pytest.mark.parametrize("fmt, kw", [("wav", {"codec": "pcm_s24le"}), ("wav", {"parameters": ["-ac", "2"]}), ("flac", {"codec": "flac"})])
def test_export_with_codec_or_parameters_drops_a_partial_frame_like_ffmpeg(fmt, kw):
    def export(cls):
        seg = cls(b"", sample_width=2, frame_rate=8000, channels=2)._spawn(bytes(range(256)) * 8 + b"\3")
        out = io.BytesIO()
        seg.export(out, format=fmt, **kw)
        back = pydub.AudioSegment.from_file(io.BytesIO(out.getvalue()), format=fmt)
        return back.sample_width, back.raw_data
    assert export(AudioSegment) == export(pydub.AudioSegment)


def test_ffmpeg_gets_a_negative_start_as_plain_text(tmp_path):
    path = str(tmp_path / "a.flac")
    AudioSegment.silent(3000, 8000).export(path, "flac")
    got = AudioSegment.from_file(path, codec="flac", start_second=fractions.Fraction(-1, 2))
    assert got.raw_data == AudioSegment.from_file(path, codec="flac", start_second=-0.5).raw_data


def test_ffmpeg_gets_tiny_seconds_as_plain_text(tmp_path):
    path = str(tmp_path / "a.flac")
    AudioSegment.silent(3000, 8000).export(path, "flac")
    for value in (1e-5, np.float64(1e-5), np.float32(1e-9)):
        assert AudioSegment.from_file(path, codec="flac", start_second=value) == AudioSegment.from_file(path)


@pytest.mark.parametrize("kind", [str, pathlib.Path])
def test_temporary_files_know_a_wav_by_the_name_of_a_str_only(tmp_path, kind):
    path = tmp_path / "a.wav"
    AudioSegment.silent(100, 8000).set_sample_width(1).export(str(path), "wav")
    got = AudioSegment.from_file_using_temporary_files(kind(path))
    want = pydub.AudioSegment.from_file_using_temporary_files(kind(path))
    assert (got.sample_width, got.raw_data) == (want.sample_width, want.raw_data)


def test_float_wav_ties_round_to_even_like_ffmpeg(tmp_path):
    samples = np.array([0.5, 1.5, 2.5, -0.5, -1.5, -2.5, 32758.5, 32759.5], "<f4") / 32768
    data = samples.tobytes()
    fmt = struct.pack("<HHIIHH", 3, 1, 8000, 32000, 4, 32)
    body = b"WAVEfmt " + struct.pack("<I", 16) + fmt + b"data" + struct.pack("<I", len(data)) + data
    path = tmp_path / "a.wav"
    path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)
    got = AudioSegment.from_file_using_temporary_files(str(path))
    want = pydub.AudioSegment.from_file_using_temporary_files(str(path))
    assert got.sample_width == 2 and got.raw_data == want.raw_data


def test_double_wav_near_a_tie_rounds_like_ffmpeg(tmp_path):
    ties = np.array([0.5, 1.5, 2.5, 100.5, -0.5, -1.5, -2.5, -100.5])
    samples = (np.concatenate([ties + 2.0 ** -25, ties - 2.0 ** -25]) / 32768).astype("<f8")
    data = samples.tobytes()
    fmt = struct.pack("<HHIIHH", 3, 1, 8000, 64000, 8, 64)
    body = b"WAVEfmt " + struct.pack("<I", 16) + fmt + b"data" + struct.pack("<I", len(data)) + data
    path = tmp_path / "a.wav"
    path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)
    got = AudioSegment.from_file_using_temporary_files(str(path))
    want = pydub.AudioSegment.from_file_using_temporary_files(str(path))
    assert got.sample_width == 2 and got.raw_data == want.raw_data


def test_parameters_on_a_wav_pydub_reads_itself(tmp_path):
    AudioSegment.silent(100, frame_rate=8000).export(str(tmp_path / "a.wav"), format="wav")
    (tmp_path / "a.bin").write_bytes((tmp_path / "a.wav").read_bytes())
    p = ["-ac", "2"]
    for lib in (pydub, __import__("pydub2")):
        seg = lib.AudioSegment
        got = [seg.from_file(str(tmp_path / "a.wav"), parameters=p).channels,
               seg.from_file(str(tmp_path / "a.bin"), format="wav", parameters=p).channels,
               seg.from_wav(str(tmp_path / "a.wav"), parameters=p).channels]
        assert got == [1, 1, 1]
    # pydub puts them after the output file, where ffmpeg ignores them
    assert AudioSegment.from_file(str(tmp_path / "a.bin"), parameters=p).channels == 2
    assert pydub.AudioSegment.from_file(str(tmp_path / "a.bin"), parameters=p).channels == 1


@pytest.mark.parametrize("codec,name", [("flac", "a.mka"), ("alac", "a.m4a")])
def test_24_bit_default_track_keeps_its_bits(tmp_path, codec, name):
    # ffprobe says 0 bits and ffmpeg "s32 (24 bit) (default)", which pydub turns into pcm_s0le and fails
    path = str(tmp_path / name)
    pcm = struct.pack("<i", 0x123456 << 8) * 800
    subprocess.run([ff, "-v", "error", "-f", "s32le", "-ar", "8000", "-ac", "1", "-i", "-", "-c:a", codec,
                    "-disposition:a", "default", path], input=pcm, check=True)
    seg = AudioSegment.from_file(path)
    assert (seg.sample_width, seg.raw_data) == (4, pcm)


@pytest.mark.skipif(os.name != "posix", reason="/dev/stdin")
def test_dev_stdin_with_a_file_behind_it(tmp_path):
    # python x.py < a.m4a: ffmpeg opens the path itself, so it needs the stdin of the program
    path = tmp_path / "a.mka"
    subprocess.run([ff, "-v", "error", "-f", "lavfi", "-i", "sine=d=1", "-c:a", "aac", str(path)], check=True)
    code = "from pydub2 import AudioSegment; print(len(AudioSegment.from_file('/dev/stdin')) >= 1000)"
    with open(path, "rb") as f:
        assert subprocess.run([sys.executable, "-c", code], stdin=f, capture_output=True, check=True).stdout.strip() == b"True"
