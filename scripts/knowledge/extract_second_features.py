"""Per-second HUD and motion features from the original recordings (development).

Decodes only each keyframe (the recordings carry one per second) plus the two
frames after it, so a full match takes about a minute instead of a full decode.
For every keyframe it writes one JSON line with the native sample identity
(PTS tick, time base, encoded-packet and pixel SHA-256), so the rows can feed
the shared one-second timeline, and the readings of our development readers:

- top bar: alive counts, score, round timer, planted-spike indicator
- ability HUD: best agent and slot charges (who is viewed)
- kill feed entries
- weapon inventory (taller ROI than the 5 s crops): spike header score
- ammo: magazine count and reserve count (the reserve changes on a weapon switch)
- motion between the keyframe and the frames 1/60 s and 2/60 s later: sparse
  optical flow on the playfield (HUD masked), homography fit, and the parallax
  that a pure camera rotation cannot explain

``--ammo-only`` decodes keyframes only and writes just the magazine and reserve
counts with the same native sample identity, to add the reserve to rows written
before it was read (``rules.second_series.load_second_records`` merges them).
``--feed-only`` likewise writes just the kill feed, read at full resolution by the
current kill-feed reader (``kill_feed_v4``: the local player's frame, all rows), so rows
written by an older reader get the newer feed without a full re-extraction. The
reference assets are optional there: without them entries carry no portrait
identities. ``--labels-only`` writes the names the game prints (the region above the
minimap and the held weapon, Japanese client); it needs no reference assets.

The run is resumable: it appends to ``<out>/<video_id>.jsonl`` and starts after
the last written keyframe, stopping before ``--budget`` seconds so it fits a
time-limited shell. PyAV is a development-time dependency of this script only; the
readers live in ``valorant_ai_coach.knowledge.second_features``, whose ``extract``
writes the same rows with FFmpeg for the application.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import time
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np

from valorant_ai_coach.knowledge.label_reader import LabelReaders
from valorant_ai_coach.knowledge.second_features import (
    EXTRACTOR_VERSION,
    AmmoReaders,
    FeedReaders,
    Readers,
)


def run(video: Path, video_id: str, source_sha256: str, out: Path,
        readers: Readers | AmmoReaders | FeedReaders | LabelReaders,
        budget: float) -> dict[str, Any]:
    import av  # development-time dependency

    started = time.monotonic()
    path = out / f"{video_id}.jsonl"
    done_tick = -1
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                done_tick = max(done_tick, int(json.loads(line)["sample"]["native_pts_tick"]))
    # Binary video container, not text: open the file in binary mode and hand
    # the handle to PyAV.
    open_container = av.open
    handle_video = video.open("rb")
    container = open_container(handle_video)
    stream = container.streams.video[0]
    time_base = Fraction(stream.time_base.numerator, stream.time_base.denominator)
    epoch = f"{EXTRACTOR_VERSION}:{source_sha256[:16]}"
    if done_tick >= 0:
        container.seek(done_tick, stream=stream, backward=True)
    written = 0
    finished = True
    frame_ticks = max(1, round(1 / (float(time_base) * float(stream.average_rate or 60))))

    def flush(handle: Any, pending: dict[str, Any] | None, key: np.ndarray | None,
              followers: dict[int, np.ndarray]) -> int:
        if pending is None or key is None:
            return 0
        after = [followers[t] for t in sorted(followers)][:readers.followers]
        pending.update(readers.read(key, after))
        if readers.followers:
            pending["motion_dt_ticks"] = [t - pending["sample"]["native_pts_tick"]
                                          for t in sorted(followers)][:2]
        handle.write(json.dumps(pending, ensure_ascii=False) + "\n")
        return 1

    with path.open("a", encoding="utf-8") as handle:
        pending: dict[str, Any] | None = None
        key_frame: np.ndarray | None = None
        followers: dict[int, np.ndarray] = {}
        key_tick = -1
        encoded = b""
        for packet in container.demux(stream):
            if packet.pts is None:
                continue
            if packet.is_keyframe:
                written += flush(handle, pending, key_frame, followers)
                pending, key_frame, followers = None, None, {}
                if time.monotonic() - started > budget:
                    finished = False
                    break
                if packet.pts <= done_tick:
                    key_tick = -1
                    continue
                key_tick = int(packet.pts)
                encoded = bytes(packet)
            elif key_tick < 0 or (key_frame is not None
                                  and len(followers) >= readers.followers):
                continue  # rest of the GOP is not needed
            # Frames come out in display order, possibly delayed (B-frames): match by PTS.
            decode_video_packet = packet.decode  # binary video frames, not text
            for frame in decode_video_packet():
                if frame.pts == key_tick and key_frame is None:
                    key_frame = frame.to_ndarray(format="bgr24")
                    pending = {
                        "sample": {
                            "source_id": video_id, "source_sha256": source_sha256,
                            "acquisition_id": epoch, "native_epoch": epoch,
                            "native_pts_tick": key_tick,
                            "native_time_base": str(time_base),
                            "acquired_frame_sha256": hashlib.sha256(encoded).hexdigest(),
                            "native_pixel_sha256": hashlib.sha256(
                                key_frame.tobytes()).hexdigest(),
                            "frame_size_px": [int(key_frame.shape[1]),
                                              int(key_frame.shape[0])],
                        },
                        "sec": round(float(key_tick * time_base), 4),
                    }
                elif (frame.pts is not None and key_tick < frame.pts <= key_tick + 2 * frame_ticks
                      and len(followers) < readers.followers):
                    followers[int(frame.pts)] = frame.to_ndarray(format="bgr24")
        else:
            written += flush(handle, pending, key_frame, followers)
    container.close()
    handle_video.close()
    return {"video_id": video_id, "written": written, "finished": finished,
            "elapsed": round(time.monotonic() - started, 1)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache", type=Path, help="reference assets (optional with "
                        "--feed-only, unused with --labels-only)")
    parser.add_argument("--videos", type=Path, required=True, help="lines: video_id=path")
    parser.add_argument("--hashes", type=Path, required=True, help="video_id -> sha256 JSON")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--budget", type=float, default=150.0)
    only = parser.add_mutually_exclusive_group()
    only.add_argument("--ammo-only", action="store_true",
                      help="keyframes only: magazine and reserve counts")
    only.add_argument("--feed-only", action="store_true",
                      help="keyframes only: the kill feed at full resolution")
    only.add_argument("--labels-only", action="store_true",
                      help="keyframes only: the printed region and weapon names")
    parser.add_argument("ids", nargs="*")
    args = parser.parse_args()
    if args.cache is None and not (args.feed_only or args.labels_only):
        parser.error("--cache is required unless --feed-only or --labels-only is given")
    args.out.mkdir(parents=True, exist_ok=True)
    videos = dict(line.split("=", 1) for line in
                  args.videos.read_text(encoding="utf-8").splitlines() if "=" in line)
    hashes = json.loads(args.hashes.read_text(encoding="utf-8"))
    readers: Readers | AmmoReaders | FeedReaders | LabelReaders
    if args.labels_only:
        readers = LabelReaders()
    elif args.feed_only:
        readers = FeedReaders(args.cache)
    elif args.ammo_only:
        readers = AmmoReaders(args.cache)
    else:
        readers = Readers(args.cache)
    started = time.monotonic()
    for video_id in args.ids or sorted(videos):
        marker = args.out / f"{video_id}.done"
        if marker.exists():
            continue
        remaining = args.budget - (time.monotonic() - started)
        if remaining < 10:
            break
        result = run(Path(videos[video_id].strip()), video_id, hashes[video_id]["sha256"],
                     args.out, readers, remaining)
        print(json.dumps(result))
        if result["finished"]:
            marker.write_text(json.dumps(result), encoding="utf-8")
        else:
            break
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
