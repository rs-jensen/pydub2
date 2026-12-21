#!/bin/bash
# pydub 0.25.1 against this checkout, for the speed tables in the README and docs/comparison.md.
# Run it with everything else closed, from the top folder: bench/night.sh
# It keeps the Mac awake, takes 1 to 2 hours and writes bench/night-<date>.md. Needs python3.13 and ffmpeg on PATH.
# ONLY="dsp" runs only the cases with that in their name.
set -euo pipefail
cd "$(dirname "$0")/.."
py=${PYTHON:-python3.13}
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
# -i keeps the Mac from sleeping until the run is over
caffeinate -i $b bench/bench.py run --venvs $work/venvs --data $work/data --out $work/results.jsonl \
    --quick --runs 5 --slow 30 --libs pydub,pydub2 ${ONLY:+--only "$ONLY"}

{
    echo "Measured on $(sysctl -n machdep.cpu.brand_string), $(sw_vers -productName) $(sw_vers -productVersion)," \
         "$($b -c 'import platform; print("Python", platform.python_version())'), $(ffmpeg -version | head -n 1 | cut -d' ' -f1-3)," \
         "pydub2 $(git rev-parse --short HEAD), $(date '+%Y-%m-%d %H:%M')."
    echo
    $b bench/bench.py report $work/results.jsonl
} > "$out"
echo "done: $out"
