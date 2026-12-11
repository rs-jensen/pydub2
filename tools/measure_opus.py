# median wall time of 5 fresh processes per case, 10 minutes of 44.1 kHz stereo
import statistics, subprocess, sys, time

subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "anoisesrc=a=0.2:d=600:seed=1", "-f", "lavfi", "-i",
                "sine=f=220:d=600", "-filter_complex", "amix=inputs=2,lowpass=6000", "-ar", "44100", "-ac", "2", "src.wav"],
               check=True)
subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", "src.wav", "-c:a", "libvorbis", "src.ogg"], check=True)
CASES = {
    "export opus": "s = AudioSegment.from_file('src.wav'); t = time.perf_counter(); s.export('out.opus', format='opus')",
    "export ogg": "s = AudioSegment.from_file('src.wav'); t = time.perf_counter(); s.export('out.ogg', format='ogg')",
    "10 s out of an ogg": "t = time.perf_counter(); AudioSegment.from_file('src.ogg', start_second=300, duration=10)",
}
for name, code in CASES.items():
    for lib in ("pydub", "pydub2"):
        runs = []
        for _ in range(5):
            out = subprocess.run([sys.executable, "-c", "import time\nfrom %s import AudioSegment\n%s\nprint(time.perf_counter() - t)"
                                  % (lib, code)], capture_output=True, text=True, check=True).stdout
            runs.append(float(out))
        print("%-20s %-7s %.2f  (%s)" % (name, lib, statistics.median(runs), " ".join("%.2f" % r for r in runs)), flush=True)
