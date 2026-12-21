# pydub2

[![PyPI](https://img.shields.io/pypi/v/pydub2)](https://pypi.org/project/pydub2/)
[![tests](https://github.com/rs-jensen/pydub2/actions/workflows/test.yml/badge.svg)](https://github.com/rs-jensen/pydub2/actions/workflows/test.yml)
[![Python](https://img.shields.io/pypi/pyversions/pydub2)](https://pypi.org/project/pydub2/)
[![License](https://img.shields.io/pypi/l/pydub2)](https://github.com/rs-jensen/pydub2/blob/main/LICENSE)
[![Downloads](https://img.shields.io/pypi/dm/pydub2)](https://pypi.org/project/pydub2/)

pydub2 is an audio library for Python with the API of pydub 0.25.1 and a C++ core. It reads and writes wav, flac, ogg, opus and mp3 without ffmpeg, and aiff and opus in webm load without it too. It works on Python 3.13 and newer, where the `audioop` module that pydub needs is gone.

It is an independent project. The API and most of the Python code come from [pydub](https://github.com/jiaaro/pydub) by James Robert, see the end of this page.

## Try it

Coming from pydub? Change `from pydub import AudioSegment` to `from pydub2 import AudioSegment`. `python -m pydub2 doctor --scan .` first lists the lines in your project that behave differently. More in [Moving a project from pydub](https://github.com/rs-jensen/pydub2/blob/main/docs/migrating.md).

    pip install pydub2

```python
from pydub2 import AudioSegment

song = AudioSegment.from_file("song.wav")
intro = song[:2000].fade_out(500) + 6  # first 2 seconds, fade out, 6 dB louder
intro.export("intro.flac", format="flac")
```

The calls people use most, put together:

```python
from pydub2 import AudioSegment
from pydub2.silence import split_on_silence

song = AudioSegment.from_file("song.wav")
voice = song[:1500] - 6  # 6 dB quieter

mixed = song.overlay(voice, position=500)  # voice on top of the song, from 0.5 s in
joined = song.append(voice, crossfade=200)  # one after the other with a 200 ms crossfade
parts = split_on_silence(song, min_silence_len=300, silence_thresh=song.dBFS - 16, keep_silence=100)
joined.export("joined.ogg", format="ogg", bitrate="128k", tags={"artist": "Me", "title": "Joined"})
```

All of these work without ffmpeg and take the same arguments as in pydub.

Code that says `import pydub`, yours or inside another package, can keep saying it. Install the compat package and `import pydub` loads pydub2, even when the real pydub is installed too:

    pip install pydub2-compat

```python
from pydub import AudioSegment  # this is pydub2 now

AudioSegment.from_file("song.wav").export("song.ogg", format="ogg")
```

`PYDUB2_COMPAT=0` in the environment gives you the real pydub back for a run. If you can edit the code, `import pydub2 as pydub` works without the compat package.

pydub2 reads mp3 on its own. To write mp3 without ffmpeg, add the LAME encoder. It is LGPL, so it lives in its own small package:

    pip install "pydub2[mp3]"

```python
intro.export("intro.mp3", format="mp3", bitrate="192k")
```

## ModuleNotFoundError: No module named 'audioop' or 'pyaudioop'

You get this when you import pydub on Python 3.13 or newer. Python 3.13 removed the `audioop` module that pydub uses. pydub then tries `pyaudioop`, which is not a package you can install.

To keep using pydub, install the module again:

    pip install audioop-lts

Or use pydub2, which doesn't need `audioop`:

    pip install pydub2

and change `from pydub import AudioSegment` to `from pydub2 import AudioSegment`.

## Why pydub2

I wanted to use pydub on Python 3.13 without `audioop-lts`, and on machines with no ffmpeg. pydub2 keeps the pydub 0.25.1 API and moves the slow parts to C++. On ten minutes of 16 bit stereo, `apply_gain` takes 0.065 s against 0.176 s in pydub, `fade` over the whole file 0.174 s against 1.632 s, and loading an mp3 peaks at 102 MiB against 305 MiB. A copy of pydub's own test suite runs against it. It is young, one person maintains it, and every known difference from pydub is listed in the differences page.

## Why you might want it

- It works on Python 3.13, 3.14 and 3.15 as it is. pydub 0.25.1 fails to import there unless you also install `audioop-lts`.
- wav, flac, ogg, opus, mp3 and aiff need no ffmpeg and no ffprobe, and neither does opus in webm, which is what browsers record. On macOS without ffmpeg, m4a and aac are read with the system's own decoders. wma, video files, and m4a and aac elsewhere still go to ffmpeg, and `pip install "pydub2[ffmpeg]"` fetches one from PyPI if you have none.
- A file is decoded straight from disk into the result, so loading needs about the size of the decoded audio and little more.
- The sample loops are in C++, so the slow parts of pydub are a lot faster.
- The whole public API has type hints and the package ships a `py.typed` marker, so mypy and your editor know the types.

Ten minutes of 16 bit stereo:

| | pydub 0.25.1 | pydub2 | measured on |
|---|---|---|---|
| `apply_gain` | 0.176 s | 0.065 s | Linux x86-64 |
| `fade` over the whole file | 1.632 s | 0.174 s | Linux x86-64 |
| `detect_silence` | 70 s | 0.14 s | Apple M2 Pro, macOS 15.7 |
| peak memory, `from_file` of an mp3 | 305 MiB | 102 MiB | Intel Xeon 2.1 GHz, Linux 6.18 |

pydub's memory is its Python process. The ffmpeg it starts uses another 50 MiB on top. Not every call is faster: reading 10 seconds out of the middle of an ogg file goes through ffmpeg in both and takes about as long. Every row and how it was measured is in [docs/comparison.md](https://github.com/rs-jensen/pydub2/blob/main/docs/comparison.md).

It also does a few things pydub does not, like reading a long file in pieces, loudness in LUFS, time stretch and pitch shift, and finding speech with a built in Silero VAD model:

```python
from pydub2 import silence

for chunk in AudioSegment.stream("long.flac", chunk_ms=10000):  # one piece in memory at a time
    print(chunk.loudness(), silence.detect_speech(chunk))

with AudioSegment.writer("louder.flac") as out:  # and written a piece at a time
    for chunk in AudioSegment.stream("long.flac"):
        out.write(chunk + 3)

silence.split_to_length(seg, 30000)  # pieces of 30 seconds at most, cut in the pauses
seg.time_stretch(1.25)  # faster, same pitch
seg.pitch_shift(-3)     # three semitones down, same length
```

## What is different, and what is missing

The samples are the same integer pcm as in pydub, so `raw_data`, `len`, `dBFS` and `get_array_of_samples()` give pydub's numbers for wav and flac. A copy of pydub's own test suite runs against pydub2 and passes.

mp3, ogg and opus are decoded by other decoders than ffmpeg's. The length is the same, but samples can differ a little, and opus at low bitrates can differ a lot. If you need pydub's exact samples, turn on strict mode. Loads and exports then go through ffmpeg with the command lines pydub uses, so you need ffmpeg and ffprobe installed:

```python
import pydub2

pydub2.strict = True  # or PYDUB2_STRICT=1 in the environment
```

Where pydub raises `audioop.error` or `wave.Error`, pydub2's error is also a `ValueError`. A few calls that hang or crash in pydub work here. All of it is in [docs/differences.md](https://github.com/rs-jensen/pydub2/blob/main/docs/differences.md). To see which lines of your own project are affected, run this. It reads your files and never runs them:

    python -m pydub2 doctor --scan .

Not there yet:

- wma and video files need ffmpeg, m4a and aac too outside macOS (Windows' own decoders are next), and so do aiff-c files of any type but `NONE`, `twos`, `sowt`, `fl32` and `fl64`.

If you find a difference from pydub that is not on the differences page, please open an issue.

## How it's tested

pydub2 is young code. The first release was in November 2026 and one person maintains it, me, so it has to earn trust through testing. A copy of pydub's own test suite runs against it and passes, next to more than 5,000 tests of its own. Every push runs them on Linux, macOS and Windows with Python 3.9 to 3.15, and every wheel, from 32 bit Windows and Linux to the Raspberry Pi and free-threaded Python, is tested on its own platform before it is published.

More than 480,000 random chains of operations have been run through pydub and pydub2 and compared sample for sample. The C++ decoders, encoders and resampler have been fuzzed under AddressSanitizer and UndefinedBehaviorSanitizer for more than 40 CPU hours and over 2 million generated files, and every input that once failed is kept as a test. The calls gradio, markitdown, audio-separator and RealtimeTTS make are tests too, and the test suites of 22 open source projects that use pydub were run with pydub2 in its place: 20 gave the same results, and the two that did not are fixed or listed on the differences page.

## Platforms

There are wheels for CPython 3.9 to 3.15 and for the free threaded 3.14t and 3.15t, on:

- Linux x86-64, x86, arm64, glibc and musl (Alpine), and 32 bit arm (armv7, Raspberry Pi OS) from Python 3.11
- macOS, Intel and Apple silicon
- Windows x86-64 and x86, and Windows arm64 from Python 3.11

`pydub2-mp3` has a wheel for the same platforms that works with every Python version, and `pydub2-compat` is pure Python. A Pyodide wheel for Python in the browser is attached to each GitHub release, where pydub2 reads and writes wav, flac, ogg, opus and mp3 without ffmpeg. Anywhere else pip builds from source, which needs CMake 3.28 or newer, a C++17 compiler and network access to download the codec libraries.

wav, flac, aiff and ogg vorbis, the effects, resampling, `time_stretch`, `pitch_shift` and `loudness` give the same bytes on every platform, and a test checks that. mp3 and opus decoding and lossy encoding differ a little between platforms, as they do with ffmpeg.

### Building from source with the system libraries

By default the build downloads the codec libraries and builds them itself. If you can't download anything while you build (a distro package, conda-forge, a sandbox), set `PYDUB2_SYSTEM_LIBS=ON` and it links the libraries that are installed instead. Nothing is fetched then, and the module uses them as shared libraries.

You need pkg-config and the development files for ogg, flac, vorbis, opus, opusfile, libopusenc and libsamplerate. On Debian and Ubuntu:

    apt install pkg-config libogg-dev libflac-dev libvorbis-dev libopus-dev libopusfile-dev libopusenc-dev libsamplerate0-dev

Pass the option through scikit-build-core, either as a config setting or in `CMAKE_ARGS`. With `--no-build-isolation` pip can't download the build tools, so install `scikit-build-core` and `nanobind` first:

    pip install --no-build-isolation -C cmake.define.PYDUB2_SYSTEM_LIBS=ON pydub2-0.2.0.tar.gz
    CMAKE_ARGS=-DPYDUB2_SYSTEM_LIBS=ON pip install --no-build-isolation .

`pydub2-mp3` takes the same option and then uses the system `libmp3lame` (`apt install libmp3lame-dev`), see its [README](https://github.com/rs-jensen/pydub2/blob/main/mp3/README.md#building-with-the-system-lame).

CMake stops with the name of the library when one is missing or older than ogg 1.3.5, flac 1.4.3, vorbis 1.3.7, opus 1.4, opusfile 0.12, libopusenc 0.2.1 or libsamplerate 0.2.2. Those are the versions in Ubuntu 24.04, where the tests were run.

The bundled build is the tested one. The wheels use the versions in [THIRD_PARTY.md](https://github.com/rs-jensen/pydub2/blob/main/THIRD_PARTY.md), with patches for libvorbis, opusfile and libopusenc. The full test suite also passes with the system libraries of Ubuntu 24.04 (the versions above), but other versions can still differ:

- The encoded flac, ogg and opus bytes depend on the library versions, so they can differ from the wheels' and from ffmpeg's if yours are newer or older.
- The libvorbis patches fix undefined behavior found by the sanitizers, among them an int overflow in `noise_normalize` that ogg export of loud audio with many channels runs into. A system libvorbis doesn't have them unless the distro added them, and the libvorbis 1.3.7 in Ubuntu 24.04 doesn't. There the export gives the same bytes as the wheels, the overflow only shows in a sanitizer build.
- The opusfile patches fix a crash when memory runs out while reading a file (CVE-2022-47021) and a leak when an opus file with several links fails to open. Debian and Ubuntu have the first fix from opusfile 0.12-4. Check your distro for the second.
- The libopusenc patch makes opus export from 44.1 kHz faster. Without it the export takes longer, with the same quality.

`pydub2-mp3` still downloads lame when it builds.

## More

- [Contributing and reporting differences](https://github.com/rs-jensen/pydub2/issues)
- [Moving a project from pydub](https://github.com/rs-jensen/pydub2/blob/main/docs/migrating.md)
- [What pydub2 adds: streaming, numpy, loudness, speech detection and more](https://github.com/rs-jensen/pydub2/blob/main/docs/features.md)
- [pydub2 next to pydub, soundfile, PyAV and others, with timings](https://github.com/rs-jensen/pydub2/blob/main/docs/comparison.md)
- [Every difference from pydub 0.25.1](https://github.com/rs-jensen/pydub2/blob/main/docs/differences.md)
- [What stays the same between releases](https://github.com/rs-jensen/pydub2/blob/main/docs/stability.md)
- [Decoding files from other people](https://github.com/rs-jensen/pydub2/blob/main/docs/untrusted-files.md)
- [Changelog](https://github.com/rs-jensen/pydub2/blob/main/CHANGELOG.md)
- [Bundled libraries](https://github.com/rs-jensen/pydub2/blob/main/THIRD_PARTY.md) and [licensing](https://github.com/rs-jensen/pydub2/blob/main/docs/licensing.md)

To report a bug, run `python -m pydub2 doctor` and paste its output into a [new issue](https://github.com/rs-jensen/pydub2/issues), with the file that fails if you can share it. `python -m pydub2 doctor song.m4a` tells you how a single file loads and why it does not.

For a security problem, please do not open a public issue. [SECURITY.md](https://github.com/rs-jensen/pydub2/blob/main/SECURITY.md) says how to reach me privately.

## Thanks to pydub

pydub2 exists because pydub is so pleasant to use. Its API, most of its Python code and its test suite come from [pydub](https://github.com/jiaaro/pydub) by James Robert, under the MIT license. Thank you, James. pydub2 is not affiliated with pydub. If pydub works for you today, there is no need to switch.

pydub2 is MIT too. The libraries built into it are MIT, BSD or public domain. LAME in `pydub2-mp3` is LGPL.
