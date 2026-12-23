import ast
import builtins
import os
import pathlib
import re
import shutil
import subprocess
import sys

import pytest

from pydub2 import _mp3

ROOT = pathlib.Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
# pages whose python blocks are run, the README first
PAGES = [README, ROOT / "docs" / "features.md", ROOT / "docs" / "untrusted-files.md"]
PAGES += [ROOT / "docs" / (n + ".md") for n in ("index", "long-files", "numpy", "ffmpeg-errors", "split-on-silence")]

# what the snippets in the README take for granted, they are pieces of one session
PRELUDE = """\
from pydub2 import AudioSegment
seg = AudioSegment.from_file("song.wav")
intro = seg[:2000]
upload = "song.wav"
"""
GIVEN = {"AudioSegment", "seg", "intro", "upload"}


def blocks(page=README):
    if not page.exists():
        return []
    out = []
    text = page.read_text(encoding="utf-8")
    for m in re.finditer(r"^```python\n(.*?)^```", text, re.S | re.M):
        out.append((text.count("\n", 0, m.start()) + 2, m.group(1)))
    return out


def free_names(code):
    tree = ast.parse(code)
    bound, used = set(dir(builtins)), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            (used if isinstance(node.ctx, ast.Load) else bound).add(node.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for a in node.names:
                bound.add((a.asname or a.name).split(".")[0])
        elif isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
    return used - bound


def test_links_between_the_pages():
    # the folder is also a site, where a link out of it leads nowhere
    pages = {p.name: p.read_text(encoding="utf-8") for p in (ROOT / "docs").glob("*.md")}
    for name, text in pages.items():
        for to, anchor in re.findall(r"\]\((?!https?:)([^)#]*)#?([^)]*)\)", re.sub(r"`[^`]*`", "", text)):
            assert (to or name) in pages, (name, to)
            heads = [re.sub(r"[^\w\- ]", "", h.lower()).replace(" ", "-") for h in re.findall(r"^#+ (.+)", pages[to or name], re.M)]
            assert not anchor or anchor in heads, (name, to, anchor)


def has_mp3_writer():
    return _mp3.available() or shutil.which("ffmpeg") is not None


def imports_pydub(code):
    return re.search(r"^\s*(import|from) pydub\b(?!2)", code, re.M) is not None


CASES = [(p.relative_to(ROOT).as_posix(), line, code) for p in PAGES for line, code in blocks(p)]


def test_readme_has_python_blocks():
    if not README.exists():
        pytest.skip("not run from a source checkout")
    assert len(blocks()) >= 5


@pytest.mark.parametrize("page,line,code", CASES, ids=["%s:%d" % c[:2] for c in CASES])
def test_readme_block_runs(page, line, code, tmp_path):
    if free_names(code) - GIVEN:
        pytest.skip("not self-contained")
    if "play_async" in code:
        pytest.skip("needs a sound device or ffplay")
    if "numpy" in code or "to_numpy" in code or "from_numpy" in code:
        pytest.importorskip("numpy")
    if '"mp3"' in code and not has_mp3_writer():
        pytest.skip("needs pydub2-mp3 or ffmpeg to write mp3")
    if ".m4b" in code and shutil.which("ffmpeg") is None:
        pytest.skip("needs ffmpeg to write m4b")

    # real files for the names the snippets open, made by pydub2 itself, so no ffmpeg is needed
    from pydub2.generators import Sine
    tone = Sine(440).to_audio_segment(duration=2000)
    tone.export(str(tmp_path / "song.wav"), format="wav").close()
    tone.export(str(tmp_path / "long.flac"), format="flac").close()
    path = [p for p in sys.path if p]
    prelude, check = PRELUDE, ""
    if imports_pydub(code):
        if not (ROOT / "compat" / "pydub2_compat.py").exists():
            pytest.skip("needs the compat folder of a source checkout")
        # the block shows pydub2-compat, load its hook the way its .pth file does
        path.insert(0, str(ROOT / "compat"))
        prelude = "import pydub2_compat\n" + PRELUDE
        check = "\nimport pydub, pydub2\nassert pydub.AudioSegment is pydub2.AudioSegment\n"
    (tmp_path / "block.py").write_text(prelude + code + check, encoding="utf-8")

    env = dict(os.environ, PYTHONPATH=os.pathsep.join(path))
    env.pop("PYDUB2_STRICT", None)
    env.pop("PYDUB2_COMPAT", None)
    done = subprocess.run([sys.executable, "block.py"], cwd=str(tmp_path), env=env,
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, "%s:%d\n%s" % (page, line, done.stderr[-2000:])
