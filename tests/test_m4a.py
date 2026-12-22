# without ffmpeg macOS reads m4a, aac and caf with AudioToolbox and Windows m4a and aac with Media Foundation. With
# ffmpeg, and elsewhere, they go to ffmpeg
import shutil
import subprocess
import sys

import pytest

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
