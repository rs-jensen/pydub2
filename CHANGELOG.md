# Changelog

What changed in each release.

## [Unreleased]

### Added

- m4a, m4b, mp4 and aac (AAC, mono and stereo) load without ffmpeg on macOS and Windows, ALAC and caf too on macOS. HE-AAC still needs ffmpeg.
  With ffmpeg installed, `from_file` uses it as before. On macOS, ALAC gives exactly the encoded samples and AAC is within 1 for most files.
- `AudioSegment.writer(path)` writes a file a segment at a time in constant memory, the other half of `stream`.
  wav, flac, ogg, opus and mp3 are built in, the rest goes to ffmpeg. An error leaves the old file as it was.
- `silence.split_to_length(seg, max_len, min_len)` cuts audio into pieces of a limited length at the quietest places, and nothing is left out.
- `silence.split_on_speech(seg, max_len=30000)` packs the speech into pieces of at most that many ms, for speech-to-text.
- `silence.detect_speech` also takes the pieces of `AudioSegment.stream(path)`, so a recording of any length is gone through in little memory.
- `read_tags` and `mediainfo` read m4a, m4b and mp4 files without ffmpeg, with the tags ffprobe gives.
- `pydub2.read_cover(path)` gives the cover picture of a file, and `export` takes those bytes as `cover`, also for m4a, m4b and mp4.
- `pydub2.read_chapters(path)` gives the chapters of an mp3, m4a, m4b or mp4 file, and `export` and `writer` write them with `chapters`.
- `append(seg, crossfade, equal_power=True)` keeps the loudness even through the crossfade.
- `seg.bass(gain_db, freq)` and `seg.treble(gain_db, freq)`.
- Wheels for 32 bit Windows and for 32 bit arm Linux (armv7) from Python 3.11. A Pyodide wheel comes with the GitHub release.

### Changed

- `export(format="ogg", codec="libopus")`, the form for voice messages in Telegram and Discord, works without ffmpeg.
- `export("book.m4b")` and `export("book.mp4")` without a `format` write m4b and mp4, where they wrote mp3 data.
- What pydub raises as `audioop.error` or `wave.Error` is now `pydub2.exceptions.AudioopError`, so `except audioop.error` and `except wave.Error` catch it.
  `python -m pydub2 doctor --scan` no longer lists those, or a `codec` that `export` handles itself.
- An export through ffmpeg no longer holds a second copy of the audio. 10 minutes of stereo to mp3 peaked at 232 MB and now 132 MB.
- Faster, with the same samples: the generators are ten times as fast as in pydub, fades up to 100 ms and crossfades 15 to 20 times as fast,
  `speedup` takes a hundredth of the time it takes in pydub, and `overlay` a tenth of what it took here.
- Much faster on long audio, with the same samples: joining many clips with a crossfade or with `len()` in the loop, `strip_silence`, `detect_silence` and loops over each ms.
  `time_stretch`, `pitch_shift`, aiff export and `from_numpy` with floats use less than half the memory.
- Adding audio to an empty segment does not copy it.
- `import pydub2` in a fresh process takes less time than `import pydub` (15 against 22 ms on an M2 Pro).
  Where the slow standard modules are imported already, pydub2 takes 3 to 4 ms more than pydub.

### Fixed

- AC-3 and DTS in a wav that says it is 16 bit pcm loaded as full scale noise from a file object or a path without `.wav`. ffmpeg reads them now, when they show in the first 8 KB.
- Audio over 4 GB that comes through ffmpeg loads, like an m4b of 7 hours in stereo. It raised `struct.error`.
- mp3 from iTunes started 12 ms late and ran long compared with ffmpeg 9.1.
- A flac whose sample rate or channel count changes on the way was cut short or played at the wrong speed. It goes to ffmpeg now.
- A flac behind an id3v2 tag, a wav behind an ID3 tag and an RF64 file with its RIFF size filled in load without ffmpeg.
- 24 bit flac or alac in mka or m4a marked as the default track was cut to 16 bit.
- `apply_gain` with an infinite gain keeps silence silent, so `seg.apply_gain(-20 - seg.dBFS)` works on a silent segment. It raised `not a number`.
- `fade(to_gain=-6)` without both `start` and `end` works as the docstring says. It raised `TypeError`, like pydub.
- `set_channels(1)` of 3 or more channels at negative full scale raised `OverflowError`, like pydub.
- `detect_speech` and `split_on_speech` give `[]` for `AudioSegment.empty()`. They raised `RuntimeError`.
- `scipy_effects`: the three filters raised on empty audio, and `eq` with one channel raised unless the length was a whole number of ms.
- `AudioSegment(data=...)` reads a wav with an odd sized chunk before the data. It raised `CouldntDecodeError`, like pydub.
- `stream` reads a wav above 384 kHz.
- `stream` with `duration` could give up to a ms more than `from_file`, when the last block was a short one.
- An app packed with PyInstaller holds the library of `pydub2-mp3`. It was left out, and mp3 export failed.
- An app packed with PyInstaller uses pydub2 for `import pydub` with pydub2-compat. It got the real pydub, or none.
- `start_second` of an ogg recorded from the middle of a radio stream or with a lost page, and of a flac whose beginning is gone, gave audio from another place. Ogg only in `stream`, or without ffmpeg.
- An RF64 wav whose sizes were never filled in, as a recorder leaves it when it is cut off, loaded as empty audio.
- An RF64 wav with a wrong number of samples in its header gave audio from another place with `start_second`, and a float one ended early.
- `start_second` in an mp3 of 24 kHz or less at a high bitrate, like 64 kbit/s at 8 kHz, was off in the first 25 ms.
- An ogg with an empty page in the middle was cut short there. One where the pages repeat goes to ffmpeg.
- `mediainfo` and `read_tags` raised `TypeError` for an aiff-c with a damaged FVER chunk, and `ValueError` for a wav with an empty LIST chunk.
- Damaged or hostile files of a few MB with very many tiny chunks, tags or pages took from 10 s to several minutes to open.
- `export` reads a changed `AudioSegment.DEFAULT_CODECS` like pydub. It was ignored, and ogg was always vorbis.
- Damaged opus, flac and ogg: `start_second` gave empty audio or another place without an error. A 24 bit wav whose size was never filled in was empty.
- Two flac files of different kinds joined could lose the second one or play it as noise.
- An ffmpeg or ffprobe that does not start is no longer called too old, and an export through ffmpeg from snap says why it fails.
- A `.cmd` or `.bat` file works as `converter` on Windows, like in pydub.
- A script that ends while daemon threads use pydub2 no longer aborts on Linux with Python 3.12 and older, and nothing is printed about leaks at exit.
- `loudness` and `normalize(target_lufs=...)` are right for audio under 3364 Hz. They gave hundreds of LUFS, and `normalize` then made it silent.
- mp3 export with `tags={}` and a cover keeps the `id3v2_version` it was given, like pydub.
- `normalize(target_lufs=...)` brings a clip under 400 ms or under -70 LUFS to the target. It came out at full scale.
- `loudness` counts all surround channels of 6.1 and 7.1, and is `-inf` for an empty segment, which raised `RuntimeError`.
- `detect_speech` and `split_on_speech` with a `threshold` of 0.15 or lower find where the speech ends.
- An aiff over 2 GB was cut at 2 GB without an error.
- `start_second` without `duration` near the end of a long aiff made room for the whole file, a MemoryError on 32 bit. It makes room for what is left.
- `start_second` in a flac with a damaged frame could land a frame or more late.
- `overlay` works on a wav that was cut off inside its last frame when that part is not mixed, like in pydub.
- The first use of pydub2 from several threads at once could turn off every warning of the program.
- A process forked while other threads work could hang on mp3 export, or keep ffmpeg waiting for the end of its input.
- Pickling or copying a segment while another thread uses it could fail.
- Clearer errors for an empty file or a file object at its end, a playlist, a cover that is not there, a file too big for memory, an export past 4 GB,
  and a joined mp3 whose sample rate changes, which was called damaged.
- `bitrate` as an int and numbers for `pydub2.max_duration` and the other limits pass type checkers.

## [0.2.1] - 2026-12-21

### Added

- Wheels for Python 3.15 and the free threaded 3.15 build.

### Fixed

- `mediainfo` and `mediainfo_json` give the `filename` like pydub, without a `file:` in front. `mediainfo` of a file with `=` in its name had no `filename` at all.
- `from_numpy` with a float16 array gives full scale for 1.0, where it wrapped around to -32768.
- `AudioSegment(array, ...)` and `_spawn` with a numpy array or an `mmap` keep it as bytes. `export`, `set_channels`, `rms` and more raised `TypeError` for such a segment, where pydub writes the file.
- opus and webm export above 768 kHz go to ffmpeg like in pydub, instead of raising `CouldntEncodeError`.
- `stream` with `start_second` or `duration` and a `chunk_ms` under about 0.5 ends where `from_file` does, it gave up to a ms too much.
- `seg += chunk` in a loop takes the same time per chunk however long it gets. Every append copied the list of all chunks before it.
- Changing the frame rate of a short segment with many channels no longer takes hundreds of MB, the buffers follow the length.
- Setting `seg._data` to a numpy array, like audalign does, works as in pydub. `max`, `rms`, `export` and more raised `TypeError`.
- mp3 export without `tags` starts with an ID3 tag that names the encoder, like ffmpeg's. Readers like mutagen's `ID3(path)` raised on a file without one.
- `from pydub2.audio_segment import audioop` gives Python's `audioop`, also from `utils` and `effects`. From Python 3.13 it needs `audioop-lts`.

## [0.2.0] - 2026-12-19

### Added

- aiff and aiff-c files with pcm or float samples load without ffmpeg, also with `start_second`, `duration`, `stream` and `mediainfo`. 16 bit mono or stereo aiff exports without ffmpeg too, as long as there are no tags, cover, codec, bitrate or parameters. Of the aiff-c types only `NONE`, `twos`, `sowt`, `fl32` and `fl64` load built in, every other type goes to ffmpeg.
- `PYDUB2_SYSTEM_LIBS=ON` builds against the codec libraries installed on the system, so the sdist builds without network access.
- mp3 export with a jpeg or png `cover` works without ffmpeg when `pydub2-mp3` is installed. The image goes into the tag as it is.
- `pydub2-mp3` takes `PYDUB2_SYSTEM_LIBS=ON` too and then uses the system `libmp3lame` instead of downloading LAME. A system LAME lacks the thread patch, so pydub2 encodes with it one mp3 at a time.
- `time_stretch(rate)` and `pitch_shift(semitones)` change the speed without the pitch and the pitch without the length.
- `export("x.aiff")` and `export("x.aif")` without a `format` write aiff, where they wrote mp3 data.
- `python -m pydub2 doctor` lists webm among what it reads and aiff and webm among what it writes without ffmpeg.
- Type hints on `AudioSegment`, the effects, silence, generators, playback and pydub's helpers in `utils`, and a `py.typed` marker, so mypy and editors see them. The effects are typed as methods too, like `seg.normalize()`. The compiled `_pydub2` module ships a `.pyi` stub as well.
- opus in webm and matroska, what a browser's MediaRecorder records in Chrome and Firefox, loads without ffmpeg, also with `start_second`, `duration` and `stream`. 30 seconds load in 0.07 s against 0.26 s through ffmpeg. The samples are libopus's, like for an opus file, and the length is ffmpeg's, with the pre-skip and `DiscardPadding` handled the way ffmpeg 9 does. webm with vorbis or with more than one audio track still goes to ffmpeg, and so does a webm with a broken element before its last Cluster, where ffmpeg goes on from the next Cluster.
- `export(format="webm")` writes opus in webm without ffmpeg when there are no tags, cover or parameters. 30 seconds take 0.45 s against 0.62 s through ffmpeg, and the file decodes to the same samples as the opus export.
- `pydub2.read_tags(path)` gives the tags of a file as a dict, the same as the `"TAG"` entry of `mediainfo`. It also takes an open file, gives `{}` for a file without tags and raises `FileNotFoundError` for a missing file, where `mediainfo` gives `{}`.
- Docstrings on the `AudioSegment` methods and properties that had none, like `from_file`, `append`, `apply_gain` and `dBFS`, and on `speedup`, `strip_silence` and `apply_mono_filter_to_each_channel`, so `help()` and editors show them.

### Changed

- The first ffmpeg load in a process asks ffmpeg and ffprobe for their demuxers at the same time, so it takes about 40 ms less.
- The wheel is 1.2 MB smaller, 1.9 MB instead of 3.1 MB on Linux x86_64. It no longer carries libsamplerate's best and fastest resamplers, which pydub2 never used.
- `start_second` or `duration` on ogg vorbis or opus in webm, which go to ffmpeg, no longer run ffprobe first. ffprobe could only say fltp there, which pydub turns into 32 bit. 10 seconds out of a 10 minute ogg went from 0.94 s to 0.85 s here, the same as pydub.
- Opus export from 44.1 kHz takes a third less time: 60 seconds of stereo went from 0.92 s to 0.61 s. The resampler inside libopusenc now uses a full sinc table for 44.1 to 48 kHz where it interpolated between table entries, which took half the time. The decoded audio differs from before by less than -75 dB.
- `apply_mono_filter_to_each_channel` puts the channels back together with one slice per channel where it went sample by sample. A minute of stereo went from 0.5 s to 0.04 s, with the same bytes. pydub needs 0.5 s.
- `pan` and `apply_gain_stereo` scale each channel in one pass. On 3 minutes of 16 bit stereo they went from 0.15 s to 0.06 s here (pydub needs 0.24 s), and mono becomes stereo in 0.008 s against 0.18 s in pydub. `set_channels(2)` and `set_channels(1)` on 16 bit are 4 times faster, 0.034 s to 0.008 s and 0.027 s to 0.006 s. The bytes are the same.

### Fixed

- A webm file with millions of empty tracks is refused before it fills the memory, 8 MB took 512 MB. `stream` checks `max_file_size` before it looks into a file on disk.
- `mediainfo` without ffprobe reads an aiff file with more than 16384 chunks before its `COMM` chunk, instead of raising `TypeError`.
- `from pydub2 import AudioSegment` no longer gives an error in `mypy --strict` and pyright, and `seg[100:200]` and `seg[::100]` are typed as an `AudioSegment` and an iterator of them instead of `Any`.
- `set_sample_width` with a width other than 1 to 4 says `Size should be 1, 2, 3 or 4` like audioop in pydub, instead of `bad width`.
- ogg export of loud audio with many channels no longer runs into an int overflow inside libvorbis. The bytes stay the same, the overflow was undefined behaviour that the sanitizer build reported. A build with `PYDUB2_SYSTEM_LIBS=ON` uses the system libvorbis and keeps the overflow unless the distro patched it.
- An mp3 export with a cover pydub refuses, like `cover=5` or `cover="x.txt"`, raises pydub's `AttributeError` or `TypeError` also when neither ffmpeg nor pydub2-mp3 is installed, and a good cover says ffmpeg is needed for it. Before, both said to install pydub2-mp3.
- ogg vorbis with a broken page header in the middle (a few bytes missing or overwritten) goes to ffmpeg like pydub, which finds the next page and decodes on. Before, the built in decoder stopped there and gave only the audio before the damage, 187008 of pydub's 335872 frames in an 8 second file with 300 bytes missing. Without ffmpeg it raises `CouldntDecodeError`.
- `start_second` or `duration` as a `numpy.float16` no longer gives a RuntimeWarning about an overflow in a cast.
- `fade` with a `duration` of 100 ms or less and no `start` or `end` raises `ZeroDivisionError` like pydub, instead of giving the audio twice.
- `play` and `play_async` with simpleaudio or pyaudio play 8 and 32 bit audio as 16 bit. Both libraries read 8 bit as unsigned and 32 bit as float, so it came out as noise.
- ogg vorbis decodes to the same samples on every platform. Before, arm64 and Windows came out a little different from macOS and Linux on x86_64.
- `time_stretch`, `pitch_shift`, `loudness` and `normalize(target_lufs=...)` give the same result on arm64 as on x86_64. Before, the arm64 builds fused multiply and add and came out a little different.
- On Python 3.9 `set_frame_rate` takes a `numpy.float32` or `Decimal` rate like pydub does there, cut to a whole number for the resampling, instead of raising `TypeError`.
- A flac file cut off inside its first frame raises `CouldntDecodeError` like pydub, instead of loading as an empty segment.
- Reading id3 tags without ffprobe counts the decoded text against the 16 MiB limit, so a big `PRIV` or text frame no longer takes four times its size in memory. Many `id3 ` chunks in a wav or aiff file no longer take longer and longer to read.
- `mediainfo` without ffprobe reads the id3 tags in the `id3 ` and `ID3 ` chunks of a wav file and in the `ID3 ` chunks of an aiff file, like ffprobe does.
- An empty opus export no longer aborts the process with libopusenc 0.2.1.
- `set_frame_rate` with a numpy integer of 2**31 or more raises `OverflowError` like pydub, not `TypeError`.
- `AudioSegment(data=file)` loads a reader whose `read()` gives data and then `None` when `max_file_size` is set, like it does without the limit.
- `loudness`, `normalize(target_lufs=...)`, `detect_speech` and `split_on_speech` work on a segment with a whole float frame rate like `44100.0`, instead of raising `TypeError`.
- A subclass of `AudioSegment` gets its own type back in the type hints, so `My.from_file(...)`, `My.silent(...)`, `my[100:200]` and methods like `my.fade_in(10)` are typed as `My`. They already gave a `My` when run. `set_channels` from mono to 3 or more channels now gives a `My` too, where it gave a plain `AudioSegment` like pydub.
- The effects called as functions, like `effects.normalize(my)`, and `split_on_silence`, `split_on_speech`, `make_chunks`, `stereo_to_ms` and `ms_to_stereo` are typed to give a `My` back for a `My` too. `stereo_to_ms`, `ms_to_stereo` and `eq` with `channel_mode` `"M+S"`, `"M"` or `"S"` now give a `My` when run, where they gave a plain `AudioSegment` like pydub.

## [0.1.0] - 2026-11-19

### Added

- `python -m pydub2 doctor` prints the pydub2 version, the formats that work without ffmpeg, which ffmpeg and ffprobe are used and where they come from, strict mode, whether `import pydub` gives pydub2 or the real pydub, and the command that fixes each missing piece. It exits with 1 when the basics do not work. `--json` prints the same as JSON.
- `python -m pydub2 doctor FILE...` says what each file is from its first bytes, whether it loads built in or through ffmpeg, and why it does not when it fails (no ffmpeg, damaged, empty, text, a playlist, longer than `max_duration`, not a regular file). It notices a truncated wav, flac, ogg and opus file, a truncated mp3 that has a Xing or Info header, and an mp3 with junk in front.
- `python -m pydub2 doctor --scan DIR` reads the Python files under DIR with `ast`, without running them, and lists what behaves differently in pydub2, with file and line. Files it cannot read or parse are listed, and a path that does not exist is an error. A file with a very long chain like `a.b.c...` is read on every platform, also where `ast.parse` gives up on it. An expression nested more than 1000 levels deep, like 1001 chained calls or additions, is listed as unreadable on every Python version, where it could crash the scan before.
- `CouldntDecodeError`, `CouldntEncodeError` and the `FileNotFoundError` for a missing ffmpeg have the attributes `format`, `reason` and `hint` for tools.
- `playback.play_async` returns a handle with `stop()`, `wait()` and `is_playing()`. A dropped handle lets the sound play to its end, sounds still playing are stopped when the interpreter exits. `playback.play` is unchanged.
- `pydub2.strict = True`, or `PYDUB2_STRICT=1` in the environment (also `true`, `yes`, `y`, `on` and `t`), makes loads, partial loads, `mediainfo` and exports use ffmpeg and ffprobe like pydub, so the samples and the exported bytes are the same as pydub 0.25.1 gives. It needs ffmpeg, and raises pydub's error with a note when it is missing. The limits for untrusted files (no URLs or playlists, `max_duration`, `max_bytes`, `max_file_size`, `ffmpeg_timeout`) stay on. A value of `PYDUB2_STRICT` that is neither a yes nor a no gives a warning at import and strict mode stays off. It is off by default.
- `pydub2.max_file_size` refuses a file larger than it with `CouldntDecodeError` before the file is read into memory. A path is checked from its size, a file object from its size left to read (a wav and `mediainfo` count from the start), a pipe, a socket or a file that grows stops one byte past the limit. It applies to `from_file`, `stream`, `AudioSegment(data=file)`, `mediainfo` and `mediainfo_json`. Without it a server that loads uploads from a file object held the whole upload in memory, whatever `max_bytes` said. It is off by default.
- `pip install "pydub2[ffmpeg]"` pulls an ffmpeg binary from the `imageio-ffmpeg` package. pydub2 uses it for m4a, aac, wma and video files when `AudioSegment.converter` is not set and no ffmpeg is on `PATH`. The `FileNotFoundError` for a missing ffmpeg now says what was looked for, and suggests this extra only when `AudioSegment.converter` is not set.

### Changed

Speed and memory numbers in this section are from Linux x86-64 (Intel Xeon, 4 cores, Python 3.13) with 10 minutes of 44.1 kHz 16 bit stereo, pydub2 0.0.1 from PyPI against this release. Times are the median of 5 runs. Memory is the peak above the size of the Python process before the audio was loaded, so the audio itself is part of it. Apple silicon and Windows will give other times.

- Loading flac, ogg vorbis and opus needs less memory: the peak is now close to the size of the decoded audio. The peak for flac went from 176 to 101 MiB, for ogg from 272 to 202 MiB and for opus from 290 to 222 MiB. This also holds with `pydub2.max_duration` set.
- Loading through ffmpeg needs a third less memory: the peak for a 202 MiB aiff file went from 610 to 412 MiB.
- `detect_speech` needs a fixed amount of extra memory, where it needed about 3 times the audio. On 40 minutes of stereo it went from 1.2 GB to 17 MB. The ranges are the same.
- Writing ogg, opus and mp3 needs a third of the memory it did. The peak was 3.1, 3.1 and 3.4 times the size of the audio and is now 1.2 times. The files are the same.
- Writing flac to a file needs 1.7 times the size of the audio where it needed 2.5. The encoded file is kept in blocks that go back to the system as they are written out. A path or a temporary file gets the blocks one at a time, a file object you pass still gets one write.
- `set_frame_rate` without `resample_quality` needs a third less memory (3.3 to 2.2 times the size of the audio) and is 4 times faster, 0.83 s down to 0.21 s.
- `overlay` is 3 times faster (0.19 s to 0.06 s). With `loop=True` it is 5 times faster (1.2 s to 0.23 s) and needs less than half the memory, 5.1 down to 2.1 times the size of the audio with `gain_during_overlay`. Overlaying at a `position` no longer copies the audio before and after it.
- `fade`, `fade_in` and `fade_out` do not copy the parts of the audio they leave alone. A fade of 2 seconds peaked at 3.0 times the size of the audio and now peaks at 2.0, and is twice as fast.
- `fade` with a duration over 100 ms makes its gain steps in one pass in C++, where python made a slice, a gain and a bytes object for each millisecond. A fade over 10 minutes went from 2.2 s to 0.2 s, 11 times faster, and from 3.9 to 2.1 times the size of the audio in peak memory. The bytes are the same. pydub needs 1.8 s.
- `append` with a crossfade is 2.7 times faster (0.33 s to 0.12 s). The parts are joined in memory, where they were written to a temporary file and read back. The audio is the same.
- `split_to_mono` and `from_mono_audiosegments` copy each sample once. `split_to_mono` is 4 times faster and went from 3.6 to 2.1 times the size of the audio in peak memory. `from_mono_audiosegments` needed 2.5 times the size of the result on top of its input and now needs 1.
- `set_sample_width(3)` is 10 times faster and building a segment from 24 bit data is 6 times faster, and both need less memory. `set_sample_width(3)` peaked at 6.6 times the size of the audio and now peaks at 3.1.
- `speedup` needs half the memory: its peak went from 3.6 to 1.9 times the size of the audio. The chunks it keeps are views of the audio and are copied once, into the result.
- `remove_dc_offset` of stereo audio is 18 times faster and needs half the memory (4.1 to 2.1 times the size of the audio).
- `apply_gain`, `invert_phase`, `normalize`, `reverse` and `max` are faster, and now take less time than pydub. `apply_gain` went from 0.40 s to 0.07 s, `normalize` from 0.51 s to 0.09 s, `reverse` from 0.24 s to 0.06 s and `max` from 0.077 s to 0.028 s. `compress_dynamic_range` is a quarter faster (1.9 s to 1.5 s). The sample loops were built for size, now they are built for speed.
- `rms` and `dBFS` are 6 times faster, `rms` went from 0.14 s to 0.021 s. The squares are added as integers while the sum is exact in a double, so the result is the same, and past that the sum is walked in order like audioop.
- `set_channels`, `set_sample_width`, `pan` and `apply_gain_stereo` are 3 to 4 times faster and now take less time than pydub. `set_channels(1)` went from 0.29 s to 0.10 s, `set_sample_width(4)` from 0.32 s to 0.11 s and `pan` from 2.3 s to 0.58 s.
- Writing opus from 44.1 kHz audio on arm64 is about 40 percent faster. 10 minutes now take about 6.2 s on an Apple M2 Pro. On x86-64 Linux the time is the same as before.
- A `pydub2.max_duration` that is negative, `nan` or not a number raises `ValueError` when a load starts, where it raised `CouldntDecodeError` or loaded raw input without a limit. One too large to matter, like `1e14`, is no limit.
- `normalize(seg, target_lufs=...)` stops the gain at full scale minus `headroom`, so a quiet file with high peaks ends below the target and does not clip.

### Fixed

- An ogg export reads back at the length pydub gives. The ogg pages are cut where ffmpeg cuts them, and libvorbis gets the audio 64 frames at a time as from ffmpeg. Both decide whether the end padding is kept. 1 second of 8 kHz mono came back as 8192 frames, where pydub gives 8000.
- `rms`, `dBFS`, `detect_silence`, `compress_dynamic_range` and `normalize` of 32 bit audio now match the audioop you have. The first call asks that audioop, so macOS arm64 and the Pythons that fuse the sum give pydub's numbers where they were off by 1 (`rms`) or 1e-8 dB (`dBFS`).
- A segment with a partial last frame, which `_spawn` can make, works like in pydub. `low_pass_filter`, `high_pass_filter`, `compress_dynamic_range` and `export` to wav and flac, also with a `codec` or `parameters`, leave the partial frame out where they raised `ValueError`. `detect_silence`, `detect_nonsilent` and `split_on_silence` give pydub's ranges and raise only when a window reaches that frame.
- 24 bit data with stray bytes after the last whole sample loads like pydub does.
- A wav export of 8 or 24 bit audio with an odd number of bytes is what the `wave` module of the running Python writes, so there is no pad byte before Python 3.15.
- A damaged flac file whose header says the maximum block size is 0 no longer makes the seek compute an infinite byte offset, which is undefined in C.
- A damaged ogg vorbis file whose last granule position is close to the 64 bit limits no longer overflows a signed integer when its length is worked out, which is undefined in C++.
- Starting an mp3 export no longer rewrites the quantizer tables that the mp3 exports running in other threads are reading. pydub2-mp3 patches LAME 3.100 at build time to fill them once.
- The Windows wheels no longer need the Visual C++ redistributable. `import pydub2` failed with "DLL load failed" on a machine without it.
- On Windows, Ctrl-C reaches ffmpeg again when you run from a console, and ffmpeg is stopped when a call is interrupted or times out.
- `export` no longer fails on Windows when a virus scanner still holds the temporary file ffmpeg wrote.
- `import pydub` with pydub2-compat no longer fails under `pythonw` when pydub2 cannot be imported.
- A converter path in another case, like `C:\ffmpeg\bin\FFMPEG.EXE`, is found on Windows.
- `AudioSegment.stream` lets go of the file when the generator ends or is closed, also before the first chunk, so it can be deleted on Windows. A close before the first chunk left the file open on Python 3.12.
- A tag too long for the Windows command line raises `CouldntEncodeError` and not a raw `OSError`.
- On x86 the mp3 encoder of pydub2-mp3 is built with the options of LAME's own configure, so 24 and 32 bit audio and some VBR settings give the same audio bytes as ffmpeg's libmp3lame. They were different whenever the low 16 bits of the samples were not zero.
- A segment built with `+`, `sum()` or `append(crossfade=0)` drops its list of parts once `raw_data` or `_data` is read, so it no longer holds its audio twice, and several threads or a signal handler can read it while it is joined. `_data` appears in `vars(seg)` after the first read, as in pydub. Subclasses that define `_data`, `__init__`, `_spawn`, `__new__`, `__setattr__` or `__getattr__` get the joined data as in pydub.
- An ogg vorbis file cut before its first audio page ends raises `CouldntDecodeError` like pydub, where a few frames were returned.
- A failed `export` leaves an existing file as it was. The file is opened once the audio is encoded, where pydub empties it first.
- `utils.mediainfo` and `mediainfo_json` without ffmpeg return `{}` for a damaged wav, flac, mp3, ogg or opus file like pydub, where they said ffmpeg was not found.
- `AudioSegment.stream` raises `FileNotFoundError` for a missing file and says "cant read this file" for a damaged one, where it said it only reads wav, flac, mp3, ogg and opus.
- A `pydub2.ffmpeg_timeout` that is not a number above 0 raises `ValueError` naming it, where it raised `TypeError` or said ffmpeg ran too long. A load that ffprobe gives broken JSON for says so, where it said "cant decode this file" with Python's text.
- On Linux and macOS `ffmpeg_timeout` and Ctrl-C stop the whole process group, so an ffmpeg behind a wrapper script (snap, conda, docker) is no longer left running.
- `CouldntEncodeError` and `CouldntDecodeError` from ffmpeg have pydub's text again, with the return code, the command for an export and all of ffmpeg's output. A decode error ends with the line `ffmpeg said: ...` as before.
- Writing ogg or opus with 3 to 8 channels puts the channels in the order vorbis and opus use, as ffmpeg does. Before, the center and right channels of 5.1 came back swapped and the low frequency channel in the wrong place.
- Bitrates that ffmpeg cannot read, like `""`, `"k"`, `"-64k"`, `"1e30k"` or `"1e400k"`, raise `CouldntEncodeError` on export of ogg, opus, mp3 and flac, as with pydub. Before, ogg raised `ValueError`, `IndexError` or `TypeError`, and the others took them. An opus bitrate under 500 or over 256000 per channel raises it too. A `bitrate` with spaces around it, like `" 64k "`, works for ogg and opus. `"64m"` is 0.064 bits, as in ffmpeg, and `0x40k`, `64Ki` and `64kB` are read like ffmpeg reads them. A `bitrate` with a null byte raises `ValueError` on export of flac, as with pydub.
- `export` with a `bitrate`, `codec` or `parameters` that is not text raises `TypeError` like pydub, where a `bitrate` like `[1]` raised `CouldntEncodeError`. `utils.mediainfo` of something that is not a path or file raises `TypeError`, where it raised `AttributeError`.
- `AudioSegment.stream` takes a `start_second` or `duration` under 0.0001 (written `1e-05` by Python) and cuts it like a longer one, where it raised `ValueError`. One of 1e12 or more raises `ValueError` like a negative or `nan` one, where a huge `start_second` gave no audio and a huge `duration` gave the whole file.
- A `start_second` or `duration` that is a `Fraction`, a `bool` or under 0.0001 works when `from_file` hands the file to ffmpeg (a-law wav, a `codec`, a negative start), and a `Fraction` or `bool` works in `AudioSegment.stream` of flac, mp3, ogg and opus. ffmpeg was given text like `1/2` or `1e-05` and refused it.
- `AudioSegment.from_file` with a `start_second` or `duration` that is negative, `nan`, infinite or too large for ffmpeg does what pydub does: a short wav with `start_second=-1` is loaded through ffmpeg, and the others raise `CouldntDecodeError`, where they raised `TooManyMissingFrames`, `ValueError`, `OverflowError` or `TypeError` or gave a wrong cut. A `start_second` that is a string like `"1.5"`, or a `Decimal` for a wav, loads like pydub does, where it raised `TypeError`.
- Part of a wav loaded with `start_second` and `duration` ends at `(start_second + duration) * 1000` ms as in pydub, where it ended at `start_second * 1000 + duration * 1000` and could be a frame off.
- `export` to flac of a rate over 65535 that is not a multiple of 10, like 67685 Hz, writes the file as ffmpeg does, where it raised `CouldntEncodeError`.
- `export` to mp3 of a segment with a sample width other than 1 to 4 raises `ValueError` with pydub2-mp3 too, as pydub raises, where it wrote a file.
- `detect_silence`, `detect_nonsilent` and `split_on_silence` with a `seek_step` of 2**31 or more give the ranges pydub gives, where they raised `TypeError`.
- A float wav (or another float source) read as 16 bit rounds a sample that falls exactly between two values to the even one, as ffmpeg does, where it rounded up and was 1 off in about 1 sample in 256.
- `AudioSegment.from_file_using_temporary_files` gives 16 bit audio for ogg, opus, flac of more than 16 bit, float and a-law wav and the other formats that go through ffmpeg, as pydub does, where it gave 32 bit and a float64 wav raised `ValueError`. Float is rounded as ffmpeg does, and a value exactly halfway between two steps can be one step off. A wav that pydub reads itself (named `.wav` or given `format="wav"`) and raw data keep their width. It hands a wav given as a `pathlib.Path` or a file object to ffmpeg and gives 16 bit, as in pydub, and knows a wav by its name for a `str` or `bytes` path only.
- An ffmpeg that exits with 0 and writes no file gives an empty export, as with pydub, and not `FileNotFoundError`.
- `export` of an empty segment to mp3 or opus, of mp3 from a rate as low as 10 Hz, and of opus below 100 Hz give what pydub gives, where they raised `RuntimeError` or `CouldntEncodeError`. Opus below 100 Hz goes through ffmpeg.
- `AudioSegment.from_file` and `AudioSegment.stream` read a named pipe (fifo) once and decode the bytes, where they opened it a second time and waited for ever for a second writer or said they could not read the file.
- `export` with a `cover` that is not an mp3 picture raises the `AttributeError` of pydub with its text. A `cover` that is not a string raises what pydub raises on every format, like `AttributeError` for an int and `TypeError` for bytes. Before, flac, ogg and the other formats gave the text about mp3 for both.
- A missing attribute on an `AudioSegment` says `'AudioSegment' object has no attribute 'x'` like pydub, where it said only `x`. An `AttributeError` inside a property of a subclass keeps its own message.
- `overlay` with a `times` that is not a number works when the overlaid audio is as long as the rest, and raises `TypeError` when it has to loop, as pydub does. It raised `TypeError` every time.
- `detect_silence` with a `silence_thresh` that is not a number raises `ValueError` for a string like `"x"`, as pydub does, and not `TypeError`.
- `detect_silence`, `detect_nonsilent`, `split_on_silence`, `strip_silence`, `speedup`, `compress_dynamic_range`, `low_pass_filter` and `high_pass_filter` call what a subclass of `AudioSegment` overrides (`rms`, `max_possible_amplitude`, `_spawn`, `get_array_of_samples`, `append` and the others pydub calls there), where they went round it.
- `set_frame_rate` and `set_sample_width` with an int that does not fit in a C int raise `OverflowError` like pydub, where they raised `TypeError` and `ValueError`.
- `scipy_effects.eq` with a `gain_dB` of `nan` raises `ValueError`. It returned `None`, or raised `AttributeError` in the mid-side modes.
- `AudioSegment.from_file(..., format="wav")` reads an integer pcm wav that the decoder refuses, like one with an odd sized chunk without its pad byte, where it raised `CouldntDecodeError`.
- A file that ffmpeg turns into a wav with a rate the decoder refuses, like 1.3 MHz, loads like in pydub, where `from_file` raised `RuntimeError`.
- mp3 from `lame -p` (with crc) and mp3 with a VBRI frame decode to the same length as with ffmpeg. The Info or VBRI frame was decoded as a frame of silence and the encoder delay was not skipped.
- mp3 with frames missing or cut short in the middle, or a frame too short for its own data, decodes the frames after it like ffmpeg. They were off by up to the full scale for a frame.
- mp3 with more frames than its Info tag counts, from a doubled frame or a damaged header, has the length ffmpeg gives. ffmpeg drops the encoder padding where the tag says the audio ends, also in the middle of the file.
- mp3 frames with a mode extension outside joint stereo (mono, plain stereo) decode like ffmpeg, which applies intensity stereo only in joint stereo and lowers the gain for the mid side bit in any mode.
- Garbage in damaged mp3 frames decodes like ffmpeg: a granule whose bit reservoir is missing is silent, values that overflow ffmpeg's fixed point unscale are 0, the last values of a granule are not read past 572, and on x86 a sample far past full scale comes out as -32768. Such frames were off by up to the full scale.
- Loading raw audio from a file object whose `read` gives `None`, with `max_duration`, `max_bytes` or `max_file_size` set, keeps the `None` like pydub does, where it gave an empty segment.
- `duration=float("inf")` fails for files loaded through ffmpeg when `max_duration` is set, like it does without a limit and in pydub. It loaded the file before.
- A `frame_rate` of 2**31 or more in `loudness`, `normalize(target_lufs=...)`, `detect_speech` and `split_on_speech` raises `RuntimeError` with the rate in the message, where it raised a `TypeError` about the arguments of the core.
- A wav export at a `frame_rate` of 2**31 or more writes the same file as pydub when the header can hold it (8 bit mono up to 2**32 - 1), and raises `CouldntEncodeError` when it cannot, where pydub gives `struct.error` and pydub2 a `TypeError`. A flac, ogg or opus export at such a rate, or a wav with a `codec` or `parameters`, raises `CouldntEncodeError` too.
- An mp3 export at a `frame_rate` more than 256 times 48000 goes through ffmpeg and gives pydub's file, where it raised `RuntimeError: rates too far apart`.
- `AudioSegment.converter = None`, which `which("ffmpeg")` gives when no ffmpeg is on `PATH`, means the usual lookup, so the ffmpeg extra is used and a missing ffmpeg raises `FileNotFoundError` with the usual text. Every ffmpeg call raised `TypeError` before.
- `export` with `codec="libvorbis"` for ogg, `"libopus"` for opus, `"libmp3lame"` for mp3 or `"flac"` for flac uses the built in encoder and works without ffmpeg, as it does without `codec`. Without ffmpeg, another codec or a `cover` gives a `FileNotFoundError` that names the codec or the cover.
- Without ffmpeg, a wav, ogg or mp3 file that only ffmpeg reads (a-law, mu-law and ADPCM wav, chained ogg, ogg flac, an m4a named .mp3) says that it needs ffmpeg and how to get it, as `python -m pydub2 doctor` does, and is also a `FileNotFoundError` like in pydub. A path, a file object and `BytesIO` now give the same error, and a damaged file object of these formats no longer says that ffmpeg is missing.
- `set_frame_rate` with a float rate like `22050.0` raises `TypeError: 'float' object cannot be interpreted as an integer` like pydub, where the message showed the arguments of the core. An mp3 export with pydub2-mp3 takes a float rate and numpy ints for the rate, channels and sample width, where it raised `ctypes.ArgumentError`.
- An ogg export with a bitrate libvorbis has no setting for, like `64` or `"192"` (bits per second, as ffmpeg reads them), says so and suggests `64k` when that works, where it said only `cant encode this`. When no bitrate works for the rate and channels, like at 192 kHz, it still says `cant encode this`. pydub fails there too.

### Security

- On Windows, pydub2 no longer starts an `ffmpeg`, `ffprobe` or `ffplay` from the current folder when none is found on `PATH`. It says ffmpeg is not found.
- A float wav whose block align is smaller than its channels and sample size say no longer makes the decoder count a frame per block align and set aside up to 1024 times the decoded size, 1 GB for a 1 MB file with 256 channels.
- Writing opus from audio at a rate over 768 kHz raises `CouldntEncodeError`. The rate comes from the file header, an ogg vorbis file can say 1 GHz, and libopusenc took minutes per channel to resample from that.
- `pydub2.max_bytes` limits the size of the decoded audio, off by default. `max_duration` alone does not bound memory, a 301 kB flac that says 8 channels at 192 kHz asked for 22 GB under a limit of an hour. `max_duration` now also holds for raw and pcm input. Both limits are checked from the header before anything is read where it gives the length, hold in strict mode and in `stream`, take `inf`, and are read once at the start of a load. A file object is still read into memory whole before it is decoded, except for raw and pcm input.

## [0.0.1] - 2026-11-16

The first release.

### Reading and writing

- wav, flac, ogg vorbis, opus and mp3 are read without ffmpeg. wav, flac, ogg vorbis and opus are written without ffmpeg.
- mp3 can be written without ffmpeg when the small `pydub2-mp3` package is installed (`pip install "pydub2[mp3]"`). It carries the LAME encoder.
- Tags of flac, ogg and opus files can be written with `tags=` without ffmpeg. `mediainfo` reads the tags of wav, flac, ogg, opus and mp3 files without ffprobe.
- `mediainfo` and `mediainfo_json` work without ffprobe for wav, flac, ogg, opus and mp3.
- `from_file` decodes a path straight from disk. Wav files over 4 GB load.
- Loading part of a file with `start_second` or `duration` seeks in wav, flac, mp3 and opus files instead of running ffmpeg.
- Exporting wav or flac at the current rate and channel count with `codec` pcm_s16le, pcm_s24le or pcm_s32le is done without ffmpeg.
- `export` takes the format from the file extension when `format` is left out. `m4a` and `aac` work as formats, `bitrate` can be an int, and `cover` can be a `pathlib.Path`.
- Everything else, such as m4a and aac, wma, aiff and video files, still goes through ffmpeg when it is installed.

### New functions

- `AudioSegment.stream(file, chunk_ms=10000, start_second=None, duration=None)` reads a long wav, flac, mp3, ogg or opus file in pieces and holds only the current piece in memory.
- `AudioSegment.from_numpy(array, frame_rate)` and `to_numpy()` move audio to and from numpy. Arrays are int8, int16 or int32, or floats between -1 and 1.
- `seg.loudness()` gives integrated loudness in LUFS (EBU R128), and `effects.normalize(seg, target_lufs=-16)` normalizes to a target.
- `silence.detect_speech` and `silence.split_on_speech` find speech with the Silero VAD model, which is built into the extension. They need no onnxruntime and no torch.
- `set_frame_rate(rate, resample_quality="high")` resamples with libsamplerate.
- `split_on_silence` and `split_on_speech` can return the `(start, end)` range of each chunk with `return_ranges=True`.
- `from_mono_audiosegments(..., fill_up=True)` pads shorter segments with silence.

### Compatibility with pydub

- The Python API is pydub 0.25.1's. `raw_data`, `dBFS`, slicing, `len` and `get_array_of_samples()` give the same numbers. Samples are kept as integer pcm, like in pydub.
- A copy of pydub's own test suite runs against pydub2.
- Python 3.13 and newer work without `audioop`. pydub2 does not need it.
- The optional `pydub2-compat` package makes `import pydub` load pydub2, even when pydub is installed. `PYDUB2_COMPAT=0` turns it off.
- ffmpeg, ffprobe and ffplay are looked up on `PATH`, never in the current directory. ffprobe and ffplay are also found next to `AudioSegment.converter`. `AudioSegment.converter` still works.
- No warning at import when ffmpeg is missing.
- `parameters` given to `export` are placed before the output file, so they take effect.
- mp3, ogg and opus samples can differ slightly from what ffmpeg gives, because other decoders are used. The lengths are the same. All differences are listed in [docs/differences.md](docs/differences.md).
- Fixes for things that fail or hang in pydub: `stereo_to_ms` and `ms_to_stereo`, `overlay(empty, loop=True)`, `append` with a crossfade under 1 ms, `low_pass_filter` and `high_pass_filter` on empty audio, `mediainfo` of a file object, file names that start with `-`, and `format="wma"`.
- Files pydub reads wrongly are read properly: wav with a-law, mu-law or float samples in WAVE_FORMAT_EXTENSIBLE, flac with 24 bit at 192 kHz and 6 or 8 channels, and wav with 12 bit samples.
- `speedup`, `+=`, `sum()`, `compress_dynamic_range`, `low_pass_filter` and `high_pass_filter` are faster on long audio, with the same output.
- Where pydub raises `audioop.error` or `wave.Error`, pydub2 raises `ValueError`.

### Safety for untrusted files

- `pydub2.max_duration` limits the length of what is decoded and `pydub2.ffmpeg_timeout` limits every ffmpeg and ffprobe call. Both are off by default. The length limit is checked while reading, so a header that lies about the length does not get around it.
- File names go to ffmpeg with a `file:` prefix and a protocol whitelist, so a name like `concat:a.wav` is a file name. ffmpeg and ffprobe are also given a list of the demuxers they may use, without hls, dash, concat and the other ones that open further files or network addresses.
- A URL given as a file name is not fetched.
- The C++ core holds no global mutable state, so several threads can decode at the same time.
- opusfile 0.12 is patched at build time for CVE-2022-47021.
- [SECURITY.md](SECURITY.md) says how to report a problem. The README has advice for services that decode uploads.

### Packaging

- One wheel of about 3 MB per platform and Python version, built from C++17 with nanobind. The codec libraries are built in and listed in [THIRD_PARTY.md](THIRD_PARTY.md).
- Wheels are built for Python 3.9 to 3.14 (Windows arm64 from 3.11) and the free threaded 3.14 build, on 64 bit Linux, macOS and Windows.
- pydub2 is MIT. LAME is LGPL, so it is in the separate `pydub2-mp3` package and loaded at runtime. See [docs/licensing.md](docs/licensing.md).
- numpy is not required to install pydub2. You only need it for `to_numpy` and `from_numpy`.
