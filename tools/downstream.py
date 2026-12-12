"""Run the tests of a package that uses pydub, once with pydub 0.25.1 and once with pydub2 through pydub2-compat,
and fail when the two runs do not fail the same tests.

    python tools/downstream.py gradio dist/*.whl

It works in the current Python environment and installs into it, so use a fresh venv. The wheels are pydub2 and
pydub2-compat (and pydub2-mp3 if you like). Tests that fail with pydub too, because of the machine, are fine.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
from importlib.metadata import version

PROJECTS = {
    "gradio": dict(
        pip=["gradio", "authlib", "itsdangerous"], repo="https://github.com/gradio-app/gradio", tag="gradio@{}",
        requirements="test/requirements.txt",
        tests=["test/components/test_audio.py", "test/components/test_video.py", "test/test_processing_utils.py",
               "test/test_helpers.py", "test/test_components.py", "test/test_blocks.py", "test/test_routes.py",
               "test/test_queueing.py"]),
    "markitdown": dict(
        pip=["markitdown[all]"], repo="https://github.com/microsoft/markitdown", tag="v{}",
        tests=["packages/markitdown/tests/test_module_misc.py", "packages/markitdown/tests/test_module_vectors.py",
               "packages/markitdown/tests/test_cli_misc.py"]),
    "audio-separator": dict(
        pip=["audio-separator[cpu]", "audioread"], repo="https://github.com/nomadkaraoke/python-audio-separator",
        tag="v{}", tests=["tests/unit"]),
    "realtimetts": dict(
        pip=["realtimetts", "pyaudio"], repo="https://github.com/KoljaB/RealtimeTTS", tag="v{}",
        tests=["tests/test_text_to_stream_alignment.py", "tests/test_audio_backend.py",
               "tests/test_stream_player_stop.py", "tests/test_character_alignment.py",
               "tests/test_base_engine_silence_trim.py"]),
}


def pip(*args):
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", *args], check=True)


def pytest(cwd, tests):
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rfE", *tests], cwd=cwd,
                       capture_output=True, text=True)
    out = r.stdout + r.stderr
    summary = [line for line in out.splitlines() if re.search(r"\d+ (passed|failed)", line)]
    print(summary[-1] if summary else out[-3000:], flush=True)
    if not summary:
        sys.exit("pytest did not run")
    return {line.split(" - ")[0] for line in out.splitlines() if line.startswith(("FAILED ", "ERROR "))}


def main(name, wheels):
    p = PROJECTS[name]
    pip(*p["pip"], "pytest", "pydub==0.25.1", "audioop-lts; python_version >= '3.13'")
    have = version(p["pip"][0].split("[")[0])
    print(name, have, flush=True)
    work = tempfile.mkdtemp()
    src = os.path.join(work, "src")
    subprocess.run(["git", "clone", "-q", "--depth", "1", "--branch", p["tag"].format(have), p["repo"], src],
                   check=True)
    if "requirements" in p:
        # pins for other Python versions can be missing on PyPI, take what installs
        for line in open(os.path.join(src, p["requirements"])):
            req = line.split("#")[0].strip()
            if req and not req.startswith(("-", "gradio")):
                subprocess.run([sys.executable, "-m", "pip", "install", "-q", req])
    cwd = src
    if name == "gradio":
        # in the source tree the tests import gradio from there, which has no built frontend
        cwd = os.path.join(work, "run")
        os.makedirs(os.path.join(cwd, "gradio"))
        shutil.copytree(os.path.join(src, "test"), os.path.join(cwd, "test"))
        shutil.copytree(os.path.join(src, "client"), os.path.join(cwd, "client"))
        for d in ("test_data", "media_assets"):
            os.symlink(os.path.join(src, "gradio", d), os.path.join(cwd, "gradio", d))
    with_pydub = pytest(cwd, p["tests"])
    pip(*wheels)
    import_check = subprocess.run([sys.executable, "-c", "import pydub; print(pydub.__file__)"],
                                  capture_output=True, text=True, check=True).stdout
    if "pydub2" not in import_check:
        sys.exit("import pydub does not load pydub2: " + import_check)
    with_pydub2 = pytest(cwd, p["tests"])
    if with_pydub != with_pydub2:
        print("fail only with pydub2:", *sorted(with_pydub2 - with_pydub), sep="\n  ")
        print("fail only with pydub:", *sorted(with_pydub - with_pydub2), sep="\n  ")
        sys.exit(1)
    print("same failures with pydub and pydub2:", len(with_pydub))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2:])
