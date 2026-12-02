"""Decode own-live minimap frames at the native 5 Hz grid and keep marker candidates.

Development only. For every own-live second of the canonical timeline (camera SELF and
life ALIVE at the second and at the next one, the rule of ``own_live_samples``) the
frames at source PTS ``t``, ``t+0.2``, ..., ``t+0.8`` s are decoded (ticks that are
multiples of 3072 at the 1/15360 time base). Each frame keeps:

- its source PTS tick and canonical second;
- the walkable-floor mask at quarter resolution (for choosing the registration later);
- up to twelve marker candidates (centre, ring vote, 37x37 patch);
- at whole seconds, whether the minimap pixels equal the timeline's recorded ROI hash
  (only where the timeline was converted the same way; BT.709 limited range is assumed).

Work is split into windows (own-live runs of at most 60 s) written as ``w<start>.npz``; a rerun skips
finished windows. Nothing is interpolated, scored or qualified here.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from valorant_ai_coach.temporal.map_canonical_pass import own_live_samples
from valorant_ai_coach.temporal.map_self_marker import (
    PATCH_RADIUS,
    candidate_centres,
    channels,
    patch_at,
    ring_votes,
)

ROI = (20, 48, 475, 475)
WIDTH, HEIGHT = ROI[2] - ROI[0], ROI[3] - ROI[1]
TICKS_PER_SECOND = 15360
STEP = 3072  # 5 Hz
WINDOW = 60
LIMIT = 12
_PTS = re.compile(rb"\bpts:\s*(-?\d+)")


def floor_quarter(roi: np.ndarray) -> np.ndarray:
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    floor = ((hsv[:, :, 1] <= 40) & (hsv[:, :, 2] >= 110) & (hsv[:, :, 2] <= 215))
    small = cv2.resize(floor.astype(np.uint8), (WIDTH // 4, HEIGHT // 4),
                       interpolation=cv2.INTER_AREA)
    return np.packbits(small > 0)


def decode_window(video: Path, start: int, end: int, wanted: set[int], ffmpeg: str,
                  ) -> list[tuple[int, np.ndarray]]:
    """Frames on the 5 Hz grid between whole seconds ``start`` and ``end`` (exclusive)."""
    command = [ffmpeg, "-hide_banner", "-loglevel", "info", "-threads", "2"]
    if start > 0:
        command += ["-ss", str(start - 0.5)]
    command += ["-t", str(end - start + 1), "-copyts", "-i", str(video),
                "-an", "-sn", "-dn", "-map", "0:v:0",
                "-vf", (f"select='gte(pts\\,{start * TICKS_PER_SECOND})*"
                        f"lt(pts\\,{end * TICKS_PER_SECOND})*not(mod(pts\\,{STEP}))',"
                        f"scale=in_color_matrix=bt709:in_range=tv:out_range=pc,format=bgr24,crop={WIDTH}:{HEIGHT}:{ROI[0]}:{ROI[1]},showinfo"),
                "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"]
    child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    ticks: list[int] = []

    def read_log() -> None:
        assert child.stderr is not None
        for line in child.stderr:
            if b"Parsed_showinfo" in line:
                match = _PTS.search(line)
                if match:
                    ticks.append(int(match.group(1)))

    reader = threading.Thread(target=read_log, daemon=True)
    reader.start()
    size = WIDTH * HEIGHT * 3
    frames: list[tuple[int, np.ndarray]] = []
    index = 0
    assert child.stdout is not None
    while True:
        data = child.stdout.read(size)
        if len(data) < size:
            break
        while len(ticks) <= index and reader.is_alive():
            time.sleep(0.002)
        if len(ticks) <= index:
            raise SystemExit("Frame without a reported PTS")
        tick = ticks[index]
        index += 1
        if tick in wanted:
            frames.append((tick, np.frombuffer(data, np.uint8).reshape(HEIGHT, WIDTH, 3)))
    child.wait()
    reader.join()
    if child.returncode:
        raise SystemExit(f"ffmpeg failed for window {start}")
    if len(ticks) != index:
        raise SystemExit("Reported PTS and decoded frames differ")
    return frames


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--index", type=Path, required=True, help="Slim canonical index")
    parser.add_argument("--video", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--deadline", type=float, default=0.0,
                        help="Stop after this many seconds (0: no limit)")
    args = parser.parse_args(argv)
    started = time.monotonic()
    index = json.loads(args.index.read_text(encoding="utf-8"))
    timeline = {"seconds": index["seconds"], "native_frames": index["native_frames"]}
    own = own_live_samples(timeline)
    seconds = sorted(set(own.values()))
    roi_hash = {int(index["native_frames"][k]["sample"]["native_pts_tick"]):
                index.get("minimap_roi_pixel_sha256", {}).get(k) for k in own}
    args.output.mkdir(parents=True, exist_ok=True)
    meta = {"schema": "development_map_trajectory_candidates_v1",
            "source_sha256": index["source"]["source_sha256"],
            "timeline_sha256": index["input_sha256"], "roi": ROI, "step_ticks": STEP,
            "patch_radius": PATCH_RADIUS, "own_live_seconds": len(seconds),
            "qualified": False, "formal_outputs": 0}
    (args.output / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    # Windows follow the own-live runs (at most WINDOW seconds each), so time spent
    # dead, spectating or between rounds is never decoded.
    by_window: dict[int, list[int]] = {}
    for second in seconds:
        start = max(by_window) if by_window else None
        if (start is None or second != by_window[start][-1] + 1
                or second - start >= WINDOW):
            by_window[second] = [second]
        else:
            by_window[start].append(second)
    for start, members in sorted(by_window.items()):
        target = args.output / f"w{start:05d}.npz"
        if target.exists():
            continue
        if args.deadline and time.monotonic() - started > args.deadline:
            print("deadline", flush=True)
            return 2
        wanted = {(s * 5 + j) * STEP for s in members for j in range(5)}
        frames = decode_window(args.video, members[0], members[-1] + 1, wanted, args.ffmpeg)
        ticks, floors, counts, centres, patches, hashes = [], [], [], [], [], []
        for tick, roi in frames:
            maps = channels(roi)
            found = candidate_centres(ring_votes(maps[0]), limit=LIMIT)
            ticks.append(tick)
            floors.append(floor_quarter(roi))
            counts.append(len(found))
            row = np.zeros((LIMIT, 3), np.float32)
            block = np.zeros((LIMIT, 2 * PATCH_RADIUS + 1, 2 * PATCH_RADIUS + 1, 3), np.uint8)
            for i, (x, y, vote) in enumerate(found):
                row[i] = (x, y, vote)
                block[i] = patch_at(roi, x, y)
            centres.append(row)
            patches.append(block)
            expected = roi_hash.get(tick) if tick % TICKS_PER_SECOND == 0 else None
            if expected is None:
                hashes.append(-1)
            else:
                hashes.append(int(hashlib.sha256(roi.tobytes()).hexdigest() == expected))
        partial = target.with_suffix(".tmp.npz")
        with partial.open("wb") as handle:
            np.savez_compressed(handle, ticks=np.asarray(ticks, np.int64),
                                floors=np.asarray(floors, np.uint8),
                                counts=np.asarray(counts, np.int8),
                                centres=np.asarray(centres, np.float32),
                                patches=np.asarray(patches, np.uint8),
                                roi_hash_match=np.asarray(hashes, np.int8),
                                wanted=np.asarray(len(wanted), np.int64))
        partial.rename(target)
        print(start, len(wanted), len(frames), round(time.monotonic() - started, 1), flush=True)
    (args.output / "done").write_text("ok", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
