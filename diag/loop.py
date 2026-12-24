"""Repeat the probe and record any output that is not JSON. mode: plain | thread | qt"""
import json, os, subprocess, sys, threading, time
from pathlib import Path
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import valorant_ai_coach.video.service as service
mode, seconds = sys.argv[1], float(sys.argv[2])
source = Path(sys.argv[3]).resolve(); 
stats = {"calls": 0, "bad": 0, "raised": 0, "slow": 0}
original = service._run_cancellable_process
def watched(command, timeout, cancel=None):
    t = time.monotonic()
    try: result = original(command, timeout, cancel)
    except BaseException as exc:
        stats["raised"] += 1; print("RAISED", type(exc).__name__, exc, flush=True); raise
    stats["calls"] += 1; dt = time.monotonic() - t; stats["slow"] += dt > 0.1
    if not (result.stdout or "").lstrip().startswith("{") or result.returncode:
        stats["bad"] += 1
        print("BAD", mode, "rc", result.returncode, "dt", round(dt, 3), "out", repr(result.stdout)[:300],
              "err", repr(result.stderr)[:600], flush=True)
    return result
service._run_cancellable_process = watched
if mode == "retry":
    import random
    ask = subprocess.Popen.communicate
    def impatient(self, input=None, timeout=None):
        return ask(self, input, random.choice([0, 0.0005, 0.005, 0.02]) if timeout else timeout)
    subprocess.Popen.communicate = impatient
video = service.VideoService("ffprobe")
end = time.monotonic() + seconds
def probe():
    try: video.probe(source)
    except Exception as exc: print("PROBE", exc, flush=True)
if mode in ("plain", "retry"):
    while time.monotonic() < end: probe()
elif mode == "thread":
    def run():
        while time.monotonic() < end: probe()
    ts = [threading.Thread(target=run) for _ in range(3)]
    [t.start() for t in ts]; [t.join() for t in ts]
else:
    from PySide6.QtCore import QCoreApplication, QRunnable, QThreadPool, QUrl
    from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
    from PySide6.QtWidgets import QApplication
    app = QApplication([]); pool = QThreadPool.globalInstance()
    class Job(QRunnable):
        done = False
        def run(self): probe(); self.done = True
    while time.monotonic() < end:
        player = QMediaPlayer(); audio = QAudioOutput(); player.setAudioOutput(audio)
        player.setSource(QUrl.fromLocalFile(str(source)))
        job = Job(); job.setAutoDelete(False); pool.start(job)
        while not job.done: app.processEvents(); time.sleep(0.002)
        player.setPosition(5000); player.play(); app.processEvents(); player.stop(); player.deleteLater(); app.processEvents()
print("STATS", mode, json.dumps(stats), flush=True)
os._exit(0)
