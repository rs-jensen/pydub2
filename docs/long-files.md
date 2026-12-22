# Long audio files and MemoryError

```
MemoryError
pydub.exceptions.CouldntDecodeError: Unable to process >4GB files
```

`AudioSegment.from_file` holds the whole file decoded in memory. One hour of 44.1 kHz stereo 16 bit audio is about 635 MB of samples, however small the mp3 was. pydub needs several times that while loading, and each edit makes a new copy.

pydub2 needs about the size of the samples to load a file, and loads wav files over 4 GB. The [memory table](comparison.md#memory) has the numbers per call. When the audio should not be in memory at all, work on it a piece at a time.

`AudioSegment.writer`, `silence.split_to_length`, `split_on_speech` with `max_len` and `detect_speech` over a stream are new in 0.3. `AudioSegment.stream` is older.

## Read a piece at a time

```python
from pydub2 import AudioSegment

for chunk in AudioSegment.stream("long.flac", chunk_ms=10000):
    print(chunk.dBFS)  # only this piece is in memory
```

`stream` reads wav, flac, mp3, ogg, opus, aiff and opus in webm, without ffmpeg. On macOS and Windows it reads m4a and aac too, and on macOS caf (new in 0.3). For other formats, convert the file with ffmpeg first. A path is read as it goes. A file object or a named pipe is read whole first.

## Write a piece at a time

New in 0.3.

```python
from pydub2 import AudioSegment

with AudioSegment.writer("louder.flac") as out:
    for chunk in AudioSegment.stream("long.flac"):
        out.write(chunk + 3)
```

wav, flac, ogg, opus and mp3 are built in (mp3 needs `pydub2-mp3` or ffmpeg). Other formats go to ffmpeg. The file is put in place when the `with` block ends. An error inside the block throws it away. A wav or aiff file holds 4 GB at most, so use flac for longer audio.

An effect applied to each piece does not know about the other pieces. A gain is fine. `normalize`, a long fade or a filter can sound different at the joins.

## Cut into pieces of a limited length

New in 0.3. For a model or a service that takes 30 seconds at a time:

```python
from pydub2 import AudioSegment, silence

seg = AudioSegment.from_file("song.wav")
for piece in silence.split_to_length(seg, max_len=30000):
    print(len(piece))
```

Each cut is at the quietest place, and the pieces add up to the audio. It takes a loaded segment, so the whole file has to fit in memory.

## Pieces for speech-to-text

New in 0.3. 16 kHz mono in pieces of at most 30 seconds, each with its times:

```python
from pydub2 import AudioSegment, silence

seg = AudioSegment.from_file("song.wav").set_channels(1).set_frame_rate(16000)
for piece, (start, end) in silence.split_on_speech(seg, max_len=30000, return_ranges=True):
    print(start, end, len(piece))  # ms in the recording
```

The pieces hold the speech and the short pauses in it, and long silence between pieces is left out. A full piece ends at the longest pause that leaves it two thirds full or more. Speech that runs longer than `max_len` without a pause is cut where it is quietest. The whole file has to fit in memory, so the pieces of `stream` raise `TypeError` here.

## Find speech in a long recording

`detect_speech` over the pieces of `stream` is new in 0.3. It keeps only a number per 32 ms and gives the same ranges as on the whole file.

```python
from pydub2 import AudioSegment, silence

ranges = silence.detect_speech(AudioSegment.stream("long.flac"))
print(ranges)  # [[start_ms, end_ms], ...]
```

`detect_silence` and `split_on_silence` need the whole file in memory.
