import asyncio, glob, subprocess, sys, wave, os
import numpy as np

W = "aacprobe"
os.makedirs(W, exist_ok=True)
WIN = sys.platform == "win32"


async def _mf(src, dst, rate, ch):
    # MediaTranscoder runs the Media Foundation decoders, the same ones IMFSourceReader uses
    from winrt.windows.storage import StorageFile, StorageFolder, CreationCollisionOption
    from winrt.windows.media.transcoding import MediaTranscoder
    from winrt.windows.media.mediaproperties import MediaEncodingProfile, AudioEncodingQuality
    s = await StorageFile.get_file_from_path_async(os.path.abspath(src))
    folder = await StorageFolder.get_folder_from_path_async(os.path.abspath(os.path.dirname(dst)))
    d = await folder.create_file_async(os.path.basename(dst), CreationCollisionOption.REPLACE_EXISTING)
    prof = MediaEncodingProfile.create_wav(AudioEncodingQuality.HIGH)
    prof.audio.sample_rate, prof.audio.channel_count, prof.audio.bits_per_sample = rate, ch, 16
    r = await MediaTranscoder().prepare_file_transcode_async(s, d, prof)
    if not r.can_transcode:
        raise RuntimeError("cannot transcode: %s" % r.failure_reason)
    await r.transcode_async()


def other_decode(enc, out, rate, ch):
    if WIN:
        asyncio.run(_mf(enc, out, rate, ch))
    else:
        run("afconvert", "-f", "WAVE", "-d", "LEI16", enc, out)


def run(*a):
    subprocess.run(a, check=True, capture_output=True)


def read(path):
    with wave.open(path) as w:
        n, ch, sw = w.getnframes(), w.getnchannels(), w.getsampwidth()
        d = np.frombuffer(w.readframes(n), "<i2").reshape(-1, ch).astype(np.int32)
    return d


rows = []
for rate, ch, dur in [(44100, 2, 3.0), (48000, 1, 1.0), (22050, 2, 0.5), (44100, 1, 0.01)]:
    src = "%s/src_%d_%d_%s.wav" % (W, rate, ch, dur)
    if not WIN:
        run("ffmpeg", "-y", "-f", "lavfi", "-i", "sine=f=440:r=%d,volume=0.5" % rate, "-f", "lavfi", "-i",
            "anoisesrc=r=%d:a=0.1" % rate, "-filter_complex", "amix=inputs=2,aformat=channel_layouts=%s" %
            ("stereo" if ch == 2 else "mono"), "-t", str(dur), "-c:a", "pcm_s16le", src)
    encs = {
        "ffmpeg-aac.m4a": ["ffmpeg", "-y", "-i", src, "-c:a", "aac", "-b:a", "128k"],
        "ffmpeg-aac.aac": ["ffmpeg", "-y", "-i", src, "-c:a", "aac", "-b:a", "96k"],
        "af-aac.m4a": ["afconvert", "-f", "m4af", "-d", "aac", "-b", "128000", src],
        "af-he.m4a": ["afconvert", "-f", "m4af", "-d", "aach", "-b", "64000", src],
        "af-alac.m4a": ["afconvert", "-f", "m4af", "-d", "alac", src],
    }
    for name, cmd in encs.items():
        enc = src[:-4] + "_" + name
        if WIN:
            if not os.path.exists(enc):
                continue
        else:
            try:
                run(*cmd, enc)
            except subprocess.CalledProcessError as e:
                rows.append((enc, "encode failed", e.stderr[-200:]))
                continue
        a, b = enc + ".ff.wav", enc + ".af.wav"
        run("ffmpeg", "-y", "-i", enc, "-c:a", "pcm_s16le", a)
        try:
            other_decode(enc, b, rate, ch)
        except Exception as e:
            rows.append((enc, "system decode failed", repr(e)[-300:]))
            continue
        x, y = read(a), read(b)
        n = min(len(x), len(y))
        diff = np.abs(x[:n] - y[:n])
        # common encoder delays, to see a priming offset one decoder keeps and the other drops
        best = (diff.max() if n else 0, 0)
        for off in [s * o for o in (64, 576, 960, 1024, 1088, 2048, 2112, 2624, 3136) for s in (1, -1)]:
            if off == 0 or n < 2048:
                continue
            xs, ys = (x[off:], y) if off > 0 else (x, y[-off:])
            m = min(len(xs), len(ys))
            if m < len(x) // 2:
                continue
            d = np.abs(xs[:m] - ys[:m]).max()
            if d < best[0]:
                best = (d, off)
        rows.append((os.path.basename(enc), "frames ffmpeg=%d system=%d" % (len(x), len(y)),
                     "max|diff|=%d p99=%d mean=%.3f bestshift=%d(max %d)" % (
                         diff.max() if n else 0, np.percentile(diff, 99) if n else 0, diff.mean() if n else 0,
                         best[1], best[0])))

for r in rows:
    print(" | ".join(map(str, r)))
