import io, os, subprocess, sys, struct
import numpy as np
import pydub2
from pydub2 import AudioSegment

ff = sys.argv[1] if len(sys.argv) > 1 else "ffmpeg"
os.makedirs("mp3probe", exist_ok=True)
print(subprocess.run([ff, "-version"], capture_output=True, text=True).stdout.splitlines()[0])


def lametag(b):
    i = b.find(b"Info")
    i = b.find(b"Xing") if i < 0 else i
    if i < 0:
        return "no xing"
    js = [j for j in (b.find(b"LAME", i, i + 200), b.find(b"Lavc", i, i + 200)) if j >= 0]
    j = min(js) if js else -1
    if j < 0:
        return "xing at %d, no lame tag" % i
    d = b[j + 21:j + 24]
    delay, pad = d[0] << 4 | d[1] >> 4, (d[1] & 15) << 8 | d[2]
    return "xing at %d %r delay=%d padding=%d" % (i, b[j:j + 9], delay, pad)


def ffcount(path):
    out = subprocess.run([ff, "-v", "error", "-i", path, "-f", "s16le", "-"], capture_output=True).stdout
    return len(out) // 2


for rate, ch, kbps in [(44100, 1, 64), (22050, 1, 64), (8000, 1, 32), (8000, 2, 32), (16000, 1, 32)]:
    n = rate
    src = "mp3probe/s%d_%d.wav" % (rate, ch)
    subprocess.run([ff, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:r=%d:d=1" % rate, "-ac", str(ch), src], check=True)
    a = "mp3probe/ff%d_%d.mp3" % (rate, ch)
    subprocess.run([ff, "-v", "error", "-y", "-i", src, "-b:a", "%dk" % kbps, a], check=True)
    seg = AudioSegment.from_file(src)
    b = "mp3probe/lame%d_%d.mp3" % (rate, ch)
    seg.export(b, format="mp3", bitrate="%dk" % kbps)
    for p in (a, b):
        data = open(p, "rb").read()
        print("%s want=%d ffmpeg=%d pydub2=%d %s" % (p, n * ch, ffcount(p), len(AudioSegment.from_file(p).get_array_of_samples()),
                                                  lametag(data[:2000])))
