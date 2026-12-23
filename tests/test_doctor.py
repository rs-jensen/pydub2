import ast
import io
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import threading
import types

import pytest

import pydub2
from pydub2 import AudioSegment, _ffmpeg, _mp3, utils
from pydub2.__main__ import FFMPEG_FIX, check_file, look, main, scan
from pydub2.exceptions import CouldntDecodeError
from pydub2.generators import Sine


@pytest.fixture
def noffmpeg(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(AudioSegment, "converter", "ffmpeg")
    monkeypatch.setitem(sys.modules, "imageio_ffmpeg", None)


def run(capsys, *args):
    code = main(["doctor", *args])
    return code, capsys.readouterr().out


def tone(path, format="flac"):
    Sine(440).to_audio_segment(duration=1000).export(str(path), format=format).close()
    return path


def test_report(capsys):
    code, out = run(capsys)
    assert code == 0
    assert out.startswith("pydub2 " + pydub2.__version__)
    code, out = run(capsys, "--json")
    r = json.loads(out)
    assert r["ok"] and r["read_natively"][:7] == ["wav", "flac", "ogg", "opus", "mp3", "aiff", "webm"] and r["strict"] is False
    assert ("m4a" in r["read_natively"]) == (sys.platform in ("darwin", "win32"))
    assert {"aiff", "webm"} <= set(r["write_natively"])
    assert r["pydub"]["resolves_to"] in (None, "pydub", "pydub2")


def test_report_without_ffmpeg(capsys, noffmpeg, monkeypatch):
    code, out = run(capsys, "--json")
    r = json.loads(out)
    assert code == 0 and r["ffmpeg"] is None
    assert 'pip install "pydub2[ffmpeg]"' in [f["run"] for f in r["fixes"]]
    code, out = run(capsys)
    assert "ffmpeg: none found" in out and ('missing, %s and video files: pip install "pydub2[ffmpeg]"' % ("HE-AAC, wma" if sys.platform in ("darwin", "win32") else "m4a, aac, wma")) in out
    monkeypatch.setattr(pydub2, "strict", True)
    code, out = run(capsys, "--json")
    assert code == 1 and json.loads(out)["strict"] is True


def test_report_old_ffmpeg(capsys, tmp_path, monkeypatch):
    exe = tmp_path / "ffmpeg"
    exe.write_text("#!/bin/sh\necho 'ffmpeg version 2.8.1 Copyright'\n")
    exe.chmod(0o755)
    monkeypatch.setattr(AudioSegment, "converter", str(exe))
    if sys.platform == "win32":
        pytest.skip("a shell script is no ffmpeg on windows")
    code, out = run(capsys, "--json")
    r = json.loads(out)
    assert code == 1 and r["ffmpeg"]["version"] == "2.8.1" and not r["ffmpeg"]["ok"]
    assert r["ffmpeg"]["from"] == "AudioSegment.converter"


@pytest.mark.skipif(sys.platform == "win32", reason="shell scripts")
@pytest.mark.parametrize("name", ["ffmpeg", "ffprobe"])
def test_report_ffmpeg_that_does_not_start(capsys, noffmpeg, tmp_path, name):
    # a missing library was called too old, and for ffprobe the report said ok
    for exe, text in (("ffmpeg", "echo 'ffmpeg version 9.1 Copyright'"), ("ffprobe", "echo 'ffprobe version 9.1 Copyright'"),
                      (name, "echo 'error while loading shared libraries: libavdevice.so.58' >&2; exit 127")):
        (tmp_path / exe).write_text("#!/bin/sh\n" + text + "\n")
        (tmp_path / exe).chmod(0o755)
    code, out = run(capsys)
    assert code == 1 and "too old" not in out and "is older than" not in out
    assert name + " does not run (error while loading shared libraries: libavdevice.so.58): install ffmpeg again" in out


def test_files(capsys, tmp_path):
    good = tone(tmp_path / "a.flac")
    data = good.read_bytes()
    cut = tmp_path / "cut.flac"
    cut.write_bytes(data[:len(data) * 2 // 3])
    playlist = tmp_path / "list.mp3"
    playlist.write_text("#EXTM3U\n#EXTINF:1,x\nhttp://example.com/a.mp3\n")
    text = tmp_path / "text.wav"
    text.write_text("this is not audio\n" * 50)
    code, out = run(capsys, "--json", str(good), str(cut), str(playlist), str(text), str(tmp_path / "none.wav"))
    a, b, c, d, e = json.loads(out)
    assert code == 1
    assert a["loads"] and a["how"] == "natively" and a["format"] == "flac" and a["channels"] == 1 and a["rate"] == 44100
    assert abs(a["duration"] - 1) < 0.01 and a["sample_width"] == 2 and a["note"] is None
    assert b["loads"] and b["reason"] == "truncated" and "last" in b["note"]
    assert not c["loads"] and c["reason"] == "playlist_refused" and c["format"] == "playlist"
    assert not d["loads"] and d["format"] is None and "not audio" in d["note"]
    assert not e["loads"] and e["reason"] == "cant_open"
    code, out = run(capsys, str(good))
    assert code == 0 and out.startswith(str(good) + ": flac, loads natively, 1.00 s, 44100 Hz, 1 channel, 16 bit")


@pytest.mark.skipif(not (_mp3.available() or shutil.which("ffmpeg")), reason="no way to write mp3")
def test_junk_before_mp3(capsys, tmp_path):
    tone(tmp_path / "a.mp3", "mp3")
    junk = tmp_path / "junk.mp3"
    junk.write_bytes(b"\0" * 3000 + (tmp_path / "a.mp3").read_bytes())
    code, out = run(capsys, "--json", str(junk))
    r = json.loads(out)[0]
    assert code == 0 and r["loads"] and "about 3000 bytes of junk: ok" in r["note"]


def test_needs_ffmpeg(capsys, noffmpeg, tmp_path):
    m4a = tmp_path / "a.m4a"
    m4a.write_bytes(b"\0\0\0\x18ftypM4A \0\0\0\0M4A isom" + b"\0" * 100)
    code, out = run(capsys, str(m4a))
    assert code == 1
    assert out == '%s: m4a needs ffmpeg, none found: pip install "pydub2[ffmpeg]"\n' % m4a
    with pytest.raises(FileNotFoundError, match="ffmpeg not found") as e:
        AudioSegment.from_file(str(m4a))
    assert (e.value.format, e.value.reason, e.value.hint) == ("m4a", "needs_ffmpeg", 'pip install "pydub2[ffmpeg]"')


def test_error_attributes(tmp_path, monkeypatch):
    playlist = tmp_path / "list.m3u8"
    playlist.write_text("#EXTM3U\nhttp://example.com/a.mp3\n")
    with pytest.raises(CouldntDecodeError) as e:
        AudioSegment.from_file(str(playlist))
    assert str(e.value) == "cant decode this file: a playlist (hls, dash or concat) is refused"
    assert (e.value.format, e.value.reason, e.value.hint) == ("playlist", "playlist_refused", None)
    good = tone(tmp_path / "a.flac")
    monkeypatch.setattr(pydub2, "max_duration", 0.5)
    with pytest.raises(CouldntDecodeError, match="^this file is longer than max_duration$") as e:
        AudioSegment.from_file(str(good))
    assert e.value.reason == "too_long"
    assert CouldntDecodeError("x").reason is None and CouldntDecodeError("x").format is None


def test_doctor_names_both_size_limits(capsys, tmp_path, monkeypatch):
    good = tone(tmp_path / "a.flac")
    monkeypatch.setattr(pydub2, "max_file_size", 100)
    code, out = run(capsys, str(good))
    assert code == 1
    assert out == "%s: larger than max_bytes or max_file_size: refused\n" % good


def test_sniff():
    assert utils.sniff(b"RIFF\0\0\0\0WAVEfmt ") == "wav"
    assert utils.sniff(b"fLaC") == "flac"
    assert utils.sniff(b"OggS" + b"\0" * 24 + b"OpusHead") == "opus"
    assert utils.sniff(b"OggS" + b"\0" * 24 + b"\x01vorbis") == "ogg"
    assert utils.sniff(b"ID3\x04") == "mp3" and utils.sniff(b"\xff\xfb\x90\x00") == "mp3"
    assert utils.sniff(b"\xff\xf1\x50\x80") == "aac"
    assert utils.sniff(b"\0\0\0\x18ftypisom") == "mp4" and utils.sniff(b"\0\0\0\x18ftypM4A ") == "m4a"
    assert utils.sniff(b"  \n#EXTM3U\n") == "playlist"
    assert utils.sniff(b"hello") is None and utils.sniff(b"") is None and utils.sniff(b"\xff") is None


SOURCE = '''import pydub
from pydub import AudioSegment
from pydub.playback import play
import audioop

AudioSegment.converter = "/opt/ffmpeg"
AudioSegment.ffprobe = "/opt/ffprobe"
pydub.utils.get_prober_name = lambda: "x"

song = AudioSegment.from_file("a.m4a")
other = AudioSegment.from_file(path, format="ogg")
song.export("out.wav", format="wav", parameters=["-ar", "16000"])
song.export("out.m4a", format="m4a", codec="aac")
AudioSegment.from_file("http://example.com/a.mp3")
info = pydub.utils.mediainfo("a.wav")
try:
    pass
except audioop.error:
    pass
mocker.patch("pydub.utils.get_prober_name")
'''


def test_scan(capsys, tmp_path):
    (tmp_path / "app.py").write_text(SOURCE)
    (tmp_path / "plain.py").write_text("song.export('x.m4a')\nimport json\n")
    (tmp_path / "broken.py").write_text("def (:\n")
    (tmp_path / "nul.py").write_bytes(b"import pydub\0\n")
    for d in ("venv", "node_modules", ".git"):
        (tmp_path / d).mkdir()
        (tmp_path / d / "x.py").write_text("import pydub\n")
    (tmp_path / "env").mkdir()
    (tmp_path / "env" / "pyvenv.cfg").write_text("")
    (tmp_path / "env" / "x.py").write_text("import pydub\n")
    r = scan(str(tmp_path))
    assert (r["files"], r["files_using_pydub"]) == (4, 1)
    got = {(f["line"], f["kind"]) for f in r["findings"]}
    assert {(1, "import"), (2, "import"), (3, "import"), (3, "note"), (4, "note"), (6, "note"), (7, "change"),
            (8, "note"), (10, "ffmpeg"), (11, "strict"), (12, "strict"), (13, "ffmpeg"), (13, "strict"),
            (14, "change"), (15, "note"), (20, "change")} <= got
    # pydub2's ValueError is an audioop.error too, so the except is fine
    assert (18, "change") not in got
    assert all(f["file"].endswith("app.py") for f in r["findings"])
    assert r["need_change"] == r["imports"] + 3 and r["imports"] == 3
    code, out = run(capsys, "--scan", str(tmp_path))
    assert code == 0 and "app.py:7: AudioSegment.ffprobe does nothing" in out
    assert out.splitlines()[-3] == "1 of 4 python files use pydub, 2 could not be read and are not counted"
    code, out = run(capsys, "--json", "--scan", str(tmp_path))
    assert json.loads(out)["need_change"] == r["need_change"]


def test_scan_long_attribute_chain(tmp_path):
    chain = "a" + ".b" * 1500
    (tmp_path / "assign.py").write_text("import pydub\n%s.converter = 1\n" % chain)
    (tmp_path / "handler.py").write_text("import pydub\ntry:\n    pass\nexcept %s.error:\n    pass\n" % chain)
    r = scan(str(tmp_path))
    assert (r["files"], r["files_using_pydub"], r["unreadable"]) == (2, 2, [])
    assert r["imports"] == 2


# deeper than ast.parse goes anywhere, Windows on arm stops at 1000 levels with Python 3.13. The scan runs with
# the 1 MB stack of the main thread on Windows, where Python 3.9 crashed in ast.parse
def test_scan_chain_deeper_than_ast_parse_goes(tmp_path):
    chain = "a" + ".b" * 100000
    (tmp_path / "assign.py").write_text("import pydub\n%s.AudioSegment.ffmpeg = 1\n" % chain)
    (tmp_path / "split.py").write_text("import pydub\nx = (a  # one\n%s.c)\nAudioSegment.ffmpeg = 1\n" % ("\n.b" * 50000))
    (tmp_path / "handler.py").write_text("import pydub\ntry:\n    pass\nexcept %s.error:\n    pass\n" % chain)
    (tmp_path / "comments.py").write_text("import pydub\nx = (a\n%s)\nAudioSegment.ffmpeg = 1\n" % (".b  # note\n" * 100000))
    (tmp_path / "accents.py").write_text("import pydub\na%s.AudioSegment.ffmpeg = 1\n" % (".é" * 100000), encoding="utf-8")
    got = []
    size = threading.stack_size(1 << 20)
    try:
        t = threading.Thread(target=lambda: got.append(scan(str(tmp_path))))
        t.start()
    finally:
        threading.stack_size(size)
    t.join()
    r = got[0]
    assert (r["files"], r["files_using_pydub"], r["unreadable"]) == (5, 5, [])
    got = {(os.path.basename(f["file"]), f["line"], f["kind"]) for f in r["findings"]}
    assert got == {("assign.py", 1, "import"), ("assign.py", 2, "change"), ("split.py", 1, "import"),
                   ("split.py", 50004, "change"), ("handler.py", 1, "import"), ("comments.py", 1, "import"),
                   ("comments.py", 100004, "change"), ("accents.py", 1, "import"), ("accents.py", 2, "change")}


SCAN_ON_SMALL_STACK = """
import json, sys, threading
from pydub2.__main__ import scan
threading.stack_size(1 << 20)
got = []
t = threading.Thread(target=lambda: got.append(scan(sys.argv[1])))
t.start()
t.join()
print(json.dumps(got[0]))
"""

# Python 3.9 and 3.10 crash on these in ast.parse, and 3.13 on some with a 1 MB stack. A new process, so a
# crash fails this test and not the whole run
DEEP = {
    "calls": "a" + ".b()" * 100000,
    "plus": "a" + " + a" * 100000,
    "subscripts": "a" + "[0]" * 100000,
    "not": "not " * 100000 + "a",
    "conditional": "a if a else " * 100000 + "a",
    "brackets": "[" * 100000 + "a" + "]" * 100000,
    "calls with comments": "(a\n" + ".b()  # x, y.z\n" * 100000 + ")",
    "strings": '"a, b" ' + '+ "c, d" ' * 100000,
}


@pytest.mark.parametrize("name", sorted(DEEP))
def test_scan_deep_nesting(tmp_path, name):
    (tmp_path / "deep.py").write_text("import pydub\nx = %s\nAudioSegment.ffmpeg = 1\n" % DEEP[name])
    e = dict(os.environ, PYTHONPATH=os.path.dirname(os.path.dirname(os.path.abspath(pydub2.__file__))))
    p = subprocess.run([sys.executable, "-c", SCAN_ON_SMALL_STACK, str(tmp_path)], capture_output=True, timeout=120, env=e)
    assert p.returncode == 0, p.stderr
    r = json.loads(p.stdout)
    assert r["files"] == 1
    # read, or listed with a reason
    assert len(r["findings"]) == 2 or r["unreadable"][0]["why"].startswith("cant parse")


def test_scan_attribute_chain_with_comment_dots(tmp_path):
    (tmp_path / "dots.py").write_text("import pydub\nx = (a\n%s)\nAudioSegment.ffmpeg = 1\n" % (".b  # x.y\n" * 100000))
    e = dict(os.environ, PYTHONPATH=os.path.dirname(os.path.dirname(os.path.abspath(pydub2.__file__))))
    p = subprocess.run([sys.executable, "-c", SCAN_ON_SMALL_STACK, str(tmp_path)], capture_output=True, timeout=120, env=e)
    assert p.returncode == 0, p.stderr
    r = json.loads(p.stdout)
    assert r["unreadable"] == [] and [f["line"] for f in r["findings"]] == [1, 100004]


def test_scan_no_pydub(capsys, tmp_path):
    (tmp_path / "a.py").write_text("from pydub2 import AudioSegment\nAudioSegment.from_file('a.m4a')\n")
    code, out = run(capsys, "--scan", str(tmp_path))
    assert code == 0 and out.splitlines()[0] == "0 of 1 python files use pydub"


def test_scan_and_files_do_not_mix(tmp_path):
    with pytest.raises(SystemExit):
        main(["doctor", "--scan", str(tmp_path), "a.wav"])


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(pydub2.__file__)))
posix = pytest.mark.skipif(sys.platform == "win32", reason="no fifos or unix sockets")


def cli(*args, **env):
    # a new process with a timeout, so a doctor that blocks fails instead of hanging the tests
    e = dict(os.environ, PYTHONPATH=ROOT, **env)
    return subprocess.run([sys.executable, "-m", "pydub2", "doctor", *args], capture_output=True, timeout=60, env=e)


def unix_socket(path):
    s = socket.socket(socket.AF_UNIX)
    # sun_path holds 104 bytes on macOS and a tmp_path is longer, so bind by a relative name
    cwd = os.getcwd()
    os.chdir(os.path.dirname(path))
    try:
        s.bind(os.path.basename(path))
    finally:
        os.chdir(cwd)
    return s


@posix
def test_files_that_are_not_files(tmp_path):
    os.mkfifo(tmp_path / "pipe.wav")
    sock = unix_socket(tmp_path / "sock.wav")
    try:
        p = cli("--json", str(tmp_path / "pipe.wav"), str(tmp_path / "sock.wav"), str(tmp_path), os.devnull)
    finally:
        sock.close()
    rs = json.loads(p.stdout)
    assert p.returncode == 1 and [r["reason"] for r in rs] == ["not_a_file"] * 4
    assert [r["note"] for r in rs] == ["is a fifo, not read", "is a socket, not read", "is a directory, not read",
                                       "is a device, not read"]


@posix
def test_scan_skips_what_is_not_a_file(tmp_path):
    (tmp_path / "a.py").write_text("import pydub\n")
    os.mkfifo(tmp_path / "pipe.py")
    sock = unix_socket(tmp_path / "sock.py")
    try:
        p = cli("--json", "--scan", str(tmp_path))
    finally:
        sock.close()
    r = json.loads(p.stdout)
    assert p.returncode == 0 and (r["files"], r["files_using_pydub"]) == (3, 1)
    assert [(os.path.basename(u["file"]), u["why"]) for u in r["unreadable"]] == [
        ("pipe.py", "is a fifo, not read"), ("sock.py", "is a socket, not read")]


@pytest.fixture
def broken_mp3(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "pydub2_mp3", types.SimpleNamespace(path=lambda: str(tmp_path / "none.so")))
    _mp3.lib.cache_clear()
    yield
    _mp3.lib.cache_clear()


def test_mp3_library_that_does_not_load(capsys, broken_mp3):
    code, out = run(capsys, "--json")
    r = json.loads(out)
    assert code == 1 and not r["ok"] and r["pydub2_mp3"] is False and "mp3" not in r["write_natively"]
    # without ffmpeg on PATH the ffmpeg fix comes first
    assert [f["run"] for f in r["fixes"] if "pydub2-mp3" in f["for"]] == ["pip install --force-reinstall pydub2-mp3"]
    code, out = run(capsys)
    assert "(pydub2-mp3 broken)" in out and "missing, pydub2-mp3 is installed but does not load" in out


def test_never_a_traceback(capsys, monkeypatch, tmp_path):
    def boom(path):
        raise RuntimeError("x")
    monkeypatch.setattr(sys.modules["pydub2.__main__"], "check_file", boom)
    code, out = run(capsys, "--json", "a.wav")
    assert code == 2 and json.loads(out) == {"error": "RuntimeError: x"}
    good = tone(tmp_path / "\xe9.flac")
    p = cli(str(good), PYTHONIOENCODING="ascii")
    assert p.returncode == 0 and p.stderr == b""
    assert p.stdout.replace(b"\r\n", b"\n").endswith(b"?.flac: flac, loads natively, 1.00 s, 44100 Hz, 1 channel, 16 bit\n")


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_format_of_files_only_ffmpeg_reads(tmp_path):
    names = ["ac3", "au", "caf", "w64", "wv", "mp2"]
    for n in names:
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=0.5", str(tmp_path / ("a." + n))], check=True)
    # an mp2 named mp3
    mp2 = tmp_path / "mp2.mp3"
    mp2.write_bytes((tmp_path / "a.mp2").read_bytes())
    files = [str(tmp_path / ("a." + n)) for n in names] + [str(mp2)]
    rs = json.loads(cli("--json", *files).stdout)
    assert [(r["format"], r["how"]) for r in rs] == [(n, "through ffmpeg") for n in names + ["mp2"]]
    # a wav behind an id3 tag is read here
    id3 = tmp_path / "id3.mp3"
    id3.write_bytes(b"ID3\4\0\0\0\0\0\x0a" + b"\0" * 10 + tone(tmp_path / "t.wav", "wav").read_bytes())
    r = check_file(str(id3))
    assert (r["format"], r["how"]) == ("wav", "natively")
    unknown = tmp_path / "x.bin"
    unknown.write_bytes(b"\x01\x02" * 100)
    r = check_file(str(unknown))
    assert r["format"] is None and not r["loads"]


def wav_head(tag, size):
    return struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", (36 + size) & 0xffffffff, b"WAVE", b"fmt ", 16, tag, 1, 8000, 8000, 1, 8,
                       b"data", size)


def test_advice_matches_the_cause(capsys, noffmpeg, tmp_path):
    empty = tmp_path / "empty.mp3"
    empty.write_bytes(b"")
    text = tmp_path / "notes.txt"
    text.write_text("no audio here\n" * 20)
    broken = tmp_path / "broken.bin"
    broken.write_bytes(b"RIFF\0\0\0\0WAVEjunkjunk" + b"\1" * 100)
    alaw = tmp_path / "alaw.wav"
    alaw.write_bytes(wav_head(6, 8000) + b"\x55" * 8000)
    code, out = run(capsys, "--json", str(empty), str(text), str(broken), str(alaw))
    assert [(r["reason"], r["hint"], r["note"]) for r in json.loads(out)] == [
        ("empty", None, "file is empty"),
        ("not_audio", None, "file is text, not audio"),
        ("cant_decode", None, "cant decode wav, the file is damaged"),
        ("needs_ffmpeg", FFMPEG_FIX, "wav needs ffmpeg, none found: " + FFMPEG_FIX)]


def test_strict_mode(capsys, noffmpeg, monkeypatch, tmp_path):
    wav, flac = tone(tmp_path / "a.wav", "wav"), tone(tmp_path / "a.flac")
    monkeypatch.setattr(pydub2, "strict", True)
    r = check_file(str(wav))
    assert r["loads"] and r["how"] == "natively"
    assert check_file(str(flac))["reason"] == "needs_ffmpeg"
    code, out = run(capsys, "--json")
    r = json.loads(out)
    assert r["read_natively"] == r["write_natively"] == ["wav"]


@pytest.mark.parametrize("format", ["wav", "mp3", "ogg", "opus", "flac"])
def test_truncated(tmp_path, format):
    if format == "mp3" and not (_mp3.available() or shutil.which("ffmpeg")):
        pytest.skip("no way to write mp3")
    # opus pages hold about a second, a cut must leave whole ones
    whole = tmp_path / ("a." + format)
    Sine(440).to_audio_segment(duration=5000).export(str(whole), format=format).close()
    data = whole.read_bytes()
    cut = tmp_path / ("cut." + format)
    cut.write_bytes(data[:len(data) * 2 // 3])
    r = check_file(str(whole))
    assert r["loads"] and r["reason"] is None and r["note"] is None
    r = check_file(str(cut))
    assert r["loads"] and r["reason"] == "truncated"
    if format in ("wav", "mp3", "flac"):
        assert abs(float(r["note"].split()[2]) - (5 - r["duration"])) < 0.01
    else:
        assert r["note"] == "truncated, the end is missing"


def test_scan_lists_what_it_cant_read(capsys, tmp_path, monkeypatch):
    (tmp_path / "old.py").write_text("import pydub\nprint 'hi'\n")
    (tmp_path / "big.py").write_text("x = 1\n" * 400000)
    with pytest.raises(SyntaxError) as e:
        ast.parse("import pydub\nprint 'hi'\n")
    code, out = run(capsys, "--scan", str(tmp_path))
    assert code == 0 and out.splitlines()[:3] == [
        "%s: larger than 2 MB" % (tmp_path / "big.py"),
        "%s: cant parse line 2: %s" % (tmp_path / "old.py", e.value.msg),  # the wording is the interpreter's
        "0 of 2 python files use pydub, 2 could not be read and are not counted"]
    # a single file works too
    r = scan(str(tmp_path / "old.py"))
    assert r["files"] == 1 and r["unreadable"][0]["file"] == str(tmp_path / "old.py")
    # a directory it cant list
    (tmp_path / "sub").mkdir()
    real = os.scandir

    def scandir(path="."):
        if os.path.basename(path) == "sub":
            raise PermissionError(13, "Permission denied", path)
        return real(path)
    monkeypatch.setattr(os, "scandir", scandir)
    assert {"file": str(tmp_path / "sub"), "why": "cant list: Permission denied"} in scan(str(tmp_path))["unreadable"]


def test_scan_missing_path(capsys, tmp_path):
    code, out = run(capsys, "--json", "--scan", str(tmp_path / "nope"))
    assert code == 2 and "no directory or file" in json.loads(out)["error"]
    code, out = run(capsys, "--scan", str(tmp_path / "nope"))
    assert code == 2 and out == ""


def test_scan_order(tmp_path, monkeypatch):
    for d in "abc":
        (tmp_path / d).mkdir()
        (tmp_path / d / "x.py").write_text("import pydub\n")
    real = os.scandir

    class Reversed:
        # what os.walk needs from scandir: an iterator that is also a context manager
        def __init__(self, path):
            with real(path) as it:
                self.it = iter(sorted(it, key=lambda e: e.name, reverse=True))

        def __iter__(self):
            return self

        def __next__(self):
            return next(self.it)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    monkeypatch.setattr(os, "scandir", Reversed)
    assert [f["file"] for f in scan(str(tmp_path))["findings"]] == [str(tmp_path / d / "x.py") for d in "abc"]


def test_doctor_patches_nothing(tmp_path, monkeypatch):
    # a load in another thread, or one that is interrupted, must never meet a wrapped _ffmpeg
    flac, real, seen = tone(tmp_path / "a.flac"), _ffmpeg.to_wav, []
    load = AudioSegment.from_file.__func__

    go, done = threading.Event(), threading.Event()

    def other():
        go.wait(60)
        seen.append(_ffmpeg._seen.get())
        done.set()
    # started before doctor runs, a thread started inside it inherits the context on free threaded 3.14
    threading.Thread(target=other, daemon=True).start()

    def from_file(cls, *args, **kwargs):
        seen.append(_ffmpeg.to_wav)
        go.set()
        assert done.wait(60)
        return load(cls, *args, **kwargs)
    monkeypatch.setattr(AudioSegment, "from_file", classmethod(from_file))
    assert check_file(str(flac))["how"] == "natively"
    assert seen == [real, None] and _ffmpeg._seen.get() is None


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_how_a_file_loads(tmp_path):
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=0.5", str(tmp_path / "a.au")], check=True)
    assert check_file(str(tmp_path / "a.au"))["how"] == "through ffmpeg"
    assert check_file(str(tone(tmp_path / "a.flac")))["how"] == "natively"
    assert _ffmpeg._seen.get() is None


@pytest.mark.parametrize("format", ["ogg", "opus"])
def test_chained_stream_is_not_damaged(noffmpeg, tmp_path, format):
    one = tone(tmp_path / ("a." + format), format)
    chain = tmp_path / ("chain." + format)
    chain.write_bytes(one.read_bytes() * 2)
    r = check_file(str(chain))
    assert r["reason"] == "needs_ffmpeg"
    # a cut stream is still caught, when more than its first audio page is left
    cut = tmp_path / ("cut." + format)
    Sine(440).to_audio_segment(duration=10000).export(str(cut), format=format).close()
    cut.write_bytes(cut.read_bytes()[:-100])
    assert check_file(str(cut))["reason"] == "truncated"


@pytest.mark.parametrize("name", ["a.raw", "a.PCM"])
def test_raw_needs_its_parameters(noffmpeg, tmp_path, name):
    path = tmp_path / name
    path.write_bytes(b"\1\2" * 100)
    r = check_file(str(path))
    assert not r["loads"] and "sample_width, frame_rate and channels" in r["note"] and "KeyError" not in r["note"]


def test_unknown_wav_length_is_not_truncation(tmp_path):
    for size in (0, 0xffffffff, 0x7ffff000, 0x7fffffff):
        path = tmp_path / ("s%d.wav" % size)
        path.write_bytes(wav_head(1, size) + b"\x80" * 8000)
        r = check_file(str(path))
        assert r["loads"] and r["reason"] is None, size
    path = tmp_path / "short.wav"
    path.write_bytes(wav_head(1, 16000) + b"\x80" * 8000)
    assert check_file(str(path))["reason"] == "truncated"


def needs_ffmpeg_files(tmp_path):
    # valid files that only ffmpeg reads, made without ffmpeg
    one = tone(tmp_path / "one.ogg", "ogg").read_bytes()
    stereo = AudioSegment.silent(500).set_channels(2).export(format="opus").read()
    mono = AudioSegment.silent(500).export(format="opus").read()
    adpcm = struct.pack("<4sI4s4sIHHIIHHHH4sI", b"RIFF", 40 + 4000, b"WAVE", b"fmt ", 20, 0x11, 1, 8000, 4055, 256, 4, 2,
                        505, b"data", 4000) + b"\x11" * 4000
    ogg_flac = b"OggS\0\2" + bytes(20) + b"\1\x33\x7fFLAC\1\0\0\1fLaC" + bytes(38)
    return {"mulaw.wav": wav_head(7, 8000) + b"\x55" * 8000, "alaw.wav": wav_head(6, 8000) + b"\x55" * 8000,
            "adpcm.wav": adpcm, "m4a.mp3": b"\0\0\0\x18ftypM4A \0\0\0\0M4A isom" + b"\0" * 100,
            "chained.ogg": one * 2, "chained.opus": stereo + mono, "flac.ogg": ogg_flac,
            # 44.1 and then 48 kHz
            "rate.mp3": (b"\xff\xfb\x90\0" + bytes(413)) * 10 + (b"\xff\xfb\x94\0" + bytes(380)) * 10}


def broken_files(tmp_path):
    good = tone(tmp_path / "good.ogg", "ogg").read_bytes()
    return {"cut.ogg": good[:200], "cut.wav": wav_head(1, 16000)[:30], "noise.wav": wav_head(1, 100)[:12] + b"\xf1" * 500}


def loads(kind, path, format=None):
    if kind == "path":
        return AudioSegment.from_file(str(path), format)
    with open(path, "rb") as f:
        return AudioSegment.from_file(f if kind == "file" else io.BytesIO(f.read()), format)


@pytest.mark.parametrize("kind", ["path", "file", "bytes"])
def test_load_without_ffmpeg_says_the_file_needs_it(noffmpeg, tmp_path, kind):
    for name, data in needs_ffmpeg_files(tmp_path).items():
        if name == "m4a.mp3" and kind != "path":
            # without the name it is just an m4a, see test_needs_ffmpeg
            continue
        path = tmp_path / name
        path.write_bytes(data)
        assert check_file(str(path))["reason"] == "needs_ffmpeg", name
        # CouldntDecodeError for the formats pydub2 reads, FileNotFoundError like pydub for a missing ffmpeg
        with pytest.raises(CouldntDecodeError, match='^cant read this file: ffmpeg not found, pydub2 needs it for this file. '
                                                     r'install ffmpeg or pip install "pydub2\[ffmpeg\]"$') as e:
            loads(kind, path)
        assert isinstance(e.value, FileNotFoundError), name
        assert (e.value.reason, e.value.hint) == ("needs_ffmpeg", FFMPEG_FIX), name
        if name not in ("m4a.mp3", "chained.opus"):  # the opus only fails when the stream gets to the second part
            with pytest.raises(CouldntDecodeError, match="^cant read this file, from_file can with ffmpeg$"):
                AudioSegment.stream(str(path) if kind == "path" else io.BytesIO(data))


@pytest.mark.parametrize("kind", ["path", "file", "bytes"])
def test_load_without_ffmpeg_of_a_broken_file(noffmpeg, tmp_path, kind):
    files = broken_files(tmp_path)
    if kind == "path":
        files.update({"empty.wav": b"", "junk.mp3": b"\x01\x02" * 500, "junk.ogg": b"\x01" * 500})
    for name, data in files.items():
        path = tmp_path / name
        path.write_bytes(data)
        with pytest.raises(CouldntDecodeError, match="^cant read this file%s$" % ("" if data else ". there is nothing in it")) as e:
            loads(kind, path)
        assert not isinstance(e.value, FileNotFoundError), name
        assert (e.value.reason, e.value.hint) == ("cant_decode", None), name
    # with no name only the format says what it is
    with pytest.raises(CouldntDecodeError, match="^cant read this file$"):
        AudioSegment.from_file(io.BytesIO(b"\x01" * 500), "wav")


def test_scan_knows_the_codecs_that_need_no_ffmpeg():
    codec = lambda code: [f["text"] for f in look(ast.parse(code))[1] if f["text"].startswith("codec")]
    assert codec('s.export("a.ogg", format="ogg", codec="libvorbis")') == []
    assert codec('s.export("a.wav", codec="pcm_s24le")') == []
    assert codec('s.export("a.ogg", format="ogg", codec="libopus")') == ["codec goes to ffmpeg, so ffmpeg must be installed"]
