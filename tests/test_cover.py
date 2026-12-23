import base64
import io
import shutil
import struct

import pytest

import _pydub2
import pydub2
from pydub2 import AudioSegment, _mp3

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
JPG = b"\xff\xd8\xff\xe0" + bytes(range(256)) * 8
seg = AudioSegment.silent(500, 44100)
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


def picture(data, kind=3):
    return struct.pack(">II", kind, 9) + b"image/png" + struct.pack(">I", 2) + b"hi" + bytes(16) + struct.pack(">I", len(data)) + data


def id3(*frames, ver=3):
    body = b""
    for name, d in frames:
        body += name + (len(d).to_bytes(3, "big") if ver == 2 else len(d).to_bytes(4, "big") + bytes(2)) + d
    n = len(body)
    return b"ID3" + bytes([ver, 0, 0, n >> 21 & 127, n >> 14 & 127, n >> 7 & 127, n & 127]) + body


@pytest.mark.parametrize("desc", [b"\0" + b"hi\0", b"\1" + b"\xff\xfe" + "\u0100h".encode("utf-16-le") + b"\0\0", b"\3\0"])
def test_id3(tmp_path, desc):
    front = desc[:1] + b"image/jpeg\0\3" + desc[1:] + JPG
    back = b"\0image/png\0\4\0" + PNG
    tag = id3((b"TIT2", b"\0T"), (b"APIC", back), (b"APIC", front))
    assert pydub2.read_cover(io.BytesIO(tag + bytes(100))) == JPG
    assert pydub2.read_cover(io.BytesIO(id3((b"APIC", back)))) == PNG
    assert pydub2.read_cover(io.BytesIO(id3((b"PIC", desc[:1] + b"JPG\3" + desc[1:] + JPG), ver=2))) == JPG
    wav = seg.export(format="wav").read() + b"id3 " + struct.pack("<I", len(tag)) + tag
    (tmp_path / "a.wav").write_bytes(wav)
    assert pydub2.read_cover(tmp_path / "a.wav") == JPG
    flac = seg.export(format="flac").read()
    assert pydub2.read_cover(io.BytesIO(tag + flac)) == JPG


@pytest.mark.parametrize("format", ["ogg", "opus"])
def test_ogg(format):
    tags = [(b"title", b"T"), (b"metadata_block_picture", base64.b64encode(picture(JPG * 60, 4))),
            (b"METADATA_BLOCK_PICTURE", base64.b64encode(picture(PNG * 900)))]
    out = _pydub2.encode(seg.raw_data, 44100, 1, 2, format, 0, tags)
    assert pydub2.read_cover(io.BytesIO(out)) == PNG * 900


def test_flac():
    flac = seg.export(format="flac").read()
    d = picture(PNG)
    assert pydub2.read_cover(io.BytesIO(flac[:42] + b"\x06" + len(d).to_bytes(3, "big") + d + flac[42:])) == PNG


def test_none_and_damage(tmp_path):
    for format in ("wav", "flac", "ogg", "opus"):
        assert pydub2.read_cover(seg.export(format=format)) is None
    for data in (b"", b"abc", id3((b"APIC", b"\0")), id3((b"APIC", b"\1image/png\0\3\xff\xfea")), b"fLaC\x86\0\0\3abc",
                 b"\0\0\0\x08ftyp\0\0\0\x01moov", b"\0\0\0\x08ftyp\0\0\0\x01free" + b"\xff" * 8, b"\0\0\0\x08ftyp\0\0\0\0moov\0\0\0\x09udta\0"):
        assert pydub2.read_cover(io.BytesIO(data)) is None
    with pytest.raises(FileNotFoundError):
        pydub2.read_cover(tmp_path / "none.mp3")


@pytest.mark.skipif(not _mp3.available(), reason="needs pydub2-mp3")
def test_mp3_round_trip(monkeypatch):
    monkeypatch.setattr("pydub2._ffmpeg.find", lambda converter: None)
    assert pydub2.read_cover(seg.export(format="mp3", cover=PNG)) == PNG
    buf = io.BytesIO()
    with AudioSegment.writer(buf, "mp3", cover=PNG, tags={"title": "T"}) as out:
        out.write(seg)
    assert pydub2.read_cover(buf) == PNG and pydub2.read_tags(buf)["title"] == "T"


@needs_ffmpeg
def test_m4a_round_trip(tmp_path):
    img = tmp_path / "c.png"
    import subprocess
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=64x64", "-frames:v", "1", str(img)], check=True)
    with AudioSegment.writer(tmp_path / "a.m4b", cover=img, tags={"title": "Bog"}) as out:
        out.write(seg)
    cover = pydub2.read_cover(tmp_path / "a.m4b")
    assert cover[:3] == b"\xff\xd8\xff"
    tags = pydub2.read_tags(tmp_path / "a.m4b")
    # from one format to the next
    for format in ("m4a", "mp3"):
        AudioSegment.from_file(tmp_path / "a.m4b").export(tmp_path / ("b." + format), format=format, tags=tags, cover=cover)
        assert pydub2.read_cover(tmp_path / ("b." + format))[:3] == b"\xff\xd8\xff"
        assert pydub2.read_tags(tmp_path / ("b." + format))["title"] == "Bog"
        assert abs(len(AudioSegment.from_file(tmp_path / ("b." + format))) - 500) < 60


@needs_ffmpeg
@pytest.mark.parametrize("format", ["mp3", "m4a"])
def test_any_image_ffmpeg_reads(tmp_path, format):
    import subprocess
    for ext in ("gif", "bmp", "tiff"):
        img = tmp_path / ("c." + ext)
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=red:s=64x64", "-frames:v", "1", str(img)], check=True)
        out = seg.export(tmp_path / "a", format=format, cover=img.read_bytes())
        out.close()
        assert pydub2.read_cover(tmp_path / "a")[:3] == b"\xff\xd8\xff"


def test_image_bytes_on_a_format_without_covers():
    with pytest.raises(AttributeError, match="only supported by MP3"):
        seg.export(format="flac", cover=PNG)


def test_cover_in_an_unsynchronised_v23_tag():
    # 2.3 puts a zero after each ff in the whole tag, and the frame size is the one before that
    image = b"\xff\xd8\xff\xe0" + b"\xff\x00\xff\xe1ab" * 50 + b"\xff\xd9"
    data = b"\0image/jpeg\0\3\0" + image
    title = b"\0after"
    body = b"APIC" + len(data).to_bytes(4, "big") + b"\0\0" + data + b"TIT2" + len(title).to_bytes(4, "big") + b"\0\0" + title
    body = body.replace(b"\xff", b"\xff\0")
    head = b"ID3\3\0\x80" + bytes(len(body) >> k & 127 for k in (21, 14, 7, 0))
    assert pydub2.read_cover(io.BytesIO(head + body)) == image
