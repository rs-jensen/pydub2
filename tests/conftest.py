import functools
import re
import shutil
import subprocess
import sys

import pytest

from pydub2.exceptions import CouldntDecodeError


OPTIONAL = {"libmp3lame", "libvorbis", "libopus", "libfdk_aac", "libshine", "aac"}
HAVE_FFMPEG = shutil.which("ffmpeg") is not None


def _lavc_delay(mp3):
    # where the delay of the Lavc tag in ffmpeg's Info frame is, and its value
    i = max(mp3.find(b"Info", 0, 8192), mp3.find(b"Xing", 0, 8192))
    j = mp3.find(b"Lavc", i, i + 200) if i >= 0 else -1
    if j < 0 or j + 24 > len(mp3):
        return None, 0
    return j + 21, mp3[j + 21] << 4 | mp3[j + 22] >> 4


def ffmpeg_lsf_extra(mp3):
    """Frames too many at the start of an mp3 that ffmpeg 9.1 wrote below 32 kHz. Its Info frame says a delay of 47
    where lame's is 576, so every decoder keeps 529 frames of lame's start. 0 for any other mp3."""
    return 529 if _lavc_delay(mp3)[1] == 47 else 0


def fix_ffmpeg_lsf_delay(path):
    # writes lame's delay of 576 into an mp3 that ffmpeg 9.1 gave 47, nothing checks the tag's crc
    data = bytearray(open(path, "rb").read())
    at, delay = _lavc_delay(data)
    if delay == 47:
        data[at] = 576 >> 4
        data[at + 1] = (576 & 15) << 4 | data[at + 1] & 15
        open(path, "wb").write(data)


@pytest.fixture
def no_imageio_ffmpeg(monkeypatch):
    # tests that act as if ffmpeg is missing must also hide the imageio-ffmpeg fallback
    monkeypatch.setitem(sys.modules, "imageio_ffmpeg", None)


@functools.lru_cache(None)
def encoders(ffmpeg):
    out = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    return {line.split()[1] for line in out.splitlines() if line.startswith(" A")}


def why(e):
    msg = str(e.value)
    cmd = getattr(e.value, "cmd", None)
    if not HAVE_FFMPEG and e.errisinstance(FileNotFoundError) and ("ffmpeg" in msg or "ffprobe" in msg):
        return "no ffmpeg"
    # pydub's suite removes its output in a finally, and that error hides the missing ffmpeg
    ctx = e.value.__context__
    if not HAVE_FFMPEG and isinstance(ctx, FileNotFoundError) and "ffmpeg" in str(ctx):
        return "no ffmpeg"
    # pydub2 raises this when it cant decode natively and has no ffmpeg to fall back on
    if e.errisinstance(CouldntDecodeError) and "cant read this file" in msg and not HAVE_FFMPEG:
        return "no ffmpeg"
    m = re.search(r"Unknown encoder '([^']+)'", msg)
    if m and HAVE_FFMPEG and m.group(1) in OPTIONAL and m.group(1) not in encoders(shutil.which("ffmpeg")):
        return "ffmpeg lacks " + m.group(1)
    if e.errisinstance(subprocess.CalledProcessError) and isinstance(cmd, list):
        for flag in ("-acodec", "-c:a"):
            if flag in cmd[:-1]:
                name = cmd[cmd.index(flag) + 1]
                if name in OPTIONAL and name not in encoders(cmd[0]):
                    return "ffmpeg lacks " + name


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    rep = (yield).get_result()
    reason = call.excinfo and why(call.excinfo)
    if reason:
        rep.outcome = "skipped"
        rep.longrepr = (str(item.path), item.location[1] or 0, "Skipped: " + reason)
