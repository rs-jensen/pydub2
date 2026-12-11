# median wall time of 5 fresh processes per case, 10 minutes of 44.1 kHz stereo
import statistics, subprocess, sys, time

subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "anoisesrc=a=0.2:d=600:seed=1", "-f", "lavfi", "-i",
                "sine=f=220:d=600", "-filter_complex", "amix=inputs=2,lowpass=6000", "-ar", "44100", "-ac", "2", "src.wav"],
               check=True)
# homebrew ffmpeg has no libvorbis
subprocess.run([sys.executable, "-c", "from pydub2 import AudioSegment; AudioSegment.from_file('src.wav').export('src.ogg', format='ogg')"],
               check=True)
CASES = {
    "export opus": "s = AudioSegment.from_file('src.wav'); t = time.perf_counter(); s.export('out.opus', format='opus')",
    "export ogg": "s = AudioSegment.from_file('src.wav'); t = time.perf_counter(); s.export('out.ogg', format='ogg')",
    "10 s out of an ogg": "t = time.perf_counter(); AudioSegment.from_file('src.ogg', start_second=300, duration=10)",
}
for name, code in CASES.items():
    for lib, py in (("pydub", sys.executable), ("pydub2", sys.executable), ("pydub2 main", "main/bin/python")):
        runs = []
        for _ in range(5):
            r = subprocess.run([py, "-c", "import time\nfrom %s import AudioSegment\n%s\nprint(time.perf_counter() - t)"
                                % (lib.split()[0], code)], capture_output=True, text=True)
            if r.returncode:
                print(name, lib, "failed:", r.stderr.strip().splitlines()[-1], flush=True)
                break
            runs.append(float(r.stdout))
        if not runs:
            continue
        print("%-20s %-11s %.2f  (%s)" % (name, lib, statistics.median(runs), " ".join("%.2f" % r for r in runs)), flush=True)
