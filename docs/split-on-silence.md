# split_on_silence is slow, or does not split

This is about `split_on_silence`, `detect_silence` and `detect_nonsilent` in pydub and in pydub2. They take the same arguments in both.

## It gives one piece, or none

`silence_thresh` is in dBFS, and everything quieter counts as silence. The default is -16, which is loud. Quiet speech is under it all the way, so the list comes back empty. When the noise in the pauses is over the threshold there is no silence to split on, and you get one piece.

Set it from the loudness of the recording:

```python
from pydub2 import AudioSegment
from pydub2.silence import split_on_silence

seg = AudioSegment.from_file("song.wav")
parts = split_on_silence(seg, min_silence_len=500, silence_thresh=seg.dBFS - 16, keep_silence=200)
print(len(parts))
```

- Too few pieces: a higher threshold (`seg.dBFS - 12`) or a shorter `min_silence_len`.
- Too many pieces: a lower threshold (`seg.dBFS - 20`) or a longer `min_silence_len`.
- Words are cut off at the ends: a longer `keep_silence`.

## It is slow in pydub

pydub measures the level at every millisecond in Python. `seek_step=10` makes it look at every tenth, which is about ten times as fast and moves the cuts by up to about 10 ms.

pydub2 does the same work in C++ and finds the same ranges. On 10 minutes of stereo it took 0.15 seconds where pydub took 70, see the [table](comparison.md). To try it, `pip install pydub2` and change the import from `pydub` to `pydub2`.

## There is noise or music behind the speech

A threshold cannot tell a voice from noise that is as loud. `detect_speech` and `split_on_speech` find the parts where somebody is talking, with a small speech model that is part of pydub2:

```python
from pydub2 import AudioSegment, silence

seg = AudioSegment.from_file("song.wav")
for piece, (start, end) in silence.split_on_speech(seg, return_ranges=True):
    print(start, end, len(piece))  # ms in the recording
```

For pieces of a limited length, for speech-to-text or an upload limit, see [long audio files](long-files.md#cut-into-pieces-of-a-limited-length).
