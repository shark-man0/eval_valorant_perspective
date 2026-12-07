"""Extract game-audio tone features for recordings (resumable, one file per recording).

Input is a TSV of ``recording_id<TAB>video_path``. Each recording gets
``<out>/<recording_id>.npz`` (see ``valorant_ai_coach.audio.game_audio``). Recordings that
already have a file are skipped, so the command can be re-run after a time budget ran out
(exit code 3).
"""

from __future__ import annotations

import argparse
import csv
import sys
import time
from pathlib import Path

from valorant_ai_coach.audio.game_audio import GAME_AUDIO_STREAM, decode_tone_track, file_sha256


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--recordings", type=Path, required=True, help="TSV: recording_id, video")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--stream", default=GAME_AUDIO_STREAM)
    ap.add_argument("--ffmpeg", default="ffmpeg")
    ap.add_argument("--budget", type=float, default=0.0, help="seconds; 0 = no limit")
    ap.add_argument("--only", nargs="*", default=None, help="recording ids to process")
    args = ap.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    with args.recordings.open(encoding="utf-8", newline="") as handle:
        rows = [r for r in csv.reader(handle, delimiter="\t") if r and not r[0].startswith("#")]
    for rid, video, *_ in rows:
        if args.only is not None and rid not in args.only:
            continue
        target = args.out / f"{rid}.npz"
        if target.exists():
            continue
        if args.budget and time.monotonic() - start > args.budget:
            print("budget reached", flush=True)
            return 3
        sha = file_sha256(Path(video))
        track = decode_tone_track(Path(video), stream=args.stream, ffmpeg=args.ffmpeg,
                                  source_sha256=sha)
        track.save(target)
        print(f"{rid} frames={len(track)} sha256={sha[:12]}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
