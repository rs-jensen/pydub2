# pydub2, audio in Python without ffmpeg

pydub2 is an audio library for Python with the API of pydub 0.25.1 and a C++ core. It reads wav, flac, ogg, opus and mp3 without ffmpeg, and works on Python 3.13 and newer without `audioop`.

    pip install pydub2

```python
from pydub2 import AudioSegment

song = AudioSegment.from_file("song.wav")
intro = song[:2000].fade_out(500) + 6  # first 2 seconds, fade out, 6 dB louder
intro.export("intro.flac", format="flac").close()
```

The source is on [GitHub](https://github.com/rs-jensen/pydub2) and the package on [PyPI](https://pypi.org/project/pydub2/). It is an independent project, and most of the Python code comes from [pydub](https://github.com/jiaaro/pydub) by James Robert.

## Solve a problem

- [No module named 'audioop' or 'pyaudioop'](migrating.md#modulenotfounderror-no-module-named-pyaudioop) on Python 3.13 and newer
- [ffmpeg or ffprobe not found, WinError 2](ffmpeg-errors.md)
- [MemoryError and files over 4 GB](long-files.md)
- [split_on_silence is slow, or gives one piece or none](split-on-silence.md)
- [Cut a recording into pieces for speech-to-text](long-files.md#pieces-for-speech-to-text)
- [AudioSegment to a numpy array and back](numpy.md)
- [Is pydub still maintained?](maintained.md)

## Use pydub2

- [Moving a project from pydub](migrating.md)
- [What pydub2 adds](features.md)
- [Differences from pydub](differences.md)
- [Compared with other audio libraries](comparison.md)
- [Uploads and other untrusted files](untrusted-files.md)
- [What stays the same between releases](stability.md)
- [Licensing](licensing.md)
