# pydub AudioSegment to numpy array and back

pydub2 has `to_numpy()` and `from_numpy()`. numpy is not installed with pydub2, so run `pip install numpy`.

## AudioSegment to numpy

```python
from pydub2 import AudioSegment

seg = AudioSegment.from_file("song.wav")
x = seg.to_numpy()  # shape (frames, channels), int8, int16 or int32
print(x.shape, x.dtype, seg.frame_rate)
```

It is a copy, so you can change it. ogg and opus files load as 32 bit, so do not assume int16.

## Floats between -1 and 1

Most models want floats, often mono at 16 kHz:

```python
import numpy as np
from pydub2 import AudioSegment

seg = AudioSegment.from_file("song.wav").set_frame_rate(16000).set_channels(1)
x = seg.to_numpy()[:, 0].astype(np.float32) / seg.max_possible_amplitude
```

## numpy to AudioSegment

```python
import numpy as np
from pydub2 import AudioSegment

t = np.arange(44100) / 44100
x = 0.5 * np.sin(2 * np.pi * 440 * t)  # floats in -1..1, (n,) or (n, channels)
seg = AudioSegment.from_numpy(x, frame_rate=44100)
seg.export("tone.wav", format="wav").close()
```

`from_numpy` takes int8, int16 and int32 as they are. Floats are clipped to -1..1 and become 16 bit. An array shaped `(channels, frames)` has to be transposed with `x.T` first.

## Static noise after converting an array

`AudioSegment(x.tobytes(), sample_width=4, ...)` with a float32 array gives noise, in pydub too, because the bytes are read as 32 bit integers. Use `from_numpy`.

## With pydub

pydub has no `to_numpy()`. This works in pydub and in pydub2:

```python
import numpy as np
from pydub2 import AudioSegment  # or: from pydub import AudioSegment

seg = AudioSegment.from_file("song.wav")
x = np.array(seg.get_array_of_samples()).reshape(-1, seg.channels)
```

For files too long to hold as one array, see [long files](long-files.md).
