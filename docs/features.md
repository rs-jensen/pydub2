# What pydub2 adds

The API is pydub's. This page is about the rest: which formats need ffmpeg, the functions pydub does not have, strict mode and the `doctor` command.

## Formats

| Format | Read | Write |
|---|---|---|
| wav | built in for pcm and float, ffmpeg for a-law, mu-law, adpcm and other codecs | built in |
| flac | built in | built in |
| ogg vorbis | built in | built in |
| opus | built in | built in |
| webm and matroska | built in for opus with one audio track (what browsers record), ffmpeg for the rest | built in for webm with opus and no tags, ffmpeg for the rest |
| mp3 | built in | `pydub2-mp3` package, or ffmpeg |
| aiff | built in for pcm, and for the aiff-c types `NONE`, `twos`, `sowt`, `fl32` and `fl64`. Every other aiff-c type (ulaw, alaw, `raw `, `in24` and so on) goes to ffmpeg | built in for 16 bit mono or stereo without tags, cover, codec, bitrate or parameters, ffmpeg for the rest |
| m4a/aac, wma, video files | ffmpeg | ffmpeg |

The ffmpeg rows need ffmpeg 3.3 or newer installed. Everything marked built in works without it. That includes
writing tags to flac, ogg and opus files and reading tags with `mediainfo`, also the id3 tags inside wav and aiff files.
It also includes naming the codec ffmpeg would use anyway: `codec="libvorbis"` for ogg, `"libopus"` for opus,
`"libmp3lame"` for mp3 and `"flac"` for flac. Another codec or a `cover` image needs ffmpeg, except a jpeg or png
cover on mp3, which `pydub2-mp3` writes when ffmpeg is missing.

To write mp3 without ffmpeg, install the small `pydub2-mp3` package, which carries the LAME encoder:

    pip install "pydub2[mp3]"

```python
seg.export("out.mp3", format="mp3")
```

If you have no ffmpeg and do not want to install one, this pulls in a ready made ffmpeg binary from the
`imageio-ffmpeg` package, so m4a, aac, wma and video files work right away:

    pip install "pydub2[ffmpeg]"

pydub2 uses that binary only when it finds no ffmpeg on `PATH` and `AudioSegment.converter` is not set. The binary
is built by others and has its own license, which is the GPL for the builds `imageio-ffmpeg` ships.
`IMAGEIO_FFMPEG_EXE` with an absolute path is honoured, as in `imageio-ffmpeg`.
`imageio-ffmpeg` has no wheel for Alpine Linux (musl). The package has no ffprobe, `mediainfo` then gives the codec, sample format and sample size only.

If ffmpeg is there, pydub2 uses ffmpeg for the things the built in code does not do, such as a
chained vorbis file or an mp3 export with unusual `parameters`.

## New compared with pydub

Read a long file piece by piece. `AudioSegment.stream` yields `chunk_ms` long segments and holds
only the current one in memory. It reads wav, flac, mp3, ogg, opus, aiff and opus in webm. A file object or a named pipe is
read whole first.

```python
for chunk in AudioSegment.stream("long.flac", chunk_ms=10000):
    print(chunk.dBFS)
```

Go to and from numpy. `to_numpy()` gives an array of shape `(frames, channels)` in the segment's
integer type. `from_numpy` takes an int8, int16 or int32 array, or floats between -1 and 1, which become 16 bit:

```python
x = seg.to_numpy()
seg2 = AudioSegment.from_numpy(x, seg.frame_rate)
```

Read the stream info of a file with `mediainfo`. For wav, flac, ogg, opus and mp3 this works
without ffprobe.

```python
from pydub2 import utils
utils.mediainfo("song.wav")["sample_rate"]
```

Read the tags of a file with `read_tags`. It gives the same dict as the `"TAG"` entry of
`mediainfo`, and `{}` when the file has no tags.

```python
import pydub2
pydub2.read_tags("song.wav").get("title")
```

Play in the background and stop it. `playback.play` still blocks, as in pydub. `play_async`
returns a handle with `stop()`, `wait(timeout=None)` (True when the sound has ended) and
`is_playing()`, and leaving a `with` block stops the sound. A dropped handle lets the sound play
to its end, and the interpreter stops what still plays when it exits. It uses simpleaudio, pyaudio or ffplay,
in the order `play` does. The ffplay temp file is removed once the process has exited, also on Windows.

```python
from pydub2 import playback
with playback.play_async(seg) as handle:
    handle.wait(2)  # stopped after two seconds if it is still playing
```

Integrated loudness in LUFS (EBU R128):

```python
seg.loudness()
```

Normalize to a loudness target:

```python
from pydub2 import effects
effects.normalize(seg, target_lufs=-16)
```

The gain is held back when the loudest sample would pass full scale minus `headroom` (0.1 dB by default), so a quiet file with sharp peaks ends up below the target and does not clip.

Resample with libsamplerate, which sounds better than the default ratecv:

```python
seg.set_frame_rate(16000, resample_quality="high")
```

Change the speed without changing the pitch, or the pitch without changing the length. `time_stretch(2.0)` plays twice as fast and `time_stretch(0.5)` at half speed, from 0.25 to 4. `pitch_shift` takes semitones from -24 to 24. Both work in the time domain (WSOLA). On the music and speech recordings I tried, at rates 0.75 to 1.5 and shifts of -3 and +4 semitones, the length, the loudness (within 0.6 dB), the pitch and the spectrum (about 1 dB per third-octave band on average) stayed where they should. Isolated clicks and drum hits can come out doubled or dropped at large rates. Other values raise `ValueError`, and so does audio too long for `pitch_shift` (2**31 frames, fewer for shifts up).

```python
seg.time_stretch(1.25)  # 25% faster, same pitch
seg.pitch_shift(-3)     # three semitones down, same length
```

`speedup` is still pydub's own and gives the same bytes as before.

Find where somebody is talking, or split on it. This uses the Silero VAD model built into the
C++ core, so you do not need onnxruntime or torch.

```python
from pydub2 import silence
silence.detect_speech(seg)    # [[start_ms, end_ms], ...]
silence.split_on_speech(seg)  # list of AudioSegment
```

## Exactly like pydub

Set `pydub2.strict = True`, or start Python with `PYDUB2_STRICT=1`, and every load and export that pydub sends to ffmpeg goes to ffmpeg here too, with the command line pydub builds. `raw_data`, `frame_rate`, `channels` and `sample_width` are then the same bytes as pydub 0.25.1 gives, and exported files are the same bytes as pydub writes on the same machine, apart from the random stream serial ffmpeg puts in every ogg and opus file. A wav that pydub reads itself is read the way pydub reads it.

It needs ffmpeg and ffprobe. Without them the call raises `FileNotFoundError` like pydub, with a note that strict mode needs ffmpeg. Those calls lose the speed and memory gains. Effects, resampling and everything else that works on samples stay as fast as before. The limits for [untrusted files](untrusted-files.md) still apply in strict mode. Set the switch once at startup and do not flip it from several threads. See [migrating.md](migrating.md#strict-mode) for when to use it.

## Something does not work

Run this and read what it says. It shows the pydub2 version, which ffmpeg it found and where, and for each thing that is missing the command that fixes it:

    python -m pydub2 doctor

Give it the files that fail and it tells you what each one is, how it loads (built in, through ffmpeg or not at all) and why:

    python -m pydub2 doctor song.m4a upload.mp3

Add `--json` for the same output as JSON. To see what in your own code behaves differently in pydub2, point it at the project. It reads the Python files and never runs them:

    python -m pydub2 doctor --scan .

When you report a problem, paste the output of the first command.

## Building from source

You need CMake 3.28 or newer, a C++17 compiler and network access, because the build downloads the codec libraries.

    pip install .

Run the tests with pytest. Some of them need ffmpeg and pydub installed and are skipped
without them.

    pip install pytest numpy "pydub==0.25.1" "audioop-lts; python_version >= '3.13'"
    pytest
