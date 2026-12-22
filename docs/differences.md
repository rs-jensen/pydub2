# Differences from pydub 0.25.1

This page lists where pydub2 does something other than pydub 0.25.1. The short version is in the README.

With `pydub2.strict = True` or `PYDUB2_STRICT=1` the sections "Reading files", "Damaged files", "Stream info and tags without ffprobe", "Writing files" and the `parameters` and ffmpeg-missing lines below do not apply: those calls use ffmpeg and ffprobe like pydub. What stays is listed in [migrating.md](migrating.md#strict-mode).

Sections: [Reading files](#reading-files), [how the samples differ](#how-the-samples-differ), [damaged files](#damaged-files), [stream info and tags](#stream-info-and-tags-without-ffprobe), [writing files](#writing-files), [errors](#errors), [ffmpeg](#ffmpeg), [bugs not copied](#things-pydub-gets-wrong-that-pydub2-does-not-copy), [quirks kept](#pydub-quirks-kept-on-purpose), [new functions and speed](#new-functions-and-speed).

## Reading files

- wav, flac, ogg and opus are read without ffmpeg, and so is mp3. With a missing converter `from_mp3` works instead of raising `OSError`.
- A file path is decoded straight from disk, so loading takes about the size of the decoded audio in memory.
- A URL passed as the file name (`from_file("http://...")`) is not fetched. pydub hands it to ffmpeg, pydub2 looks for a file with that name.
- A wrong `format` is ignored for wav, flac, mp3, ogg, opus and aiff data and for opus in webm, which is read as what it is. pydub raises `CouldntDecodeError`, because ffmpeg is told the wrong format.
- Loading part of a wav, flac, mp3 or opus file with `start_second` or `duration` seeks in the file instead of running ffmpeg. You get the same frames as pydub (ffmpeg's `-ss` and `-t` rounding, then pydub's slicing), with the same small sample differences as a full load of that format.
- Part of an ogg vorbis file goes through ffmpeg when it is there. ffmpeg cuts by packet times that drift from the sample count near the start of some files. Without ffmpeg the file is cut at the exact sample, which can be a few hundred samples from pydub. `stream` always cuts at the exact sample.
- `AudioSegment` accepts `bytearray`, `memoryview`, numpy arrays and other buffers as data, and `raw_data` is always `bytes`. One with items wider than a byte, or with more than one dimension, is read as the bytes it holds. pydub keeps the object and counts its items, so a segment made from an int16 array is half as long there.
- `format="opus"` loads an opus file. pydub raises `CouldntDecodeError`, because ffmpeg has no opus demuxer and only reads it as `ogg`. With `strict` it raises like pydub.

### m4a, mp4, aac and caf without ffmpeg

Without ffmpeg, macOS and Windows read m4a, m4b, mp4 and aac files with the decoder of the system, in mono and stereo. macOS reads caf with AAC or ALAC too.

- Read: plain AAC (AAC-LC, what nearly every m4a holds), and ALAC on macOS. An aac file can have an id3 tag in front.
- With ffmpeg installed, `from_file` uses ffmpeg as before, because Apple's decoder can be 1 off in a few samples from one load to the next. `stream` uses the decoder of the system either way.
- Needs ffmpeg: HE-AAC (AAC+, common in web radio), because the decoders of both systems leave out treble or stereo in some of these files without an error. More than two channels, an mp4 with several edits, one with several sound tracks unless only the first is on, an m4a or caf cut off in its last packets, an m4a whose iTunes padding tag (iTunSMPB) does not fit its length, as after joining files, an m4a in more than 32768 fragments or with more than 1024 boxes in one box, two recordings in fragments joined into one m4a, aac files of different rates or channels joined to one, and a file given as another format (`format="aac"` for an m4a).
- Also needs ffmpeg on Windows: ALAC, aac files of 24000 Hz or less, an m4a at those rates unless its header says it is not HE-AAC (ffmpeg writes that, Apple does not), and an m4a whose times do not fit its edit list. The N editions and Server Core have no decoder, everything goes to ffmpeg there.
- Samples and length: ALAC gives exactly the samples that were encoded (ffmpeg 8 shifts them). AAC is within 1 for most files. Where the encoder filled quiet bands with noise, as ffmpeg's does for noisy sound, each decoder makes its own noise, and the difference can be large. An m4a has the length its edit list gives, ffmpeg before 8 adds the padding of the last packet (up to 1024 samples). In a caf with AAC every ffmpeg keeps that padding at the end, and macOS drops it.
- In a video whose sound starts later than the picture, `start_second` counts from the start of the sound, as in `from_file(file)[start:]`. ffmpeg counts from the start of the picture.
- On macOS, a forked process needs ffmpeg for these, as Apple's decoder can crash after a fork. That goes for `multiprocessing` with `fork`. Its default there, `spawn`, is fine. Import pydub2 before the fork, else it cannot tell.
- `mediainfo` of aac and caf files still asks ffprobe.

### Unusual wav files

- Wav files over 4 GB load (RF64, or a data size of 0xFFFFFFFF from a pipe). pydub refuses them.
- RF64 and a wav behind an ID3 tag load without ffmpeg.
- Like pydub, a path ending in `.wav` with a pcm header is read as pcm, also when it holds AC-3 or DTS. The same file as a file object or under another name goes to ffmpeg. `stream` loads it whole through ffmpeg. Only the first 8 KB of the data are looked at, in 16 bit: audio that starts later, like a DTS CD track with silence in front, is read as pcm, and so are MP3 or AAC in a pcm wav and the G.729 of act recorders, all of which ffmpeg finds.
- `AudioSegment(data=...)` reads a wav with an odd sized chunk and its pad byte before the data. pydub raises `CouldntDecodeError` there.
- A wav with a sample rate or a channel count of 0 raises `CouldntDecodeError`. pydub reads such a wav path whole into a segment that `len` cannot measure, and otherwise raises, not always `CouldntDecodeError`.
- ffmpeg cannot read some wav from a pipe that has no whole frame and an odd chunk without its pad byte or a chunk after the data, so pydub raises `CouldntDecodeError` for them. pydub2 reads them.
- `stream` leaves out a partial last frame of a wav, where `from_file` keeps the stray bytes like pydub.
- `stream` raises `CouldntDecodeError` for a wav with an odd chunk that has no pad byte after it. `from_file` reads such a file like pydub does.

### Other rare cases

- Sample widths other than 8, 16, 24 and 32 bit that ffprobe reports for a file are read as 16 bit, and as 32 bit when the samples are 32 bit integers, like 24 bit flac in mka. pydub fails on those, or for a 64 bit wav gives a segment of 8 byte samples, where `len` and slicing work and `rms`, gain and `export` to wav raise.
- `from_file_using_temporary_files` of a wav path with a `start_second` or `duration` that pydub cannot slice, like `nan`, raises `ValueError` in pydub (it seeks a file it already closed). pydub2 goes on to ffmpeg like `from_file` does, and ffmpeg refuses it with `CouldntDecodeError`.

### How the samples differ

- mp3 decodes to the same length as ffmpeg. A few samples in 1000 are off by 1 LSB (up to 1.5 in 100 against an x86 ffmpeg), because minimp3 does its float synthesis a little differently from ffmpeg's mp3float.
- ogg vorbis has the same length as ffmpeg. ffmpeg 4 keeps the padding at the end of many files, so with it pydub gives up to about 1000 samples more there. Samples differ by under 1024 at 32 bit scale, from float rounding in a different decoder.
- opus goes through libopus, where ffmpeg uses its own opus decoder. The length is the same, but samples can differ a lot: with six short sounds at 6, 12 and 24 kbps the largest difference was three quarters of full scale. Neither decoder came out closer to the original. The samples are the same as ffmpeg's with `-c:a libopus`, except near peaks at full scale, which that decoder clips softly and pydub2 cuts off.
- mp3 from iTunes, which has no LAME tag, is cut as its `iTunSMPB` comment says, like ffmpeg 9.1 does. ffmpeg 8 and older keep the padding, so pydub gives a few thousand samples more there, mostly at the end, and starts about 12 ms earlier.
- A float sample exactly halfway between two 16 bit values goes to the even one there, as in ffmpeg on x86. ffmpeg on arm64 rounds it up, so on Apple silicon pydub is 1 higher in half of those, about 1 sample in 1000 of loud 32 bit float.
- `from_file_using_temporary_files` of a 32 bit float wav rounds the samples to 32 bit and then to 16 bit. A quiet sample (under 128 at 16 bit scale) very close to halfway between two values can be 1 off from ffmpeg, which rounds once. Quiet noise has a few such samples in a million.
- `from_file_using_temporary_files` of a float wav with a sample of 65536 times full scale or more, inf or nan, which only a damaged file has: ffmpeg wraps it around in an int or makes it -32768 or 0, and pydub2 clips it to full scale. nan, and a 32 bit float of 2**32 times full scale or more, give -32768.
- `rms` of 32 bit audio is summed in a double, and on arm64 some audioop builds fuse the multiply and add of that sum, which moves a few `rms` values by 1 and `dBFS` by about 1e-8 dB. `detect_silence`, `compress_dynamic_range`, `normalize` and `dBFS` use the same sum.
  - pydub2 does what your audioop does (the standard library module, or `audioop-lts`). It asks it once for the `rms` of a fixed buffer and follows the answer. That is also right for uv managed Pythons on Linux aarch64, which fuse.
  - Without an audioop to ask, the normal case on Python 3.13 and up, pydub2 goes by the platform: fused on macOS arm64 and on Linux aarch64 from Python 3.13, not on x86_64. Windows arm64 was not measured and counts as not fused.
- opus in webm and matroska is read without ffmpeg, with libopus like an opus file.
  - The length is ffmpeg's: the pre-skip from the OpusHead (ffmpeg ignores `CodecDelay`), and `DiscardPadding` cuts the end of a block or, below 0, its start. Like ffmpeg, a `DiscardPadding` longer than the block is ignored, and so is one on the first block, as in ffmpeg 9. ffmpeg before 9.0 then also loses the pre-skip, so it gives the pre-skip (often 312 samples) more at the start of such a file.
  - Block timestamps are not used, so a gap in the recording is not filled, as in pydub.
  - webm with vorbis, with laced blocks or with more than one audio track goes to ffmpeg, and so does `start_second` or `duration` on webm when ffmpeg is installed, because ffmpeg cuts by the block times in whole ms. Without ffmpeg, and in `stream`, the cut is at the exact sample.
  - A broken element with another Cluster after it (bytes missing or overwritten) makes the built in reader give up, so `from_file` uses ffmpeg, which goes on from the next Cluster. Damage in the last Cluster, or junk after it, still gives the audio up to there.
- Chained opus (several opus streams one after the other) decodes without ffmpeg. libopus starts each link fresh where ffmpeg's decoder carries its state across, so a few samples after each join can differ.
  - A chain whose links have another channel count needs ffmpeg.
  - With ffmpeg installed, `from_file` still sends a chained file to ffmpeg. `stream` does not.
- A flac where the sample rate or the channel count changes on the way goes to ffmpeg, which converts to the first one. Without ffmpeg it raises `CouldntDecodeError`, or for some such files gives the audio up to the change. One where the bit depth changes goes there too, and ffmpeg 6.1 gives the audio up to the change.
- aiff and aiff-c with pcm (`NONE`, `twos`, `sowt`) or float (`fl32`, `fl64`) samples load without ffmpeg and give the same samples as ffmpeg, also the odd ones: more than 8 bits are cut or padded the way pydub does, `sowt` is always 16 bit, and the frame count in the COMM chunk is not trusted.
  - The chunks are walked like ffmpeg walks them, so a file with a wrong FORM size, a cut sound chunk or a missing COMM chunk loads or fails the same way, with the exceptions below. In about 3 of 1000 files with a few bytes flipped at random, the FORM size and a cut at the end make ffmpeg stop where pydub2 goes on, or the other way round.
  - Every aiff-c type but those goes to ffmpeg, also `raw `, `in24` and `in32`, which are not compressed.
- Malformed aiff where this gives audio and pydub something else: a COMM chunk of odd size with no pad byte (19, or 27 for aiff-c) gives the frames here and none in pydub, an odd sound chunk with no pad byte followed by COMM loads here and fails in pydub, and a `CHAN` chunk that describes one channel of a stereo file gives 2 channels here and 1 in pydub. More than a million chunks in front of COMM are refused here, ffmpeg reads them. A `fl32` sample of about 2**32 times full scale or more, or a positive nan, gives the lowest value here and the highest in pydub, in files with more than one sample.
- An empty 24 bit aiff (no frames) loads here and fails in pydub with an `IndexError`, like an empty 24 bit wav. A double with a sample of exactly +1.0 or more is clipped to full scale like in a wav, an x86 ffmpeg 6.1 wraps it to the lowest value.

### Damaged files

- Damaged files can have another length than with ffmpeg, a few ms of difference where the damage is, up to a frame for flac (see below).
- mp3 keeps and drops frames around junk like ffmpeg does. It mixes a stream that switches between mono and stereo like ffmpeg, and it decodes a last frame cut short up to the cut.
- mp3 with junk in front of the first frame or the id3 tag (zeros, a stray byte, a tag with a wrong size, a second tag) is decoded without ffmpeg. It finds its first frame like ffmpeg does: two headers in a row within 64k. A file that starts with junk also needs four frames in a row that start within the first 1 MiB.
- mp3 inside mpeg ts, mpeg ps, mp4, matroska, avi, flv, zip, tar and the like goes to ffmpeg. So does a junk start whose frames are cut up more than twice.
- Past 64k of junk, or with a long run of repeated sync words in it, the result can differ by a frame or a few samples.
- Still decoded differently: mp3PRO and a last frame cut inside its first 36 bytes. Frames that decode junk (damaged side info, damaged main data, or a bit reservoir from the wrong frame) follow ffmpeg's rules, but not its fixed point and float arithmetic. Of 1632 damaged test files (junk of 1 byte to 64 kB, fake sync words, cut, doubled and missing frames, each header bit flipped, random main data) 39 differ by more than 1: 34 by 2 to 9 in at most 9 samples, the worst by 296 in one sample of a frame far past full scale. A seek into such a damaged stream can differ from the full read for a frame or two after the seek point.
- An mp3 whose sample rate, MPEG version or layer changes inside the file (two files joined, or a frame header damaged into another rate) goes to ffmpeg, which resamples to the rate of the first frame. Without ffmpeg it raises `CouldntDecodeError`. A change between mono and stereo is decoded here, see above.
- mp3 in free format goes to ffmpeg. ffmpeg cannot read free format either, so such a file raises `CouldntDecodeError` with or without ffmpeg, like pydub. An mp3 with a single audio frame raises like pydub too.
- In an mp3 with junk inside or several files joined, `start_second` and `duration` count the samples of the full load, so you get `from_file(file)[start:]`. ffmpeg also counts the frames it drops, and pydub can land a frame (26 ms) early for every such place.
- Two flac files joined into one load whole, like in pydub. A `start_second` inside the first can land at the same time of the second instead, because its frame numbers start over.
- A flac frame with a bad crc is kept as silence of the same length. ffmpeg keeps its damaged samples, which can be loud noise. The length is the same and that one frame differs. ffmpeg 6 drops that frame and the two after it instead.
- A flac frame with a damaged or missing header is kept as silence too. ffmpeg drops it, so the file is one frame (4096 samples in most files, 93 ms) longer than with ffmpeg.
- A flac frame that dr_flac cannot decode is dropped like ffmpeg does, and decoding goes on after it. The first frame, the last frame and more than 8 damaged frames in a row are dropped, where ffmpeg may keep them. The frame after a damaged one can be silent too in a full read, where a seek behind the damage finds it.
- Damaged ogg vorbis keeps the audio of a page with a bad checksum, where ffmpeg drops the page (about a second).
- opus with a bad page, and ogg vorbis with a broken page header before the end (bytes missing or overwritten), make the built in decoder give up, so `from_file` uses ffmpeg. Junk after the last page, like an id3v1 tag, is no damage.
- A file that the built in readers cannot decode (damaged, or chained vorbis) goes to ffmpeg. Without ffmpeg, see [Errors](#errors).

## Stream info and tags without ffprobe

- `utils.mediainfo` and `mediainfo_json` work without ffprobe for wav, flac, ogg, opus, mp3, aiff and opus in webm (without its tags). They return a subset of what ffprobe gives (15 of about 37 keys).
- The stream keys are `index`, `codec_name`, `codec_type`, `codec_tag_string`, `codec_tag`, `sample_fmt`, `sample_rate`, `channels`, `bits_per_sample`, `bits_per_raw_sample` and `duration`. The format keys are `nb_streams`, `format_name` and `size`, and `TAG` when there are tags.
- Not there: `bit_rate`, `channel_layout`, `start_time`, `duration_ts`, `time_base`, `nb_frames`, `initial_padding`, `probe_score`, `codec_long_name`, `profile`, `disposition` and the rest.
- All values are strings in `mediainfo`. `duration` is the decoded length. ffprobe's can be a bit longer for mp3 and opus.
- With ffprobe installed you get all of its keys.
- Other files (wma and so on) use `ffmpeg -i`, the one from `AudioSegment.converter`. They only get `index`, `codec_type`, `codec_name`, `sample_fmt`, `bits_per_sample` and `bits_per_raw_sample`. There are no tags, and no `channels`, `sample_rate`, `duration` or `size`.
- For those files the two sample size keys come from the sample format ffmpeg prints. A compressed file gets 32 where ffprobe says 0 and N/A.

### m4a, m4b and mp4

- m4a, m4b and mp4 give the tags ffprobe 9.1 gives, in its order, those of the file and of every track. Where a value differs:
  - One with several lines comes whole (with ffprobe `mediainfo` keeps the first line).
  - The Mac Roman characters ffmpeg writes as broken text come out right.
  - What only video and old QuickTime files have is left out: `timecode`, `vendor_id`, the encoder of a video track, the place in a 3gpp file and languages other than English from before the iso codes. A damaged file that ffprobe refuses can still give tags.
- Their stream keys are those of the first audio track, where `mediainfo` with ffprobe mixes all streams, so a cover picture wins.
  - There are `bit_rate`, `profile` and `channel_layout` too, and `format_name`, `size`, `duration` and `bit_rate` of the file, but no `nb_streams`.
  - A key that can't be told for sure is left out: rate and channels of AAC at 24 kHz or less that does not say whether it is HE-AAC, the length of a fragmented file, the codec of anything but AAC, ALAC and mp3 (`ffmpeg -i` is asked then when it is there). HE-AAC at 88.2 or 96 kHz shows as the LC at half the rate inside it. A file without an audio track needs ffmpeg for `mediainfo`, not for `read_tags`.

### Tags

- Without ffprobe, `mediainfo` returns the tags of wav (LIST INFO and `id3 ` or `ID3 ` chunks), flac, ogg, opus, mp3 and aiff (NAME, AUTH, (c), ANNO and `ID3 ` chunks) files, like ffprobe does.
  - flac, wav, mp3 and aiff tags are at format level, ogg and opus tags at stream level. Doubled keys are joined with `;` in flac, ogg and opus. In wav and aiff the last text chunk wins, and an id3 tag in a chunk only fills keys that are not set yet, except for the renamed ones like TIT2 (title), which replace what is there.
- For mp3 that means ID3v2.2, 2.3 and 2.4 at the start (stacked tags, compressed and unsynchronised frames; encrypted frames are skipped). ID3v1 is read only when the v2 tags gave nothing. The encoder name from the Xing or Info frame is a stream tag.
- The tag reader leaves out `METADATA_BLOCK_PICTURE`, because ffprobe shows it as a video stream. It keeps up to 16 MiB of tag text and 65536 tags, and skips a single value that does not fit.
- ID3 chapters, cover pictures and GEOB frames are left out (`read_chapters` and `read_cover` give the first two). A file the built in decoder cannot open gets no tags.
- An id3 comment is named by its description, or `comment` without one, like ffprobe before 9.1. ffprobe 9.1 names it `comment-<description>-<language>`.
- A TXXX key that only differs in case from another key is dropped, like ffmpeg 7 does. ffmpeg 8 keeps both.
- A UTF-16 comment with an empty description and no byte order mark is kept, like ffmpeg 8.1 does. ffmpeg 7 and 8.0 drop it.
- Invalid utf-8 is replaced per byte in a slightly different way. `CHAPTER001` style keys and cover pictures are shown as tags, where ffprobe makes chapters and streams of them.
- An id3 tag inside a wav or aiff chunk shares the 16 MiB of tag text and the 4096 frames with all the other id3 tags of the file. That holds for mp3 too:
  - The text counts after decoding and escaping, and a frame whose text does not fit is skipped, where ffprobe shows it whole.
  - A wav tag that runs past its chunk is read on into what follows, like ffmpeg does. An aiff tag longer than its chunk makes ffmpeg refuse the file, here the audio loads and that chunk gives no tags. aiff `PRIV` frames are not shown, as in ffprobe.
  - A wav LIST INFO entry named `TIT2` next to an id3 chunk is shown as `TIT2` and the id3 title as `title`, where ffprobe gives one `title` from the INFO entry.

## Writing files

- `export` takes the format from the extension of the path when `format` is left out: wav, flac, ogg, opus, mp3, m4a, m4b, mp4, aac, webm, aiff and aif. Any other extension (wma and raw too) and a file object give mp3, as every path does in pydub.
- `format="pcm"` is the same as `"raw"`, and `"m4a"` and `"aac"` work. `"m4b"` works too, and a cover on m4a, m4b and mp4, where pydub raises `AttributeError`. `bitrate` can be an int and `cover` can be a `pathlib.Path`, which on a format that can't have one gets the text about mp3, where pydub says the path has no `lower`. An int that ffmpeg would refuse as text, like `-64`, raises `CouldntEncodeError`, where pydub raises `TypeError` for any int.
- wav, flac, ogg and opus are written without ffmpeg, and so is webm with opus when there are no tags, cover, parameters or other codec. It holds the packets the opus export makes, the pre-skip as `CodecDelay` and the end as `DiscardPadding` like ffmpeg, and has no Cues. With tags it goes to ffmpeg.
- `export` of wav and flac is done without ffmpeg when `codec` is pcm_s16le, pcm_s24le or pcm_s32le (flac: none or flac), and `parameters` is only `-sample_fmt s16` or `s32`, `-ar` and `-ac` with the current rate and channels. The samples are the same as ffmpeg's.
- `codec="libvorbis"` for ogg, `"libopus"` for opus and ogg, `"libmp3lame"` for mp3 and `"flac"` for flac are the encoders ffmpeg uses for these formats when no codec is given. The export then stays built in and gives the same file as without `codec`. pydub hands it to ffmpeg.
- Any other codec and a `cover` go to ffmpeg, and without ffmpeg the `FileNotFoundError` says that the codec or the cover needs it. The exception is a jpeg or png cover on mp3 with `pydub2_mp3` and no ffmpeg: LAME writes it into an ID3v2.3 tag as it is, where ffmpeg would make it mjpeg. Anything else, such as a new rate or channel count, goes to ffmpeg.
- The built in encoders read `bitrate` as ffmpeg reads a number: signs, `k`, `M`, `Ki` and the other suffixes, `0x` and exponents. ffmpeg also takes expressions like `2*32k`. They go to ffmpeg when it is installed, and raise `CouldntEncodeError` when it is not.
- `export` of flac, ogg and opus with `tags` writes the Vorbis comments without ffmpeg, with the keys, case, order and values ffmpeg gives them. `album_artist`, `track`, `disc` and `comment` are written as ALBUMARTIST, TRACKNUMBER, DISCNUMBER and DESCRIPTION. Keys match without case and the last one wins. An empty value or key drops the entry, and `a=b` as a key splits at the first `=`.
- The `encoder` tag says `pydub2` where ffmpeg's says Lavf or Lavc. A flac comment block over 16 MiB raises `CouldntEncodeError`, where ffmpeg fails earlier on the command line length. `cover` and mp3 are unchanged.
- `export` of wav with `tags` and a `codec` or `parameters` goes through ffmpeg, so the tags are written, like pydub.

### wav and flac

- 24 bit wav gets a plain PCM header, where ffmpeg writes WAVE_FORMAT_EXTENSIBLE and a LIST chunk.
- A wav export leaves out a partial last frame (data from `_spawn` that is not a whole number of frames). pydub writes the stray bytes into the data chunk, so its size is not a multiple of the block align and ffmpeg reports an invalid PCM packet. pydub2 writes a file that every reader accepts.
- Exporting more than 4 GiB as wav raises `CouldntEncodeError`. pydub raises `struct.error`.
- A wav export with a float `frame_rate` rounds it like the `wave` module. A float `frame_rate` (`silent(frame_rate=3.5)`, `44100.0`) works everywhere, also for mp3. `set_frame_rate` raises `TypeError` for a float rate, the new one or the current one, with the text pydub gives. `detect_silence` and what is built on it do the millisecond math with the float, like pydub. `loudness`, `normalize` with `target_lufs`, `detect_speech` and `split_on_speech` take a whole float rate like `44100.0`.
- flac export writes 8 bit audio as 16 bit and 32 bit audio as 24 bit (the low byte is dropped), like ffmpeg. A file read back has `sample_width` 2 and 4. Flac with `-sample_fmt s32` is 24 bit too.

### ogg and opus

- Exported ogg, opus and flac files never match ffmpeg byte for byte, but they use its settings. opus is unconstrained vbr at 64k per stream plus 32k per coupled pair (96k stereo). vorbis is q3, or ABR without slow rate management when a bitrate is given. flac is level 5 with ffmpeg's block size.
- Sizes are within a few percent of ffmpeg's. opus at 16 kHz is within 7%. flac is within 3 percent for speech, music and noise, sometimes smaller and sometimes larger. Pure sine tones differ more: one test file came out 15 percent smaller and another 33 percent larger. We write no padding block, ffmpeg writes 8 kB.
- vorbis tags name libVorbis. The ogg pages are cut where ffmpeg cuts them, and the last granule is the input length. ffmpeg keeps the end padding of some files, so they read back up to 32 ms too long. pydub2 reads the same length, as pydub does.
- ogg of empty audio reads back as empty audio when ffmpeg is installed. ffmpeg writes no audio page at all, and pydub cannot read its own file back.
- opus: the OpusHead input rate is the real rate, where ffmpeg writes the rate it resampled to (48000 for 44100). The tags name libopusenc where ffmpeg's say Lavf and Lavc.
- opus from 11025, 22050 or 32000 Hz audio can read back up to 3 samples at 48 kHz longer or shorter than pydub's. ffmpeg resamples these rates itself before libopus, and its resampler rounds the length another way.
- opus with 3 or 4 channels is written. ffmpeg's libopus has no channel layout for them, so pydub raises `CouldntEncodeError`.
- opus below 100 Hz goes to ffmpeg, because libopusenc corrupts memory when it resamples up from so low. ffmpeg encodes down to 1 Hz. Opus above 768 kHz goes to ffmpeg too, where libopusenc takes minutes. Without ffmpeg it raises `FileNotFoundError`.

### mp3

- The audio frames of mp3 from `pydub2_mp3` are the same as ffmpeg's when ffmpeg's libmp3lame is LAME 3.100, byte for byte on Linux x86. The ID3 tag and the Info frame at the start can differ, see above. Ubuntu 26.04's ffmpeg has a LAME 3.101 beta and imageio-ffmpeg 9 has another LAME, so their mp3 is not the same. On Windows, VBR mp3 (`-q:a`) is the same as the gyan.dev ffmpeg 9.1 build's. Older builds differed slightly.
- mp3 written by `pydub2_mp3` always starts with an Info frame carrying the encoder delay and padding, so the file reads back at the length it was written with. That includes low constant bitrates, where lame has no room for its own and ffmpeg uses a bigger frame. The crc fields of that frame are left 0 when lame did not write it, and its size can differ from ffmpeg's (417 bytes against 208 at the default bitrate).
- mp3 written by `pydub2_mp3` without `tags` starts with an ID3v2.3 tag that only names LAME (`TSSE=LAME ...`). ffmpeg writes an ID3v2.4 tag that names its own version (`TSSE=Lavf...`). Up to 0.2.0 there was no tag.
- With `pydub2_mp3` and `tags`, the id3 tag is version 2.3 when `id3v2_version="3"` is asked for or ffmpeg is missing. Otherwise ffmpeg writes the default 2.4.
- An mp3 export with `pydub2_mp3` shorter than one frame (a millisecond or two, or empty) reads back here at the length it was written with. ffmpeg's own file of 1 ms reads back as 47 samples (the rest of the first frame after its 1105 sample delay), so pydub gives 6 ms at 8 kHz and 1 ms at 44.1 kHz, and its empty export cannot be read at all.
  - pydub reading our 1 ms file at 8, 11.025, 12, 16, 22.05 or 24 kHz gets one whole extra frame (23 to 67 ms), because ffmpeg ignores the padding of the Info frame there.
  - From 10 ms up, all combinations give the same length as pydub, for every rate, mono and stereo, and the default, 64k, 128k, 320k and `-q:a 2` encodes.
- ffmpeg 9.1 writes a wrong delay in the Info frame of mp3 below 32 kHz (47 where LAME's is 576), so its mp3 at those rates decode 529 samples longer, in ffmpeg and here. `pydub2_mp3` keeps LAME's own Info frame.
- A tag text with a lone surrogate that stands for a byte, like `\udc80`, is written as U+FFFD by `pydub2_mp3`. ffmpeg writes the byte.

## Errors

- When ffmpeg is missing, a file in a format pydub2 cannot read itself raises `FileNotFoundError`. A wav, flac, mp3, ogg or opus file it cannot decode raises `CouldntDecodeError`, known by its name, its `format` or its first bytes.
  - When ffmpeg would read it, like a-law, mu-law and ADPCM wav, chained ogg, ogg flac and an mp3 whose sample rate changes, the error is also a `FileNotFoundError` as in pydub, and says that the file needs ffmpeg and how to get it. A damaged file only says that it cannot be read.
- Where pydub raises `audioop.error` or `wave.Error`, pydub2 raises `pydub2.exceptions.AudioopError`. It is a `ValueError`, a `wave.Error` and, when `audioop` or `audioop-lts` can be imported, an `audioop.error`, so `except` with any of the three catches it. That covers `set_sample_width(5)`, `set_frame_rate(0)`, a rate of 0 or below in an export and `get_dc_offset` on 3 channels with an odd number of frames.
- `pydub2.max_duration`, `pydub2.max_bytes`, `pydub2.max_file_size` and `pydub2.ffmpeg_timeout` are new, all off by default. A file longer than `max_duration`, that decodes to more than `max_bytes`, or that is larger than `max_file_size`, raises `CouldntDecodeError`. `max_file_size` also applies to a file object given to `mediainfo`, `mediainfo_json` and `AudioSegment(data=file)`.
- A negative width, channel count or rate goes the same way. `set_sample_width(-1)`, `set_frame_rate(-5)` and a wav export with width -1 are `ValueError`. `set_channels(0)` is `ValueError` in both.
- On a new `AudioSegment` a width, channel count or rate of 0 or below raises the same class as pydub (`ZeroDivisionError`, or `ValueError` from `len`).
- `apply_gain` and fades with a nan gain raise `ValueError`. With an infinite gain, which `seg.apply_gain(-20 - seg.dBFS)` asks for when `seg` is silent, a zero sample stays zero. Both are undefined in audioop, where 32 bit silence can become noise on x86.
- `remove_dc_offset` with an offset that does not fit the sample width raises `ValueError` where pydub raises `OverflowError`.
- `scipy_effects.eq` with a nan `gain_dB` raises `ValueError`. pydub returns `None`, or fails with `AttributeError` in the mid-side modes.

## ffmpeg

- `parameters` given when loading (`from_file` and the like) are placed before the output file, so they take effect. pydub puts them after it, where ffmpeg ignores them. In `export` they take effect in both.
- A pcm wav that pydub reads itself (`format="wav"`, `from_wav` or a name ending in `.wav`) does not go to ffmpeg, so `codec` and `parameters` do nothing there, as in pydub. The same file under another name or from a file object without `format` goes to ffmpeg, where the parameters take effect.
- No warning at import when ffmpeg is missing.
- A private ffmpeg set as `converter` (absolute, relative or with spaces in the path) is enough for reading, `mediainfo` and export. In pydub the ffprobe call fails with `FileNotFoundError`.
- ffmpeg, ffprobe and ffplay are looked up on `PATH`, never in the current directory. An ffmpeg next to avconv wins over avconv.
- ffprobe and ffplay are also looked for in the folder of `AudioSegment.converter` when it has one and `PATH` has none.
- Setting `AudioSegment.ffmpeg` or `.ffprobe` does nothing, as in pydub. Set `converter`.
- `from_file` and `export` use the `converter` of the class they are called on, so a subclass of `AudioSegment` can have its own. `converter` can be a `pathlib.Path`. It can also be `None`, which `utils.which("ffmpeg")` gives when it finds nothing, and then ffmpeg is looked up as if `converter` was not set. In pydub every ffmpeg call then fails with `TypeError` or `FileNotFoundError`.
- A monkeypatched `get_prober_name` is used for `mediainfo` and `mediainfo_json`. `get_encoder_name`, `get_prober_name` and `get_player_name` return the full path they found, and `get_prober_name` gives no warning when it finds nothing.
- Files that fall back to ffmpeg get the same sample width as in pydub (from ffprobe, or from the `ffmpeg -i` output when ffprobe is missing).
- Data on a pipe goes through ffmpeg's `cache:` protocol like in pydub, so mp4 with the moov atom at the end works.
- ffmpeg is started without a console window on Windows. Output of ffprobe and ffmpeg that is not utf-8 is decoded with errors ignored.
- `set_channels` from mono to 3 or more channels, `utils.stereo_to_ms`, `utils.ms_to_stereo` and `eq` with `channel_mode` `"M+S"`, `"M"` or `"S"` give a segment of the class they are called on, like every other method that makes a new segment. pydub gives a plain `AudioSegment` there.
- Files go to ffmpeg with a `file:` prefix and `-protocol_whitelist`, so a name like `concat:a.wav` is just a file name. With `pydub2.strict` the prefix is left out, because it would change the `filename` that ffprobe reports. The whitelists stay, so such a name fails to load, as in pydub.
- A file that starts like an ffconcat script, an HLS playlist or a DASH manifest raises `CouldntDecodeError`.
- ffmpeg and ffprobe are also given the list of demuxers they may use (`-format_whitelist`). It is taken from `ffmpeg -demuxers` without hls, dash, concat, imf, sdp, rtsp, rtp and lavfi. A playlist hidden behind a comment or blank lines then cannot make them open other files. Asking for one of those with `format=` fails too.
- An ffmpeg that cannot list its demuxers raises `CouldntDecodeError` instead of running without the list.
- The oldest ffmpeg that works is 3.3 (April 2017). `-protocol_whitelist` and `-format_whitelist` came in 3.0 and `-demuxers` in 3.3.

## Things pydub gets wrong that pydub2 does not copy

These files are read properly:

- WAVE_FORMAT_EXTENSIBLE wav (ffmpeg writes it for more than 2 channels and for float wav of any channel count) with a-law, mu-law or float samples: pydub reads the bytes as integer pcm and gives noise.
- flac at 24 bit and 192 kHz with 6 or 8 channels: pydub gives 0 frames.
- wav with 12 bit samples in 16 bit: pydub gives a sample width of 1 and twice the frames.
- WAVE_FORMAT_EXTENSIBLE wav with 24 valid bits in 32 bit samples, from a file object: ffmpeg takes it for 24 bit float and pydub gives noise.

These calls hang or crash in pydub and work in pydub2:

- `fade` with no `duration` and only one or neither of `start` and `end`. The missing one is the start or the end of the segment.
- `overlay(empty, loop=True)`, and `append` with a crossfade under 1 ms.
- `low_pass_filter`, `high_pass_filter` and `band_pass_filter` on empty audio, also with `scipy_effects`.
- `mediainfo` of a file object, files whose name starts with `-`, and `format="wma"`.
- `eq` and the other `scipy_effects` channel modes.
- A 24 bit `AudioSegment` with no data (`IndexError` in pydub).
- `stereo_to_ms` and `ms_to_stereo` in `pydub2.utils` (they raise `NameError` in pydub).
- `start_second` or `duration` under 0.0001, which Python writes as `1e-05`, or a `Fraction` or `bool`: pydub passes the text to ffmpeg, which fails with `CouldntDecodeError`. They load here.
- `strip_silence` and `append` with a crossfade that covers no frame (a few Hz, or under 1 ms) return the audio. pydub raises `ZeroDivisionError` in `fade`. A fade over zero frames does nothing here.

`play` and `play_async` of 8 or 32 bit audio through simpleaudio or pyaudio play noise in pydub, because both libraries read 8 bit as unsigned and 32 bit as float. pydub2 hands them 16 bit.

`set_channels(1)` of 3 or more channels raises `OverflowError` in pydub when samples at negative full scale round down past it. pydub2 gives full scale there, and the same samples as pydub everywhere else, rounding bias included.

## pydub quirks kept on purpose

These give a result in pydub without an error, so pydub2 gives the same result.

- `AudioSegment.silent()` has the frame count pydub computes, `seg[-1]` is empty (`seg[-1:]` is the last millisecond), and `speedup(playback_speed=1.0)` shortens the audio.
- `set_frame_rate` resamples without a low pass filter, so high frequencies alias.
- `compress_dynamic_range` releases as slowly as pydub does. A quiet part after a loud one stays attenuated for a while.
- Exporting wav without `codec` or `parameters` ignores `tags`, and tags of a loaded file are not kept when it is exported again. Read them with `mediainfo(path)["TAG"]`.
- 24 bit audio is widened to 32 bit on load, so `sample_width` is 4 afterwards. `export(format="wav", codec="pcm_s24le")` writes it as 24 bit.
- `detect_silence` and what is built on it return `[]` for audio shorter than `min_silence_len` before looking at `seek_step`. A `seek_step` of 0 raises `ValueError` and a float raises `TypeError`, as the `range` call in pydub does. Negative steps and a negative `min_silence_len` follow pydub's own loop.
- `detect_silence` keeps a running sum, so it is linear in the length of the audio. The one exception is a window whose sum of squares is above 2^50 (32 bit audio at the default threshold, 16 bit audio with a window of minutes) and lands on the threshold in every window, which only crafted audio does. audioop rounds that sum in a double, so pydub2 sums each such window the same way and takes as long as pydub.
- `speedup` with a `chunk_size` that leaves no room to crossfade (`chunk_size=1`) raises `ZeroDivisionError` at once, like pydub does when it fades the empty first chunk.

## New functions and speed

The functions pydub does not have, like `stream`, `writer`, `detect_speech`, `from_numpy` and `time_stretch`, are on [what pydub2 adds](features.md#new-compared-with-pydub). What matters when you compare with pydub:

- `from_mono_audiosegments(..., fill_up=True)` pads shorter segments with silence. `split_on_silence` and `split_on_speech` take `return_ranges=True` and return `(chunk, (start, end))` pairs.
- `stream` joined gives the same as `from_file` with the same arguments. The exceptions are with ffmpeg installed: `start_second` or `duration` on ogg vorbis or webm, where `from_file` uses ffmpeg and `stream` cuts at the exact sample, and m4a, aac and caf on macOS and Windows, see [Reading files](#reading-files).
- `pydub2.logging_utils`, `silence.db_to_float` and the other module level names of pydub exist. `pyaudioop` is not there, because the C++ core does that work. The `audioop` name in `audio_segment`, `effects` and `utils` is Python's own module, so from 3.13 it needs `audioop-lts`.
- `+=` and `sum()` of many segments are linear. `compress_dynamic_range`, `low_pass_filter` and `high_pass_filter` are several times faster. All of them give the same bytes.
- `speedup` is much faster on long audio, with the same output.
- A 24 bit `AudioSegment` is widened without a Python loop.
- `fade` with a duration far past the end of the audio and `overlay(loop=True)` give the same bytes as pydub, only faster.
- pydub2 does not work in more than one Python interpreter in the same process, as mod_wsgi makes when it hosts several apps. Give those `WSGIApplicationGroup %{GLOBAL}`.

The copy of pydub's own test suite (`tests/pydub_suite`) passes 113 of 113 tests with pydub2-mp3 installed, none are skipped.
