# not run by pytest, mypy checks that the usual calls give the types a user expects
from typing import Dict, Iterator, List, assert_type

from pydub2 import AudioSegment, read_tags
from pydub2.silence import detect_nonsilent, split_on_silence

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
