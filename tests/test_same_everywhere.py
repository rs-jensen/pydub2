import hashlib

import pytest

from pydub2 import AudioSegment, effects
from pydub2.silence import detect_silence

# measured on all six wheel platforms, these give the same bytes everywhere. mp3, ogg and opus decoding
# do not, they follow ffmpeg on each platform. stretch and loudness are checked in their own tests
EXPECTED = {
    "set_frame_rate 22050": "218fed135a90d24bb22e74aa58d90dbc",
    "set_frame_rate 48000": "ff7736c6007f2364cf9a7b55de96d3ad",
    "set_frame_rate 8000": "0e1ee17ca19a21b3a3538e26c4328623",
    "low_pass_filter": "dd624374f17302c9e72835e596412614",
    "high_pass_filter": "c5d5f7a7bf3fd48a68f839832efda608",
    "normalize": "4746799a61d8a02c029d4d5dce68164e",
    "fade": "7da6ea5349e7d422c880acf6a581ca3e",
    "overlay": "5ac3629072d98614a87c9d1ca8d77af3",
    "append": "4486de03072f66af0dbbb2dafe5e1aa5",
    "compress_dynamic_range": "05dfe08f79435535621837cf0b07e1f3",
    "apply_gain": "4209aafd954095a36b01330668b9f73e",
    "pan": "6dc0e51363df594895c259bca551dd95",
    "speedup": "ba12f625f741c0c06cad83f96a3d3d6c",
    "set_channels": "2d5a9163c0e21e044eef8b4ca3fac3d2",
    "set_sample_width": "6e9b30dfcb68f82477b65caca15abf28",
    "wav": "27f7bec61972b5756ff4b5bfac98a08f",
    "aiff": "25d812d9d4e558bbc3dd44aabf16f6ca",
}

OPS = {
    "set_frame_rate 22050": lambda s: s.set_frame_rate(22050),
    "set_frame_rate 48000": lambda s: s.set_frame_rate(48000),
    "set_frame_rate 8000": lambda s: s.set_frame_rate(8000),
    # called from effects, importing scipy_effects puts its own filters on AudioSegment
    "low_pass_filter": lambda s: effects.low_pass_filter(s, 1000),
    "high_pass_filter": lambda s: effects.high_pass_filter(s, 1000),
    "normalize": lambda s: s.normalize(),
    "fade": lambda s: s.fade_in(200).fade_out(300),
    "overlay": lambda s: s.overlay(s.reverse(), gain_during_overlay=-3),
    "append": lambda s: s.append(s, crossfade=100),
    "compress_dynamic_range": lambda s: s.compress_dynamic_range(),
    "apply_gain": lambda s: s.apply_gain(-4.5),
    "pan": lambda s: s.pan(0.3),
    "speedup": lambda s: s.speedup(1.5),
    "set_channels": lambda s: s.set_channels(1),
    "set_sample_width": lambda s: s.set_sample_width(1),
    "wav": lambda s: s.export(format="wav").read(),
    "aiff": lambda s: s.export(format="aiff").read(),
}


def _segment():
    # integer noise with a silent gap, so nothing depends on the platform's sin
    x, out = 12345, bytearray()
    for i in range(2 * 44100):
        x = (x * 1103515245 + 12345) % 2 ** 31
        v = 0 if 30000 <= i < 50000 else (x >> 15) % 20000 - 10000
        out += v.to_bytes(2, "little", signed=True)
    return AudioSegment(bytes(out), frame_rate=44100, channels=2, sample_width=2)


@pytest.mark.parametrize("name", sorted(OPS))
def test_same_bytes_on_every_platform(name):
    out = OPS[name](_segment())
    assert hashlib.md5(out if isinstance(out, bytes) else out.raw_data).hexdigest() == EXPECTED[name]


def test_same_silence_on_every_platform():
    assert detect_silence(_segment(), min_silence_len=100, silence_thresh=-40) == [[340, 567]]
