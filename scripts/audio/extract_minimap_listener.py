"""Read where the listener looks on the minimap, for the spike-site audio (development).

``view``: for every 5 Hz frame in which the recorder's trajectory has a minimap position,
the direction of the pointer next to the recorder's ring.
``ring``: the highlighted ring itself (``map_self_ring.read_self_ring``) at 2.5 Hz, with its
pointer. While the recorder is dead the ring marks the ally being spectated, whose sound
the recording carries.

    python scripts/audio/extract_minimap_listener.py view VIDEO TRAJECTORY.json START END OUT.csv
    python scripts/audio/extract_minimap_listener.py ring VIDEO START END OUT.csv

Rows are written to ``OUT.csv.part`` and renamed when the window is done, so a stopped
batch can be resumed by skipping finished files.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

from valorant_ai_coach.audio.spike_direction import MINIMAP_ROI_PX, pointer_direction
from valorant_ai_coach.temporal.map_self_ring import read_self_ring

TICKS_PER_SECOND = 15360


def frames(video: str, start: float, end: float, fps: float
           ) -> Iterator[tuple[float, NDArray[np.uint8]]]:
    left, top, right, bottom = MINIMAP_ROI_PX
    w, h = right - left, bottom - top
    cmd = ["ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-i", video,
           "-t", f"{end - start:.3f}", "-vf", f"fps={fps},crop={w}:{h}:{left}:{top}",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    assert proc.stdout is not None
    n = 0
    while True:
        buf = proc.stdout.read(w * h * 3)
        if len(buf) < w * h * 3:
            break
        yield start + n / fps, np.frombuffer(buf, np.uint8).reshape(h, w, 3)
        n += 1
    if proc.wait() != 0:
        raise RuntimeError(f"ffmpeg failed on {video}")


def view(video: str, trajectory: Path, start: float, end: float) -> list[str]:
    doc = json.loads(trajectory.read_text(encoding="utf-8"))
    pos = sorted((int(f["native_pts_tick"]) / TICKS_PER_SECOND, f["roi_px"])
                 for f in doc["frames"] if f.get("measured") and f.get("roi_px"))
    times = np.array([p[0] for p in pos])
    rows = ["second,yaw_deg,peak"]
    if not len(times):
        return rows
    for t, rgb in frames(video, start, end, 5.0):
        j = int(np.argmin(np.abs(times - t)))
        if abs(times[j] - t) <= 0.25:
            yaw, peak = pointer_direction(rgb, *pos[j][1])
            rows.append(f"{t:.3f},{yaw:.1f},{peak:.3f}")
    return rows


def ring(video: str, start: float, end: float) -> list[str]:
    rows = ["second,x,y,yaw_deg,peak"]
    for t, rgb in frames(video, start, end, 2.5):
        found = read_self_ring(np.ascontiguousarray(rgb[..., ::-1]))
        if found["status"] == "UNIQUE":
            x, y = found["center_roi_px"]
            yaw, peak = pointer_direction(rgb, x, y)
            rows.append(f"{t:.3f},{x:.2f},{y:.2f},{yaw:.1f},{peak:.3f}")
    return rows


def main(argv: list[str]) -> int:
    if argv[:1] == ["view"] and len(argv) == 6:
        rows, out = view(argv[1], Path(argv[2]), float(argv[3]), float(argv[4])), argv[5]
    elif argv[:1] == ["ring"] and len(argv) == 5:
        rows, out = ring(argv[1], float(argv[2]), float(argv[3])), argv[4]
    else:
        print(__doc__, file=sys.stderr)
        return 2
    Path(out + ".part").write_text("\n".join(rows) + "\n", encoding="utf-8")
    os.replace(out + ".part", out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
