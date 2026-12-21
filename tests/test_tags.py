import base64
import io
import json
import os
import platform
import random
import re
import shutil
import struct
import subprocess
import sys
import time
import tracemalloc
import zlib

import pytest

import _pydub2
from pydub2 import AudioSegment, _ffmpeg, utils as utils2

pydub = pytest.importorskip("pydub")
need_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                                 reason="needs ffmpeg and ffprobe for the oracle")

sets = {
    "common": {"title": "T", "artist": "A", "album": "Al", "album_artist": "AA", "date": "2020", "year": "2021",
               "track": "3", "genre": "G", "comment": "C", "composer": "Co", "disc": "1"},
    "mixed case": {"Title": "T", "ARTIST": "A", "aLbUm_ArTiSt": "AA", "Date": "2020"},
    "unknown": {"foo": "bar", "x_y": "z", "encoder": "mine", "ENCODER": "m2", "vendor": "v"},
    "non ascii": {"title": "Ål æø 日本語 \U0001F600", "artist": "é"},
    "empty": {"title": "", "artist": "A"},
    "long": {"title": "x" * 100000, "comment": "y" * 300},
    "equals": {"a=b": "c", "t": "v=w", "=": "v"},
    "newlines": {"a\nb": "c", "title": "l1\nl2\r\nl3"},
    "spaces": {"my key": "v", " lead": " x ", "tab\tk": "v", "k~": "v", "k}": "v"},
    "twice": {"title": "1", "TITLE": "2", "Album": "x", "album": ""},
    "renamed": {"tracknumber": "1", "discnumber": "2", "albumartist": "x", "album artist": "y", "description": "d"},
    "renamed twice": {"Track": "1", "DISC": "2", "album_artist": "x", "COMMENT": "c"},
    "not text": {"track": 3, "x": None, "y": 1.5},
    "nothing": {},
    "no key": {"": "v", "a": "b"},
    "bytes": {"title": "a\udc80b"},
}
formats = ["flac", "ogg", "opus"]


def windows_cant(name):
    return sys.platform == "win32" and name in ("long", "bytes")


CANT = "a windows command line holds 32k and no lone surrogate, so the oracle cant do this"


def raw():
    return bytes(range(256)) * 400


def ours():
    return AudioSegment(raw(), sample_width=2, frame_rate=22050, channels=1)


def theirs():
    return pydub.AudioSegment(raw(), sample_width=2, frame_rate=22050, channels=1)


def probe(path):
    p = subprocess.run(["ffprobe", "-v", "error", "-of", "json", "-show_format", "-show_streams", str(path)],
                       capture_output=True)
    return where(json.loads(p.stdout))


def where(info):
    return [list(info["format"].get("tags", {}).items()), list(info["streams"][0].get("tags", {}).items())]


def masked(tags):
    return [[(k, "x" if k == "encoder" else v) for k, v in part] for part in tags]


def no_ffprobe(monkeypatch):
    which = utils2.which
    monkeypatch.setattr(utils2, "which", lambda p: None if os.path.basename(p) in ("ffprobe", "avprobe") else which(p))


@need_ffmpeg
@pytest.mark.parametrize("name", sets)
@pytest.mark.parametrize("format", formats)
def test_tags_like_pydub(tmp_path, monkeypatch, name, format):
    if windows_cant(name):
        pytest.skip(CANT)
    tags = sets[name]
    a, b, plain = (str(tmp_path / (n + "." + format)) for n in "abc")
    theirs().export(a, format=format, tags=tags)
    ours().export(plain, format=format)
    monkeypatch.setattr(_ffmpeg, "from_wav", None)
    ours().export(b, format=format, tags=tags)
    assert masked(probe(b)) == masked(probe(a))
    assert AudioSegment.from_file(b).raw_data == AudioSegment.from_file(plain).raw_data


@need_ffmpeg
@pytest.mark.parametrize("format", formats)
def test_tag_errors_like_pydub(tmp_path, format):
    for tags in (["x"], {"a": "b\0c"}, {"a\0": "b"}):
        with pytest.raises(Exception) as want:
            theirs().export(str(tmp_path / "a"), format=format, tags=tags)
        with pytest.raises(Exception) as got:
            ours().export(str(tmp_path / "b"), format=format, tags=tags)
        assert got.type.__name__ == want.type.__name__


def test_wav_keeps_dropping_tags():
    s = ours()
    assert s.export(format="wav", tags={"title": "T"}).read() == s.export(format="wav").read()


@need_ffmpeg
@pytest.mark.parametrize("name", sets)
@pytest.mark.parametrize("format", formats + ["wav"])
def test_mediainfo_tags_without_ffprobe(tmp_path, monkeypatch, name, format):
    if windows_cant(name):
        pytest.skip(CANT)
    # wav only gets tags from ffmpeg, with a codec
    kw = {"codec": "pcm_s16le"} if format == "wav" else {}
    paths = [str(tmp_path / (n + "." + format)) for n in "ab"]
    theirs().export(paths[0], format=format, tags=sets[name], **kw).close()
    ours().export(paths[1], format=format, tags=sets[name], **kw).close()
    want = [probe(p) for p in paths]
    no_ffprobe(monkeypatch)
    for p, w in zip(paths, want):
        assert where(utils2.mediainfo_json(p)) == w
        assert utils2.mediainfo(p).get("TAG", {}) == dict(w[0] + w[1])


others = [
    [(b"Title", b"1"), (b"TITLE", b"2")],
    [(b"title", b"1"), (b"x", b"y"), (b"title", b"2"), (b"Title", b"3"), (b"z", b"w")],
    [(b"a", b"1"), (b"b", b"2"), (b"c", b"3"), (b"a", b"4"), (b"d", b"5")],
    [(b"ALBUMARTIST", b"1"), (b"album_artist", b"2")],
    [(b"ALBUMARTIST", b"1"), (b"ALBUMARTIST", b"2"), (b"x", b"y")],
    [(b"nokey", b""), (b"ARTIST", b"a"), (b"TrackNumber", b"7"), (b"description", b"d")],
    [(b"x", b"\xff\xfe"), (b"y", b"\xc3")],
    [(b"title", b"t"), (b"Metadata_Block_Picture", b"AAAA"), (b"artist", b"a")],
]


@need_ffmpeg
@pytest.mark.parametrize("tags", others)
@pytest.mark.parametrize("format", formats)
def test_tags_of_other_writers(tmp_path, monkeypatch, format, tags):
    p = tmp_path / ("a." + format)
    p.write_bytes(_pydub2.encode(raw(), 22050, 1, 2, format, 0, tags))
    want = probe(p)
    no_ffprobe(monkeypatch)
    assert where(utils2.mediainfo_json(str(p))) == want


@need_ffmpeg
@pytest.mark.parametrize("format", formats)
def test_mediainfo_tag_dict(tmp_path, monkeypatch, format):
    p = str(tmp_path / ("a." + format))
    ours().export(p, format=format, tags=sets["common"]).close()
    want = pydub.utils.mediainfo(p)["TAG"]
    no_ffprobe(monkeypatch)
    assert utils2.mediainfo(p)["TAG"] == want


def wav_with(entries, audio=b"\0\0" * 100):
    info = b"INFO" + b"".join(k + struct.pack("<I", 2) + b"v\0" for k in entries)
    body = b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, 8000, 16000, 2, 16) + b"LIST" + struct.pack("<I", len(info)) \
        + info + b"data" + struct.pack("<I", len(audio)) + audio
    return b"RIFF" + struct.pack("<I", len(body)) + body


def flac_with(tags):
    return _pydub2.encode(b"\0" * 400, 8000, 1, 2, "flac", 0, tags)


def ogg_with(tags):
    return _pydub2.encode(b"\0" * 400, 8000, 1, 2, "ogg", 0, tags)


HOSTILE = {
    "distinct keys in flac": (lambda n: flac_with([(b"k%d" % i, b"v") for i in range(n)]), 1000),
    "distinct ids in wav": (lambda n: wav_with([("%04x" % i).encode() for i in range(n)]), 1000),
    "repeated key in flac": (lambda n: flac_with([(b"k", b"v" * 100)] * n), 1000),
    "long packet in ogg": (lambda n: ogg_with([(b"k", b"v" * n)]), 1 << 20),
}


def seconds(tmp_path, data, ogg):
    p = tmp_path / "a"
    p.write_bytes(data)
    best = 1e9
    for _ in range(5):
        t = time.perf_counter()
        if ogg:
            # the decoder is slower than linear on a packet this long, so the tag reader is timed alone
            f = io.BytesIO(data)
            utils2._ogg_tags(lambda i, n: (f.seek(i), f.read(n))[1], 7)
        else:
            utils2.mediainfo_json(str(p))
        best = min(best, time.perf_counter() - t)
    return best


@pytest.mark.parametrize("name", HOSTILE)
def test_hostile_tags_take_linear_time(tmp_path, monkeypatch, name):
    make, n = HOSTILE[name]
    no_ffprobe(monkeypatch)
    ogg = "ogg" in name
    small, big = seconds(tmp_path, make(n), ogg), seconds(tmp_path, make(8 * n), ogg)
    # 8 times the tags may take 8 times as long, quadratic is 64
    assert big < 25 * small


class Counting(io.BufferedReader):
    got = 0

    def read(self, n=-1):
        b = super().read(n)
        Counting.got += len(b)
        return b


@pytest.mark.parametrize("name", ["wav", "flac", "ogg"])
def test_mediainfo_reads_only_the_tags(tmp_path, monkeypatch, name):
    audio = os.urandom(20_000_000)
    data = {"wav": lambda: wav_with([b"INAM"], audio), "flac": lambda: _pydub2.encode(audio, 8000, 1, 2, "flac", 0, [(b"title", b"t")]),
            "ogg": lambda: _pydub2.encode(audio[:10_000_000], 8000, 1, 2, "ogg", 0, [(b"title", b"t")])}[name]()
    p = tmp_path / ("a." + name)
    p.write_bytes(data)
    no_ffprobe(monkeypatch)
    monkeypatch.setattr(utils2, "open", lambda path, mode: Counting(io.FileIO(path)), raising=False)
    Counting.got = 0
    info = utils2.mediainfo_json(str(p))
    assert Counting.got < 100_000 and "title" in str(info)
    assert len(data) > 1_000_000


def test_tags_are_utf8_whatever_the_filesystem_says(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "fsencode", lambda x: x.encode("latin-1", "surrogateescape"))
    p = str(tmp_path / "a.flac")
    ours().export(p, format="flac", tags={"title": "\u00c5l \u65e5\u672c"}).close()
    no_ffprobe(monkeypatch)
    assert utils2.mediainfo_json(p)["format"]["tags"]["title"] == "\u00c5l \u65e5\u672c"


def syncsafe(n):
    return bytes([n >> 21 & 127, n >> 14 & 127, n >> 7 & 127, n & 127])


def id3_frame(name, data, ver=3, flags=0):
    if ver == 2:
        return name + len(data).to_bytes(3, "big") + data
    size = syncsafe(len(data)) if ver == 4 else struct.pack(">I", len(data))
    return name + size + struct.pack(">H", flags) + data


def id3_tag(frames, ver=3, flags=0, pad=0):
    body = b"".join(frames) + b"\0" * pad
    return b"ID3" + bytes([ver, 0, flags]) + syncsafe(len(body)) + body


def text(name, s, enc=0, ver=3):
    return id3_frame(name, bytes([enc]) + s, ver)


def id3v1(title=b"Title", artist=b"Artist", track=0, genre=13):
    b = b"TAG" + title.ljust(30, b"\0") + artist.ljust(30, b" ") + b"Album".ljust(30, b"\0") + b"1999"
    return b + (b"Comment".ljust(28, b"\0") + bytes([0, track]) if track else b"Comment".ljust(30, b"\0")) + bytes([genre])


def utf16(s, bom=True):
    return s.encode("utf-16" if bom else "utf-16-be")


def id3_cases():
    t = text
    return {
        "two comments": [id3_tag([id3_frame(b"COMM", b"\0eng\0first"), id3_frame(b"COMM", b"\0eng\0second")]), b""],
        "same txxx twice": [id3_tag([t(b"TXXX", b"k\0one"), t(b"TXXX", b"k\0two")]), b""],
        "txxx title before tit2": [id3_tag([t(b"TXXX", b"title\0tx"), t(b"TIT2", b"T")]), b""],
        "txxx title after tit2": [id3_tag([t(b"TIT2", b"T"), t(b"TXXX", b"title\0tx")]), b""],
        "comment and txxx comment": [id3_tag([id3_frame(b"COMM", b"\0eng\0c"), t(b"TXXX", b"comment\0tx")]), b""],
        "common": [id3_tag([t(b"TIT2", b"Hello"), t(b"TPE1", b"Art"), t(b"TALB", b"Alb"), t(b"TRCK", b"3/10"),
                            t(b"TCON", b"(13)"), t(b"TYER", b"2001"), t(b"TPE2", b"AA"), t(b"TPOS", b"1/2")]), b""],
        "genres": [id3_tag([t(b"TCON", b"13")]), b""],
        "genre with text": [id3_tag([t(b"TCON", b"(13)Pop")]), b""],
        "genre too big": [id3_tag([t(b"TCON", b"(200)")]), b""],
        "latin 1": [id3_tag([t(b"TIT2", b"\xc5l \xe6\xf8")]), b""],
        "utf 16 with bom": [id3_tag([t(b"TIT2", utf16("hej 日本"), 1)]), b""],
        "utf 16 little endian": [id3_tag([t(b"TIT2", b"\xff\xfe" + "hej 日".encode("utf-16-le"), 1)]), b""],
        "utf 16 big endian": [id3_tag([t(b"TIT2", utf16("hej \U0001f600", False), 2)]), b""],
        "utf 8": [id3_tag([t(b"TIT2", "hej \U0001f600".encode(), 3, 4)], 4), b""],
        "unknown encoding": [id3_tag([t(b"TIT2", b"abc", 9), t(b"TPE1", b"x")]), b""],
        "bad bom": [id3_tag([t(b"TIT2", b"\0\0abc", 1), t(b"TPE1", b"x")]), b""],
        "lone surrogate": [id3_tag([t(b"TIT2", b"\xff\xfea\0\0\xd8b\0", 1), t(b"TPE1", b"x")]), b""],
        "user frames": [id3_tag([id3_frame(b"TXXX", b"\0my key\0my val"), id3_frame(b"TXXX", b"\0MY KEY\0other"),
                                 id3_frame(b"TXXX", b"\0title\0t"), id3_frame(b"TXXX", b"\0empty\0"),
                                 id3_frame(b"TXXX", b"\0\0no key")]), b""],
        "user frame utf 16": [id3_tag([id3_frame(b"TXXX", b"\1" + utf16("k") + b"\0\0" + utf16("v") + b"\0\0")]), b""],
        "comments": [id3_tag([id3_frame(b"COMM", b"\0engdesc\0text"), id3_frame(b"COMM", b"\0eng\0plain"),
                              id3_frame(b"COMM", b"\0deu\0second"), id3_frame(b"COMM", b"\0eng\0")]), b""],
        "lyrics": [id3_tag([id3_frame(b"USLT", b"\0engdesc\0words"), id3_frame(b"USLT", b"\0eng\0two")]), b""],
        "date from three": [id3_tag([t(b"TYER", b"1999"), t(b"TDAT", b"1503"), t(b"TIME", b"1230")]), b""],
        "date from year": [id3_tag([t(b"TYER", b"1999"), t(b"TDRC", b"2020")]), b""],
        "date not numbers": [id3_tag([t(b"TYER", b"99"), t(b"TDAT", b"1503")]), b""],
        "recording time": [id3_tag([t(b"TDRC", b"2020-01-02", 3, 4)], 4), b""],
        "v2.2": [id3_tag([id3_frame(b"TT2", b"\0Title", 2), id3_frame(b"TP1", b"\0Art", 2), id3_frame(b"TCO", b"\0(17)", 2),
                          id3_frame(b"TYE", b"\0" b"2002", 2), id3_frame(b"TDA", b"\0" b"0102", 2),
                          id3_frame(b"COM", b"\0engd\0c", 2), id3_frame(b"TRK", b"\0" b"5", 2),
                          id3_frame(b"TXX", b"\0k\0v", 2), id3_frame(b"TBP", b"\0" b"120", 2)], 2), b""],
        "v2.4": [id3_tag([id3_frame(b"TIT2", b"\3Title", 4), id3_frame(b"TSSE", b"\3Lavf", 4)], 4), b""],
        "v2.4 footer": [id3_tag([id3_frame(b"TIT2", b"\3Title", 4)], 4, 0x10) + b"3DI" + bytes([4, 0, 0x10]) + syncsafe(20), b""],
        "v2.4 tag at the end": [b"", id3_tag([t(b"TIT2", b"x", 3, 4)], 4)],
        "v2.4 sizes not syncsafe": [id3_tag([id3_frame(b"TXXX", b"\0k\0" + b"v" * 300, 3), t(b"TIT2", b"t")], 4), b""],
        "extended header v2.3": [id3_tag([b"\0\0\0\6\0\0\0\0\0\0", t(b"TIT2", b"ext")], 3, 0x40), b""],
        "extended header v2.4": [id3_tag([b"\0\0\0\6\1\0", t(b"TIT2", b"ext", 3, 4)], 4, 0x40), b""],
        "unsynchronised tag": [id3_tag([id3_frame(b"TIT2", b"\0a\xff\0\xe0b")], 3, 0x80), b""],
        "unsynchronised frame": [id3_tag([id3_frame(b"TIT2", b"\0a\xff\0\xe0b", 3, 2)]), b""],
        "encrypted frame": [id3_tag([id3_frame(b"TIT2", b"\0abc", 3, 4), t(b"TPE1", b"x")]), b""],
        "data length": [id3_tag([id3_frame(b"TIT2", b"\0\0\0\4\0abc", 3, 1), t(b"TPE1", b"x")]), b""],
        "compressed": [id3_tag([id3_frame(b"TIT2", b"\0\0\0\5" + zlib.compress(b"\0abcd"), 3, 9), t(b"TPE1", b"x")]), b""],
        "compressed lying about its size": [id3_tag([id3_frame(b"TIT2", b"\0\0\0\2" + zlib.compress(b"\0abcd"), 3, 9)]), b""],
        "empty frames": [id3_tag([id3_frame(b"TIT2", b""), id3_frame(b"TPE1", b"\0"), id3_frame(b"TALB", b"\0\0"),
                                  t(b"TCOM", b"c")]), b""],
        "padding": [id3_tag([t(b"TIT2", b"p")], 3, 0, 50), b""],
        "duplicates": [id3_tag([t(b"TIT2", b"1"), t(b"TIT2", b"2"), t(b"tit2", b"3")]), b""],
        "private frames": [id3_tag([id3_frame(b"PRIV", b"own\0\1a\\b\tx\ny\xff"), id3_frame(b"PRIV", b"own\0two"),
                                    id3_frame(b"PRIV", b"empty\0"), t(b"TIT2", b"t")]), b""],
        "pictures are not tags": [id3_tag([id3_frame(b"APIC", b"\0image/jpeg\0\3\0" + b"x" * 20), t(b"TIT2", b"t")]), b""],
        "two tags": [id3_tag([t(b"TIT2", b"a")]) + id3_tag([t(b"TIT2", b"b"), t(b"TPE1", b"c")]), b""],
        "version 5 is skipped": [id3_tag([t(b"TIT2", b"a")], 5) + id3_tag([t(b"TPE1", b"c")]), b""],
        "v1 only": [b"", id3v1(track=7)],
        "v1 only latin 1": [b"", id3v1(title=b"T\xe5l", genre=200)],
        "v1 and v2": [id3_tag([t(b"TIT2", b"v2 title")]), id3v1()],
        "v1 and an empty v2": [id3_tag([t(b"TIT2", b"")]), id3v1()],
        "v1 and only private v2": [id3_tag([id3_frame(b"PRIV", b"own\0z")]), id3v1()],
    }


@pytest.fixture(scope="module")
def mp3_audio(tmp_path_factory):
    if shutil.which("ffmpeg") is None:
        pytest.skip("needs ffmpeg")
    p = tmp_path_factory.mktemp("mp3") / "a.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=duration=1", "-ac", "1", "-ar", "22050",
                    "-write_id3v2", "0", "-write_xing", "0", str(p)], check=True)
    return p.read_bytes()


def ffprobe_version():
    out = subprocess.run(["ffprobe", "-version"], capture_output=True, text=True).stdout
    m = re.search(r"version n?(\d+)\.(\d+)", out)
    return (int(m.group(1)), int(m.group(2))) if m else (99, 0)


def comments_before_9_1(tags, text_chunks_win=False):
    # ffprobe 9.1 names an id3 comment comment-<description>-<language>, where it was the description, or comment
    # without one. In an id3 tag the first of each name stays, and in wav and aiff a text chunk wins over an id3 tag.
    # The built in reader gives the older names
    out = []
    for part in tags:
        seen, kept = set(), []
        plain = {k.lower() for k, v in part if not k.startswith("comment-")} if text_chunks_win else set()
        for k, v in part:
            if k.startswith("comment-"):
                k = k[8:].rpartition("-")[0] or "comment"
                if k.lower() in plain:
                    continue
            if k.lower() not in seen:
                seen.add(k.lower())
                kept.append((k, v))
        out.append(kept)
    return out


def test_comments_before_9_1():
    new = [[("comment-desc-eng", "text"), ("comment-eng", "plain"), ("comment-deu", "second"), ("encoder", "x")],
           [("comment-a-b-eng", "c"), ("comment", "tx")]]
    assert comments_before_9_1(new) == [[("desc", "text"), ("comment", "plain"), ("encoder", "x")], [("a-b", "c"),
                                                                                                      ("comment", "tx")]]
    chunks = [[("comment-eng", "idc"), ("comment", "chunk")], []]
    assert comments_before_9_1(chunks) == [[("comment", "idc")], []]
    assert comments_before_9_1(chunks, text_chunks_win=True) == [[("comment", "chunk")], []]


def same_as_ffprobe(path, monkeypatch, ordered=True):
    want = probe(path)
    if ffprobe_version() >= (9, 1):
        want = comments_before_9_1(want, text_chunks_win=not ordered)
    no_ffprobe(monkeypatch)
    got = where(utils2.mediainfo_json(path))
    if not ordered:
        # the order of the tags of wav id3 chunks changes between ffmpeg versions, keys and values are what counts
        got, want = ([sorted(part) for part in x] for x in (got, want))
        want = list(want)
        assert list(got) == want
    else:
        assert got == want
    assert utils2.mediainfo(path).get("TAG", {}) == dict(want[1] + want[0])


@need_ffmpeg
@pytest.mark.parametrize("name", id3_cases())
def test_id3_like_ffprobe(tmp_path, monkeypatch, mp3_audio, name):
    head, tail = id3_cases()[name]
    p = tmp_path / "a.mp3"
    p.write_bytes(head + mp3_audio + tail)
    same_as_ffprobe(str(p), monkeypatch)


@need_ffmpeg
@pytest.mark.parametrize("version", ["3", "4"])
@pytest.mark.parametrize("v1", ["0", "1"])
@pytest.mark.parametrize("name", ["common", "non ascii", "unknown", "twice", "empty", "long", "equals", "renamed"])
def test_id3_of_ffmpeg(tmp_path, monkeypatch, name, version, v1):
    if windows_cant(name):
        pytest.skip(CANT)
    args = [x for k, v in sets[name].items() for x in ("-metadata", "%s=%s" % (k, v))]
    p = str(tmp_path / "a.mp3")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=duration=1", *args, "-id3v2_version", version,
                    "-write_id3v1", v1, p], check=True)
    same_as_ffprobe(p, monkeypatch)


@need_ffmpeg
@pytest.mark.skipif(shutil.which("lame") is None, reason="needs lame")
@pytest.mark.parametrize("args", [[], ["--tt", "T", "--ta", "A", "--tl", "Al", "--ty", "2020", "--tn", "4", "--tg", "13", "--add-id3v2"],
                                  ["--id3v1-only", "--tt", "T", "--ta", "A"], ["--id3v2-only", "--tt", "T", "--tc", "C"]])
def test_id3_of_lame(tmp_path, monkeypatch, args):
    if args[:1] == ["--id3v2-only"] and ffprobe_version() < (8, 1):
        pytest.skip("older ffprobe drops this comment")
    wav, p = str(tmp_path / "a.wav"), str(tmp_path / "a.mp3")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=duration=1", wav], check=True)
    subprocess.run(["lame", "--quiet", *args, wav, p], check=True)
    same_as_ffprobe(p, monkeypatch)


def id3_of(data):
    return utils2._mp3_tags(io.BytesIO(data), len(data))[0]


def test_id3_values():
    t = text
    assert id3_of(id3_tag([t(b"TIT2", b"T"), t(b"TCON", b"(13)"), t(b"TYER", b"1999"), t(b"TDAT", b"1503")]))\
        == {"title": "T", "genre": "Pop", "date": "1999-03-15"}
    assert id3_of(id3_tag([id3_frame(b"TT2", b"\1" + utf16("å"), 2)], 2)) == {"title": "å"}
    assert id3_of(id3_tag([id3_frame(b"COMM", b"\0eng\0hi")])) == {"comment": "hi"}
    assert id3_of(id3_tag([id3_frame(b"COMM", b"\1eng\0\0\xff\xfeC\0")])) == {"comment": "C"}
    assert id3_of(id3_tag([t(b"TIT2", b"a"), t(b"TIT2", b"b")])) == {"title": "a"}
    assert id3_of(b"x" * 200 + id3v1(track=3)) == {
        "title": "Title", "artist": "Artist", "album": "Album", "date": "1999", "comment": "Comment", "track": "3", "genre": "Pop"}
    assert id3_of(id3_tag([t(b"TIT2", b"v2")]) + b"x" * 200 + id3v1()) == {"title": "v2"}
    assert id3_of(b"x" * 300) == {}


def rich():
    return id3_tag([text(b"TIT2", b"a" * 20), text(b"TIT2", utf16("b" * 9), 1), id3_frame(b"TXXX", b"\0k\0v"),
                    id3_frame(b"COMM", b"\1eng" + utf16("d") + b"\0\0" + utf16("t")), id3_frame(b"USLT", b"\0engd\0t"),
                    id3_frame(b"PRIV", b"o\0\1\2"), text(b"TYER", b"1999"), text(b"TDAT", b"1503"),
                    id3_frame(b"TIT2", b"\0\0\0\5" + zlib.compress(b"\0abcd"), 3, 9), id3_frame(b"TALB", b"\0a\xff\0b", 3, 2)])


def test_id3_prefixes_and_flips_never_raise():
    data = rich()
    for i in range(len(data) + 1):
        id3_of(data[:i])
    rng = random.Random(1)
    for _ in range(3000):
        b = bytearray(data)
        for _ in range(rng.randint(1, 4)):
            b[rng.randrange(len(b))] = rng.randrange(256)
        id3_of(bytes(b) + b"\0" * rng.randint(0, 200))


def test_id3_bad_encodings_and_sizes_never_raise():
    for enc in range(256):
        for body in (b"", b"a", b"abc\0def", b"\xff\xfea\0", b"\xfe\xff\0a\0\0\0b", b"\0\0\xd8\0"):
            for name in (b"TIT2", b"TXXX", b"COMM", b"USLT", b"TCON"):
                id3_of(id3_tag([id3_frame(name, bytes([enc]) + body + body)]))
    for size in (0, 1, 3, 9, 10, 11, 0x7f, 0x80, 0x3fff, 0x4000, 0x7fffffff, 0xffffffff):
        for ver in (2, 3, 4):
            for flags in (0, 1, 2, 4, 8, 15, 0xff):
                f = b"TIT2" + struct.pack(">I", size) + struct.pack(">H", flags) + b"\0abc" * 3
                id3_of(id3_tag([f], ver, flags & 0xf0))
                id3_of(id3_tag([f], ver, flags) + b"x" * 50)
    id3_of(b"ID3\3\0\0\x7f\x7f\x7f\x7f" + b"x" * 100)
    id3_of(b"ID3\3\0\0\x80\0\0\0" + b"x" * 100)
    id3_of(b"ID3\xff\xff\0\0\0\0\0")


def id3_speed(make, n):
    data = make(n)
    t = time.perf_counter()
    id3_of(data)
    return time.perf_counter() - t


ID3_HOSTILE = {
    "frames of size 0": (lambda n: id3_tag([id3_frame(b"TIT2", b"")] * n), 20000),
    "frames that are all different": (lambda n: id3_tag([id3_frame(b"TXXX", b"\0k%d\0v" % i) for i in range(n)]), 5000),
    "the same frame again and again": (lambda n: id3_tag([text(b"TIT2", b"x" * 100)] * n), 5000),
    "tags one after the other": (lambda n: b"ID3\3\0\0\0\0\0\0" * n, 20000),
    "tags with a lying size": (lambda n: b"ID3\3\0\0" + syncsafe(10 ** 7) + b"x" * n, 20000),
    "frames that say they are huge": (lambda n: id3_tag([b"TIT2\x0f\xff\xff\xff\0\0" + b"x" * 20] * n), 20000),
    "private frame with control bytes": (lambda n: id3_tag([id3_frame(b"PRIV", b"o\0" + b"\1" * n)]), 1 << 18),
    "compressed frame that grows": (lambda n: id3_tag([id3_frame(b"TIT2", n.to_bytes(4, "big") + zlib.compress(b"\0" * n), 3, 9)]), 1 << 18),
    "compressed frames again and again": (lambda n: id3_tag([id3_frame(b"TIT2", (1 << 20).to_bytes(4, "big") + zlib.compress(b"\0" * (1 << 20)), 3, 9)] * n), 100),
    "compressed frames that fail to inflate": (lambda n: id3_tag([id3_frame(b"TIT2", (1 << 20).to_bytes(4, "big") + zlib.compress(b"\0" * (1 << 20))[:-1], 3, 9)] * n), 100),
    "compressed frames one byte short": (lambda n: id3_tag([id3_frame(b"TIT2", ((1 << 20) - 1).to_bytes(4, "big") + zlib.compress(b"\0" * (1 << 20)), 3, 9)] * n), 100),
    "utf 16 with its zeros in the wrong place": (lambda n: id3_tag([id3_frame(b"TXXX", b"\1\xff\xfe" + b"a\0\0" * n)]), 1 << 17),
    "unsynchronised": (lambda n: id3_tag([id3_frame(b"TIT2", b"\0" + b"\xff\0" * n, 3, 2)]), 1 << 17),
}


@pytest.mark.parametrize("name", ID3_HOSTILE)
def test_id3_hostile_takes_linear_time(name):
    make, n = ID3_HOSTILE[name]
    small, big = id3_speed(make, n), id3_speed(make, 8 * n)
    # 8 times the bytes may take 8 times as long, quadratic is 64
    assert big < 25 * small + 0.05
    assert big < 10


def test_id3_reads_only_the_tags(tmp_path):
    p = tmp_path / "a.mp3"
    p.write_bytes(id3_tag([text(b"TIT2", b"t")]) + os.urandom(20_000_000) + id3v1())
    f = Counting(io.FileIO(p))
    Counting.got = 0
    assert utils2._mp3_tags(f, p.stat().st_size)[0] == {"title": "t"}
    assert Counting.got < 1000


def cover(n):
    img = b"\xff\xd8\xff\xe0" + os.urandom(n)
    pic = struct.pack(">II", 3, 10) + b"image/jpeg" + struct.pack(">I", 0) + struct.pack(">IIIII", 1, 1, 24, 0, len(img)) + img
    return base64.b64encode(pic)


@pytest.mark.parametrize("format", ["ogg", "opus"])
def test_a_cover_over_the_cap_leaves_the_other_tags(format):
    tags = [(b"title", b"T"), (b"METADATA_BLOCK_PICTURE", cover(13 << 20)), (b"artist", b"A")]
    data = _pydub2.encode(raw(), 22050, 1, 2, format, 0, tags)
    assert len(data) > 17 << 20
    f = io.BytesIO(data)
    got = utils2._convert(utils2._ogg_tags(lambda i, n: (f.seek(i), f.read(n))[1], 7 if format == "ogg" else 8), {})
    assert got == {"title": "T", "artist": "A"}


@need_ffmpeg
def test_cover_and_many_tags_like_ffprobe(tmp_path, monkeypatch):
    many = [(b"k%d" % i, b"v") for i in range(5000)] + [(b"title", b"last")]
    paths = {"a.flac": _pydub2.encode(raw(), 22050, 1, 2, "flac", 0, many),
             "b.opus": _pydub2.encode(raw(), 22050, 1, 2, "opus", 0, [(b"title", b"T"), (b"METADATA_BLOCK_PICTURE", cover(5 << 20))])}
    want = {}
    for name, data in paths.items():
        (tmp_path / name).write_bytes(data)
        want[name] = probe(tmp_path / name)
    assert len(dict(want["a.flac"][0])) > 4096
    no_ffprobe(monkeypatch)
    for name in paths:
        assert where(utils2.mediainfo_json(str(tmp_path / name))) == want[name]


@pytest.mark.parametrize("format", ["ogg", "opus"])
def test_a_cut_comment_page_gives_what_was_read(format):
    data = _pydub2.encode(raw(), 22050, 1, 2, format, 0, [(b"title", b"T" * 150000), (b"artist", b"A")])
    for cut in range(200, 170000, 997):
        f = io.BytesIO(data[:cut])
        utils2._ogg_tags(lambda i, n: (f.seek(i), f.read(n))[1], 7 if format == "ogg" else 8)


def test_inflating_that_fails_is_paid_for():
    frame = id3_frame(b"TIT2", ((1 << 20) - 1).to_bytes(4, "big") + zlib.compress(b"\0" * (1 << 20)), 3, 9)
    good = id3_frame(b"TIT2", (1 << 20).to_bytes(4, "big") + zlib.compress(b"\0" * (1 << 20)), 3, 9)
    short = id3_tag([frame] * 12)
    # the baseline inflates the same bytes without a failure, 12 MiB of tag of these must not cost more than 20 times that
    t = time.perf_counter()
    id3_of(id3_tag([good] * 12))
    base = time.perf_counter() - t
    t = time.perf_counter()
    id3_of(id3_tag([frame] * 4000)[:12 << 20])
    # the armv7 wheels are tested in qemu, where a failing inflate costs far more than one that works
    assert time.perf_counter() - t < (100 if platform.machine().startswith("armv7") else 20) * base + 0.5
    assert id3_of(short) == {}


def riff(id, body):
    return id + struct.pack("<I", len(body)) + body + b"\0" * (len(body) & 1)


def with_chunks(fmt, chunks):
    # chunks go in front of the audio, after the fmt chunk of a wav and the form header of an aiff
    data = ours().export(format=fmt).read()
    at = 36 if fmt == "wav" else 12
    out = data[:at] + chunks + data[at:]
    size = struct.pack("<I" if fmt == "wav" else ">I", len(out) - 8)
    return out[:4] + size + out[8:]


def form_chunk(id, body):
    return id + struct.pack(">I", len(body)) + body + b"\0" * (len(body) & 1)


def comm(s, enc=0):
    return id3_frame(b"COMM", bytes([enc]) + b"eng\0" + s)


def more_chunk_cases():
    one = id3_tag([comm(b"first"), text(b"TXXX", b"k\0one"), text(b"TIT2", b"T1")])
    two = id3_tag([comm(b"second"), text(b"TXXX", b"k\0two"), text(b"TXXX", b"title\0txtitle")])
    both = id3_tag([text(b"TXXX", b"title\0txtitle"), text(b"TIT2", b"T2")])
    priv = id3_tag([id3_frame(b"PRIV", b"owner\0\x01\x02ab"), text(b"TIT2", b"T")])
    tag = id3_tag([text(b"TIT2", b"Title"), text(b"TALB", b"Album"), text(b"TPE1", b"Artist")])
    wav = {"two chunks": riff(b"id3 ", one) + riff(b"id3 ", two), "two chunks reversed": riff(b"id3 ", two) + riff(b"id3 ", one),
           "title twice": riff(b"id3 ", one) + riff(b"id3 ", both), "priv": riff(b"id3 ", priv),
           "priv twice": riff(b"id3 ", priv) + riff(b"id3 ", priv)}
    aiff = {"two chunks": form_chunk(b"ID3 ", one) + form_chunk(b"ID3 ", two),
            "two chunks reversed": form_chunk(b"ID3 ", two) + form_chunk(b"ID3 ", one),
            "title twice": form_chunk(b"ID3 ", one) + form_chunk(b"ID3 ", both), "priv": form_chunk(b"ID3 ", priv)}
    for name, text_id, frame in (("comment", b"ANNO", comm(b"idc")), ("title", b"NAME", text(b"TXXX", b"title\0tx")),
                                 ("author", b"AUTH", text(b"TXXX", b"AUTHOR\0x")), ("renamed", b"NAME", text(b"TIT2", b"T"))):
        a, b = form_chunk(text_id, b"chunk"), form_chunk(b"ID3 ", id3_tag([frame]))
        aiff["text then id3 " + name], aiff["id3 then text " + name] = a + b, b + a
    # ffmpeg reads on past the end of a wav chunk, into whatever follows it
    for cut in (25, 28, 33, len(tag) - 3, len(tag) - 1):
        wav["cut at %d" % cut] = b"id3 " + struct.pack("<I", cut) + tag[:cut] + b"\0" * (cut & 1) + riff(b"JUNK", tag[cut:])
    aiff["cut after the tags"] = form_chunk(b"ID3 ", tag + b"\0" * 5)
    # ffprobe passes the bytes of a frame id on, a broken one comes out with a replacement character
    odd = id3_tag([text(b"TI\x892", b"x"), text(b"TIT2", b"T")])
    wav["odd frame id"], aiff["odd frame id"] = riff(b"id3 ", odd), form_chunk(b"ID3 ", odd)
    return {"wav": wav, "aiff": aiff}


def tag_chunk_cases():
    cases, more = base_chunk_cases(), more_chunk_cases()
    return {f: {**cases[f], **more[f]} for f in cases}


def base_chunk_cases():
    tag = id3_tag([text(b"TIT2", b"Title"), text(b"TPE1", "Art \xe5".encode("latin-1")), text(b"TXXX", b"my key\0v")])
    tag4 = id3_tag([id3_frame(b"TIT2", b"\3T\xc3\xa5", 4), id3_frame(b"TALB", b"\0Al", 4)], ver=4)
    info = riff(b"LIST", b"INFO" + riff(b"INAM", b"Info title\0") + riff(b"IART", b"Info artist\0"))
    return {
        "wav": {"id3 chunk": riff(b"id3 ", tag), "ID3 chunk": riff(b"ID3 ", tag), "v2.4": riff(b"id3 ", tag4),
                "info then id3": info + riff(b"id3 ", tag), "id3 then info": riff(b"id3 ", tag) + info,
                "two": riff(b"id3 ", tag) + riff(b"ID3 ", tag4), "empty": riff(b"id3 ", b""),
                "short": riff(b"id3 ", tag[:15]), "stacked": riff(b"id3 ", tag + tag4)},
        "aiff": {"ID3 chunk": form_chunk(b"ID3 ", tag), "v2.4": form_chunk(b"ID3 ", tag4),
                 "name then id3": form_chunk(b"NAME", b"Name") + form_chunk(b"ID3 ", tag),
                 "id3 then name": form_chunk(b"ID3 ", tag) + form_chunk(b"NAME", b"Name") + form_chunk(b"ANNO", b"n"),
                 "lower case": form_chunk(b"id3 ", tag), "empty": form_chunk(b"ID3 ", b""),
                 "all text": form_chunk(b"NAME", b"N") + form_chunk(b"AUTH", b"A") + form_chunk(b"(c) ", b"C") +
                 form_chunk(b"ANNO", b"x\0y"), "twice": form_chunk(b"ANNO", b"a") + form_chunk(b"ANNO", b"b")},
    }


@need_ffmpeg
@pytest.mark.parametrize("fmt,name", [(f, n) for f, c in tag_chunk_cases().items() for n in c])
def test_id3_chunks_of_wav_and_aiff_like_ffprobe(tmp_path, monkeypatch, fmt, name):
    p = tmp_path / ("a." + fmt)
    p.write_bytes(with_chunks(fmt, tag_chunk_cases()[fmt][name]))
    same_as_ffprobe(str(p), monkeypatch, ordered=False)


def chunk_of(fmt, tag):
    return riff(b"id3 ", tag) if fmt == "wav" else form_chunk(b"ID3 ", tag)


def squeezed(n, key):
    # a v2.4 tag with one compressed TXXX frame that inflates to n bytes
    body = zlib.compress(b"\0" + key + b"\0" + b"v" * n)
    return id3_tag([id3_frame(b"TXXX", struct.pack(">I", n + len(key) + 2) + body, 4, 9)], 4)


@pytest.mark.parametrize("fmt", ["wav", "aiff"])
def test_id3_chunks_share_one_budget_for_inflating(tmp_path, monkeypatch, fmt):
    no_ffprobe(monkeypatch)
    n = utils2.LIMIT // 2 - 65536
    p = tmp_path / ("a." + fmt)
    p.write_bytes(with_chunks(fmt, b"".join(chunk_of(fmt, squeezed(n, b"k%d" % i)) for i in range(30))))
    assert p.stat().st_size < 1 << 20
    # in a process of its own, tracemalloc counts every thread, and a thread left from another test can allocate
    code = ("import os, tracemalloc\nimport pydub2.utils as u\nw = u.which\n"
            "u.which = lambda p: None if os.path.basename(p) in ('ffprobe', 'avprobe') else w(p)\n"
            "tracemalloc.start()\ntags = u.mediainfo(%r)['TAG']\n"
            "print(tracemalloc.get_traced_memory()[1], list(tags), len(tags.get('k0', '')))" % str(p))
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    peak, rest = out.stdout.strip().split(" ", 1)
    keys, size = rest.rsplit(" ", 1)
    # the first tag fits the text budget of the file, the next ones find too little left
    assert keys == "['k0']" and int(size) == n
    assert int(peak) < 80 << 20


@pytest.mark.parametrize("fmt", ["wav", "aiff"])
def test_id3_chunks_stop_at_the_tag_cap(tmp_path, monkeypatch, fmt):
    no_ffprobe(monkeypatch)
    chunks = [chunk_of(fmt, id3_tag([text(b"TXXX", b"k%d\0v" % (4000 * j + i)) for i in range(4000)])) for j in range(100)]
    p = tmp_path / ("a." + fmt)
    p.write_bytes(with_chunks(fmt, b"".join(chunks)))
    t = time.perf_counter()
    tags = utils2.mediainfo(str(p))["TAG"]
    assert len(tags) == utils2.MAX_FRAMES <= utils2.MAX_TAGS
    assert list(tags) == ["k%d" % i for i in range(len(tags))]
    assert time.perf_counter() - t < 5


@pytest.mark.parametrize("fmt", ["wav", "aiff"])
def test_id3_chunk_that_claims_too_much(tmp_path, monkeypatch, fmt):
    no_ffprobe(monkeypatch)
    tag = id3_tag([text(b"TIT2", b"t")])
    claim = tag[:6] + syncsafe(2 ** 27) + tag[10:]
    p = tmp_path / ("a." + fmt)
    p.write_bytes(with_chunks(fmt, chunk_of(fmt, claim)))
    t = time.perf_counter()
    info = utils2.mediainfo(str(p))
    assert time.perf_counter() - t < 5
    # ffmpeg refuses an aiff like this, the audio loads here and the chunk gives no tags. wav reads on to the end of the file
    assert info.get("TAG", {}) == ({"title": "t"} if fmt == "wav" else {})
    assert len(AudioSegment.from_file(str(p)).raw_data) == len(raw())


def test_id3_chunk_tags_without_ffprobe(tmp_path, monkeypatch):
    # what the oracle tests above check against ffprobe, written out
    no_ffprobe(monkeypatch)
    one = id3_tag([comm(b"first"), text(b"TXXX", b"k\0one"), text(b"TIT2", b"T1")])
    two = id3_tag([comm(b"second"), text(b"TXXX", b"k\0two"), text(b"TXXX", b"title\0tx"), text(b"TALB", b"Al")])
    priv = id3_tag([id3_frame(b"PRIV", b"owner\0\x01\x02ab")])
    want = {"comment": "first", "k": "one", "title": "T1", "album": "Al"}
    for fmt, chunks, tags in (
            ("wav", riff(b"id3 ", one) + riff(b"ID3 ", two), want),
            ("aiff", form_chunk(b"ID3 ", one) + form_chunk(b"ID3 ", two), want),
            ("aiff", form_chunk(b"NAME", b"Nm") + form_chunk(b"ID3 ", id3_tag([text(b"TXXX", b"title\0x")])), {"title": "Nm"}),
            ("aiff", form_chunk(b"ID3 ", priv), {}),
            ("wav", riff(b"id3 ", priv), {"id3v2_priv.owner": "\\x01\\x02ab"})):
        p = tmp_path / ("a." + fmt)
        p.write_bytes(with_chunks(fmt, chunks))
        assert utils2.mediainfo(str(p)).get("TAG", {}) == tags


def timed(path):
    t = time.perf_counter()
    info = utils2.mediainfo(str(path))
    return info, time.perf_counter() - t


@pytest.mark.parametrize("fmt", ["wav", "aiff"])
def test_id3_chunks_that_chain_are_read_once(tmp_path, monkeypatch, fmt):
    no_ffprobe(monkeypatch)
    # each tag claims 8 bytes, which is the header of the next chunk, so a tag leads on through all the chunks after it
    tag = b"ID3\x04\x00\x00" + syncsafe(8)
    chunk = (b"id3 " + struct.pack("<I", 10) if fmt == "wav" else b"ID3 " + struct.pack(">I", 10)) + tag
    p = tmp_path / ("a." + fmt)
    p.write_bytes(with_chunks(fmt, chunk * 4000))
    info, took = timed(p)
    assert took < 4 and len(AudioSegment.from_file(str(p)).raw_data) == len(raw())


@pytest.mark.parametrize("fmt", ["wav", "aiff"])
def test_many_id3_chunks_cost_the_same_with_many_tags_before(tmp_path, monkeypatch, fmt):
    no_ffprobe(monkeypatch)
    keys = [bytes(97 + i // 26 ** j % 26 for j in range(4)) for i in range(60000)]
    info = riff(b"LIST", b"INFO" + b"".join(k + struct.pack("<I", 2) + b"v\0" for k in keys)) if fmt == "wav" else b""
    empty = b"ID3\x04\x00\x00" + syncsafe(0)
    one = id3_tag([text(b"TXXX", b"k\0v")], 4)
    chunk = riff(b"id3 ", empty) if fmt == "wav" else form_chunk(b"ID3 ", empty)
    last = riff(b"id3 ", one) if fmt == "wav" else form_chunk(b"ID3 ", one)
    p = tmp_path / ("a." + fmt)
    p.write_bytes(with_chunks(fmt, info + chunk * 400 + last))
    tags, took = timed(p)
    assert took < 4 and tags["TAG"]["k"] == "v" and len(tags["TAG"]) == (60001 if fmt == "wav" else 1)


def priv_frame(n):
    # one compressed PRIV frame that holds n bytes of \x80, the escaped text is 4 times as long
    body = zlib.compress(b"owner\0" + b"\x80" * n)
    return id3_tag([id3_frame(b"PRIV", struct.pack(">I", n + 6) + body, 4, 9)], 4)


def peak_of(path):
    tracemalloc.start()
    try:
        tags = utils2.mediainfo(str(path)).get("TAG", {})
        return tags, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def test_a_big_priv_frame_is_not_made_four_times_as_big_in_a_wav(tmp_path, monkeypatch):
    no_ffprobe(monkeypatch)
    p = tmp_path / "a.wav"
    p.write_bytes(with_chunks("wav", riff(b"id3 ", priv_frame(15 << 20))))
    tags, peak = peak_of(p)
    assert sum(map(len, tags.values())) <= utils2.LIMIT and peak < 50 << 20


def test_a_big_priv_frame_is_not_made_four_times_as_big_in_an_mp3(tmp_path, monkeypatch, mp3_audio):
    no_ffprobe(monkeypatch)
    p = tmp_path / "a.mp3"
    p.write_bytes(priv_frame(15 << 20) + mp3_audio)
    tags, peak = peak_of(p)
    assert sum(map(len, tags.values())) <= utils2.LIMIT and peak < 50 << 20


def test_a_priv_frame_that_fits_is_escaped_like_before(tmp_path, monkeypatch):
    no_ffprobe(monkeypatch)
    n = 200000
    p = tmp_path / "a.wav"
    p.write_bytes(with_chunks("wav", riff(b"id3 ", priv_frame(n))))
    assert utils2.mediainfo(str(p))["TAG"] == {"id3v2_priv.owner": "\\x80" * n}


def test_id3_chunk_tag_order(tmp_path, monkeypatch):
    # the order ffmpeg 6.1.1 gives, ffmpeg 9 puts the renamed keys first in some of these
    no_ffprobe(monkeypatch)
    tag = id3_tag([text(b"TIT2", b"Title"), text(b"TXXX", b"my key\0v")])
    info = riff(b"LIST", b"INFO" + riff(b"INAM", b"Info title\0") + riff(b"IART", b"Info artist\0"))
    two = id3_tag([text(b"TIT2", b"T2"), text(b"TALB", b"Al")])
    priv = id3_tag([id3_frame(b"PRIV", b"owner\0ab"), text(b"TIT2", b"T")])
    for chunks, want in (
            (riff(b"id3 ", tag) + info, ["my key", "title", "artist"]),
            (riff(b"id3 ", tag) + riff(b"id3 ", two), ["my key", "title", "album"]),
            (riff(b"id3 ", priv) * 2, ["id3v2_priv.owner", "title"])):
        p = tmp_path / "a.wav"
        p.write_bytes(with_chunks("wav", chunks))
        assert list(utils2.mediainfo_json(str(p))["format"]["tags"]) == want


@need_ffmpeg
@pytest.mark.parametrize("probe", [True, False])
@pytest.mark.parametrize("format", formats + ["mp3"])
def test_read_tags(tmp_path, monkeypatch, format, probe):
    import pydub2
    p = str(tmp_path / ("a." + format))
    ours().export(p, format=format, tags={"title": "T", "artist": "A"}).close()
    want = pydub.utils.mediainfo(p)["TAG"]
    if not probe:
        no_ffprobe(monkeypatch)
    assert pydub2.read_tags(p) == want
    with open(p, "rb") as f:
        assert pydub2.read_tags(f) == want
    assert want["title"] == "T" and want["artist"] == "A"


@pytest.mark.parametrize("probe", [True, False])
def test_read_tags_of_a_file_without_tags_or_no_file(tmp_path, monkeypatch, probe):
    import pydub2
    if not probe:
        no_ffprobe(monkeypatch)
    p = tmp_path / "a.wav"
    ours().export(str(p), format="wav").close()
    assert pydub2.read_tags(str(p)) == {}
    assert pydub2.read_tags(p) == {}
    with pytest.raises(FileNotFoundError):
        pydub2.read_tags(str(tmp_path / "missing.flac"))
