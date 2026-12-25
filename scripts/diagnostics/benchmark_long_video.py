"""Time the HUD analysis on a made-up 1080p60 recording and print a digest of its result.

    python scripts/diagnostics/benchmark_long_video.py WORK_DIRECTORY [--seconds 8]

The recording, its HUD profile and the time stamps are the same in every run, so two
versions of the code can be compared: run both with the same directory (``--source`` names
the ``src`` folder of the other version). Equal digests mean equal packages, observations,
events and diagnostics. The picture is synthetic: the times compare versions on one computer
and do not predict the time of a real match, and the digest says nothing about accuracy.

``--recording`` with ``--layout`` compares versions on a real recording instead, and ``--save``
keeps the whole result so that two unequal ones can be compared. Keep both out of the repository.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path

import cv2
import numpy as np

FONT = cv2.FONT_HERSHEY_SIMPLEX
PROFILE_SECONDS = 20  # the profile generator samples this much of the recording


def _world(rng: np.random.Generator) -> np.ndarray:
    total = np.zeros((1600, 3200, 3), np.float32)
    for size in (8, 32, 128):
        noise = rng.random((1600 // size + 2, 3200 // size + 2, 3)).astype(np.float32)
        total += cv2.resize(noise, (3200, 1600), interpolation=cv2.INTER_CUBIC)
    image = np.clip((total / 3 - 0.5) * 400 + 100, 0, 255).astype(np.uint8)
    for _ in range(500):
        x, y = int(rng.integers(0, 3000)), int(rng.integers(0, 1500))
        width, height = (int(value) for value in rng.integers(20, 200, 2))
        color = tuple(int(value) for value in rng.integers(20, 220, 3))
        cv2.rectangle(image, (x, y), (x + width, y + height), color, -1)
    return image


def _draw_hud(frame: np.ndarray, boxes: dict[str, tuple[int, int, int, int]],
              second: int) -> None:
    white = (230, 230, 230)
    for name in ("top_match_bar", "player_hp_armor", "abilities", "ammo_current_weapon"):
        x1, y1, x2, y2 = boxes[name]
        frame[y1:y2, x1:x2] = 60
        if name in ("top_match_bar", "abilities"):
            for y in range(y1 + 4, y2 - 3, 12):
                cv2.line(frame, (x1 + 4, y), (x2 - 4, y), (220, 220, 220), 2)
            cv2.rectangle(frame, (x1 + 4, y1 + 4), (x2 - 5, y2 - 5), (150, 150, 150), 2)
    x, y = boxes["player_hp_armor"][:2]
    for start, end in (((37, 129), (145, 129)), ((145, 129), (194, 80)), ((194, 80), (218, 80))):
        cv2.line(frame, (x + start[0], y + start[1]), (x + end[0], y + end[1]), white, 2)
    cv2.putText(frame, "80", (x + 82, y + 114), FONT, 1, white, 2)
    x, y = boxes["ammo_current_weapon"][:2]
    cv2.line(frame, (x + 60, y + 154), (x + 174, y + 154), white, 1)
    cv2.putText(frame, "12", (x + 76, y + 136), FONT, 0.8, white, 2)
    left = 99 - second % 100
    texts = {"round_timer": f"{left // 60}:{left % 60:02d}", "ally_score": str(second // 100),
             "enemy_score": str(second // 200)}
    for name, text in texts.items():
        x1, y1, x2, y2 = boxes[name]
        frame[y1:y2, x1:x2] = 0
        (width, height), _ = cv2.getTextSize(text, FONT, 1, 2)
        cv2.putText(frame, text, ((x1 + x2 - width) // 2, (y1 + y2 + height) // 2), FONT, 1,
                    (255, 255, 255), 2, cv2.LINE_AA)


def make_recording(path: Path, seconds: int, boxes: dict[str, tuple[int, int, int, int]]) -> None:
    world = _world(np.random.default_rng(29))
    encoder = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", "1920x1080",
         "-r", "60", "-i", "pipe:0", "-c:v", "libx264", "-preset", "veryfast", "-b:v", "20M",
         "-g", "60", "-pix_fmt", "yuv420p", "-video_track_timescale", "15360", str(path)],
        stdin=subprocess.PIPE,
    )
    assert encoder.stdin is not None
    for index in range(seconds * 60):
        now = index / 60
        x, y = int(640 + 600 * np.sin(now * 0.9)), int(260 + 240 * np.sin(now * 0.53))
        frame = world[y:y + 1080, x:x + 1920].copy()
        _draw_hud(frame, boxes, index // 60)
        encoder.stdin.write(frame.tobytes())
    encoder.stdin.close()
    if encoder.wait() != 0:
        raise RuntimeError("The synthetic recording could not be encoded")


def _synthetic(work: Path, seconds: int) -> tuple[Path, Path]:
    from valorant_ai_coach.hud.calibrate_profile import create_profile
    from valorant_ai_coach.hud.layout import HudLayout
    from valorant_ai_coach.resources import resource_path

    layout_path = resource_path("config/hud_layout_1080p_v3.json")
    layout = HudLayout.load(layout_path)
    boxes = {name: layout.normalized_roi(name).pixel_bounds(1920, 1080)
             for name in layout.regions}
    video = work / f"recording_{seconds}.mp4"
    if not video.exists():
        make_recording(video, seconds, boxes)
    profile = work / "profile" / "hud_layout.json"
    if not profile.exists():
        sample = work / "profile_sample.mp4"
        make_recording(sample, PROFILE_SECONDS, boxes)
        base = work / "base.json"
        shutil.copy2(layout_path, base)
        create_profile(sample, base, profile.parent, samples=16)
    return video, profile


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument("work", type=Path)
    parser.add_argument("--seconds", type=int, default=8)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[2] / "src")
    parser.add_argument("--recording", type=Path, help="a real recording to use instead")
    parser.add_argument("--layout", type=Path, help="the HUD layout for --recording")
    parser.add_argument("--template-profile", type=Path, help="if it is not beside the layout")
    parser.add_argument("--save", type=Path, help="write the whole result to this JSON file")
    args = parser.parse_args()
    if (args.recording is None) != (args.layout is None):
        parser.error("--recording and --layout belong together")
    if not (args.source / "valorant_ai_coach").is_dir():
        parser.error(f"--source has no valorant_ai_coach folder: {args.source}")
    sys.path.insert(0, str(args.source.resolve()))
    from valorant_ai_coach.bootstrap import build_services
    from valorant_ai_coach.diagnostics.runtime_timing import RuntimeTimingCollector
    from valorant_ai_coach.settings import AppSettings, SettingsStore

    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    if args.recording is not None:
        video, profile = args.recording.resolve(), args.layout.resolve()
    else:
        video, profile = _synthetic(work, args.seconds)

    output = work / "output"
    shutil.rmtree(output, ignore_errors=True)
    services = build_services(
        SettingsStore(work / "settings.json"),
        settings=AppSettings(
            data_dir=output, hud_mode="real", hud_layout_path=str(profile),
            hud_template_profile_path=str(args.template_profile.resolve())
            if args.template_profile else "",
        ),
    )
    processor = services.pipeline.hud_video_processor
    metadata = services.video.probe(video)
    with RuntimeTimingCollector() as timing:
        started = time.perf_counter()
        result = processor.process(metadata=metadata, match_id="BENCHMARK",
                                   output_dir=output / "frames", require_detected_rounds=False)
        elapsed = time.perf_counter() - started
    text = json.dumps(asdict(result), sort_keys=True,
                      default=lambda value: value.name if isinstance(value, Path) else str(value))
    text = text.replace(str(output), "")
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if args.save:
        args.save.write_text(text, encoding="utf-8")
    shutil.rmtree(output)
    print(json.dumps({
        "elapsed_sec": round(elapsed, 1), "frames": result.sampled_frame_count,
        "result_sha256": digest,
        "stage_sec": {name: round(stage["total_sec"], 1)
                      for name, stage in timing.snapshot()["stages"].items() if stage["calls"]},
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
