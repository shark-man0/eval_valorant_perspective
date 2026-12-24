"""Run the timeline processes on a made-up recording, without private reading material.

The packaged application starts itself again for these processes, so this must be tried
in the package itself (``--timeline-smoke-test``). Decoding, frame-reader processes,
measurements, export, features and cancelling are the real ones; the screen reader and
the feature readers are replaced, because their models and templates are private.
"""

from __future__ import annotations

import importlib
import json
import logging
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from threading import Event
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

from valorant_ai_coach.resources import executable_path, map_worker_root
from valorant_ai_coach.video import VideoService

from .hud_video_processor import HudVideoProcessingResult
from .timeline_video_processor import FILES, TimelineAssets, TimelineVideoProcessor
from .timeline_worker import RESULT_NAME, TIME_BASE, worker_main

LOGGER = logging.getLogger(__name__)
SECONDS = 4


class SmokeObserver:
    """Stands in for the private screen reader; it reads nothing."""

    def __init__(self, _config: Path) -> None:
        self.fingerprint, self.bindings = "a" * 64, dict[str, Any]()

    def inspect(self, _image: NDArray[np.uint8]) -> dict[str, Any]:
        return {"signals": [], "context": {}, "map_candidates": [], "raw": {}}


class _SmokeReaders:
    followers = 2

    def __init__(self, _cache: Path) -> None: ...

    def read(self, frame: NDArray[np.uint8], after: list[NDArray[np.uint8]]) -> dict[str, Any]:
        return {"mean": float(frame.mean()), "followers": len(after)}


def _smoke_request(request: dict[str, Any], progress: Callable[[str, float], None]) -> None:
    sys.path.insert(0, str(map_worker_root()))
    from valorant_ai_coach.knowledge import second_features
    from valorant_ai_coach.temporal import independent_evaluation, screen_cues
    from valorant_ai_coach.temporal.lean_bundle import load_lean_bundle
    from valorant_ai_coach.temporal.replay import file_sha, personal_source_id

    # The private configuration names these; they must be part of the package.
    for name in ("match_observer", "composite_view", "view_readers.purchase_view"):
        importlib.import_module(f"valorant_ai_coach.temporal.{name}")
    work, video = Path(request["work"]), Path(request["video"])
    source_sha256 = file_sha(video)
    source_id = personal_source_id(source_sha256)
    screen_cues.ScreenCueObserver = SmokeObserver  # type: ignore[assignment, misc]
    second_features.Readers = _SmokeReaders  # type: ignore[assignment, misc]
    run = work / "timeline_run"
    run.mkdir(exist_ok=True)
    independent_evaluation.build_timeline(
        run, video=video, recording_id=source_id, source_sha256=source_sha256,
        purpose="personal_analysis", options=independent_evaluation.FROZEN_OPTIONS,
        policy={"purpose": "personal_analysis", "recording": {
            "path": str(video), "source_id": source_id, "source_sha256": source_sha256}},
        reader_config=Path(request["assets"]["reader_config"]),
        references={name: Path(request["assets"][name])
                    for name in independent_evaluation.REFERENCE_NAMES},
        workers=2, progress=progress,
    )
    features = work / "features.jsonl"
    second_features.extract(
        video, source_id, source_sha256, features, cache=work, ffmpeg=request["ffmpeg"],
        ffprobe=request["ffprobe"], workers=2,
        progress=lambda share: progress("second_features", share))
    rows = [json.loads(line) for line in features.read_text(encoding="utf-8").splitlines()]
    if [row["followers"] for row in rows] != [2] * SECONDS:
        raise ValueError("The feature decode did not return every requested frame")
    bundle, _ = load_lean_bundle(run / "timeline" / "timeline_PRIVATE.json")
    (work / RESULT_NAME).write_text(json.dumps({
        "source_sha256": source_sha256, "packages": [], "seconds": len(bundle["seconds"]),
        "rounds_confirmed": 0, "conflicts": [],
    }), encoding="utf-8")


def smoke_worker(request: dict[str, Any], sender: Any, cancel: Any) -> None:
    worker_main(request, sender, cancel, run=_smoke_request)


def _make_inputs(folder: Path, ffmpeg: str) -> tuple[Path, TimelineAssets]:
    video = folder / "recording.mp4"
    subprocess.run(
        [ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i",
         f"testsrc2=size=1920x1080:rate=60:duration={SECONDS}", "-c:v", "libx264",
         "-preset", "ultrafast", "-g", "60", "-pix_fmt", "yuv420p",
         "-video_track_timescale", TIME_BASE.partition("/")[2], str(video)],
        check=True, stdin=subprocess.DEVNULL, capture_output=True,
    )
    rng = np.random.default_rng(3)
    sizes = {"label_reference": (28, 158), "remote_hint": (60, 200),
             "remote_duration": (30, 40), "camera_hint": (50, 200)}
    for name, size in sizes.items():
        cv2.imwrite(str(folder / f"{name}.png"), rng.integers(0, 256, size).astype(np.uint8))
    (folder / "reader_config.json").write_text("{}", encoding="utf-8")
    (folder / "cache").mkdir()
    description = folder / "assets.json"
    description.write_text(json.dumps({
        "schema": "timeline_assets_v1", "knowledge_cache": "cache",
        **{name: f"{name}.{'json' if name == 'reader_config' else 'png'}" for name in FILES},
    }), encoding="utf-8")
    return video, TimelineAssets.load(description)


def run_timeline_smoke(folder: Path) -> HudVideoProcessingResult:
    """Build one timeline, then cancel a second one; ``folder`` must be new."""
    folder.mkdir(parents=True)
    ffmpeg = executable_path("ffmpeg", "ffmpeg")
    ffprobe = executable_path("ffprobe", "ffprobe")
    video, assets = _make_inputs(folder, ffmpeg)
    metadata = VideoService(ffprobe, ffmpeg_path=ffmpeg).probe(video)
    processor = TimelineVideoProcessor(assets=assets, work_root=folder / "work", ffmpeg=ffmpeg,
                                       ffprobe=ffprobe, worker=smoke_worker)
    seen: list[float] = []
    result = processor.process(metadata=metadata, match_id="SMOKE", output_dir=folder,
                               progress_cb=lambda value, _text: seen.append(value))
    if result.sampled_frame_count != SECONDS or seen != sorted(seen) or seen[-1] < 0.9:
        raise RuntimeError(f"Unexpected timeline smoke result: {result.diagnostics} {seen}")
    cancel = Event()
    try:
        processor.process(metadata=metadata, match_id="CANCELLED", output_dir=folder,
                          cancel_event=cancel, progress_cb=lambda _value, _text: cancel.set())
    except InterruptedError:
        LOGGER.info("Timeline smoke passed: %s", result.diagnostics)
    else:
        raise RuntimeError("The timeline process did not stop on a cancel")
    shutil.rmtree(folder)
    return result
