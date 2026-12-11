import hashlib
import os
import sys

import numpy as np
from pydub2 import AudioSegment
from pydub2.silence import detect_speech


def md5(b):
    return hashlib.md5(b).hexdigest()[:12]


def make(out):
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "noise_ref.raw"), "wb") as f:
        f.write(AudioSegment.from_file(os.path.join(os.path.dirname(__file__), "noise.ogg")).raw_data)
    rng = np.random.default_rng(7)
    t = np.arange(44100 * 4) / 44100
    x = sum(np.sin(2 * np.pi * f * t + p) / (i + 2) for i, (f, p) in enumerate(zip([110, 220, 330.5, 1234, 4400], rng.random(5) * 6)))
    x = x + rng.normal(0, 0.05, t.size)
    left, right = x, np.roll(x, 333) * 0.8
    pcm = (np.stack([left, right], 1) / np.abs(x).max() * 0.7 * 32767).astype("<i2")
    seg = AudioSegment(pcm.tobytes(), frame_rate=44100, channels=2, sample_width=2)
    seg.export(os.path.join(out, "s16.wav"), format="wav")
    seg.set_sample_width(4).export(os.path.join(out, "s32.wav"), format="wav")
    for fmt, kw in [("flac", {}), ("mp3", {"bitrate": "128k"}), ("ogg", {}), ("opus", {}), ("aiff", {})]:
        seg.export(os.path.join(out, "in." + fmt), format=fmt, **kw)
    seg.set_frame_rate(16000).set_channels(1).export(os.path.join(out, "voice.opus"), format="opus", bitrate="16k")


def show(name, value):
    print("HASH %-24s %s" % (name, value))


def hashes(src):
    s = AudioSegment.from_file(os.path.join(os.path.dirname(__file__), "noise.ogg"))
    show("decode noise.ogg", hashlib.md5(s.raw_data).hexdigest())
    ref = np.fromfile(os.path.join(src, "noise_ref.raw"), "<i4").astype(np.int64)
    got = np.frombuffer(s.raw_data, "<i4").astype(np.int64)
    d = np.abs(ref - got)
    idx = np.nonzero(d)[0]
    print("OGGDIFF n", idx.size, "of", d.size, "max", d.max(), "first", idx[:10].tolist(), "vals", ref[idx[:5]].tolist(), got[idx[:5]].tolist())
    for name in sorted(n for n in os.listdir(src) if not n.endswith(".raw")):
        s = AudioSegment.from_file(os.path.join(src, name))
        show("decode " + name, "%s %d" % (md5(s.raw_data), s.frame_count()))
    seg = AudioSegment.from_file(os.path.join(src, "s16.wav"))
    for fmt, kw in [("wav", {}), ("flac", {}), ("mp3", {"bitrate": "128k"}), ("mp3", {"parameters": ["-q:a", "2"]}),
                    ("ogg", {}), ("opus", {}), ("aiff", {})]:
        data = seg.export(format=fmt, **kw).read()
        show("encode %s %s" % (fmt, "vbr" if kw.get("parameters") else ""), md5(data))
    show("set_frame_rate 22050", md5(seg.set_frame_rate(22050).raw_data))
    show("set_frame_rate 48000", md5(seg.set_frame_rate(48000).raw_data))
    show("low_pass 1000", md5(seg.low_pass_filter(1000).raw_data))
    show("normalize", md5(seg.normalize().raw_data))
    show("fade", md5(seg.fade_in(500).fade_out(700).raw_data))
    show("overlay", md5(seg.overlay(seg.reverse(), gain_during_overlay=-3).raw_data))
    show("compress", md5(seg.compress_dynamic_range().raw_data))
    show("time_stretch 1.3", md5(seg.time_stretch(1.3).raw_data))
    show("pitch_shift 3", md5(seg.pitch_shift(3).raw_data))
    show("loudness", repr(seg.loudness()))
    show("detect_speech", repr(detect_speech(seg.set_frame_rate(16000))))


if __name__ == "__main__":
    make(sys.argv[2]) if sys.argv[1] == "make" else hashes(sys.argv[2])
