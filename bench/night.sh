#!/bin/bash
# pydub 0.25.1 against this checkout, for the speed tables in the README and docs/comparison.md.
# Run it with everything else closed, from the top folder: bench/night.sh
# On macOS and Linux. It keeps the machine awake, takes 1 to 2 hours and writes bench/night-<date>.md.
# Needs ffmpeg on PATH and python3.13 (or PYTHON=python3), on Linux also a C++ compiler for the build.
# ONLY="dsp" runs only the cases with that in their name.
set -euo pipefail
cd "$(dirname "$0")/.."
py=${PYTHON:-$(command -v python3.13 || echo python3)}
out=bench/night-$(date +%Y-%m-%d).md
work=bench/night
mkdir -p $work
rm -rf $work/wheels $work/venvs $work/results.jsonl

$py -m pip wheel -q --no-deps -w $work/wheels .
for v in pydub pydub2; do
    $py -m venv $work/venvs/$v
    $work/venvs/$v/bin/pip install -q numpy
done
$work/venvs/pydub/bin/pip install -q pydub==0.25.1 audioop-lts
$work/venvs/pydub2/bin/pip install -q $work/wheels/pydub2-*.whl

b=$work/venvs/pydub2/bin/python
# the test audio stays between runs, making it takes a few minutes
$b bench/bench.py gen $work/data
# keeps the machine from sleeping until the run is over
if command -v caffeinate >/dev/null; then awake="caffeinate -i"
elif command -v systemd-inhibit >/dev/null; then awake="systemd-inhibit --what=sleep:idle --why=bench"
else awake=""; fi
$awake $b bench/bench.py run --venvs $work/venvs --data $work/data --out $work/results.jsonl \
    --quick --runs 5 --slow 30 --libs pydub,pydub2 ${ONLY:+--only "$ONLY"}

{
    if [ "$(uname)" = Darwin ]; then
        machine="$(sysctl -n hw.model), $(sysctl -n machdep.cpu.brand_string), $(sw_vers -productName) $(sw_vers -productVersion)"
    else
        machine="$(cat /sys/devices/virtual/dmi/id/product_version 2>/dev/null || uname -m), $(grep -m1 'model name' /proc/cpuinfo | cut -d: -f2- | xargs), $(. /etc/os-release && echo "$PRETTY_NAME") $(uname -r)"
    fi
    echo "Measured on $machine," \
         "$($b -c 'import platform; print("Python", platform.python_version())'), $(ffmpeg -version | head -n 1 | cut -d' ' -f1-3)," \
         "pydub2 $(git rev-parse --short HEAD), $(date '+%Y-%m-%d %H:%M')."
    echo
    $b bench/bench.py report $work/results.jsonl
} > "$out"
echo "done: $out"
