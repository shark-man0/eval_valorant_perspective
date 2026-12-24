"""Analyse the parity input on this machine and write down every result (Issue #36).

Each stage calls the production code of one layer, from the decoder up to the rule
decisions, so a difference between two machines shows in the lowest layer where it
begins. What the readers say here is not a claim about accuracy: the reference pictures
of the panel measurements and the drawn HUD are stand-ins for the private ones.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from importlib import metadata
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

ROOT = Path(__file__).resolve().parents[2]
# The timeline modules import reviewed helpers from ``scripts``.
sys.path[:0] = [str(Path(__file__).resolve().parent), str(ROOT)]
import platform_parity_input as parity_input  # noqa: E402

ImageU8 = NDArray[np.uint8]
SCHEMA = "platform_parity_v1"
PACKAGES = ("numpy", "opencv-python", "shapely", "jsonschema")
# Kept as pictures so that a differing decoder can be measured, not only noticed.
KEPT_FRAMES = (0, 600)
MATCH_ID = "PARITY"


def pixel_sha256(image: NDArray[Any]) -> str:
    return hashlib.sha256(np.ascontiguousarray(image).tobytes()).hexdigest()


def _tool_version(command: str) -> str:
    shown = subprocess.run([command, "-version"], check=True, capture_output=True, text=True,
                           encoding="utf-8").stdout
    return shown.splitlines()[0]


def environment(ffmpeg: str, ffprobe: str) -> dict[str, Any]:
    backends = [line.strip() for line in cv2.getBuildInformation().splitlines()
                if line.strip().startswith(("avcodec", "avformat", "avutil", "swscale",
                                            "Baseline:", "Dispatched code", "Parallel"))]
    return {
        "system": platform.system(), "release": platform.release(),
        "machine": platform.machine(), "python": platform.python_version(),
        "packages": {name: metadata.version(name) for name in PACKAGES},
        "ffmpeg": _tool_version(ffmpeg), "ffprobe": _tool_version(ffprobe),
        "opencv_build": backends, "opencv_threads": cv2.getNumThreads(),
        "cpu_count": os.cpu_count(),
    }


def _plain(value: Any, folder: Path) -> Any:
    """JSON values without this machine's folder names."""
    text = json.dumps(value, ensure_ascii=False, default=str)
    for spelling in {str(folder), folder.as_posix(), str(folder.resolve()),
                     folder.resolve().as_posix()}:
        text = text.replace(json.dumps(spelling, ensure_ascii=False)[1:-1], "<work>")

    def visit(item: Any) -> Any:
        if isinstance(item, dict):
            return {key: visit(child) for key, child in item.items()}
        if isinstance(item, list):
            return [visit(child) for child in item]
        if isinstance(item, str) and "<work>" in item:
            return item.replace("\\", "/")
        return item

    return visit(json.loads(text))


# --- decoders ---------------------------------------------------------------------------


def opencv_frames(bundle: Path, work: Path, output: Path, _tools: dict[str, str]) -> Any:
    """The decoder inside OpenCV, which reads the frames of the ordinary analysis."""
    from valorant_ai_coach.video import VideoService

    rows = []
    capture = cv2.VideoCapture(str(bundle / "stills.mp4"))
    try:
        index = 0
        while capture.grab():
            if index % 60 in (0, 31):
                ok, frame = capture.retrieve()
                rows.append({"frame": index, "read": bool(ok), "pixel_sha256": pixel_sha256(frame)})
                if index in KEPT_FRAMES:
                    cv2.imwrite(str(output / f"opencv_{index:04d}.png"), frame)
            index += 1
    finally:
        capture.release()
    # The production service writes JPEG files, which is what the readers open.
    samples = VideoService(_tools["ffprobe"], ffmpeg_path=_tools["ffmpeg"]).extract_frames(
        bundle / "hud.mp4", [0.0, 1.25, 2.9, 3.61, 5.2], work / "frames", max_dimension=None)
    files = [{"time_sec": sample.time_sec, "source_pts_ticks": sample.source_pts_ticks,
              "image_sha256": sample.source_image_sha256,
              "pixel_sha256": pixel_sha256(cv2.imread(str(sample.path)))} for sample in samples]
    return {"decoder": capture_backend(bundle / "stills.mp4"), "frames": index, "read": rows,
            "service": files}


def capture_backend(video: Path) -> str:
    capture = cv2.VideoCapture(str(video))
    try:
        return str(capture.getBackendName())
    finally:
        capture.release()


def ffmpeg_frames(bundle: Path, _work: Path, _output: Path, tools: dict[str, str]) -> Any:
    """The FFmpeg program writing PNG files, as the native-frame measurements use it."""
    from valorant_ai_coach.video.native import decode_native_window

    video = bundle / "hud.mp4"
    with decode_native_window(
        video, start_sec=2.9, end_sec=3.7, source_video_sha256=parity_input.sha256(video),
        ffmpeg=tools["ffmpeg"], ffprobe=tools["ffprobe"], timeout_sec=300,
    ) as frames:
        rows = [{"pts_tick": frame.pts_ticks, "pixel_sha256": frame.pixel_sha256}
                for frame in frames]
    return {"frames": rows, "steps": {name: _decoding_steps(bundle / name, tools["ffmpeg"])
                                      for name in ("stills.mp4", "hud.mp4")}}


def _decoding_steps(video: Path, ffmpeg: str) -> dict[str, str]:
    """Tells the H.264 decoder apart from the colour conversion that follows it."""
    steps = {
        "decoded_pixel_sha256": "format=yuv420p",
        "converted_pixel_sha256": "format=bgr24",
        "exactly_converted_pixel_sha256":
            "scale=flags=bicubic+accurate_rnd+bitexact,format=bgr24",
    }
    return {name: hashlib.sha256(subprocess.run(
        [ffmpeg, "-v", "error", "-nostdin", "-i", str(video), "-vf", filters,
         "-frames:v", "10", "-f", "rawvideo", "pipe:1"],
        check=True, capture_output=True, timeout=120).stdout).hexdigest()
        for name, filters in steps.items()}


# --- readers ----------------------------------------------------------------------------


class PublicReaders:
    """The per-second readers that can run without the private reference pictures."""

    followers = 2
    digits: Path

    def __init__(self, _cache: Path) -> None:
        from valorant_ai_coach.knowledge import second_features
        from valorant_ai_coach.knowledge.ammo_reader import AmmoReader
        from valorant_ai_coach.knowledge.score_reader import ScoreReader

        with np.load(self.digits) as data:
            self.score = ScoreReader(data["timer"])
            self.ammo = AmmoReader(data["magazine"], data["reserve"])
        self.feed = second_features.FeedReaders(None)
        self.mask = second_features.motion_mask()

    def read(self, frame: ImageU8, after: list[ImageU8]) -> dict[str, Any]:
        from valorant_ai_coach.knowledge import second_features as features
        from valorant_ai_coach.knowledge.ammo_reader import AMMO_ROI
        from valorant_ai_coach.knowledge.top_bar import (
            read_top_bar,
            spike_icon_shape,
            spike_planted_indicator,
        )
        from valorant_ai_coach.temporal.screen_cues import barrier_pixels

        bar = features.crop(frame, features.TOP_BAR_ROI, 0.5)
        ammo = features.crop(frame, AMMO_ROI)
        top = read_top_bar(bar)
        return {
            "alive": [top.ally.alive, top.enemy.alive], "alive_consistent": top.consistent,
            "score": list(vars(self.score.read(bar)).values()),
            "timer": list(self.score.read_timer_scored(bar)),
            "planted": list(spike_planted_indicator(bar)),
            "spike_shape": list(spike_icon_shape(bar)),
            "magazine": list(vars(self.ammo.read(ammo)).values()),
            "reserve": list(vars(self.ammo.read_reserve(ammo)).values()),
            **self.feed.read(frame, after),
            "barrier": {key: value for key, value in barrier_pixels(frame).items()
                        if key != "map_signature"},
            "motion": [features.motion_features(frame, later, self.mask) for later in after],
        }


def same_pixels(bundle: Path, work: Path, _output: Path, _tools: dict[str, str]) -> Any:
    """The same readers on pictures that need no video decoder: only arithmetic can differ."""
    PublicReaders.digits = bundle / "digits.npz"
    readers = PublicReaders(work)
    scenes: dict[str, list[ImageU8]] = {}
    for path in sorted((bundle / "pictures").glob("*.png")):
        image = np.asarray(cv2.imread(str(path)), np.uint8)
        scenes.setdefault(path.stem.rpartition("_")[0], []).append(image)
    result = {name: {"pixel_sha256": [pixel_sha256(image) for image in images],
                     **readers.read(images[0], images[1:])} for name, images in scenes.items()}
    return json.loads(json.dumps(result))


def second_features(bundle: Path, work: Path, _output: Path, tools: dict[str, str]) -> Any:
    """One row a second, decoded by FFmpeg into raw frames."""
    from valorant_ai_coach.knowledge import second_features as features

    PublicReaders.digits = bundle / "digits.npz"
    features.Readers = PublicReaders  # type: ignore[assignment, misc]
    video, rows = bundle / "stills.mp4", work / "features.jsonl"
    features.extract(video, "PARITY", parity_input.sha256(video), rows, cache=work,
                     ffmpeg=tools["ffmpeg"], ffprobe=tools["ffprobe"], workers=2)
    return [json.loads(line) for line in rows.read_text(encoding="utf-8").splitlines()]


# --- whole analyses ---------------------------------------------------------------------


class PixelObserver:
    """Stands in for the private screen reader: measures the barrier, names nothing."""

    def __init__(self, _config: Path) -> None:
        self.fingerprint, self.bindings = "a" * 64, dict[str, Any]()

    def inspect(self, image: ImageU8) -> dict[str, Any]:
        from valorant_ai_coach.temporal.screen_cues import barrier_pixels

        return {"signals": [], "context": {}, "map_candidates": [],
                "raw": {"barrier": barrier_pixels(image)}}


def timeline(bundle: Path, work: Path, _output: Path, tools: dict[str, str]) -> Any:
    """The shared timeline: acquisition, panel measurements and export."""
    from valorant_ai_coach.temporal import independent_evaluation, screen_cues
    from valorant_ai_coach.temporal.lean_bundle import load_lean_bundle
    from valorant_ai_coach.temporal.media_tools import ENVIRONMENT
    from valorant_ai_coach.temporal.replay import personal_source_id

    os.environ[ENVIRONMENT["ffmpeg"]] = tools["ffmpeg"]
    os.environ[ENVIRONMENT["ffprobe"]] = tools["ffprobe"]
    video = bundle / "stills.mp4"
    digest = parity_input.sha256(video)
    source_id = personal_source_id(digest)
    screen_cues.ScreenCueObserver = PixelObserver  # type: ignore[assignment, misc]
    config = work / "reader_config.json"
    config.write_text("{}", encoding="utf-8")
    run = work / "timeline_run"
    run.mkdir()
    independent_evaluation.build_timeline(
        run, video=video, recording_id=source_id, source_sha256=digest,
        purpose="personal_analysis", options=independent_evaluation.FROZEN_OPTIONS,
        policy={"purpose": "personal_analysis", "recording": {
            "path": str(video), "source_id": source_id, "source_sha256": digest}},
        reader_config=config, workers=2,
        references={name: bundle / f"{name}.png"
                    for name in independent_evaluation.REFERENCE_NAMES},
    )
    bundle_data, _ = load_lean_bundle(run / "timeline" / "timeline_PRIVATE.json")
    return {
        "seconds": bundle_data["seconds"],
        **{name: json.loads((run / f"{name}_PRIVATE.json").read_text(encoding="utf-8"))
           for name in ("camera_panel", "spike_icon", "decimal_timer")},
    }


def application(bundle: Path, work: Path, _output: Path, tools: dict[str, str]) -> Any:
    """What the application does with a recording: HUD, Rounds, Facts, rules and storage."""
    from valorant_ai_coach.bootstrap import build_services
    from valorant_ai_coach.settings import AppSettings, SettingsStore

    services = build_services(SettingsStore(work / "settings.json"), settings=AppSettings(
        data_dir=work / "data", hud_mode="real", mock_ai=True,
        hud_layout_path=str(bundle / "hud_profile" / "hud_layout.json"),
        ffmpeg_path=tools["ffmpeg"], ffprobe_path=tools["ffprobe"]))
    result = services.pipeline.analyze_video(bundle / "hud.mp4", match_id=MATCH_ID)
    folder = result.analysis_json.parent
    return {
        "status": result.status, "errors": list(result.errors),
        "hud": json.loads((folder / "hud-analysis.json").read_text(encoding="utf-8")),
        "analysis": json.loads(result.analysis_json.read_text(encoding="utf-8")),
        "packages": services.repository.list_round_packages(MATCH_ID),
    }


def rules(_bundle: Path, _work: Path, _output: Path, _tools: dict[str, str]) -> Any:
    """Facts, rule candidates and decisions for the repository's synthetic Rounds."""
    from valorant_ai_coach.application import MockCoachAdapter, RoundAnalyzer
    from valorant_ai_coach.facts import FactBuilder
    from valorant_ai_coach.resources import resource_path
    from valorant_ai_coach.rules import DeterministicRuleEngine, RuleSelector
    from valorant_ai_coach.schema_validation import SchemaValidator

    analyzer = RoundAnalyzer(
        fact_builder=FactBuilder(),
        selector=RuleSelector(resource_path("config/rule_trigger_registry_v2.json")),
        rule_engine=DeterministicRuleEngine(), coach=MockCoachAdapter(),
        validator=SchemaValidator())
    result = {}
    for path in sorted((ROOT / "tests" / "cases").glob("*/input.json")):
        analysis = analyzer.analyze(json.loads(path.read_text(encoding="utf-8")))
        result[path.parent.name] = {
            "facts": analysis.round_package.get("derived_facts"),
            "candidates": [candidate.rule_id for candidate in analysis.candidates],
            "decisions": analysis.deterministic_decisions, "output": analysis.output}
    return result


STAGES: dict[str, Callable[[Path, Path, Path, dict[str, str]], Any]] = {
    "opencv_frames": opencv_frames, "ffmpeg_frames": ffmpeg_frames,
    "same_pixels": same_pixels, "second_features": second_features, "timeline": timeline,
    "application": application, "rules": rules,
}


def run_stage(name: str, bundle: Path, output: Path, tools: dict[str, str]) -> None:
    with tempfile.TemporaryDirectory(prefix="parity-", ignore_cleanup_errors=True) as folder:
        work = Path(folder).resolve()
        started = time.perf_counter()
        values = STAGES[name](bundle, work, output, tools)
        document = {"seconds": round(time.perf_counter() - started, 2),
                    "values": _plain(_plain(values, work), bundle)}
    (output / f"{name}.json").write_text(
        json.dumps(document, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
        encoding="utf-8")


def record(bundle: Path, output: Path, tools: dict[str, str]) -> bool:
    """Every stage in its own process; one that fails does not hide the others."""
    files = parity_input.verify(bundle)
    output.mkdir(parents=True)
    children = {
        name: subprocess.Popen([
            sys.executable, str(Path(__file__).resolve()), str(bundle), str(output),
            "--stage", name, *(part for tool, path in tools.items()
                               for part in (f"--{tool}", path))])
        for name in STAGES
    }
    codes = {name: child.wait() for name, child in children.items()}
    (output / "environment.json").write_text(json.dumps({
        "schema": SCHEMA, "input": files, "stages": codes,
        "environment": environment(**tools),
    }, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return not any(codes.values())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path, help="folder made by platform_parity_input.py")
    parser.add_argument("output", type=Path, help="new folder")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    parser.add_argument("--stage", choices=STAGES, help=argparse.SUPPRESS)
    args = parser.parse_args()
    tools = {name: shutil.which(getattr(args, name)) or getattr(args, name)
             for name in ("ffmpeg", "ffprobe")}
    if args.stage:
        run_stage(args.stage, args.bundle.resolve(), args.output.resolve(), tools)
        return 0
    return 0 if record(args.bundle.resolve(), args.output.resolve(), tools) else 1


if __name__ == "__main__":
    raise SystemExit(main())
