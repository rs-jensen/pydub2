# Couldn't find ffmpeg or avconv, ffprobe not found, WinError 2

```
RuntimeWarning: Couldn't find ffmpeg or avconv - defaulting to ffmpeg, but may not work
FileNotFoundError: [WinError 2] The system cannot find the file specified
FileNotFoundError: [Errno 2] No such file or directory: 'ffprobe'
```

These come from pydub when it cannot start the ffmpeg or ffprobe program. pydub needs both for every format except wav. They are separate programs, not Python packages that pydub installs for you.

## Windows

Install ffmpeg, which includes ffprobe:

    winget install Gyan.FFmpeg

Then close the terminal or editor and open it again, so it sees the new `PATH`. Check that both are found:

    where ffmpeg
    where ffprobe

If you installed it from a zip file, add its `bin` folder, the one with `ffmpeg.exe` and `ffprobe.exe` in it, to `PATH`. In pydub, setting `AudioSegment.converter` to the full path of `ffmpeg.exe` is not enough to read files, because ffprobe is still looked up on `PATH`.

## macOS and Linux

    brew install ffmpeg        # macOS with Homebrew
    sudo apt install ffmpeg    # Debian and Ubuntu

A service, cron job or IDE can have a shorter `PATH` than your terminal.

## Or use pydub2

pydub2 is a separate library with pydub's API. It reads and writes wav, flac, ogg and opus, and reads mp3, without ffmpeg or ffprobe:

    pip install pydub2

```python
from pydub2 import AudioSegment

seg = AudioSegment.from_file("song.wav")
seg.export("song.ogg", format="ogg").close()
```

`pip install "pydub2[mp3]"` adds mp3 writing. From 0.3 pydub2 also reads m4a and aac without ffmpeg on Windows and macOS. For wma and video files, and for m4a on Linux, it needs ffmpeg too. `pip install "pydub2[ffmpeg]"` gets an ffmpeg binary with pip, on Windows too. It has no ffprobe, and pydub2 does not need one to load files. When ffmpeg is needed and missing, the call raises `FileNotFoundError: ffmpeg not found, pydub2 needs it for ...`.

## CouldntDecodeError: Decoding failed. ffmpeg returned error code: 1

Here ffmpeg was found and started, and it could not read the file. The error text continues with ffmpeg's own output, and the last lines usually say why. Common reasons are an empty or half downloaded file, something that is not audio (an HTML error page saved as `.mp3`), or a `format=` that does not match the file. The number varies with the ffmpeg version and the problem.

pydub2 can tell you what a file is and how it would load:

    pip install pydub2
    python -m pydub2 doctor yourfile.mp3

Without ffmpeg, pydub2 says `CouldntDecodeError: cant read this file` for a damaged wav, flac, ogg, opus, mp3 or aiff file.
