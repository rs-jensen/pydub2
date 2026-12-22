# without ffmpeg macOS reads m4a, aac and caf with AudioToolbox and Windows m4a and aac with Media Foundation. With
# ffmpeg, and elsewhere, they go to ffmpeg
import os
import shutil
import struct
import subprocess
import sys
from io import BytesIO

import pytest

import _pydub2
import pydub2
from pydub2 import AudioSegment

MAC = sys.platform == "darwin"
pytestmark = pytest.mark.skipif(not (MAC and shutil.which("afconvert") or sys.platform == "win32") or not shutil.which("ffmpeg"),
                                reason="the decoders of macOS or Windows, ffmpeg to compare with")


def ffmpeg_reads(path):
    pydub2.strict = True
    try:
        return AudioSegment.from_file(path)
    finally:
        pydub2.strict = False


@pytest.fixture(scope="module")
def files(tmp_path_factory):
    d = tmp_path_factory.mktemp("m4a")
    wav = str(d / "a.wav")
    # a tone without noise, the noise substitution in aac makes up noise that each decoder makes up differently
    AudioSegment.silent(1300, 44100).overlay(__import__("pydub2.generators").generators.Sine(440).to_audio_segment(1300, -6)).set_channels(2).export(wav, format="wav")
    out = {}
    for name, args in (("alac", ["-f", "m4af", "-d", "alac"]), ("aac", ["-f", "m4af", "-d", "aac"]), ("caf", ["-f", "caff", "-d", "alac"])):
        out[name] = str(d / (name + (".caf" if name == "caf" else ".m4a")))
        if MAC:
            subprocess.run(["afconvert", *args, wav, out[name]], check=True)
        elif name != "caf":
            codec = ["alac"] if name == "alac" else ["aac", "-aac_pns", "0"]
            subprocess.run(["ffmpeg", "-v", "error", "-i", wav, "-c:a", *codec, out[name]], check=True)
    out["adts"] = str(d / "a.aac")
    subprocess.run(["ffmpeg", "-v", "error", "-i", wav, "-c:a", "aac", "-aac_pns", "0", out["adts"]], check=True)
    out["wav"] = wav
    return out


def close(a, b):
    # Apple's AAC decoder can be 1 off in a few samples from one load to the next
    a, b = a.get_array_of_samples(), b.get_array_of_samples()
    return len(a) == len(b) and max((abs(x - y) for x, y in zip(a, b)), default=0) <= 1


@pytest.fixture
def no_ffmpeg(monkeypatch, no_imageio_ffmpeg):
    monkeypatch.setattr(AudioSegment, "converter", "/nonexistent/ffmpeg")


@pytest.mark.skipif(MAC, reason="COM is Windows")
def test_the_thread_can_still_choose_its_com_mode(files, no_ffmpeg):
    import ctypes
    import threading
    got = []

    def run():
        AudioSegment.from_file(files["aac"])
        got.append(ctypes.windll.ole32.CoInitializeEx(None, 2))  # apartment threaded, what a GUI asks for

    t = threading.Thread(target=run)
    t.start()
    t.join()
    assert got == [0]


def test_with_ffmpeg_it_reads_them(files):
    for name in ("alac", "aac", "adts"):
        assert AudioSegment.from_file(files[name]).raw_data == ffmpeg_reads(files[name]).raw_data


@pytest.mark.skipif(not MAC, reason="Windows has no ALAC decoder on every edition, ALAC goes to ffmpeg there")
def test_alac_is_the_samples_that_went_in(files, no_ffmpeg):
    # ffmpeg 7 gives the same, ffmpeg 8 on macOS shifts and pads them
    for name in ("alac", "caf"):
        assert AudioSegment.from_file(files[name]).raw_data == AudioSegment.from_file(files["wav"]).raw_data


@pytest.mark.skipif(not MAC, reason="ALAC goes to ffmpeg on Windows")
def test_alac_packet_that_audiotoolbox_leaves_out(no_ffmpeg):
    # made by ffmpeg: 800 frames of clipped noise and silence, which went missing without an error, then 500 frames more
    path = os.path.join(os.path.dirname(__file__), "data", "alac_lost_packet.m4a")
    with pytest.raises(FileNotFoundError, match="ffmpeg"):
        AudioSegment.from_file(path)
    with pytest.raises(pydub2.exceptions.CouldntDecodeError):
        list(AudioSegment.stream(path))


def test_aac_is_within_a_step_of_ffmpeg_without_it(files, monkeypatch, no_imageio_ffmpeg):
    want = {n: ffmpeg_reads(files[n]) for n in ("aac", "adts")}
    monkeypatch.setattr(AudioSegment, "converter", "/nonexistent/ffmpeg")
    for name in ("aac", "adts"):
        got = AudioSegment.from_file(files[name])
        assert (got.frame_rate, got.channels, got.sample_width) == (want[name].frame_rate, want[name].channels, 2)
        a, b = got.get_array_of_samples(), want[name].get_array_of_samples()
        # an m4a is cut to its length, an older ffmpeg leaves the padding of the last packet on
        assert len(a) <= len(b) and max(abs(x - y) for x, y in zip(a, b)) <= 1
    # the edit list gives the exact length
    assert len(AudioSegment.from_file(files["aac"])) == 1300


def test_seek_and_stream_land_on_the_same_samples(files, no_ffmpeg):
    for name in ("aac", "alac") if MAC else ("aac",):
        whole = AudioSegment.from_file(files[name])
        part = AudioSegment.from_file(files[name], start_second=0.4, duration=0.5)
        assert close(part, whole[400:900])
        streamed = whole._spawn(b"".join(c.raw_data for c in AudioSegment.stream(files[name], 300)))
        assert close(streamed, whole)


def test_damaged_m4a_raises(files, no_ffmpeg):
    data = open(files["aac"], "rb").read()
    # ffmpeg might read what AudioToolbox refuses, so it says ffmpeg is missing
    with pytest.raises(FileNotFoundError, match="ffmpeg"):
        AudioSegment.from_file(__import__("io").BytesIO(data[:600]), format="m4a")


@pytest.mark.skipif(MAC, reason="Media Foundation")
def test_damaged_index_behind_the_fragments(files, tmp_path, no_ffmpeg):
    # Media Foundation never came back when it counts fewer entries than it has. In a process of its own, as a hang there holds up everything
    path = str(tmp_path / "a.m4a")
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anoisesrc=duration=3:sample_rate=44100:seed=1", "-c:a", "aac", "-movflags",
                    "+frag_keyframe+empty_moov", path], check=True, timeout=60)
    whole = AudioSegment.from_file(path).raw_data
    data = open(path, "rb").read()
    at = data.rindex(b"tfra") + 16
    assert data[at:at + 4] != bytes(4)
    with open(path, "wb") as f:
        f.write(data[:at] + bytes(4) + data[at + 4:])
    run = "import _pydub2, sys; sys.stdout.buffer.write(_pydub2.Decoder(sys.argv[1]).read())"
    assert subprocess.run([sys.executable, "-c", run, path], check=True, timeout=60, stdout=subprocess.PIPE).stdout == whole


@pytest.mark.skipif(MAC, reason="Media Foundation")
def test_seek_behind_damage_is_not_empty(files, tmp_path, no_ffmpeg):
    path = str(tmp_path / "a.m4a")
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=440:duration=8", "-c:a", "aac", "-movflags", "+faststart", path], check=True)
    data = open(path, "rb").read()
    with open(path, "wb") as f:
        f.write(data[:len(data) // 2] + bytes(len(data) - len(data) // 2))
    try:
        assert len(AudioSegment.from_file(path, start_second=6)) == len(AudioSegment.from_file(path)[6000:])
    except FileNotFoundError as e:
        assert "ffmpeg" in str(e)


@pytest.mark.skipif(MAC, reason="Media Foundation")
def test_seek_into_a_hole_is_not_the_sound_behind_it(files, tmp_path, no_ffmpeg):
    path = str(tmp_path / "a.m4a")
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=440:duration=8", "-c:a", "aac", "-movflags", "+faststart", path], check=True)
    whole = len(AudioSegment.from_file(path))
    data = open(path, "rb").read()
    a, b = len(data) * 4 // 10, len(data) * 7 // 10
    with open(path, "wb") as f:
        f.write(data[:a] + bytes(b - a) + data[b:])
    for second in (4, 4.5, 5):
        try:
            assert abs(len(AudioSegment.from_file(path, start_second=second)) - (whole - second * 1000)) <= 1
        except FileNotFoundError as e:
            assert "ffmpeg" in str(e)


def test_aac_of_silence_and_then_sound_keeps_its_end(tmp_path, monkeypatch, no_imageio_ffmpeg):
    # the frames of silence are a few bytes, a length guessed from the first ones is far off
    from pydub2.generators import WhiteNoise
    for name, parts in (("quiet", [0, 1]), ("loud", [1, 0])):
        path = str(tmp_path / (name + ".aac"))
        two = [AudioSegment.silent(4000, 44100), WhiteNoise(sample_rate=44100).to_audio_segment(4000, -3)]
        sum(two[i] for i in parts).export(str(tmp_path / "a.wav"), format="wav")
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(tmp_path / "a.wav"), "-c:a", "aac", "-aac_coder", "fast", "-b:a", "192k", path],
                       check=True, timeout=60)  # the default coder of ffmpeg 9.1 never ends on this sound
        want = ffmpeg_reads(path)
        with monkeypatch.context() as m:
            m.setattr(AudioSegment, "converter", "/nonexistent/ffmpeg")
            assert abs(len(AudioSegment.from_file(path)) - len(want)) < 50
            assert abs(sum(len(c) for c in AudioSegment.stream(path)) - len(want)) < 50
            whole = AudioSegment.from_file(path)
            assert close(AudioSegment.from_file(path, start_second=5, duration=1), whole[5000:6000])


def test_aac_with_junk_in_the_middle_is_not_cut_short(files, no_ffmpeg):
    # everything after the junk was left out without a word on macOS. All of it or an error is fine
    data = open(files["adts"], "rb").read()
    half = data.index(data[:2], len(data) // 2)
    whole = len(AudioSegment.from_file(files["adts"]))
    try:
        got = len(AudioSegment.from_file(__import__("io").BytesIO(data[:half] + bytes(500) + data[half:]), format="aac"))
    except FileNotFoundError as e:
        assert "ffmpeg" in str(e)
    else:
        assert abs(whole - got) < 60
    # a cut last frame and a tag at the end are no damage
    for end in (data + b"TAG" + bytes(125), data[:-5]):
        assert 0 <= whole - len(AudioSegment.from_file(__import__("io").BytesIO(end), format="aac")) < 25


@pytest.mark.parametrize("args", [["-use_editlist", "0"], ["-movflags", "+frag_keyframe+empty_moov"]])
def test_m4a_without_an_edit_list_keeps_its_start(files, tmp_path, monkeypatch, no_imageio_ffmpeg, args):
    # AudioToolbox makes up 2112 frames to leave out
    path = str(tmp_path / "a.m4a")
    subprocess.run(["ffmpeg", "-v", "error", "-i", files["wav"], "-c:a", "aac", "-aac_pns", "0", *args, path], check=True, timeout=60)
    want = ffmpeg_reads(path).get_array_of_samples()
    monkeypatch.setattr(AudioSegment, "converter", "/nonexistent/ffmpeg")
    whole = AudioSegment.from_file(path)
    got = whole.get_array_of_samples()
    # the padding of the last packet can be there or not
    assert abs(len(got) - len(want)) <= 2 * 1024 and max(abs(x - y) for x, y in zip(got, want)) <= 1
    assert close(AudioSegment.from_file(path, start_second=0.4, duration=0.5), whole[400:900])
    assert close(whole._spawn(b"".join(c.raw_data for c in AudioSegment.stream(path, 300))), whole)


HE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "he_aac_v2.m4a")  # 5 s from afconvert


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-y", "-v", "error", *args], check=True, timeout=60)


def like_ffmpeg(path, monkeypatch, off=1, refuse=False, pad=1024, head=0):
    # the same sound at the same place as ffmpeg gives, or with refuse an error that asks for ffmpeg
    want = ffmpeg_reads(path)
    with monkeypatch.context() as m:
        m.setattr(AudioSegment, "converter", "/nonexistent/ffmpeg")
        try:
            whole = AudioSegment.from_file(path)
        except FileNotFoundError as e:
            assert refuse and "ffmpeg" in str(e)
            return None
        assert (whole.frame_rate, whole.channels) == (want.frame_rate, want.channels)
        a, b = whole.get_array_of_samples(), want.get_array_of_samples()
        # an older ffmpeg leaves the padding of the last packet on
        assert abs(len(a) - len(b)) <= pad * whole.channels
        bad = [i for i, (x, y) in enumerate(zip(a, b)) if abs(x - y) > off and i >= head * whole.channels]
        assert not bad, (len(bad), bad[0], bad[-1], len(a), len(b), whole.channels)
        end = len(whole) - 300
        for at in (100, end // 2, end):
            at -= at % 10  # a whole number of frames at 44100
            assert close(AudioSegment.from_file(path, start_second=at / 1000, duration=0.2), whole[at:at + 200])
        assert close(whole._spawn(b"".join(c.raw_data for c in AudioSegment.stream(path, 77))), whole)
    return whole


def edits(path, *new):
    # writes these over the edits of the file, (length, start) in frames
    data = bytearray(open(path, "rb").read())
    at = data.index(b"elst") + 4
    assert data[at] == 0 and struct.unpack(">I", data[at + 4:at + 8])[0] == len(new)
    for i, e in enumerate(new):
        struct.pack_into(">II", data, at + 8 + 12 * i, *e)
    open(path, "wb").write(data)


def test_joined_aac_keeps_its_end(files, tmp_path, monkeypatch, no_imageio_ffmpeg):
    # the packets at the seams say they are shorter than what they decode to, 62 ms went missing for two seams
    path, names = str(tmp_path / "a.m4a"), tmp_path / "list.txt"
    ffmpeg("-i", files["wav"], "-c:a", "aac", "-aac_pns", "0", str(tmp_path / "one.m4a"))
    names.write_text("file 'one.m4a'\n" * 6)
    ffmpeg("-f", "concat", "-safe", "0", "-i", str(names), "-c", "copy", path)
    # a decoder can make a few samples of a seam differently
    like_ffmpeg(path, monkeypatch, off=200)


@pytest.mark.parametrize("args", [["-ss", "0.5"], ["-ss", "0.31", "-t", "0.6"], ["-movflags", "+frag_keyframe+delay_moov"]])
def test_cut_aac_starts_where_the_edit_says(files, tmp_path, monkeypatch, no_imageio_ffmpeg, args):
    path, one = str(tmp_path / "a.mp4"), str(tmp_path / "one.m4a")
    ffmpeg("-i", files["wav"], "-c:a", "aac", "-aac_pns", "0", one)
    ffmpeg(*(args if args[0] == "-ss" else []), "-i", one, "-c", "copy", *(args if args[0] != "-ss" else []), path)
    # the first packet needs the one before the cut, Media Foundation fills that in differently
    like_ffmpeg(path, monkeypatch, head=0 if MAC else 1024)


def test_an_edit_far_into_the_file(files, tmp_path, monkeypatch, no_imageio_ffmpeg):
    # as in a video cut with -c copy, whose sound starts at the keyframe before the cut
    path = str(tmp_path / "a.m4a")
    ffmpeg("-i", files["wav"], "-c:a", "aac", "-aac_pns", "0", "-movie_timescale", "44100", path)
    edits(path, (22050, 20000))
    assert like_ffmpeg(path, monkeypatch, refuse=not MAC) or not MAC


def test_an_edit_that_ends_after_the_last_packet(files, tmp_path, monkeypatch, no_imageio_ffmpeg):
    # some versions of ffmpeg write how short the last packet is and round the edit up to a whole ms, past that. All of the
    # packet came then, up to 23 ms too much
    path = str(tmp_path / "a.m4a")
    ffmpeg("-i", files["wav"], "-c:a", "aac", "-aac_pns", "0", "-movie_timescale", "44100", path)
    data = bytearray(open(path, "rb").read())
    at = data.index(b"stts") + 8
    packets = sum(struct.unpack_from(">%dI" % (2 * struct.unpack_from(">I", data, at)[0]), data, at + 4)[::2])
    end = at - 12 + struct.unpack_from(">I", data, at - 12)[0]
    new = struct.pack(">5I", 2, packets - 1, 1024, 1, 500)
    for box in (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"stts"):
        i = data.index(box) - 4
        struct.pack_into(">I", data, i, struct.unpack_from(">I", data, i)[0] + len(new) - (end - at))
    data[at:end] = new
    open(path, "wb").write(data)
    edits(path, (packets * 1024, 1024))
    assert like_ffmpeg(path, monkeypatch).frame_count() == (packets - 2) * 1024 + 500


def test_a_part_that_starts_near_the_edit(files, tmp_path, monkeypatch, no_imageio_ffmpeg):
    # the packet the edit cuts in two has time 0 in some versions of Windows, a seek to it counted from the wrong frame
    path = str(tmp_path / "a.m4a")
    ffmpeg("-i", files["wav"], "-c:a", "aac", "-aac_pns", "0", "-movie_timescale", "44100", path)
    edits(path, (44100, 2112))
    monkeypatch.setattr(AudioSegment, "converter", "/nonexistent/ffmpeg")
    whole = AudioSegment.from_file(path)
    for ms in range(0, 300, 10):
        assert close(AudioSegment.from_file(path, start_second=ms / 1000, duration=0.05), whole[ms:ms + 50]), ms


def test_a_fragment_that_claims_billions_of_packets(files, tmp_path, no_ffmpeg):
    # AudioToolbox made a list of them all, minutes and gigabytes for a small file
    path = str(tmp_path / "a.mp4")
    ffmpeg("-i", files["wav"], "-c:a", "aac", "-movflags", "+frag_keyframe+empty_moov", "-frag_duration", "300000", path)
    data = bytearray(open(path, "rb").read())
    assert AudioSegment.from_file(BytesIO(data)).frame_count() > 57330
    struct.pack_into(">I", data, data.index(b"trun") + 8, 1 << 25)
    with pytest.raises(FileNotFoundError, match="ffmpeg"):
        AudioSegment.from_file(BytesIO(data))


def test_two_recordings_in_fragments_joined_go_to_ffmpeg(files, tmp_path, no_ffmpeg):
    # AudioToolbox gave the first one and no error
    path = str(tmp_path / "a.m4a")
    ffmpeg("-i", files["wav"], "-c:a", "aac", "-movflags", "+frag_keyframe+empty_moov", "-frag_duration", "300000", path)
    data = open(path, "rb").read()
    _pydub2.Decoder(data)
    with pytest.raises(RuntimeError):
        _pydub2.Decoder(data * 2)


def test_very_many_fragments_go_to_ffmpeg(files, tmp_path, no_ffmpeg):
    # AudioToolbox needs time by the square of their number, minutes for an hour of small ones
    path = str(tmp_path / "a.mp4")
    ffmpeg("-i", files["wav"], "-c:a", "aac", "-movflags", "+empty_moov", "-frag_duration", "300000", path)
    data = open(path, "rb").read()
    empty = struct.pack(">I4s", 8, b"moof")
    if MAC:  # Media Foundation takes no empty one
        assert AudioSegment.from_file(BytesIO(data + empty * 9)).frame_count() > 57330
    with pytest.raises(FileNotFoundError, match="ffmpeg"):
        AudioSegment.from_file(BytesIO(data + empty * 32768))


def test_a_box_with_a_negative_size(files, no_ffmpeg):
    # AudioToolbox went round between the same two boxes for ever. From a subprocess, a hang cannot be stopped in here
    data = open(files["aac"], "rb").read()
    at = struct.unpack(">I", data[:4])[0]
    bad = data[:at] + struct.pack(">I4sI4sq", 8, b"free", 1, b"free", -8) + data[at:]
    code = "import _pydub2, sys\ntry:\n    _pydub2.Decoder(sys.stdin.buffer.read())\nexcept RuntimeError:\n    print('no')"
    assert subprocess.run([sys.executable, "-c", code], input=bad, capture_output=True, timeout=30).stdout.strip() == b"no"


def test_several_edits_go_to_ffmpeg(files, tmp_path, no_ffmpeg):
    # only the first was read
    path = str(tmp_path / "a.m4a")
    ffmpeg("-itsoffset", "0.5", "-i", files["wav"], "-c:a", "aac", "-movie_timescale", "44100", path)
    assert abs(len(AudioSegment.from_file(path)) - 1300) < 30
    edits(path, (10000, 1024), (10000, 30000))
    with pytest.raises(FileNotFoundError, match="ffmpeg"):
        AudioSegment.from_file(path)
    with pytest.raises(pydub2.exceptions.CouldntDecodeError):
        AudioSegment.stream(path)


def test_the_default_track_is_read(files, tmp_path, monkeypatch, no_imageio_ffmpeg):
    path, other = str(tmp_path / "a.mp4"), str(tmp_path / "b.wav")
    AudioSegment.from_file(files["wav"])[:700].export(other, format="wav")
    for first, second in (("default", "0"), ("0", "default")):
        ffmpeg("-i", files["wav"], "-i", other, "-map", "0", "-map", "1", "-c:a", "aac", "-aac_pns", "0",
               "-disposition:a:0", first, "-disposition:a:1", second, path)
        got = like_ffmpeg(path, monkeypatch, refuse=second == "default")
        assert (got is None) == (second == "default")


def with_smpb(path, front, back, n):
    # writes the iTunSMPB tag into a file from ffmpeg, whose moov, udta, meta and ilst are last, one in the other
    data = bytearray(open(path, "rb").read())
    text = b" 00000000 %08X %08X %016X" % (front, back, n) + b" 00000000" * 8

    def box(kind, body):
        return struct.pack(">I", len(body) + 8) + kind + body
    tag = box(b"----", box(b"mean", bytes(4) + b"com.apple.iTunes") + box(b"name", bytes(4) + b"iTunSMPB") +
              box(b"data", struct.pack(">II", 1, 0) + text))
    for kind in (b"moov", b"udta", b"meta", b"ilst"):
        at = data.rindex(kind) - 4
        size = struct.unpack(">I", data[at:at + 4])[0]
        assert at + size == len(data)
        struct.pack_into(">I", data, at, size + len(tag))
    open(path, "wb").write(data + tag)


def test_the_padding_tag_of_itunes(files, tmp_path, no_ffmpeg):
    # iTunes and afconvert say what to leave out in a tag, not in an edit. Windows gave the priming frames as sound
    path = str(tmp_path / "a.m4a")
    ffmpeg("-i", files["wav"], "-c:a", "aac", "-aac_pns", "0", path)
    want = AudioSegment.from_file(path)
    ffmpeg("-i", files["wav"], "-c:a", "aac", "-aac_pns", "0", "-use_editlist", "0", path)
    n = int(want.frame_count())
    with_smpb(path, 1024, -(n + 1024) % 1024, n)
    whole = AudioSegment.from_file(path)
    assert close(whole, want)
    assert close(AudioSegment.from_file(path, start_second=0.9, duration=0.2), whole[900:1100])


@pytest.mark.parametrize("front, n", [(1024, 20000), (200000, 57330)])
def test_a_padding_tag_that_does_not_fit_goes_to_ffmpeg(files, tmp_path, no_ffmpeg, front, n):
    # a file joined to one with the tag was cut to the length of the first
    path = str(tmp_path / "a.m4a")
    ffmpeg("-i", files["wav"], "-c:a", "aac", "-use_editlist", "0", path)
    with_smpb(path, front, 0, n)
    with pytest.raises(FileNotFoundError, match="ffmpeg"):
        AudioSegment.from_file(path)


@pytest.mark.skipif(not MAC, reason="ALAC goes to ffmpeg on Windows")
def test_alac_cut_and_joined(files, tmp_path, no_ffmpeg):
    # the edit was not read, up to 93 ms from before the cut came along. A seek after a seam was off by a part of a packet
    wav = AudioSegment.from_file(files["wav"])
    path = str(tmp_path / "a.m4a")
    ffmpeg("-ss", "0.5", "-i", files["alac"], "-c", "copy", path)
    assert AudioSegment.from_file(path).raw_data == wav[500:].raw_data
    ffmpeg("-ss", "0.5", "-t", "0.4", "-i", files["alac"], "-c", "copy", path)
    # this one has no short packet at the end, and AudioToolbox does not take the edit then
    cut = AudioSegment.from_file(path)
    # -c copy keeps the last packet whole
    assert 400 <= len(cut) < 500 and cut.raw_data == wav[500:].raw_data[:len(cut.raw_data)]
    assert AudioSegment.from_file(path, start_second=0.1, duration=0.2).raw_data == cut[100:300].raw_data
    assert b"".join(c.raw_data for c in AudioSegment.stream(path, 77)) == cut.raw_data
    names = tmp_path / "list.txt"
    names.write_text("file '%s'\n" % files["alac"] * 3)
    ffmpeg("-f", "concat", "-safe", "0", "-i", str(names), "-c", "copy", path)
    assert AudioSegment.from_file(path).raw_data == (wav * 3).raw_data
    assert AudioSegment.from_file(path, start_second=3, duration=0.5).raw_data == (wav * 3)[3000:3500].raw_data


@pytest.mark.skipif(not MAC, reason="ALAC goes to ffmpeg on Windows")
def test_alac_with_the_padding_tag_of_another_length(files, tmp_path, no_ffmpeg):
    # afconvert writes the tag for ALAC too, and a joined file that kept the one of the first part ended after that part
    path = str(tmp_path / "a.m4a")
    ffmpeg("-i", files["wav"], "-c:a", "alac", path)
    want = AudioSegment.from_file(path)
    with_smpb(path, 0, 0, 20000)
    assert AudioSegment.from_file(path).raw_data == want.raw_data
    assert b"".join(c.raw_data for c in AudioSegment.stream(path, 77)) == want.raw_data


def test_joined_aac_of_two_rates_goes_to_ffmpeg(files, tmp_path, no_ffmpeg):
    # all of it was read at the rate of the first
    other = str(tmp_path / "b.aac")
    ffmpeg("-i", files["wav"], "-ar", "48000", "-c:a", "aac", other)
    data = open(files["adts"], "rb").read() + open(other, "rb").read()
    with pytest.raises(FileNotFoundError, match="ffmpeg"):
        AudioSegment.from_file(BytesIO(data), format="aac")


def test_a_file_cut_off_in_its_last_packet(files, tmp_path, monkeypatch, no_imageio_ffmpeg):
    # AudioToolbox left out four whole packets of a longer file
    path, wav = str(tmp_path / "a.m4a"), str(tmp_path / "a.wav")
    (AudioSegment.from_file(files["wav"]) * 8).export(wav, format="wav")
    if MAC:
        subprocess.run(["afconvert", "-f", "m4af", "-d", "aac", wav, path], check=True)
    else:
        ffmpeg("-i", wav, "-c:a", "aac", "-aac_pns", "0", "-movflags", "+faststart", path)
    data = open(path, "rb").read()
    open(path, "wb").write(data[:-10])
    want = ffmpeg_reads(path)
    monkeypatch.setattr(AudioSegment, "converter", "/nonexistent/ffmpeg")
    try:
        got = AudioSegment.from_file(path)
    except FileNotFoundError as e:
        assert "ffmpeg" in str(e)
    else:
        assert got.frame_count() >= want.frame_count()


@pytest.mark.skipif(not MAC, reason="Windows reads no caf")
def test_a_caf_cut_off_in_its_last_packet(files, tmp_path, no_ffmpeg):
    # it lost three whole packets too
    path = str(tmp_path / "a.caf")
    subprocess.run(["afconvert", "-f", "caff", "-d", "aac", files["wav"], path], check=True)
    data = open(path, "rb").read()
    assert len(AudioSegment.from_file(BytesIO(data))) == 1300
    with pytest.raises(FileNotFoundError, match="ffmpeg"):
        AudioSegment.from_file(BytesIO(data[:-10]))


def adts_frames(data):
    out, i = [], 0
    while i + 7 <= len(data):
        n = (data[i + 3] & 3) << 11 | data[i + 4] << 3 | data[i + 5] >> 5
        out.append(data[i:i + n])
        i += n
    return out


def test_aac_with_id3_tags_around_it(files, tmp_path, monkeypatch, no_imageio_ffmpeg):
    # radio rips and podcasts. The picture makes the tag longer than what is read to tell the format
    data = open(files["adts"], "rb").read()
    picture = b"\0image/png\0\3\0" + bytes(70000)
    size = len(picture) + 10
    front = b"ID3\3\0\0" + bytes([size >> 21, size >> 14 & 127, size >> 7 & 127, size & 127]) + b"APIC" + struct.pack(">I", len(picture)) + b"\0\0" + picture
    back = b"TAG" + bytes(125)
    path = str(tmp_path / "a.aac")
    for tagged in (front + data, data + back, front + data + back):
        open(path, "wb").write(tagged)
        # with ffmpeg it is ffmpeg that reads it
        assert AudioSegment.from_file(path).raw_data == ffmpeg_reads(path).raw_data
        with monkeypatch.context() as m:
            m.setattr(AudioSegment, "converter", "/nonexistent/ffmpeg")
            whole = AudioSegment.from_file(files["adts"])
            for f in (path, BytesIO(tagged)):
                assert close(AudioSegment.from_file(f), whole)
            assert close(AudioSegment.from_file(path, start_second=0.9, duration=0.2), whole[900:1100])
            assert close(whole._spawn(b"".join(c.raw_data for c in AudioSegment.stream(path, 77))), whole)


def test_faac_starts_where_ffmpeg_starts_it(files, tmp_path, monkeypatch, no_imageio_ffmpeg):
    # the name faac writes in front of its first packet, ffmpeg leaves out 1024 frames by it
    first, *rest = adts_frames(open(files["adts"], "rb").read())
    name = "110" + "1111" + format(2, "08b") + "0" * 17 + "".join(format(c, "08b") for c in b"libfaac 1.28") + "0" * 15
    b = name + "".join(format(c, "08b") for c in first[7:])
    b += "0" * (-len(b) % 8)
    body = int(b, 2).to_bytes(len(b) // 8, "big")
    head, n = bytearray(first[:7]), len(body) + 7
    head[3:6] = bytes([head[3] & 0xfc | n >> 11, n >> 3 & 255, (n & 7) << 5 | head[5] & 31])
    adts, m4a = str(tmp_path / "a.aac"), str(tmp_path / "a.m4a")
    open(adts, "wb").write(bytes(head) + body + b"".join(rest))
    ffmpeg("-i", adts, "-c", "copy", m4a)
    # the same with the place of the sound in 64 bit, the moov box is last
    b = bytearray(open(m4a, "rb").read())
    i = b.index(b"stco") - 4
    size, _, _, count = struct.unpack_from(">I4sII", b, i)
    b[i:i + size] = struct.pack(">I4sII", 16 + 8 * count, b"co64", 0, count) + b"".join(struct.pack(">Q", x) for x in struct.unpack_from(">%dI" % count, b, i + 16))
    for box in (b"moov", b"trak", b"mdia", b"minf", b"stbl"):
        j = b.index(box) - 4
        struct.pack_into(">I", b, j, struct.unpack_from(">I", b, j)[0] + 4 * count)
    wide = str(tmp_path / "b.m4a")
    open(wide, "wb").write(b)
    for path in (adts, m4a, wide):
        whole = like_ffmpeg(path, monkeypatch, pad=0)
        assert whole.frame_count() == len(rest) * 1024


def test_m4a_with_a_chapter_track(files, tmp_path, monkeypatch, no_imageio_ffmpeg):
    path, meta = str(tmp_path / "a.m4a"), tmp_path / "c.txt"
    meta.write_text(";FFMETADATA1\n" + "".join("[CHAPTER]\nTIMEBASE=1/1000\nSTART=%d\nEND=%d\ntitle=%d\n" % (a, a + 600, a) for a in (0, 600)))
    ffmpeg("-i", files["wav"], "-i", str(meta), "-map", "0", "-map_metadata", "1", "-c:a", "aac", "-aac_pns", "0", path)
    assert open(path, "rb").read().count(b"trak") == 2
    like_ffmpeg(path, monkeypatch)


def test_he_aac_goes_to_ffmpeg(files, tmp_path, no_ffmpeg):
    # the decoders here drop its treble and stereo without an error
    adts, plain = (str(tmp_path / n) for n in ("a.aac", "b.aac"))
    ffmpeg("-i", HE, "-c", "copy", adts)
    ffmpeg("-i", files["wav"], "-ar", "22050", "-ac", "1", "-c:a", "aac", plain)
    he, lc = open(adts, "rb").read(), open(plain, "rb").read()
    refused = [HE]
    # only the packets say it, the first ones or later ones
    for i, data in enumerate((he, lc + he)):
        open(adts, "wb").write(data)
        path = str(tmp_path / ("%d.m4a" % i))
        ffmpeg("-i", adts, "-c", "copy", path)
        refused += [BytesIO(data), path]
    for f in refused:
        with pytest.raises(FileNotFoundError, match="ffmpeg"):
            AudioSegment.from_file(f)


def test_plain_aac_at_a_low_rate(files, tmp_path, monkeypatch, no_imageio_ffmpeg):
    # as low as the rate HE-AAC has in its header. An m4a from ffmpeg says that it is none, an aac file cant
    for name in ("a.m4a", "a.aac"):
        path = str(tmp_path / name)
        ffmpeg("-i", files["wav"], "-ar", "22050", "-c:a", "aac", "-aac_pns", "0", path)
        assert like_ffmpeg(path, monkeypatch, refuse=name == "a.aac" and not MAC) or not MAC


@pytest.mark.skipif(not MAC, reason="AudioToolbox")
def test_very_many_boxes_in_one_go_to_ffmpeg(files, no_ffmpeg):
    # AudioToolbox takes a time that grows with the square of them, 80000 tracks of 8 bytes took 42 s
    data = open(files["aac"], "rb").read()
    at = data.index(b"moov") - 4
    end = at + int.from_bytes(data[at:at + 4], "big")
    for n, ok in ((900, True), (2000, False)):
        more = data[:at] + (end - at + 8 * n).to_bytes(4, "big") + data[at + 4:end] + b"\0\0\0\x08trak" * n + data[end:]
        if ok:
            _pydub2.Decoder(more)
        else:
            with pytest.raises(RuntimeError):
                _pydub2.Decoder(more)
