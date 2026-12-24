"""Extract game-audio tone features for recordings (resumable, one file per recording).

Input is a TSV of ``recording_id<TAB>video_path``. Each recording gets
``<out>/<recording_id>.npz`` (see ``valorant_ai_coach.audio.game_audio``). Recordings that
already have matching source bytes and audio stream are skipped. Re-run after a time budget expires
(exit code 3).
"""

from __future__ import annotations

import argparse
import csv
import sys
import time
from pathlib import Path
from zipfile import BadZipFile

from valorant_ai_coach.audio.game_audio import (
    GAME_AUDIO_STREAM,
    ToneTrack,
    decode_tone_track,
)
from valorant_ai_coach.file_io import sha256_file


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
        if args.budget and time.monotonic() - start > args.budget:
            print("budget reached", flush=True)
            return 3
        source = Path(video)
        before = source.stat()
        sha = sha256_file(source)
        if target.exists():
            try:
                cached = ToneTrack.load(target)
            except (ValueError, EOFError, KeyError, BadZipFile):
                pass  # Incomplete or incompatible cache; replace after successful extraction.
            else:
                if cached.source_sha256 == sha and cached.stream == args.stream:
                    continue
        track = decode_tone_track(source, stream=args.stream, ffmpeg=args.ffmpeg,
                                  source_sha256=sha)
        after = source.stat()
        if (before.st_ino, before.st_size, before.st_mtime_ns) != (
                after.st_ino, after.st_size, after.st_mtime_ns):
            raise ValueError(f"{rid}: recording changed during extraction")
        track.save(target)
        print(f"{rid} frames={len(track)} sha256={sha[:12]}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
