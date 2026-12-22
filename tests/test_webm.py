import array
import io
import random
import re
import struct
import subprocess

import pytest

import _pydub2
import pydub2
from pydub2 import AudioSegment
from pydub2.audio_segment import _opus_samples
from pydub2.exceptions import CouldntDecodeError

ff = "ffmpeg"
try:
    subprocess.run([ff, "-version"], capture_output=True, check=True)
except (OSError, subprocess.CalledProcessError):
    pytest.skip("no ffmpeg", allow_module_level=True)

_v = re.search(rb"version n?(\d+)\.", subprocess.run([ff, "-version"], capture_output=True).stdout)
FF_MAJOR = int(_v.group(1)) if _v else 0
UNKNOWN = b"\x01" + b"\xff" * 7


def opus(tmp_path, channels=2, seconds=3):
    # opus packets and the OpusHead from an ogg file ffmpeg writes, and what the ogg decodes to
    path = tmp_path / "a.opus"
    subprocess.run([ff, "-y", "-v", "error", "-f", "lavfi", "-i", "anoisesrc=a=0.3:d=%d:seed=1" % seconds, "-af",
                    "lowpass=3000", "-ac", str(channels), "-c:a", "libopus", "-b:a", "48k", str(path)], check=True)
    data = path.read_bytes()
    packets, cur, at = [], b"", 0
    while at < len(data):
        n = data[26 + at]
        lace = data[at + 27:at + 27 + n]
        at += 27 + n
        for v in lace:
            cur += data[at:at + v]
            at += v
            if v < 255:
                packets.append(cur)
                cur = b""
    return packets[0], packets[2:], _pydub2.decode(data)[0]


def el(eid, body, size=None):
    return eid + (b"\x01" + len(body).to_bytes(7, "big") if size is None else size) + body


def uint(eid, v):
    return el(eid, v.to_bytes(8, "big").lstrip(b"\0") or b"\0")


def webm(head, packets, unknown=True, discard=None, tracks=None, laced=False, video=False):
    # a webm like a browser's MediaRecorder writes, with a BlockGroup for each packet that has a DiscardPadding in ns
    discard = discard or {}
    tracks = tracks or [(1, 2, b"A_OPUS", head)]
    if video:
        tracks = [(2, 1, b"V_VP8", b"")] + tracks
    size = UNKNOWN if unknown else None
    entries = b"".join(el(b"\xae", uint(b"\xd7", n) + uint(b"\x83", t) + el(b"\x86", c) + el(b"\x63\xa2", p) +
                                  # ffmpeg 7.1 to 8.0 refuses the file when a video track has no size
                                  (el(b"\xe0", uint(b"\xb0", 64) + uint(b"\xba", 64)) if t == 1 else b""))
                       for n, t, c, p in tracks)
    blocks = b""
    for i, p in enumerate(packets):
        if video:
            blocks += el(b"\xa3", bytes([0x82, 0, 0, 0x80]) + bytes(range(200)))
        if i in discard:
            ns = discard[i]
            blocks += el(b"\xa0", el(b"\xa1", bytes([0x81, 0, 0, 0]) + p) +
                         el(b"\x75\xa2", ns.to_bytes(4, "big", signed=True)))
        else:
            blocks += el(b"\xa3", bytes([0x81, 0, 0, 0x86 if laced else 0x80]) + p)
    cluster = el(b"\x1f\x43\xb6\x75", el(b"\xe7", b"\0") + blocks, size)
    return el(b"\x1a\x45\xdf\xa3", el(b"\x42\x82", b"webm")) + el(b"\x18\x53\x80\x67", el(b"\x16\x54\xae\x6b", entries) + cluster, size)


@pytest.mark.parametrize("channels", [1, 2, 6])
@pytest.mark.parametrize("unknown", [True, False])
@pytest.mark.parametrize("video", [False, True])
def test_same_samples_as_the_ogg(tmp_path, channels, unknown, video):
    head, packets, ogg = opus(tmp_path, channels)
    data = webm(head, packets, unknown, video=video)
    pcm, rate, ch, width = _pydub2.decode(data)
    assert (rate, ch, width) == (48000, channels, 4)
    # the ogg ends at its last granule position, the webm keeps all of the last packet without a DiscardPadding
    assert pcm[:len(ogg)] == ogg
    same_as_libopus(tmp_path, data, pcm)


def libopus(tmp_path, data):
    # ffmpeg with libopus, it gives 16 bit
    path = tmp_path / "x.webm"
    path.write_bytes(data)
    out = subprocess.run([ff, "-v", "error", "-c:a", "libopus", "-i", str(path), "-f", "s32le", "-"], capture_output=True,
                         check=True).stdout
    return array.array("i", out)


def same_as_libopus(tmp_path, data, pcm, drop=0):
    # drop is how many samples ffmpeg gives at the start that we dont
    lib = libopus(tmp_path, data)[drop:]
    assert len(lib) * 4 == len(pcm) and max(abs(x - y) for x, y in zip(array.array("i", pcm), lib)) <= 1 << 16


# DiscardPadding cuts the end of a packet, below 0 it cuts the start, and ffmpeg ignores one longer than the packet.
# ffmpeg ignores one on the first packet, and before 9.0 its empty skip there also replaced the pre-skip
@pytest.mark.parametrize("where", [0, 1, 2, -1])
@pytest.mark.parametrize("ns", [1, 499999, 520834, 20000000, 2 ** 31 - 1, -1000000, -20000000, -2 ** 31])
def test_discard_padding_like_ffmpeg(tmp_path, where, ns):
    head, packets, ogg = opus(tmp_path, 2, 1)
    data = webm(head, packets, discard={where % len(packets): ns})
    pcm = _pydub2.decode(data)[0]
    drop = 0
    if where == 0:
        assert pcm == _pydub2.decode(webm(head, packets))[0]
        drop = 2 * struct.unpack_from("<H", head, 10)[0] if 0 < FF_MAJOR < 9 else 0
    same_as_libopus(tmp_path, data, pcm, drop)


def test_no_ffmpeg_needed(tmp_path, monkeypatch):
    head, packets, ogg = opus(tmp_path, 2, 5)
    data = webm(head, packets, discard={len(packets) - 1: 10000000})
    path = tmp_path / "a.webm"
    path.write_bytes(data)
    monkeypatch.setattr(AudioSegment, "converter", "no-such-ffmpeg")
    pcm = _pydub2.decode(data)[0]
    for src in (str(path), io.BytesIO(data)):
        seg = AudioSegment.from_file(src)
        assert (seg.raw_data, seg.frame_rate, seg.channels, seg.sample_width) == (pcm, 48000, 2, 4)
    assert b"".join(s.raw_data for s in AudioSegment.stream(str(path), chunk_ms=700)) == pcm
    # a seek decodes from two seconds before, which gives the same samples as a read from the start
    whole = AudioSegment.from_file(str(path))
    for start, duration in [(4, 0.5), (2.5, None), (0, 1)]:
        part = AudioSegment.from_file(str(path), start_second=start, duration=duration)
        assert part.raw_data == whole[start * 1000:None if duration is None else (start + duration) * 1000].raw_data
    assert AudioSegment.from_file_using_temporary_files(str(path)).sample_width == 2


@pytest.mark.parametrize("channels", [1, 2, 6])
def test_like_pydub(tmp_path, channels):
    pydub = pytest.importorskip("pydub")
    head, packets, ogg = opus(tmp_path, channels)
    path = tmp_path / "a.webm"
    path.write_bytes(webm(head, packets, discard={len(packets) - 1: 5000000}))
    mine, theirs = AudioSegment.from_file(str(path)), pydub.AudioSegment.from_file(str(path))
    assert (mine.frame_rate, mine.channels, mine.sample_width, len(mine.raw_data)) == \
        (theirs.frame_rate, theirs.channels, theirs.sample_width, len(theirs.raw_data))
    # pydub goes through ffmpeg's own opus decoder, which is not libopus
    same_as_libopus(tmp_path, path.read_bytes(), mine.raw_data)


# ffmpeg cuts webm by the block times in whole ms, so a part goes to ffmpeg when it is there
def test_part_like_pydub(tmp_path):
    pydub = pytest.importorskip("pydub")
    head, packets, ogg = opus(tmp_path, 2, 3)
    path = str(tmp_path / "a.webm")
    with open(path, "wb") as f:
        f.write(webm(head, packets, discard={len(packets) - 1: 5000000}))
    for start, duration in [(1, None), (None, 1.3), (1.234, 0.777)]:
        mine = AudioSegment.from_file(path, start_second=start, duration=duration)
        assert mine.raw_data == pydub.AudioSegment.from_file(path, start_second=start, duration=duration).raw_data


# a gap between the timestamps is not filled in pydub either
def test_gap_in_timestamps(tmp_path):
    pydub = pytest.importorskip("pydub")
    head, packets, ogg = opus(tmp_path, 2, 1)

    def cluster(ms, ps):
        return el(b"\x1f\x43\xb6\x75", uint(b"\xe7", ms) + b"".join(
            el(b"\xa3", b"\x81" + (20 * i).to_bytes(2, "big") + b"\x80" + p) for i, p in enumerate(ps)))
    entry = el(b"\xae", uint(b"\xd7", 1) + uint(b"\x83", 2) + el(b"\x86", b"A_OPUS") + el(b"\x63\xa2", head))
    path = tmp_path / "a.webm"
    path.write_bytes(el(b"\x1a\x45\xdf\xa3", el(b"\x42\x82", b"webm")) + el(b"\x18\x53\x80\x67", el(
        b"\x16\x54\xae\x6b", entry) + cluster(0, packets[:25]) + cluster(5000, packets[25:])))
    assert len(AudioSegment.from_file(str(path)).raw_data) == len(pydub.AudioSegment.from_file(str(path)).raw_data)


# these go to ffmpeg, and without it from_file says so
@pytest.mark.parametrize("kind", ["laced", "vorbis", "two audio tracks", "no blocks"])
def test_left_to_ffmpeg(tmp_path, monkeypatch, kind):
    head, packets, ogg = opus(tmp_path, 2, 1)
    data = {"laced": lambda: webm(head, packets, laced=True),
            "vorbis": lambda: webm(head, packets, tracks=[(1, 2, b"A_VORBIS", b"")]),
            "two audio tracks": lambda: webm(head, packets, tracks=[(1, 2, b"A_OPUS", head), (2, 2, b"A_OPUS", head)]),
            "no blocks": lambda: webm(head, [])}[kind]()
    with pytest.raises(RuntimeError):
        _pydub2.decode(data)
    path = tmp_path / "a.webm"
    path.write_bytes(data)
    monkeypatch.setattr(AudioSegment, "converter", "no-such-ffmpeg")
    with pytest.raises((FileNotFoundError, CouldntDecodeError)):
        AudioSegment.from_file(str(path))


def test_damaged_files_dont_crash(tmp_path):
    head, packets, ogg = opus(tmp_path, 2, 1)
    whole = webm(head, packets, discard={3: -5000000, len(packets) - 1: 3000000})
    rnd = random.Random(1)
    cases = [whole[:n] for n in range(0, len(whole), 37)]
    for _ in range(300):
        b = bytearray(whole)
        for _ in range(rnd.randint(1, 4)):
            b[rnd.randrange(len(b))] = rnd.randrange(256)
        cases.append(bytes(b))
    for data in cases:
        try:
            pcm, rate, channels, width = _pydub2.decode(data)
        except RuntimeError:
            continue
        assert len(pcm) % (channels * width) == 0 and len(pcm) <= len(whole) * 400


# a broken element in a Cluster: ffmpeg goes on from the next Cluster, the built in reader would stop there and give
# only the audio before the damage, so the file goes to ffmpeg
@pytest.mark.parametrize("how", ["missing", "zeros"])
def test_broken_cluster_goes_to_ffmpeg(tmp_path, monkeypatch, how):
    pydub = pytest.importorskip("pydub")
    path = str(tmp_path / "a.webm")
    subprocess.run([ff, "-y", "-v", "error", "-f", "lavfi", "-i", "anoisesrc=a=0.3:d=10:seed=1", "-ac", "2", "-c:a", "libopus",
                    path], check=True)
    with open(path, "rb") as f:
        whole = f.read()
    clusters = [i for i in range(len(whole)) if whole.startswith(b"\x1f\x43\xb6\x75", i)]
    assert len(clusters) >= 2
    at = (clusters[0] + clusters[1]) // 2
    data = whole[:at] + (b"" if how == "missing" else bytes(300)) + whole[at + 300:]
    path = str(tmp_path / "b.webm")
    with open(path, "wb") as f:
        f.write(data)
    with pytest.raises(RuntimeError):
        _pydub2.decode(data)
    mine, theirs = AudioSegment.from_file(path), pydub.AudioSegment.from_file(path)
    assert mine.raw_data == theirs.raw_data and mine.frame_count() > 10 * 48000 * 0.6
    monkeypatch.setattr(AudioSegment, "converter", "no-such-ffmpeg")
    with pytest.raises((FileNotFoundError, CouldntDecodeError)):
        AudioSegment.from_file(path)
    # damage in the last Cluster and junk at the end have no Cluster after them
    assert _pydub2.decode(whole + b"TAG" + bytes(125)) == _pydub2.decode(whole)
    at = clusters[-1] + 100
    assert _pydub2.decode(whole[:at] + bytes(300) + whole[at + 300:])[0]


def test_mediainfo_without_ffprobe(tmp_path, monkeypatch):
    head, packets, ogg = opus(tmp_path, 2, 1)
    path = tmp_path / "a.webm"
    path.write_bytes(webm(head, packets))
    want = pydub2.utils.mediainfo(str(path))
    which = pydub2.utils.which
    monkeypatch.setattr(pydub2.utils, "which", lambda p: None if "ffprobe" in p else which(p))
    got = pydub2.utils.mediainfo(str(path))
    for key in ("codec_name", "codec_type", "codec_tag_string", "codec_tag", "sample_fmt", "sample_rate", "channels",
                "bits_per_sample", "format_name", "size"):
        assert got[key] == want[key], key
    assert got["duration"] == "%.6f" % (len(_pydub2.decode(path.read_bytes())[0]) / 8 / 48000)
    assert pydub2.utils.mediainfo_json(str(path))["streams"][0]["codec_name"] == "opus"


def test_sniffed_as_webm(tmp_path):
    head, packets, ogg = opus(tmp_path, 1, 1)
    data = webm(head, packets)
    assert pydub2.utils.native_format(data[:64]) == "webm"
    with pytest.raises(CouldntDecodeError):
        AudioSegment.from_file(io.BytesIO(data[:20]))


@pytest.mark.parametrize("rate, channels, ms", [(48000, 2, 12000), (44100, 1, 3000), (8000, 2, 700), (16000, 6, 1500)])
def test_export_without_ffmpeg(tmp_path, monkeypatch, rate, channels, ms):
    opus(tmp_path, 2, 13)
    seg = AudioSegment.from_file(str(tmp_path / "a.opus"))[:ms]
    seg = seg.set_frame_rate(rate).set_channels(1).set_channels(channels) if channels != 2 else seg.set_frame_rate(rate)
    monkeypatch.setattr(AudioSegment, "converter", "no-such-ffmpeg")
    path = tmp_path / "out.webm"
    seg.export(str(path), format="webm")
    data = path.read_bytes()
    # the packets of the opus export, the length of the source
    assert _pydub2.decode(data)[0] == _pydub2.decode(seg.export(format="opus").read())[0]
    back = AudioSegment.from_file(str(path))
    assert back.channels == channels and abs(len(back.raw_data) // (4 * channels) - ms * 48) <= 1
    # what ffmpeg and pydub read from it
    same_as_libopus(tmp_path, data, back.raw_data)
    info = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=format_name,duration:stream=codec_name,channels",
                           str(path)], capture_output=True, text=True, check=True).stdout.split()
    assert {"codec_name=opus", "channels=%d" % channels, "format_name=matroska,webm"} <= set(info)
    assert abs(1000 * float(next(x for x in info if x.startswith("duration="))[9:]) - ms) < 30


def test_export_bitrate_and_what_goes_to_ffmpeg(tmp_path, monkeypatch):
    opus(tmp_path, 2, 3)
    seg = AudioSegment.from_file(str(tmp_path / "a.opus"))
    small, big = (len(seg.export(format="webm", bitrate=b).read()) for b in ("24k", "128k"))
    assert small * 3 < big
    monkeypatch.setattr(AudioSegment, "converter", "no-such-ffmpeg")
    seg.export(format="webm", codec="libopus")
    for kw in ({"tags": {"title": "a"}}, {"codec": "libvorbis"}, {"parameters": ["-ac", "1"]}):
        with pytest.raises(FileNotFoundError):
            seg.export(format="webm", **kw)


def test_export_timestamps_like_ffmpeg(tmp_path):
    opus(tmp_path, 2, 12)
    AudioSegment.from_file(str(tmp_path / "a.opus")).export(str(tmp_path / "ours.webm"), format="webm").close()
    subprocess.run([ff, "-y", "-v", "error", "-i", str(tmp_path / "a.opus"), "-c:a", "copy", str(tmp_path / "theirs.webm")], check=True)
    got = [subprocess.run(["ffprobe", "-v", "error", "-show_entries", "packet=pts", "-of", "csv=p=0", str(tmp_path / f)],
                          capture_output=True, text=True, check=True).stdout.replace(",", " ").split() for f in ("ours.webm", "theirs.webm")]
    assert len(got[0]) >= 600 and abs(int(got[0][0]) - int(got[1][0])) <= 1
    assert all(abs(int(a) - 20 * i - int(got[0][0])) <= 1 for i, a in enumerate(got[0]))


def test_too_many_tracks_are_refused(tmp_path):
    head, packets, ogg = opus(tmp_path, 2, 1)
    data = webm(head, packets, tracks=[(i + 2, 1, b"V_VP8", b"") for i in range(1000)] + [(1, 2, b"A_OPUS", head)])
    with pytest.raises(RuntimeError):
        _pydub2.decode(data)


def test_stream_checks_the_size_before_it_parses(tmp_path, monkeypatch):
    head, packets, ogg = opus(tmp_path, 2, 1)
    path = tmp_path / "a.webm"
    path.write_bytes(webm(head, packets))
    monkeypatch.setattr(pydub2, "max_file_size", 1000)
    monkeypatch.setattr(_pydub2, "Decoder", lambda *a: pytest.fail("parsed"))
    with pytest.raises(CouldntDecodeError, match="larger than max_file_size"):
        AudioSegment.stream(str(path))


@pytest.mark.parametrize("fmt", ["opus", "webm"])
def test_export_above_768_khz_goes_to_ffmpeg(monkeypatch, fmt):
    seg = AudioSegment(bytes(2 * 100000), sample_width=2, frame_rate=1000000, channels=1)
    assert abs(len(AudioSegment.from_file(seg.export(format=fmt, codec="libopus"), fmt)) - 100) < 30
    monkeypatch.setattr(AudioSegment, "converter", "/no/ffmpeg")
    with pytest.raises(FileNotFoundError):
        seg.export(format=fmt, codec="libopus")


def test_opus_packet_lengths():
    # the frame sizes of RFC 6716 table 2, in samples at 48 kHz
    silk, hybrid, celt = [480, 960, 1920, 2880], [480, 960], [120, 240, 480, 960]
    assert [_opus_samples(bytes([c << 3])) for c in range(32)] == silk * 3 + hybrid * 2 + celt * 4


def test_a_start_inside_a_long_pre_skip(tmp_path):
    # the packets of the pre-skip were left out, so the first ms were decoded without what comes before them
    head, packets, _ = opus(tmp_path, 1)
    data = webm(head[:10] + struct.pack("<H", 3840) + head[12:], packets)
    whole = _pydub2.decode(data)[0]
    d = _pydub2.Decoder(data)
    d.seek(100)
    assert d.read(4000) == whole[400:400 + 16000]
