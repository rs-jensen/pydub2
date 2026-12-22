# pydub2-mp3

The LAME mp3 encoder for [pydub2](https://pypi.org/project/pydub2/). With it installed, `export(format="mp3")` works without ffmpeg.

    pip install pydub2-mp3

`pip install "pydub2[mp3]"` does the same.

The wheel holds only `libmp3lame` (LAME 3.100, encoder only) and has no Python extension, so one wheel per platform covers every Python version. pydub2 loads it with ctypes. LAME is LGPL, which is why it lives in its own package and pydub2 itself stays MIT. See [LICENSE](https://github.com/rs-jensen/pydub2/blob/main/mp3/LICENSE). The project is at [github.com/rs-jensen/pydub2](https://github.com/rs-jensen/pydub2).

`pydub2_mp3.path()` gives the path to the library.

Nuitka leaves the library out of a standalone app, add `--include-data-files="$(python -c "import pydub2_mp3; print(pydub2_mp3.path())")"=pydub2_mp3/`.

## Building with the system LAME

To build without downloading LAME, for example for a distro package, set `PYDUB2_SYSTEM_LIBS=ON`. Then nothing is built: the package only records where the system `libmp3lame` is, and `pydub2_mp3.path()` returns that path. You need the LAME development files (`apt install libmp3lame-dev` on Debian and Ubuntu).

    pip install --no-build-isolation -C cmake.define.PYDUB2_SYSTEM_LIBS=ON ./mp3

The bundled LAME has a patch that lets several threads encode at once. A system LAME doesn't, so with it pydub2 encodes one mp3 at a time. `pydub2_mp3.patched` says which one you have, and `pydub2_mp3.lame_version` gives the system library's version.
