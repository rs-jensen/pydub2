"""Exit 1 when a library in THIRD_PARTY.md has a newer release upstream.

Run from the source tree, it needs git and network access.
"""
import pathlib
import re
import subprocess
import sys

# name in THIRD_PARTY.md: (repository, tag prefix)
UPSTREAM = {
    "dr_wav": ("mackron/dr_libs", "wav-"),
    "dr_flac": ("mackron/dr_libs", "flac-"),
    "dr_mp3": ("mackron/dr_libs", "mp3-"),
    "libebur128": ("jiixyj/libebur128", "v"),
    "libogg": ("xiph/ogg", "v"),
    "libvorbis": ("xiph/vorbis", "v"),
    "libFLAC": ("xiph/flac", ""),
    "libopus": ("xiph/opus", "v"),
    "opusfile": ("xiph/opusfile", "v"),
    "libopusenc": ("xiph/libopusenc", "v"),
    "libsamplerate": ("libsndfile/libsamplerate", ""),
}


def version(text):
    return tuple(int(x) for x in text.split("."))


def ours(path=pathlib.Path(__file__).parent.parent / "THIRD_PARTY.md"):
    rows = re.findall(r"^\| (\S+) \| ([\d.]+) ", path.read_text(encoding="utf-8"), re.M)
    return {name: version(v) for name, v in rows if name in UPSTREAM}


def latest(repo, prefix):
    out = subprocess.run(["git", "ls-remote", "--tags", "--refs", "https://github.com/%s" % repo],
                         capture_output=True, text=True, check=True, timeout=120).stdout
    tags = re.findall(r"refs/tags/%s(\d+(?:\.\d+)*)$" % re.escape(prefix), out, re.M)
    return max(map(version, tags))


def main():
    have = ours()
    missing = set(UPSTREAM) - set(have)
    if missing:
        sys.exit("not found in THIRD_PARTY.md: %s" % ", ".join(sorted(missing)))
    old = 0
    for name, (repo, prefix) in UPSTREAM.items():
        new = latest(repo, prefix)
        show = lambda v: ".".join(map(str, v))
        print("%-14s %-10s %s" % (name, show(have[name]), show(new)))
        old += new > have[name]
    sys.exit(1 if old else 0)


if __name__ == "__main__":
    main()
