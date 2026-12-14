"""Inspect a bounded DEVELOPMENT native window; every output stays a candidate.

No FPS conversion, motion/peek label, enemy Fact, status Event or rule count is
created. Both integer-second endpoint pixels must reproduce the canonical index.
Fractional frames are a new acquisition, never claimed to be old full-pixel matches.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
from collections import Counter
from fractions import Fraction
from importlib import import_module
from pathlib import Path
from typing import Any, cast

import cv2
import numpy as np
from numpy.typing import NDArray

from valorant_ai_coach.hud.minimap_obscuration import inspect_minimap_obscuration
from valorant_ai_coach.recordings.catalog import RecordingCatalog
from valorant_ai_coach.temporal.evidence import freeze_native_sample
from valorant_ai_coach.temporal.relative_minimap_motion import relative_minimap_displacement
from valorant_ai_coach.video.native import decode_native_window
from valorant_ai_coach.visual.minimap_enemy_candidates import inspect_red_portraits
from valorant_ai_coach.visual.native_rule_readers import NativeRuleReaders, ReaderOptions

BASE = Fraction(1, 15360)
STEP = 3072


def read_bgr_bytes(raw: bytes) -> NDArray[np.uint8] | None:
    image = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
    return None if image is None else cast(NDArray[np.uint8], image)


def implementation_fingerprint() -> dict[str, str]:
    paths = {"probe": Path(__file__)}
    for name in ("visual.minimap_enemy_candidates", "temporal.relative_minimap_motion",
                 "hud.minimap_obscuration", "temporal.map_self_ring", "video.native",
                 "visual.native_rule_readers", "visual.enemy_portraits", "hud.status_badges",
                 "hud.native_ammo", "temporal.map_canonical_pass", "temporal.map_direct_recorder",
                 "knowledge.assets", "hud.status_shapes", "hud.native_template_ammo",
                 "knowledge.ammo_reader"):
        path = import_module(f"valorant_ai_coach.{name}").__file__
        if path is None:
            raise ValueError("Reader implementation is unavailable")
        paths[name] = Path(path)
    return {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in paths.items()}


def own_active(index: dict[str, Any], sec: int) -> bool:
    seconds = {r["timestamp"]: r for r in index["seconds"]}
    return all(
        (seconds.get(t, {}).get(key) or {}).get("value") == value
        and (seconds.get(t, {}).get(key) or {}).get("status") == "OBSERVED"
        for t in (sec, sec + 1)
        for key, value in (("camera_state", "SELF"), ("life_state", "ALIVE"),
                           ("round_state", "ACTIVE"))
    )


def require_private_new_output(output: Path) -> None:
    path = output.resolve()
    if any((parent / ".git").exists() for parent in (path, *path.parents)):
        raise ValueError("Keep native rule inputs outside Git")
    if path.exists():
        raise ValueError("A new private output directory is required")


def probe(*, catalog_path: Path, recording_id: str, index_path: Path, start: int,
          seconds: int, output: Path, normal_image: Path | None = None,
          normal_sample: str | None = None, reader_options: ReaderOptions | None = None,
          dense_native: bool = False) -> dict[str, Any]:
    if type(start) is not int or start < 0 or type(seconds) is not int or seconds not in (1, 2):
        raise ValueError("An integer start and a bounded 1/2-second window are required")
    catalog = RecordingCatalog(catalog_path)
    catalog.guard([recording_id], "development_analysis")
    recording = catalog.state.recordings[recording_id]
    if recording.split != "DEVELOPMENT":
        raise ValueError("Only current DEVELOPMENT recordings may be inspected")
    index_bytes = index_path.read_bytes()
    index = json.loads(index_bytes)
    if index["source"]["source_sha256"] != recording.source_sha256:
        raise ValueError("Native index and catalog source differ")
    readers = NativeRuleReaders(reader_options or ReaderOptions(),
                                source_sha256=recording.source_sha256,
                                timeline_sha256=index["input_sha256"], catalog=catalog)
    canonical: dict[int, str] = {}
    for native_row in index["native_frames"].values():
        sample = native_row["sample"]
        if (sample["native_time_base"] != str(BASE)
                or sample["source_sha256"] != recording.source_sha256):
            continue
        tick, pixels = int(sample["native_pts_tick"]), sample["native_pixel_sha256"]
        if tick in canonical and canonical[tick] != pixels:
            raise ValueError("Conflicting canonical pixels at one native PTS")
        canonical[tick] = pixels
    endpoints = (start * 15360, (start + seconds) * 15360)
    if not all(tick in canonical for tick in endpoints):
        raise ValueError("Both original canonical endpoint pixels are required")
    require_private_new_output(output)
    video = next((catalog.local_path(v["path"]) for v in recording.locations.values()
                  if catalog.local_path(v["path"]).is_file()), None)
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if video is None or ffmpeg is None or ffprobe is None:
        raise ValueError("The original video, FFmpeg and ffprobe are required")
    if (normal_image is None) != (normal_sample is None):
        raise ValueError("A normal image requires its original canonical sample")
    normal: NDArray[np.uint8] | None = None
    normal_reference = None
    if normal_image is not None:
        original = index["native_frames"].get(normal_sample, {})
        sample = freeze_native_sample(original["sample"])
        if (sample["source_sha256"] != recording.source_sha256
                or not own_active(index, math.floor(
                    int(sample["native_pts_tick"]) * Fraction(sample["native_time_base"])))
                or original.get("camera", {}).get("value") != "SELF"
                or original.get("life", {}).get("value") != "ALIVE"):
            raise ValueError("Normal reference must be this source's observed own-live frame")
        raw_normal = normal_image.read_bytes()
        normal = read_bgr_bytes(raw_normal)
        if (normal is None or normal.shape != (1080, 1920, 3)
                or hashlib.sha256(normal.tobytes()).hexdigest() != sample["native_pixel_sha256"]):
            raise ValueError("Original normal reference pixels required")
        normal_reference = {"sample": sample, "native_path": "frames/normal.png",
                            "encoded_sha256": hashlib.sha256(raw_normal).hexdigest()}
    pins = implementation_fingerprint()
    decoder_sha = hashlib.sha256(Path(ffmpeg).read_bytes()).hexdigest()
    output.mkdir(parents=True, mode=0o700)
    (output / "frames").mkdir(mode=0o700)
    if normal_reference is not None:
        (output / "frames/normal.png").write_bytes(raw_normal)
    catalog.record_exposure(recording_id, "development_use", "bounded native rule input probe")
    rows, pairs = [], []
    counts: Counter[str] = Counter()
    previous: tuple[int, NDArray[np.uint8]] | None = None
    with decode_native_window(
        video, start_sec=start, end_sec=start + seconds,
        source_video_sha256=recording.source_sha256, ffmpeg=ffmpeg, ffprobe=ffprobe,
        max_png_bytes=512 * 1024 * 1024,
    ) as frames:
        by_tick = {f.pts_ticks: f for f in frames if f.time_base == BASE}
        if not all(tick in by_tick and by_tick[tick].pixel_sha256 == canonical[tick]
                   for tick in endpoints):
            raise ValueError("Original canonical endpoint pixels were not reproduced")
        for frame in frames:
            if frame.time_base != BASE or (not dense_native and frame.pts_ticks % STEP):
                continue
            raw = frame.path.read_bytes()
            image = read_bgr_bytes(raw)
            if (hashlib.sha256(raw).hexdigest() != frame.encoded_sha256 or image is None
                    or image.shape != (1080, 1920, 3)
                    or hashlib.sha256(image.tobytes()).hexdigest() != frame.pixel_sha256):
                raise ValueError("Native decoded frame changed")
            original = canonical.get(frame.pts_ticks)
            if original is not None and original != frame.pixel_sha256:
                raise ValueError("A canonical native frame differs")
            relative = f"frames/native-{frame.pts_ticks}.png"
            (output / relative).write_bytes(raw)
            eligible = own_active(index, math.floor(frame.time_sec))
            row: dict[str, Any] = {
                "native_pts_tick": frame.pts_ticks, "native_time_base": str(BASE),
                "native_epoch": frame.source_epoch, "native_path": relative,
                "encoded_sha256": frame.encoded_sha256,
                "native_pixel_sha256": frame.pixel_sha256,
                "canonical_full_pixel_match": None if original is None else True,
                "bracketing_own_live_active_observed": eligible,
                "native_camera_state": "UNVERIFIED", "motion_state": "UNKNOWN",
            }
            if eligible:
                row.update(readers.inspect(image))
                if normal is None:
                    normal = image
                roi = image[48:475, 20:475]
                row["red_portraits"] = inspect_red_portraits(roi)
                row["map_obscuration"] = inspect_minimap_obscuration(normal, image)
                counts["red_portrait_proposals"] += row["red_portraits"]["passing_pixel_checks"]
                counts["obscuration_candidates"] += row["map_obscuration"]["status"] == "CANDIDATE"
                if frame.pts_ticks % STEP == 0:
                    if previous is not None and frame.pts_ticks - previous[0] == STEP:
                        motion = relative_minimap_displacement(previous[1], roi)
                        pairs.append({"before_tick": previous[0], "after_tick": frame.pts_ticks,
                                      "measurement": motion})
                        counts[f"motion_{motion['status'].lower()}"] += 1
                    previous = (frame.pts_ticks, roi)
            else:
                row["reason"] = "not_bracketing_own_live_active_observed"
                counts["ineligible_frames"] += 1
                previous = None
            rows.append(row)
    if implementation_fingerprint() != pins:
        raise ValueError("Reader implementation changed during the probe")
    if hashlib.sha256(Path(ffmpeg).read_bytes()).hexdigest() != decoder_sha:
        raise ValueError("Native decoder changed during the probe")
    report = {
        "schema": "development_native_rule_input_probe_v1", "recording_id": recording_id,
        "source_sha256": recording.source_sha256, "timeline_sha256": index["input_sha256"],
        "index_sha256": hashlib.sha256(index_bytes).hexdigest(),
        "decoder_sha256": decoder_sha, "implementation_sha256": pins,
        "optional_reader_input_sha256": readers.input_pins,
        "sampling": "all_native_frames" if dense_native else "native_0.2_second_points",
        "normal_reference": normal_reference,
        "qualification": "development_only", "formal_outputs": 0,
        "independently_qualified": 0, "native_camera_qualification": "UNVERIFIED",
        "motion_state": "UNKNOWN", "enemy_spotted_count": None,
        "disadvantageous_effect_active": None, "continuous_path_inferred": False,
        "counts": dict(counts), "frames": rows, "relative_displacements": pairs,
    }
    (output / "report_PRIVATE.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return {"frames": len(rows), **dict(counts), "formal_outputs": 0}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("catalog", "index", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--recording", required=True)
    parser.add_argument("--start", type=int, required=True)
    parser.add_argument("--seconds", type=int, choices=(1, 2), default=1)
    parser.add_argument("--normal-image", type=Path)
    parser.add_argument("--normal-sample")
    parser.add_argument("--dense-native", action="store_true",
                        help="Retain every native frame for shot/peek review (still unqualified)")
    for name in ("enemy-assets", "enemy-report", "enemy-atlas", "tesseract", "status-fast",
                 "status-best", "ammo-model", "status-shapes", "ammo-templates"):
        parser.add_argument(f"--{name}", type=Path)
    args = parser.parse_args()
    print(json.dumps(probe(catalog_path=args.catalog, recording_id=args.recording,
                           index_path=args.index, start=args.start,
                           seconds=args.seconds, output=args.output,
                           normal_image=args.normal_image, normal_sample=args.normal_sample,
                           dense_native=args.dense_native,
                           reader_options=ReaderOptions(
                               enemy_assets=args.enemy_assets, enemy_report=args.enemy_report,
                               enemy_atlas=args.enemy_atlas, tesseract=args.tesseract,
                               status_fast=args.status_fast, status_best=args.status_best,
                               ammo_model=args.ammo_model, status_shapes=args.status_shapes,
                               ammo_templates=args.ammo_templates))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
