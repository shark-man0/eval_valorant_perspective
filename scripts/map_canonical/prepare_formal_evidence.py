"""Restore exact native parents of corroborated Map holds/changes, DEVELOPMENT only.

This prepares evidence, not formal Events. The evaluation's explicit Map option
still requires an accepted review bound to these exact report/candidate files.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

import cv2

from valorant_ai_coach.facts.map_position_promotion import load_candidates_for_evaluation
from valorant_ai_coach.recordings.catalog import RecordingCatalog
from valorant_ai_coach.temporal.camera_panel import decode_samples
from valorant_ai_coach.temporal.map_timeline_report import bind_map_timeline
from valorant_ai_coach.temporal.replay import file_sha


def prepare(*, catalog_path: Path, recording_id: str, index_path: Path,
            report_path: Path, candidates_path: Path, output: Path) -> dict[str, Any]:
    catalog = RecordingCatalog(catalog_path)
    catalog.guard([recording_id], "development_analysis")
    recording = catalog.state.recordings[recording_id]
    if recording.split != "DEVELOPMENT":
        raise ValueError("Native Map evidence may only use current DEVELOPMENT recordings")
    index = json.loads(index_path.read_text(encoding="utf-8"))
    if index["source"]["source_sha256"] != recording.source_sha256:
        raise ValueError("Catalog and native index name different sources")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    bind_map_timeline(report, index["input_sha256"], {
        "source": index["source"], "qualification": "development_only", "formal_outputs": 0,
        "seconds": index["seconds"], "native_frames": index["native_frames"],
    })
    candidates = load_candidates_for_evaluation(
        candidates_path, report_path, index["input_sha256"])
    supported = {ref for p in candidates["positions"]
                 if p.get("eligible") is True and p.get("support_detail") == "corroborated"
                 for ref in p["evidence_refs"]}
    wanted = {ref.removeprefix("sample:") for event in candidates["events"]
              if event["type"] in {"position_hold", "position_change"}
              and event["evidence_refs"] and set(event["evidence_refs"]) <= supported
              for ref in event["evidence_refs"]}
    source = next((catalog.local_path(location["path"])
                   for location in recording.locations.values()
                   if catalog.local_path(location["path"]).is_file()), None)
    if source is None or file_sha(source) != recording.source_sha256:
        raise ValueError("The original catalog video bytes are required")
    resolved = output.resolve()
    if any((parent / ".git").exists() for parent in [resolved, *resolved.parents]):
        raise ValueError("Keep native Map evidence outside Git")
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    catalog.record_exposure(recording_id, "development_use", "formal Map native evidence")
    samples = [index["native_frames"][key]["sample"] for key in sorted(wanted)]
    frames: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for sample, image in decode_samples(source, samples, missing):
        if image.shape != (1080, 1920, 3):
            raise ValueError("The reviewed native 1080p Map geometry is required")
        key = sample["sample_sha256"]
        roi = image[48:475, 20:475]
        native_name, roi_name = f"native-{key}.png", f"roi-{key}.png"
        for name, pixels in ((native_name, image), (roi_name, roi)):
            ok, encoded = cv2.imencode(".png", pixels)
            if not ok:
                raise OSError("Native Map evidence could not be encoded")
            (output / name).write_bytes(encoded.tobytes())
        frames.append({"sample_sha256": key, "native_path": native_name, "roi_path": roi_name,
                       "full_pixel_sha256": hashlib.sha256(image.tobytes()).hexdigest(),
                       "roi_pixel_sha256": hashlib.sha256(roi.tobytes()).hexdigest()})
    receipt = {"schema": "formal_map_native_evidence_v1",
               "source_sha256": recording.source_sha256,
               "timeline_sha256": index["input_sha256"],
               "report_sha256": file_sha(report_path),
               "candidates_sha256": file_sha(candidates_path),
               "index": {"path": str(index_path.resolve()), "sha256": file_sha(index_path)},
               "frames_directory": ".", "frames": frames,
               "requested_frames": len(wanted), "missing_samples": missing,
               "formal_outputs": 0}
    (output / "evidence_PRIVATE.json").write_text(
        json.dumps(receipt, indent=2), encoding="utf-8")
    return {"requested": len(wanted), "restored": len(frames), "missing": len(missing),
            "formal_outputs": 0}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("catalog", "index", "report", "candidates", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--recording", required=True)
    args = parser.parse_args(argv)
    result = prepare(catalog_path=args.catalog, recording_id=args.recording,
                     index_path=args.index, report_path=args.report,
                     candidates_path=args.candidates, output=args.output)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
