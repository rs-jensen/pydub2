"""Ways the ffmpeg on a test machine differs from the one the tests were written against."""
import re


def _lavc_delay(mp3):
    # where the delay of the Lavc tag in ffmpeg's Info frame is, and its value
    i = max(mp3.find(b"Info", 0, 8192), mp3.find(b"Xing", 0, 8192))
    j = mp3.find(b"Lavc", i, i + 200) if i >= 0 else -1
    if j < 0 or j + 24 > len(mp3):
        return None, 0
    return j + 21, mp3[j + 21] << 4 | mp3[j + 22] >> 4


def ffmpeg_lsf_extra(mp3):
    """Frames too many at the start of an mp3 that ffmpeg 9.1 wrote below 32 kHz. Its Info frame says a delay of 47
    where lame's is 576, so every decoder keeps 529 frames of lame's start. 0 for any other mp3."""
    return 529 if _lavc_delay(mp3)[1] == 47 else 0


def fix_ffmpeg_lsf_delay(path):
    # writes lame's delay of 576 into an mp3 that ffmpeg 9.1 gave 47, nothing checks the tag's crc
    data = bytearray(open(path, "rb").read())
    at, delay = _lavc_delay(data)
    if delay == 47:
        data[at] = 576 >> 4
        data[at + 1] = (576 & 15) << 4 | data[at + 1] & 15
        open(path, "wb").write(data)


def lame_snr_floor(mp3, least):
    """LAME 4.1 and the 3.101 beta of Ubuntu 26.04 encode differently from the 3.100 in pydub2-mp3 (4.0 does not),
    measured 15.8 to 30 dB apart"""
    version = re.search(rb"LAME(\d+)\.(\d+)", mp3)
    if version and (3, 101) <= tuple(map(int, version.groups())) != (4, 0):
        return min(least, 12)
    return least
