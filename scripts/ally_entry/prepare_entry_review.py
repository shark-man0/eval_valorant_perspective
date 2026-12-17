"""Prepare and pin a blind review of ally entry candidates (development only).

``prepare`` reads finished ally bundles (``detect_recording.py`` with
``--overlay-out``) and their canonical crop folders, and writes a NEW private
directory with:

* ``crop-NNN.png``: the original canonical minimap crop of both crossing ends of
  every entry candidate (no candidate is left out);
* ``sheet-NNN.png``: the same crop enlarged with a coordinate grid and nothing
  from the reader drawn on it, for blind labelling;
* ``cohort.json``, ``frozen.json``, ``scoring.json``, ``labels_template.json``.

Label every ally marker you can see on each sheet (crop pixel coordinates and a
portrait key that stays the same for the same ally on another sheet), WITHOUT
opening the bundles or any reader output, then run ``pin`` with the filled
labels file. ``pin`` writes the label pin and the ``reviewed_ally_entry_v1``
manifest that ``timeline_evaluation evaluate --formal-ally-entry`` consumes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from valorant_ai_coach.ally_entry.minimap_markers import MarkerParameters
from valorant_ai_coach.facts.ally_entry_review import (
    MATCH_DISTANCE_PX,
    QUALITY_TARGET,
    SCHEMA,
    reader_fingerprints,
)

SHEET_SCALE = 3
GRID_PX = 25


def _ref(path: Path, base: Path) -> dict[str, str]:
    return {"path": str(path.resolve().relative_to(base.resolve())),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _write(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def _sheet(roi: np.ndarray) -> np.ndarray:
    big = cv2.resize(roi, None, fx=SHEET_SCALE, fy=SHEET_SCALE,
                     interpolation=cv2.INTER_NEAREST)
    height, width = roi.shape[:2]
    for x in range(0, width, GRID_PX):
        cv2.line(big, (x * SHEET_SCALE, 0), (x * SHEET_SCALE, big.shape[0]), (90, 90, 90), 1)
        cv2.putText(big, str(x), (x * SHEET_SCALE + 2, 12), cv2.FONT_HERSHEY_SIMPLEX, .35,
                    (255, 255, 255), 1)
    for y in range(0, height, GRID_PX):
        cv2.line(big, (0, y * SHEET_SCALE), (big.shape[1], y * SHEET_SCALE), (90, 90, 90), 1)
        cv2.putText(big, str(y), (2, y * SHEET_SCALE + 12), cv2.FONT_HERSHEY_SIMPLEX, .35,
                    (255, 255, 255), 1)
    return big


def prepare(args: argparse.Namespace) -> int:
    out: Path = args.output
    out.mkdir(parents=True, exist_ok=False)
    cohort: list[dict[str, Any]] = []
    bindings = []
    recordings: dict[str, str] = {}
    for spec in args.source:
        rid = spec.split("=", 1)[0]
        bundle_path, decode, overlay = (Path(p) for p in spec.split("=", 1)[1].split(","))
        bundle = json.loads(bundle_path.read_bytes())
        if bundle.get("development_run", {}).get("recording_id") != rid:
            raise SystemExit(f"{bundle_path} is not the bundle of {rid}")
        recordings[rid] = bundle["source_sha256"]
        local_bundle = out / f"bundle-{rid}.json"
        shutil.copyfile(bundle_path, local_bundle)
        local_overlay = None
        if bundle["development_run"]["static_teal_overlay"]["sha256"] is not None:
            local_overlay = out / f"overlay-{rid}.npy"
            shutil.copyfile(overlay, local_overlay)
        bindings.append((rid, bundle["source_sha256"], local_bundle, local_overlay))
        observations = {o["observation_id"]: o for o in bundle["observations"]}
        roles: dict[str, list[dict[str, str]]] = {}
        for candidate in bundle["entry_candidates"]:
            for field, role in (("before_observation_id", "entry_before"),
                                ("after_observation_id", "entry_after")):
                key = observations[candidate[field]]["sample_sha256"]
                roles.setdefault(key, []).append(
                    {"candidate_id": candidate["candidate_id"], "role": role})
        for key in sorted(roles, key=lambda k: hashlib.sha256(
                f"{rid}:{k}".encode("utf-8")).hexdigest()):  # noqa: UP012
            index = len(cohort)
            crop = decode / "crops" / f"{key}.png"
            target = out / f"crop-{index:03d}.png"
            shutil.copyfile(crop, target)
            roi = cv2.imdecode(np.frombuffer(target.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
            ok, encoded = cv2.imencode(".png", _sheet(roi))
            if not ok:
                raise SystemExit("could not write a label sheet")
            (out / f"sheet-{index:03d}.png").write_bytes(encoded.tobytes())
            cohort.append({"index": index, "recording_id": rid, "sample_sha256": key,
                           "roi_pixel_sha256": hashlib.sha256(roi.tobytes()).hexdigest(),
                           "entry_roles": roles[key]})
    _write(out / "cohort.json", cohort)
    _write(out / "frozen.json", {"marker_parameters_sha256": MarkerParameters().sha256(),
                                 "reader_pins": reader_fingerprints()})
    frozen = hashlib.sha256((out / "frozen.json").read_bytes()).hexdigest()
    _write(out / "scoring.json", {"distance_px": MATCH_DISTANCE_PX,
                                  "precision_target_wilson95_lower": QUALITY_TARGET,
                                  "frozen_model_protocol_sha256": frozen})
    _write(out / "labels_template.json", {
        "label_source": "ai_visual", "status": "provisional", "model_outputs_inspected": False,
        "annotations": {str(row["index"]): {"ally_markers": [], "unknown_boxes": [],
                                            "frame_unknown": False, "label_source": "ai_visual"}
                        for row in cohort}})
    _write(out / "sources.json", {"development_recordings": recordings, "bindings": [
        {"recording_id": rid, "source_sha256": sha, "bundle": str(b.name),
         "overlay": None if o is None else str(o.name)} for rid, sha, b, o in bindings]})
    print(json.dumps({"frames": len(cohort), "sources": len(bindings)}))
    return 0


def pin(args: argparse.Namespace) -> int:
    out: Path = args.output
    labels = json.loads(args.labels.read_bytes())
    cohort_ref = _ref(out / "cohort.json", out)
    scoring_ref = _ref(out / "scoring.json", out)
    frozen_ref = _ref(out / "frozen.json", out)
    labels["cohort_sha256"] = cohort_ref["sha256"]
    labels["scoring_protocol_sha256"] = scoring_ref["sha256"]
    if labels.get("model_outputs_inspected") is not False:
        raise SystemExit("labels must state model_outputs_inspected=false")
    _write(out / "labels.json", labels)
    labels_ref = _ref(out / "labels.json", out)
    _write(out / "label_pin.json", {
        "model_protocol_sha256": frozen_ref["sha256"], "labels_sha256": labels_ref["sha256"],
        "cohort_sha256": cohort_ref["sha256"], "scoring_protocol_sha256": scoring_ref["sha256"],
        "model_outputs_inspected_before_pin": False})
    sources = json.loads((out / "sources.json").read_bytes())
    _write(out / "manifest.json", {
        "schema": SCHEMA, "label_source": labels["label_source"], "status": "provisional",
        "independently_qualified": 0,
        "development_recordings": sources["development_recordings"],
        "frozen_protocol": frozen_ref, "scoring_protocol": scoring_ref, "cohort": cohort_ref,
        "labels": labels_ref, "label_pin": _ref(out / "label_pin.json", out),
        "crops_directory": ".",
        "bindings": [{"recording_id": b["recording_id"], "source_sha256": b["source_sha256"],
                      "bundle": _ref(out / b["bundle"], out),
                      "overlay": None if b["overlay"] is None else _ref(out / b["overlay"], out)}
                     for b in sources["bindings"]]})
    print(json.dumps({"manifest": str(out / "manifest.json")}))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--source", action="append", required=True,
                   help="RECORDING_ID=BUNDLE.json,DECODE_DIR,OVERLAY.npy")
    p.add_argument("--output", type=Path, required=True, help="new private directory")
    q = sub.add_parser("pin")
    q.add_argument("--output", type=Path, required=True, help="the prepared directory")
    q.add_argument("--labels", type=Path, required=True, help="filled labels file")
    args = parser.parse_args(argv)
    return prepare(args) if args.command == "prepare" else pin(args)


if __name__ == "__main__":
    raise SystemExit(main())
