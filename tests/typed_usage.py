# not run by pytest, mypy and pyright check that the usual calls give the types a user expects
from typing import Dict, Iterator, List, Optional, Tuple, assert_type

import pydub2
from pydub2 import AudioSegment, read_chapters, read_cover, read_tags
from pydub2 import effects
from pydub2.utils import make_chunks, stereo_to_ms
from pydub2.silence import detect_nonsilent, split_on_silence, split_on_speech, split_to_length

a = AudioSegment.from_file("a.mp3")
assert_type(a, AudioSegment)
assert_type(a[100], AudioSegment)
assert_type(a[100:200], AudioSegment)
assert_type(a[:5000], AudioSegment)
assert_type(a[-5000:], AudioSegment)
assert_type(a[::100], Iterator[AudioSegment])
for chunk in a[::100]:
    assert_type(chunk, AudioSegment)
assert_type(a + a, AudioSegment)
assert_type(a.overlay(a, position=10), AudioSegment)
assert_type(a.append(a, crossfade=10), AudioSegment)
assert_type(a.normalize().fade_in(10), AudioSegment)
assert_type(split_on_silence(a), List[AudioSegment])
assert_type(detect_nonsilent(a), List[List[int]])
assert_type(a.dBFS, float)
assert_type(read_tags("a.mp3"), Dict[str, str])
assert_type(read_cover("a.mp3"), Optional[bytes])
chapters = read_chapters("a.mp3")
assert_type(chapters, List[Tuple[int, int, str]])
a.export("a.m4b", chapters=chapters)
AudioSegment.writer("a.m4b", chapters=chapters)
a.export("a.mp3", bitrate=64000)
AudioSegment.writer("a.mp3", bitrate=64000)
pydub2.max_duration = 3600
pydub2.max_file_size = pydub2.max_bytes = 10 ** 9
pydub2.ffmpeg_timeout = 1.5
assert_type(a.bass(3).treble(-3), AudioSegment)
assert_type(a.append(a, 10, equal_power=True), AudioSegment)
with AudioSegment.writer("a.mp3", bitrate="64k") as out:
    assert_type(out.write(a), None)


class My(AudioSegment):
    pass


m = My.from_file("a.mp3")
assert_type(m, My)
assert_type(My.silent(100), My)
assert_type(My.empty(), My)
assert_type(m[100:200], My)
assert_type(m[::100], Iterator[My])
assert_type(m + m, My)
assert_type(m + a, My)
assert_type(m.overlay(a).fade_in(10).normalize(), My)
assert_type(m.set_channels(1).split_to_mono(), List[My])
assert_type(next(My.stream("a.mp3")), My)
assert_type(effects.normalize(m), My)
assert_type(effects.pan(m, 0.5), My)
assert_type(effects.normalize(a), AudioSegment)
assert_type(split_on_silence(m), List[My])
assert_type(split_on_silence(m, return_ranges=True), List[Tuple[My, Tuple[int, int]]])
assert_type(split_on_speech(m), List[My])
assert_type(split_to_length(m, 1000), List[My])
assert_type(split_to_length(m, 1000, return_ranges=True), List[Tuple[My, Tuple[int, int]]])
assert_type(make_chunks(m, 100), List[My])
assert_type(stereo_to_ms(m), My)
