# What pydub2 adds

The API is pydub's. This page is about the rest: which formats need ffmpeg, the functions pydub does not have, strict mode and the `doctor` command. In the examples `seg` and `intro` are `AudioSegment`s you have loaded, and `AudioSegment` is imported from `pydub2`.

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
| m4a/aac | mono and stereo AAC built in on macOS and Windows, ALAC and both in caf on macOS (new in 0.3), ffmpeg for the rest, HE-AAC too | ffmpeg |
| wma, video files | ffmpeg | ffmpeg |

The ffmpeg rows need ffmpeg 3.3 or newer installed. Everything marked built in works without it. That includes
writing tags to flac, ogg and opus files and reading tags with `mediainfo`, also the id3 tags inside wav and aiff files and those of m4a, m4b and mp4.
It also includes naming the codec ffmpeg would use anyway: `codec="libvorbis"` for ogg, `"libopus"` for opus,
`"libmp3lame"` for mp3 and `"flac"` for flac. Another codec or a `cover` image needs ffmpeg, except a jpeg or png
cover on mp3, which `pydub2-mp3` writes when ffmpeg is missing.

To write mp3 without ffmpeg, install the small `pydub2-mp3` package, which carries the LAME encoder:

    pip install "pydub2[mp3]"

```python
seg.export("out.mp3", format="mp3")
```

If you have no ffmpeg and do not want to install one, this pulls in a ready made ffmpeg binary from the
`imageio-ffmpeg` package, so m4a, aac, wma and video files work right away (from 0.3, macOS and Windows read m4a and aac without it, with their own decoders):

    pip install "pydub2[ffmpeg]"

pydub2 uses that binary only when it finds no ffmpeg on `PATH` and `AudioSegment.converter` is not set. The binary
is built by others and has its own license, which is the GPL for the builds `imageio-ffmpeg` ships.
`IMAGEIO_FFMPEG_EXE` with an absolute path is honoured, as in `imageio-ffmpeg`.
`imageio-ffmpeg` has no wheel for Alpine Linux (musl). The package has no ffprobe, `mediainfo` then gives the codec, sample format and sample size only.

If ffmpeg is there, pydub2 uses ffmpeg for the things the built in code does not do, such as a
chained vorbis file or an mp3 export with unusual `parameters`.

## New compared with pydub

Read a long file piece by piece ([more](long-files.md)). `AudioSegment.stream` yields `chunk_ms` long segments and holds
only the current one in memory. It reads wav, flac, mp3, ogg, opus, aiff and opus in webm, m4a and aac on macOS and Windows, and caf on macOS. A file object or a named pipe is
read whole first.

```python
for chunk in AudioSegment.stream("long.flac", chunk_ms=10000):
    print(chunk.dBFS)
```

Write a long file piece by piece, new in 0.3. `AudioSegment.writer` holds only the current piece in memory. Three hours of mp3
to ogg, opus, mp3, flac or m4b take under 100 MB, about what ten minutes take:

```python
with AudioSegment.writer("book.ogg", tags={"title": "My book"}) as out:
    for chunk in AudioSegment.stream("long.flac"):
        out.write(chunk + 3)
```

wav, flac, ogg, opus and mp3 are built in like in `export` and give the same file, apart from mp3 at a frame rate mp3
does not have and mp3 tags, which are always ID3v2.3. Every other extension ffmpeg knows, like m4b, goes to ffmpeg
through a pipe. The first piece decides the frame rate, the channels and the sample width. Later pieces are converted to it
one at a time, and one at a lower rate loses up to a few frames, so join very short pieces before you write them. The file takes its place
when the `with` block ends. An error inside the block throws it away and leaves the old file as it was. That includes a wav
or aiff that reaches 4 GB, 6 hours 45 minutes of 16 bit stereo at 44.1 kHz, so record to flac when it can get longer. It can also
write to a binary file object, and an error then leaves half a file in it. wav, flac and mp3 need one that can seek. ogg
and opus only need a `write` method, so they can go straight out over the network.

Cut audio into pieces (new in 0.3) for a model or a service with a limit, like 30 seconds. Each cut is at the quietest place, so in
a pause when there is one, and the pieces add up to the audio. `min_len` is half of `max_len` when you leave it out:

```python
from pydub2 import silence
silence.split_to_length(seg, max_len=30000, min_len=5000)
```

Keep the tags and the cover when you change the format. `read_cover` and `cover=` with m4a are new in 0.3. `read_cover` gives the image as bytes, or `None`. It reads mp3,
m4a, flac, ogg, opus, wav and aiff. A cover can be written to mp3, and to m4a, m4b and mp4 through ffmpeg:

```python
import pydub2
seg.export("out.mp3", format="mp3", tags=pydub2.read_tags("song.wav"), cover=pydub2.read_cover("song.wav"))
```

`read_tags` gives what ffprobe shows, so a `comment` can be the kind of the cover picture (`Cover (front)`) and an m4a has `major_brand` and
`handler_name` in it. Take out what the new file should not have.

New in 0.3: `read_tags` reads m4a, m4b and mp4 files without ffmpeg, with the names and values ffprobe gives.

Join files into an audiobook with a chapter for each, new in 0.3. A chapter is `(start_ms, end_ms, title)`. `writer` reads the
list when the file is closed, so append to it while you write. Writing m4b needs ffmpeg:

```python
import pydub2
from pydub2 import AudioSegment
chapters, at = [], 0
with AudioSegment.writer("book.m4b", chapters=chapters) as out:
    for name in ["song.wav", "long.flac"]:
        start = at
        for chunk in AudioSegment.stream(name):
            out.write(chunk)
            at += chunk.duration_seconds * 1000
        chapters.append((start, at, name))
pydub2.read_chapters("book.m4b")  # [(0, 61000, "song.wav"), ...]
```

`export` takes the same list. Chapters go in mp3, m4a, m4b and mp4, other formats raise `ValueError`. `export` takes an
empty list for every format, so `chapters=pydub2.read_chapters(path)` works for a file without chapters. `writer` does not, the list can still grow. mp3 with `pydub2-mp3` needs no
ffmpeg, and `read_chapters` never does. ffmpeg 8.0 and older do not show an mp3 chapter with a title over 126 bytes, unless
it is exported with `id3v2_version="3"`. `read_chapters` gives `[]` for a file without chapters and for other formats, and 4096 chapters at most.

Times are rounded to whole ms and the chapters sorted by start. A chapter ends where the next one starts at the latest, and
at the end of the audio. One with nothing left is left out. A negative start, an end before the start or a title that is not
text raises an error. m4a, m4b and mp4 have no room for a gap: a chapter there lasts until the next, and audio before the
first one becomes a chapter with an empty title.

New in 0.3: crossfade two songs without the dip in the middle that the crossfade of pydub has:

```python
seg.append(intro, crossfade=1000, equal_power=True)
```

New in 0.3: turn the bass or the treble up or down, in dB. The second number is the frequency where it starts, 100 and 3000 Hz when
left out:

```python
seg.bass(6).treble(-3, 5000)
```

Go to and from numpy ([more](numpy.md)). `to_numpy()` gives an array of shape `(frames, channels)` in the segment's
integer type. `from_numpy` takes an int8, int16 or int32 array, or floats between -1 and 1, which become 16 bit:

```python
x = seg.to_numpy()
seg2 = AudioSegment.from_numpy(x, seg.frame_rate)
```

Write 24 bit wav with `codec`. 24 bit audio is held as 32 bit, so without it you get a 32 bit file:

```python
seg.export("out.wav", format="wav", codec="pcm_s24le")
```

Read the stream info of a file with `mediainfo`. For wav, flac, ogg, opus, mp3, aiff, webm with opus, m4a, m4b and mp4 this works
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

New in 0.3, for speech-to-text: 16 kHz mono in pieces of at most 30 seconds, with their times ([more](long-files.md#pieces-for-speech-to-text)):

```python
from pydub2 import AudioSegment, silence

seg = AudioSegment.from_file("song.wav").set_channels(1).set_frame_rate(16000)
for piece, (start, end) in silence.split_on_speech(seg, max_len=30000, return_ranges=True):
    print(start, end, len(piece))  # ms in the recording
```

A long recording does not have to be loaded. New in 0.3, `detect_speech` takes the pieces of `stream` too, keeps only a number
per 32 ms, and gives the same ranges as on the whole file. Ten minutes of 44.1 kHz stereo take about 3.5 seconds on
one core, 16 kHz mono under one.

```python
from pydub2 import AudioSegment, silence
silence.detect_speech(AudioSegment.stream("long.flac"))
```

## Exactly like pydub

Set `pydub2.strict = True`, or start Python with `PYDUB2_STRICT=1`, and every load and export that pydub sends to ffmpeg goes to ffmpeg here too, with the command line pydub builds. `raw_data`, `frame_rate`, `channels` and `sample_width` are then the same bytes as pydub 0.25.1 gives, and exported files are the same bytes as pydub writes on the same machine, apart from the random ids ffmpeg puts in every ogg, opus and webm file. A wav that pydub reads itself is read the way pydub reads it.

It needs ffmpeg and ffprobe. Without them the call raises `FileNotFoundError` like pydub, with a note that strict mode needs ffmpeg. Those calls lose the speed and memory gains. [migrating.md](migrating.md#strict-mode) says when to use it and what stays different.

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
