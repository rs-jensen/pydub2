import functools
import re
import shutil
import subprocess
import sys

import pytest

from pydub2.exceptions import CouldntDecodeError


OPTIONAL = {"libmp3lame", "libvorbis", "libopus", "libfdk_aac", "libshine", "aac"}
HAVE_FFMPEG = shutil.which("ffmpeg") is not None
try:
    import numpy  # noqa: F401
    NO_NUMPY = False
except ImportError:
    NO_NUMPY = True


@pytest.fixture
def no_imageio_ffmpeg(monkeypatch):
    # tests that act as if ffmpeg is missing must also hide the imageio-ffmpeg fallback
    monkeypatch.setitem(sys.modules, "imageio_ffmpeg", None)


@functools.lru_cache(None)
def encoders(ffmpeg):
    out = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    return {line.split()[1] for line in out.splitlines() if line.startswith(" A")}


def why(e):
    if e.errisinstance(ImportError) and getattr(e.value, "name", None) == "numpy":
        return "no numpy"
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


def pytest_ignore_collect(collection_path):
    # 32 bit Linux has no numpy wheels, the files that import it at the top are left out there
    path = collection_path / "conftest.py" if collection_path.is_dir() else collection_path
    if NO_NUMPY and path.suffix == ".py" and path.exists():
        return re.search(r"^(import|from) numpy\b", path.read_text(encoding="utf-8"), re.M) is not None or None


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    rep = (yield).get_result()
    reason = call.excinfo and why(call.excinfo)
    if reason:
        rep.outcome = "skipped"
        rep.longrepr = (str(item.path), item.location[1] or 0, "Skipped: " + reason)
