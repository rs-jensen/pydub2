# read_tags and mediainfo of m4a, m4b and mp4 files without ffmpeg. Where ffmpeg is there, ffprobe says what is right
import io
import os
import shutil
import struct
import subprocess
import sys
import time

import pytest

import pydub2
from pydub2 import AudioSegment, utils
from pydub2.exceptions import CouldntDecodeError

need_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                                 reason="needs ffmpeg and ffprobe")


def no_ffprobe(monkeypatch):
    which = utils.which
    monkeypatch.setattr(utils, "which", lambda p: None if os.path.basename(p) in ("ffprobe", "avprobe") else which(p))


@pytest.fixture
def no_ffmpeg(monkeypatch, no_imageio_ffmpeg):
    no_ffprobe(monkeypatch)
    monkeypatch.setattr(AudioSegment, "converter", "/nonexistent/ffmpeg")


def box(name, *parts):
    d = b"".join(parts)
    return struct.pack(">I", 8 + len(d)) + name + d


def big(name, *parts):
    # a box with a 64 bit size
    d = b"".join(parts)
    return struct.pack(">I4sQ", 1, name, 16 + len(d)) + d


def nums(*n):
    return struct.pack(">%dI" % len(n), *n)


def data(value, kind=1):
    return box(b"data", nums(kind, 0), value)


def free(name, value, mean=b"com.apple.iTunes"):
    return box(b"----", box(b"mean", nums(0), mean), box(b"name", nums(0), name), data(value))


def meta(*items, handler=b"mdir", keys=()):
    keys = box(b"keys", nums(0, len(keys)), *[box(b"mdta", k) for k in keys]) if keys else b""
    return box(b"meta", nums(0), box(b"hdlr", nums(0, 0), handler, bytes(13)), keys, box(b"ilst", *items))


def quick(name, text, lang=0x55c4):
    return box(name, struct.pack(">HH", len(text), lang), text)


def esds(asc=b"\x12\x10"):
    def part(tag, body):
        return bytes([tag, len(body)]) + body
    return box(b"esds", nums(0), part(3, b"\0\1\0" + part(4, b"\x40\x15" + bytes(11) + part(5, asc))))


def mp4(udta=b"", trak_udta=b"", brand=b"M4A ", wrap=box, codec=b"mp4a", first=False, version=0):
    ftyp = box(b"ftyp", brand, nums(512), b"M4A isom")
    entry = box(codec, bytes(6), struct.pack(">H", 1), bytes(8), struct.pack(">HHHHI", 2, 16, 0, 0, 44100 << 16), esds())
    stbl = box(b"stbl", box(b"stsd", nums(0, 1), entry), box(b"stsz", nums(0, 100, 10)))
    times = struct.pack(">IQQIQ", 1 << 24, 0, 0, 44100, 88200) if version else nums(0, 0, 0, 44100, 88200)
    mdia = box(b"mdia", box(b"mdhd", times, struct.pack(">HH", 0x55c4, 0)),
               box(b"hdlr", nums(0, 0), b"soun", bytes(12), b"SoundHandler\0"), box(b"minf", stbl))
    moov = wrap(b"moov", box(b"mvhd", nums(0, 3800000000, 0, 1000, 2000)), box(b"trak", mdia, box(b"udta", trak_udta)),
                box(b"udta", udta))
    mdat = box(b"mdat", bytes(1000))
    return ftyp + (moov + mdat if first else mdat + moov)


FILE = [("major_brand", "M4A "), ("minor_version", "512"), ("compatible_brands", "M4A isom"),
        ("creation_time", "2024-05-31T11:33:20.000000Z")]
STREAM = [("language", "und"), ("handler_name", "SoundHandler")]
ITEMS = [
    box(b"\xa9nam", data("T\u00e6 \u8a9e".encode())), box(b"\xa9ART", data(b"A\x8a", 0)), box(b"trkn", data(struct.pack(">HHHH", 0, 3, 12, 0), 0)),
    box(b"disk", data(struct.pack(">HHH", 0, 1, 0), 0)), box(b"gnre", data(b"\0\x12", 0)), box(b"cpil", data(b"\1", 21)),
    box(b"tves", data(nums(7), 21)), box(b"\xa9lyr", data(b"l1\nl2\0gone")), box(b"covr", data(b"\xff\xd8", 13)), box(b"tmpo", data(b"\0x", 21)),
    free(b"ASIN", b"B0"), free(b"NARRATOR", b"N"), box(b"desc", data(b"")), box(b"\xa9cmt", data(b"one"), data(b"two")),
]
TAGS = [("title", "T\u00e6 \u8a9e"), ("artist", "A\u00e4"), ("track", "3/12"), ("disc", "1"), ("genre", "Rock"), ("compilation", "1"),
        ("episode_sort", "7"), ("lyrics", "l1\nl2"), ("ASIN", "B0"), ("NARRATOR", "N"), ("description", ""), ("comment", "one;two")]


@pytest.mark.parametrize("kw", [{}, {"first": True}, {"wrap": big}, {"version": 1}], ids=["moov last", "moov first", "64 bit", "long mdhd"])
def test_names_and_values(no_ffmpeg, kw):
    d = mp4(meta(*ITEMS), **kw)
    assert list(pydub2.read_tags(io.BytesIO(d)).items()) == STREAM + FILE + TAGS
    info = utils.mediainfo(io.BytesIO(d))
    assert info.pop("TAG") == dict(STREAM + FILE + TAGS)
    assert info == {"index": "0", "codec_name": "aac", "codec_type": "audio", "codec_tag_string": "mp4a",
                    "codec_tag": "0x6134706d", "sample_fmt": "fltp", "bits_per_sample": "0", "profile": "LC",
                    "sample_rate": "44100", "channels": "2", "channel_layout": "stereo", "bit_rate": str(len(d) * 8 // 2),
                    "duration": "2.000000", "format_name": "mov,mp4,m4a,3gp,3g2,mj2", "size": str(len(d))}
    stream = utils.mediainfo_json(io.BytesIO(d))["streams"][0]
    assert (stream["channels"], stream["bits_per_sample"], stream["bits_per_raw_sample"]) == (2, 32, 32)


def test_other_places(no_ffmpeg):
    d = mp4(quick(b"\xa9nam", b"T", 0x15c7) + quick(b"\xa9ART", b"A\x8a", 0) + box(b"\xa9day", b"2020")
            + meta(box(nums(1), data(b"v")), box(nums(2), data(b"out of range")), handler=b"mdta", keys=[b"com.apple.quicktime.make"]),
            quick(b"\xa9nam", b"track"), brand=b"qt  ")
    got = pydub2.read_tags(io.BytesIO(d))
    want = {"title": "T", "title-eng": "T", "artist": "A\u00e4", "artist-eng": "A\u00e4", "date": "2020", "com.apple.quicktime.make": "v",
            "vendor_id": "[0][0][0][0]", "major_brand": "qt  "}
    assert {k: got[k] for k in want} == want
    assert "out of range" not in got.values()
    # a codec that is not told apart: no name for it, the tags are there all the same
    info = utils.mediainfo(io.BytesIO(mp4(codec=b"ac-3")))
    assert "codec_name" not in info and "sample_rate" not in info and info["TAG"]["handler_name"] == "SoundHandler"


def test_no_moov_and_strict(no_ffmpeg, monkeypatch):
    assert pydub2.read_tags(io.BytesIO(box(b"ftyp", b"M4A ", nums(0)))) == {}
    monkeypatch.setattr(pydub2, "strict", True)
    with pytest.raises(FileNotFoundError):
        pydub2.read_tags(io.BytesIO(mp4()))


def test_every_cut_and_flipped_byte(no_ffmpeg):
    d = mp4(meta(*ITEMS[:6], free(b"ASIN", b"B0")) + meta(box(nums(1), data(b"v")), handler=b"mdta", keys=[b"k"])
            + quick(b"\xa9nam", b"T") + box(b"loci", nums(0), b"\x15\xc7p\0\0" + nums(1 << 16, 2 << 16, 0)), wrap=big)
    for i in range(len(d)):
        for bad in (d[:i], d[:i] + b"\xff" + d[i + 1:], d[:i] + b"\0" + d[i + 1:], d[:i] + b"\1" + d[i + 1:]):
            f = io.BytesIO(bad)
            for read in (pydub2.read_tags, utils.mediainfo):
                try:
                    assert isinstance(read(f), dict)
                except (CouldntDecodeError, FileNotFoundError):
                    pass  # no mp4 by its start, or no audio track that can be told: it takes ffmpeg


def test_hostile_tags_stay_small(no_ffmpeg, monkeypatch):
    many = [box(b"\xa9nam", *[data(b"x")] * 100000), box(b"\xa9cmt", data(b"y" * (20 << 20)))]
    keys = [b"k" * 100] * 100000
    for udta in (meta(*many), meta(box(nums(1), data(b"v")), handler=b"mdta", keys=keys), meta(*[free(b"n%d" % i, b"v") for i in range(50000)]),
                 meta(*[box(nums(1), data(b"v"))] * 50000, handler=b"mdta", keys=[b"k" * (15 << 20)])):
        start = time.perf_counter()
        got = pydub2.read_tags(io.BytesIO(mp4(udta)))
        assert sum(map(len, got.values())) < 2 * utils.LIMIT
        assert time.perf_counter() - start < 60
    monkeypatch.setattr(pydub2, "max_file_size", 100)
    with pytest.raises(CouldntDecodeError, match="max_file_size"):
        pydub2.read_tags(io.BytesIO(mp4()))


def run(*command):
    # the aac encoder of ffmpeg 9.1 can loop forever on some input
    subprocess.run(command, check=True, capture_output=True, timeout=60)


KEYS = ("title artist album album_artist composer genre date track disc comment description copyright encoder compilation "
        "lyrics grouping sort_name sort_artist synopsis show episode_id network season_number episode_sort media_type "
        "gapless_playback location").split()


@pytest.fixture(scope="module")
def made(tmp_path_factory):
    d = tmp_path_factory.mktemp("tags")
    tone = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=duration=1.3"]
    tags = [x for k in KEYS for x in ("-metadata", "%s=%s" % (k, {"track": "1/10", "disc": "2", "location": "+55.6+012.5/"}.get(k, "1 " + k)))]
    plain = ["-metadata", "title=\u00e6 " + "x" * 30000]
    for name, args in [("aac.m4a", tags), ("alac.m4a", ["-c:a", "alac", "-movflags", "+faststart"] + tags), ("loci.mp4", tags),
                       ("frag.mp4", ["-movflags", "frag_keyframe+empty_moov"] + plain), ("long.m4b", ["-ac", "2", "-ar", "22050"] + plain),
                       ("mdta.mp4", ["-movflags", "use_metadata_tags", "-metadata", "own=v"] + tags),
                       ("quick.mov", ["-movie_timescale", "1000"] + tags), ("none.m4a", ["-map_metadata", "-1", "-fflags", "+bitexact"])]:
        run(*tone, *args, str(d / name))
    if sys.platform == "darwin":
        run(*tone, str(d / "tone.wav"))
        for codec in ("aac", "alac"):
            run("afconvert", "-f", "m4af", "-d", codec, str(d / "tone.wav"), str(d / ("apple_%s.m4a" % codec)))
    try:
        from mutagen.mp4 import MP4, MP4FreeForm
    except ImportError:
        pass
    else:
        shutil.copy(d / "none.m4a", d / "mutagen.m4a")
        m = MP4(str(d / "mutagen.m4a"))
        if m.tags is None:
            m.add_tags()
        for key in "\xa9nam \xa9alb aART \xa9wrt \xa9day soal soaa catg keyw purd egid \xa9grp".split():
            m[key] = ["v " + key + " \u65e5\u672c"]
        m["trkn"], m["disk"], m["cpil"], m["pcst"] = [(3, 12)], [(1, 0)], True, True
        m["----:com.apple.iTunes:ASIN"] = [MP4FreeForm(b"B0")]
        m.save()
    return sorted(str(p) for p in d.iterdir() if p.suffix != ".wav")


@need_ffmpeg
def test_like_ffprobe(made, monkeypatch):
    want = {p: utils.mediainfo(p) for p in made}
    no_ffprobe(monkeypatch)
    for path, theirs in want.items():
        tags = theirs.get("TAG", {})
        assert list(pydub2.read_tags(path).items()) == list(tags.items()), path
        ours = utils.mediainfo(path)
        assert ours.pop("TAG", {}) == tags
        assert {k: theirs.get(k) for k in ours} == ours, path
        assert {"codec_name", "channels", "sample_rate"} <= set(ours) or path.endswith("long.m4b"), path
