import io
import json
import shutil
import struct
import subprocess

import pytest

import pydub2
from pydub2 import AudioSegment, _ffmpeg, _mp3
from pydub2.exceptions import CouldntDecodeError, CouldntEncodeError

seg = AudioSegment.silent(3000, 44100)
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
needs_probe = pytest.mark.skipif(shutil.which("ffprobe") is None, reason="needs ffprobe")
needs_lame = pytest.mark.skipif(not _mp3.available(), reason="needs pydub2-mp3")
ODD = [(0, 501, "a=b;c#d\\e\\"), (501, 1000, "to\nlinjer\r\n[CHAPTER]"), (1000, 1501, "æ\u0100語\U0001f600"), (1501, 2000, ""),
       (2000, 2500, "# ;\\\n" + "x" * 121), (2500, 3000, " x" * 200)]


@pytest.fixture(params=["ffmpeg", "lame"])
def way(request, monkeypatch):
    if request.param == "ffmpeg":
        if shutil.which("ffmpeg") is None:
            pytest.skip("needs ffmpeg")
        monkeypatch.setattr(_mp3, "available", lambda: False)
    else:
        if not _mp3.available():
            pytest.skip("needs pydub2-mp3")
        monkeypatch.setattr(_ffmpeg, "find", lambda converter: None)


def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_chapters", "-of", "json", str(path)], capture_output=True, check=True)
    return [(round(float(c["start_time"]) * 1000), round(float(c["end_time"]) * 1000), c.get("tags", {}).get("title", ""))
            for c in json.loads(out.stdout)["chapters"]]


def both(path, chapters, **kwargs):
    # the same file from export and from writer
    seg.export(path, format=path.suffix[1:], chapters=chapters, **kwargs).close()
    yield path
    live = []
    with AudioSegment.writer(path, chapters=live, **kwargs) as out:
        for i, chapter in enumerate(chapters):
            out.write(seg[i * 500:(i + 1) * 500])
            live.append(chapter)
        out.write(seg[len(chapters) * 500:])
    yield path


@pytest.mark.parametrize("kwargs", [{}, {"tags": {"title": "Bog", "artist": "æ\u0100"}}])
def test_mp3(tmp_path, way, kwargs):
    for path in both(tmp_path / "a.mp3", ODD, **kwargs):
        assert pydub2.read_chapters(path) == pydub2.read_chapters(io.BytesIO(path.read_bytes())) == ODD
        assert abs(len(AudioSegment.from_file(path)) - 3000) < 60
        if shutil.which("ffprobe"):
            # ffmpeg names a chapter without a title after its id
            got = [(x, y, "" if t.startswith("chp") else t) for x, y, t in probe(path)]
            # 8.0 and older lose the last one, its title is over 126 bytes
            assert got == ODD or got == ODD[:-1]
        assert pydub2.read_tags(path).get("title") == kwargs.get("tags", {}).get("title")


@needs_ffmpeg
def test_mp3_id3v23(tmp_path):
    seg.export(tmp_path / "a.mp3", format="mp3", chapters=ODD, tags={"title": "T"}, id3v2_version="3", parameters=["-ac", "2", "-id3v2_version", "3"]).close()
    assert (tmp_path / "a.mp3").read_bytes()[3] == 3
    assert pydub2.read_chapters(tmp_path / "a.mp3") == ODD


@needs_ffmpeg
@needs_probe
@pytest.mark.parametrize("ext", ["m4a", "m4b", "mp4"])
def test_mp4(tmp_path, ext):
    png = tmp_path / "c.png"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=64x64", "-frames:v", "1", str(png)], check=True)
    for path in both(tmp_path / ("a." + ext), ODD, cover=png, tags={"title": "Bog"}):
        assert pydub2.read_chapters(path) == probe(path) == ODD
        assert pydub2.read_cover(path)[:3] == b"\xff\xd8\xff"
        assert pydub2.read_tags(path)["title"] == "Bog"
        assert abs(len(AudioSegment.from_file(path)) - 3000) < 60


@needs_ffmpeg
def test_many(tmp_path):
    many = [(i * 5, i * 5 + 5, "Kapitel %d" % i) for i in range(600)]
    for name in ("a.mp3", "a.m4b"):
        for path in both(tmp_path / name, many):
            assert pydub2.read_chapters(path) == many
            # a table of contents takes 255, the 256th is the first in the next one
            assert name != "a.mp3" or path.read_bytes().count(b"chp255\0") == 2


def test_no_chapters_changes_nothing(tmp_path, way):
    plain = seg.export(format="mp3").read()
    assert seg.export(format="mp3", chapters=[]).read() == plain
    assert pydub2.read_chapters(io.BytesIO(plain)) == []
    for chapters in (None, []):
        with AudioSegment.writer(tmp_path / "a.mp3", chapters=chapters) as out:
            out.write(seg)
        assert pydub2.read_chapters(tmp_path / "a.mp3") == [] and len(AudioSegment.from_file(tmp_path / "a.mp3")) == 3000


def test_order_overlap_and_range():
    rule = _ffmpeg.chapter_list
    assert rule([(1000, 9000, "b"), (0, 1500, "a"), (3000, 4000, "past"), (500, 500, "empty")], 3000) == [(0, 500, "a"), (1000, 3000, "b")]
    assert rule([(0.4, 999.6, "a"), (1000, 1200.5, "b")], 3000) == [(0, 1000, "a"), (1000, 1200, "b")]
    assert rule([(0, 9, "a\udc80")], 9) == [(0, 9, "a\ufffd")]
    for bad in ((-1, 5, "a"), (5, 4, "a"), (0, float("nan"), "a"), (0, float("inf"), "a"), (0, 5, "a\0b"), (0, 5)):
        with pytest.raises(ValueError):
            rule([bad])
    for bad in ((0, 5, None), (0, 5, b"a"), ("0", 5, "a"), 5):
        with pytest.raises(TypeError):
            rule([bad])


@needs_ffmpeg
def test_mp4_starts_at_zero(tmp_path):
    for path in both(tmp_path / "a.m4b", [(700, 1000, "a"), (1500, 2000, "b")]):
        assert pydub2.read_chapters(path) == [(0, 700, ""), (700, 1500, "a"), (1500, 2000, "b")]


@needs_lame
def test_mp3_keeps_gaps_and_has_limits(tmp_path, way):
    for path in both(tmp_path / "a.mp3", [(700, 1000, "a"), (1500, 9000, "past the end"), (9000, 9500, "gone")]):
        assert pydub2.read_chapters(path) == [(700, 1000, "a"), (1500, 3000, "past the end")]
    for bad in ([(0, 2 ** 32, "a")], [(0, 1, "a" * (1 << 27))], [(i, i + 1, "") for i in range(255 * 255 + 1)]):
        with pytest.raises(CouldntEncodeError):
            _mp3.chapter_tag(io.BytesIO(), bad)


@pytest.mark.parametrize("format", ["wav", "ogg", "flac", "raw", "webm"])
def test_format_without_chapters(tmp_path, format):
    with pytest.raises(ValueError, match="chapters can go in mp3, m4a, m4b, mp4, not in " + format):
        seg.export(tmp_path / "a", format=format, chapters=[(0, 1000, "a")])
    with pytest.raises(ValueError, match="chapters can go in"):
        AudioSegment.writer(tmp_path / "a", format, chapters=[])
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("format", ["wav", "ogg", "flac", "raw"])
def test_export_takes_the_empty_list_of_a_file_without_chapters(format):
    none = pydub2.read_chapters(seg.export(format="wav"))
    assert none == [] and len(seg.export(format=format, chapters=none).read())


def test_chapters_from_a_generator(tmp_path, way):
    chapters = [(0, 1000, "a"), (1000, 6000, "b")]
    with AudioSegment.writer(tmp_path / "a.mp3", chapters=(c for c in chapters)) as out:
        out.write(seg)
        out.write(seg)
    assert pydub2.read_chapters(tmp_path / "a.mp3") == chapters


@needs_lame
def test_writer_finds_a_bad_chapter_at_the_next_write(tmp_path):
    chapters = []
    with pytest.raises(ValueError):
        with AudioSegment.writer(tmp_path / "a.mp3", chapters=chapters) as out:
            out.write(seg)
            chapters.append((5, 4, "a"))
            out.write(seg)
            pytest.fail("not found")
    assert not list(tmp_path.iterdir())


@needs_lame
def test_writer_finds_a_bad_chapter_that_is_not_the_last(tmp_path):
    chapters = []
    with pytest.raises(ValueError):
        with AudioSegment.writer(tmp_path / "a.mp3", chapters=chapters) as out:
            out.write(seg)
            chapters += [(5, 4, "a"), (5, 6, "b")]
            out.write(seg)
            pytest.fail("not found")


def size4(n, ver):
    return bytes(n >> k & 127 for k in (21, 14, 7, 0)) if ver == 4 else n.to_bytes(4, "big")


def frame(name, d, ver, flags=0):
    return name + size4(len(d), ver) + bytes([0, flags]) + d


def tag(body, ver, flags=0):
    return b"ID3" + bytes([ver, 0, flags]) + size4(len(body), 4) + body


def chap(start, end, inner, ver, flags=0):
    return frame(b"CHAP", b"c%d\0" % start + struct.pack(">IIII", start, end, 0, 0) + inner, ver, flags)


@pytest.mark.parametrize("ver", [3, 4])
def test_id3(ver):
    def tit(d):
        return frame(b"TIT2", d, ver)

    body = chap(2000, 3000, tit(b"\0caf\xe9\0"), ver) + chap(0, 1000, tit(b"\1\xfe\xff" + "語".encode("utf-16-be")), ver)
    body += chap(1000, 2000, frame(b"TIT3", b"\0no", ver) + tit(b"\3" + b"l" * 200), ver) + chap(3000, 3001, b"", ver)
    body += chap(9, 8, tit(b"\0backwards"), ver)
    want = [(0, 1000, "語"), (1000, 2000, "l" * 200), (2000, 3000, "café"), (3000, 3001, "")]
    assert pydub2.read_chapters(io.BytesIO(tag(body, ver) + bytes(100))) == want


def test_id3_unsynchronised():
    title = b"\1\xff\xfe" + "\u00ff\u0100ab".encode("utf-16-le")
    undo = lambda d: d.replace(b"\xff", b"\xff\0")  # more than has to be, which is allowed
    # 2.3 does the whole tag, sizes and all, 2.4 each frame, and the size counts what is in the file
    body = b"".join(chap(i, i + 1, frame(b"TIT2", title, 3), 3) for i in (255, 256, 511))
    assert pydub2.read_chapters(io.BytesIO(tag(undo(body), 3, 128))) == [(i, i + 1, "\u00ff\u0100ab") for i in (255, 256, 511)]
    body = b"".join(frame(b"CHAP", undo(chap(i, i + 1, frame(b"TIT2", title, 4), 4)[10:]), 4, 2) for i in (255, 256, 511))
    assert pydub2.read_chapters(io.BytesIO(tag(body, 4, 128))) == [(i, i + 1, "\u00ff\u0100ab") for i in (255, 256, 511)]


def box(name, *parts):
    d = b"".join(parts)
    return struct.pack(">I", 8 + len(d)) + name + d


def nums(*n):
    return struct.pack(">%dI" % len(n), *n)


def m4b(texts=(), scale=1000, stsz=None, stsc=(1, 1, 1, 2, 2, 1), stts=None, chpl=b"", handler=b"text", ref=2, big=False, repeat=1):
    ftyp = box(b"ftyp", b"M4B \0\0\0\0")
    data = [struct.pack(">H", len(t)) + t for t in texts]
    # the first chunk has one sample and the others two, by the default stsc
    chunks, at = [], len(ftyp) + 8
    for i, d in enumerate(data):
        if i == 0 or i % 2:
            chunks.append(at)
        at += len(d)
    chunks *= repeat
    stts = stts or nums(len(data), scale)
    stbl = box(b"stbl", box(b"stts", nums(0, len(stts) // 8), stts), box(b"stsc", nums(0, len(stsc) // 3, *stsc)),
               stsz or box(b"stsz", nums(0, 0, len(data), *map(len, data))),
               box(b"co64", nums(0, len(chunks)), struct.pack(">%dQ" % len(chunks), *chunks)) if big else box(b"stco", nums(0, len(chunks), *chunks)))
    text = box(b"trak", box(b"tkhd", nums(0, 0, 0, 2, 0, 0)), box(b"mdia", box(b"mdhd", nums(0, 0, 0, scale, 0, 0)),
               box(b"hdlr", nums(0, 0), handler, bytes(13)), box(b"minf", stbl)))
    sound = box(b"trak", box(b"tkhd", nums(0x1000000, 0, 0, 0, 0, 1, 0, 0)), box(b"tref", box(b"chap", nums(7, ref))))
    return ftyp + box(b"mdat", *data) + box(b"moov", box(b"mvhd", nums(0, 0, 0, 600, 6000)), sound, text, box(b"udta", box(b"chpl", chpl) if chpl else b""))


CHPL = b"".join(struct.pack(">QB", t * 10000, len(s)) + s for t, s in ((4000, b"b"), (0, "\u00e6".encode())))


def test_mp4_layouts():
    texts = [b"a", b"\xfe\xff" + "語".encode("utf-16-be"), b"", b"\xff\xfed\0", "\u00e6".encode()]
    want = [(i * 1000, i * 1000 + 1000, t) for i, t in enumerate(["a", "語", "", "d", "\u00e6"])]
    layout = dict(stsc=(1, 1, 1, 2, 2, 1))
    for kw in ({}, {"big": True}, {"scale": 44100}, {"handler": b"sbtl"}, {"chpl": bytes(4) + b"\2" + CHPL}):
        assert pydub2.read_chapters(io.BytesIO(m4b(texts, **layout, **kw))) == want
    # without the track the list of Nero, with a count of one byte or four
    nero = [(0, 4000, "\u00e6"), (4000, 10000, "b")]
    for head in (bytes(4) + b"\2", b"\1" + bytes(7) + b"\2"):
        for kw in ({"handler": b"vide"}, {"ref": 5}, {}):
            assert pydub2.read_chapters(io.BytesIO(m4b(texts if kw else (), chpl=head + CHPL, **kw))) == nero


BAD = {
    "no timescale": m4b([b"a"], scale=0), "a size of all bits": m4b([b"a"], stsz=box(b"stsz", nums(0, 2 ** 32 - 1, 2 ** 32 - 1))),
    "no chunk runs": m4b([b"a"], stsc=()), "chpl cut": m4b(chpl=b"\1"), "chpl count": m4b(chpl=b"\1" + b"\xff" * 8),
    "chap": tag(frame(b"CHAP", b"a", 3) + frame(b"CHAP", b"", 3) + frame(b"CHAP", b"a\0" + bytes(15), 3), 3), "empty": b"", "flac": b"fLaC",
    "moov past the end": box(b"ftyp", b"M4B ") + b"\xff\xff\xff\xffmoov",
}


@pytest.mark.parametrize("name", BAD)
def test_damage(name):
    got = pydub2.read_chapters(io.BytesIO(BAD[name]))
    assert got == [] or name == "a size of all bits"


def test_every_cut_and_flipped_byte():
    files = [m4b([b"a", b"b", b"c"], chpl=bytes(4) + b"\2" + CHPL)]
    files += [tag(chap(1, 2, frame(b"TIT2", b"\1\xff\xfea\0", v), v) * 2, v, 128) for v in (3, 4)]
    for data in files:
        for i in range(len(data)):
            for d in (data[:i], data[:i] + b"\xff" + data[i + 1:], data[:i] + b"\0" + data[i + 1:]):
                for start, end, title in pydub2.read_chapters(io.BytesIO(d)):
                    assert 0 <= start <= end and isinstance(title, str)


def test_a_small_file_gives_no_huge_list():
    # every sample is the same 64 kB, and the tables say there are four billion of them
    data = m4b([b"a" * 65000], stsz=box(b"stsz", nums(0, 65002, 2 ** 32 - 1)), stsc=(1, 1, 1), stts=nums(2 ** 32 - 1, 1), repeat=4096)
    assert 1 < len(pydub2.read_chapters(io.BytesIO(data))) < 300
    data = m4b([b""], stsz=box(b"stsz", nums(0, 1, 2 ** 32 - 1)), stsc=(1, 2 ** 32 - 1, 1), stts=nums(2 ** 32 - 1, 1))
    assert len(pydub2.read_chapters(io.BytesIO(data))) <= 4096


def test_missing_and_too_big(tmp_path, monkeypatch):
    with pytest.raises(FileNotFoundError):
        pydub2.read_chapters(tmp_path / "none.mp3")
    monkeypatch.setattr(pydub2, "max_file_size", 50)
    with pytest.raises(CouldntDecodeError, match="max_file_size"):
        pydub2.read_chapters(io.BytesIO(bytes(100)))


@needs_ffmpeg
@pytest.mark.parametrize("ext", ["m4a", "m4b", "mp4"])
def test_export_takes_the_format_from_the_extension(tmp_path, ext):
    path = tmp_path / ("a." + ext)
    seg.export(path, chapters=[(0, 3000, "a")]).close()
    assert path.read_bytes()[4:8] == b"ftyp"
    assert pydub2.read_chapters(path) == [(0, 3000, "a")]
