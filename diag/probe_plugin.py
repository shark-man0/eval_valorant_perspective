"""Probe a real file after every test and record output that is not JSON."""
import os, threading, time
from pathlib import Path
import pytest
import valorant_ai_coach.video.service as service
SOURCE = Path(os.environ["DIAG_SOURCE"]); LOG = Path(os.environ["DIAG_LOG"])
run, stats = service._run_cancellable_process, {"calls": 0, "bad": 0, "raised": 0}
COMMAND = ["ffprobe", "-v", "error", "-show_entries", "format=start_time,duration,size:stream=index", "-of", "json", str(SOURCE)]
def probe(where):
    t = time.monotonic()
    try: r = run(COMMAND, 45.0)
    except BaseException as exc:
        stats["raised"] += 1; note(f"RAISED {where} {exc!r}"); return
    stats["calls"] += 1
    if r.returncode or not r.stdout.lstrip().startswith("{"):
        stats["bad"] += 1
        note(f"BAD {where} rc={r.returncode} dt={time.monotonic()-t:.3f} out={r.stdout[:300]!r} err={r.stderr[:500]!r}")
def note(text):
    with LOG.open("a", encoding="utf-8") as f: f.write(text + "\n")
@pytest.hookimpl(trylast=True)
def pytest_runtest_teardown(item):
    w = threading.Thread(target=probe, args=(item.nodeid,)); w.start(); w.join(60)
def pytest_sessionfinish(session): note(f"STATS suite {stats}")
