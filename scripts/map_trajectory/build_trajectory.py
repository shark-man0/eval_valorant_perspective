"""Score stored marker candidates, track them at 5 Hz and rebuild the 1 Hz canonical report.

Development only. Inputs are one recording's ``extract_candidates.py`` windows, the
earlier canonical report and records (registration modes, Map library witnesses), the
atlas, the canonical index and a marker model. Outputs:

- ``--trajectory``: every own-live 5 Hz frame with its tracked candidate, the measured
  flag, the registration used and reference coordinates (``development_map_trajectory_v1``);
- ``--report``: a ``development_recorder_map_path_v1`` report for the same canonical
  samples as before, where each whole second takes the trajectory's measured position at
  that very frame. A Map library witness more than 6 minimap pixels away makes the second
  abstain; a library-only position of the earlier report is kept.

Nothing is interpolated and nothing is qualified.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from collections import Counter
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from valorant_ai_coach.temporal.map_canonical_pass import (
    RegistrationModes,
    _atlas_mask,
    build_report,
    to_reference,
)
from valorant_ai_coach.temporal.map_self_marker import (
    MarkerModel,
    patch_features,
    refine_centre,
)
from valorant_ai_coach.temporal.map_self_trajectory import (
    VERSION,
    Frame,
    TrackRules,
    summarize,
    track,
)

TICKS_PER_SECOND = 15360
QUARTER = (113, 106)  # stored floor mask: (455 // 4, 427 // 4)


def load_windows(directory: Path) -> dict[str, np.ndarray]:
    parts = [np.load(p) for p in sorted(directory.glob("w*.npz")) if ".tmp" not in p.name]
    if not parts or not (directory / "done").exists():
        raise SystemExit(f"Unfinished candidate extraction: {directory}")
    merged = {key: np.concatenate([p[key] for p in parts]) for key in
              ("ticks", "floors", "counts", "centres", "patches", "roi_hash_match")}
    order = np.argsort(merged["ticks"], kind="stable")
    return {key: value[order] for key, value in merged.items()}


def quarter_iou(floor_bits: np.ndarray, placed: np.ndarray) -> float:
    floor = np.unpackbits(floor_bits)[:QUARTER[0] * QUARTER[1]].reshape(QUARTER[1], QUARTER[0])
    union = int((floor | placed).sum())
    return float((floor & placed).sum()) / union if union else 0.0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--candidates", type=Path, required=True)
    parser.add_argument("--canonical-report", type=Path, required=True)
    parser.add_argument("--records", type=Path, required=True)
    parser.add_argument("--atlas", type=Path, required=True)
    parser.add_argument("--index", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--knowledge", type=Path, required=True)
    parser.add_argument("--trajectory", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--rules", default="{}", help="JSON overrides of TrackRules")
    args = parser.parse_args(argv)
    rules = TrackRules(**json.loads(args.rules))

    meta = json.loads((args.candidates / "meta.json").read_text(encoding="utf-8"))
    index = json.loads(args.index.read_text(encoding="utf-8"))
    old = json.loads(args.canonical_report.read_text(encoding="utf-8"))
    records = json.loads(args.records.read_text(encoding="utf-8"))
    if not (meta["timeline_sha256"] == index["input_sha256"] == old["timeline_sha256"]):
        raise SystemExit("Candidates, index and canonical report name different timelines")
    data = load_windows(args.candidates)
    model = MarkerModel.load(args.model)

    # Scores of every stored candidate.
    rows, where = [], []
    for f, count in enumerate(data["counts"]):
        for c in range(int(count)):
            rows.append(patch_features(data["patches"][f, c], float(data["centres"][f, c, 2])))
            where.append((f, c))
    scores = model.score(np.asarray(rows, np.float32)) if rows else np.zeros(0, np.float32)
    per_frame: list[list[tuple[float, float, float]]] = [[] for _ in data["counts"]]
    for (f, c), score in zip(where, scores, strict=True):
        x, y, _ = data["centres"][f, c]
        per_frame[f].append((float(x), float(y), float(score)))

    # Registration: the earlier report's modes, verified per frame on the stored floor.
    observation = next(o for segment in old["segments"] for o in segment)
    map_id, reference_sha = observation["map_id"], observation["reference_sha256"]
    atlas = cv2.imread(str(args.atlas), cv2.IMREAD_UNCHANGED)
    if atlas is None:
        raise SystemExit("Atlas could not be read")
    if hashlib.sha256(args.atlas.read_bytes()).hexdigest() != old["canonical_pass"].get(
            "atlas_sha256", hashlib.sha256(args.atlas.read_bytes()).hexdigest()):
        raise SystemExit("Atlas differs from the canonical report's")
    modes = RegistrationModes(map_id, reference_sha, _atlas_mask(np.asarray(atlas, np.uint8)))
    for mode in old["canonical_pass"]["registration_modes"]:
        modes.modes.append(np.asarray(mode["matrix"], np.float64))
        modes.support.append(int(mode["support"]))
    quarter = np.diag([0.25, 0.25, 1.0])
    placed = [cv2.warpPerspective(modes.atlas_mask, quarter @ m, QUARTER,
                                  flags=cv2.INTER_NEAREST) for m in modes.modes]
    verified: list[int | None] = []
    for bits in data["floors"]:
        ious = [quarter_iou(bits, p) for p in placed]
        order = sorted(range(len(ious)), key=lambda i: -ious[i])
        runner = ious[order[1]] if len(order) > 1 else 0.0
        ok = ious and ious[order[0]] >= 0.35 and ious[order[0]] - runner >= 0.10
        verified.append(order[0] if ok else None)

    knowledge = {row[0]: row for row in json.loads(args.knowledge.read_text(
        encoding="utf-8"))["maps"]}
    reference_px_per_m = abs(knowledge[map_id][4]) * 100 * 1024
    scale = [math.sqrt(abs(np.linalg.det(m[:2, :2]))) for m in modes.modes]
    typical = float(np.median(scale)) if scale else 0.404
    frames = [Frame(int(t), per_frame[i], reference_px_per_m * typical)
              for i, t in enumerate(data["ticks"])]
    tracked = track(frames, int(meta["step_ticks"]), rules)

    # A gap-free run has one placement: its verified frames vote; unverified frames follow.
    by_segment: dict[int, Counter[int]] = {}
    for row in tracked:
        mode = verified[row["index"]]
        if mode is not None:
            by_segment.setdefault(row["segment"], Counter())[mode] += 1
    out_rows = []
    counts: Counter[str] = Counter()
    for row in tracked:
        f = row["index"]
        tick = int(data["ticks"][f])
        votes = by_segment.get(row["segment"])
        mode = verified[f] if verified[f] is not None else (
            votes.most_common(1)[0][0] if votes else None)
        item = {"native_pts_tick": tick, "second": tick // TICKS_PER_SECOND,
                "measured": row["measured"], "registration_mode": mode,
                "registration": "frame" if verified[f] is not None else (
                    "run" if mode is not None else None)}
        counts["frames"] += 1
        if row["candidate"] is not None:
            item.update(roi_px=row["roi_px"], score=round(row["score"], 4), link=row["link"],
                        run=row["run"])
        if row["measured"]:
            # The tracked candidate's centre, refined to sub-pixel precision.
            dx, dy = refine_centre(data["patches"][f, row["candidate"]])
            item["roi_px"] = [round(row["roi_px"][0] + dx, 2), round(row["roi_px"][1] + dy, 2)]
            item["candidate_px"] = row["roi_px"]
        if row["measured"] and mode is not None:
            item["map_reference_px"] = [round(v, 2) for v in to_reference(
                modes.modes[mode], item["roi_px"])]
            counts["measured"] += 1
        elif row["measured"]:
            item["measured"] = False
            counts["measured_without_registration"] += 1
        out_rows.append(item)
    summary = summarize(tracked)
    summary.update({"frames_registered": sum(r["registration_mode"] is not None
                                             for r in out_rows),
                    "measured_registered": counts["measured"],
                    "roi_hash_checked": int((data["roi_hash_match"] >= 0).sum()),
                    "roi_hash_equal": int((data["roi_hash_match"] == 1).sum())})
    trajectory = {
        "schema": VERSION, "qualified": False, "formal_outputs": 0,
        "interpolated": False, "timeline_sha256": index["input_sha256"],
        "source_sha256": meta["source_sha256"], "map_id": map_id,
        "reference_sha256": reference_sha, "step_ticks": meta["step_ticks"],
        "model_sha256": model.sha256, "rules": rules.__dict__,
        "summary": summary, "frames": out_rows,
    }
    args.trajectory.write_text(json.dumps(trajectory, separators=(",", ":")),
                               encoding="utf-8")

    # 1 Hz report on the same canonical samples.
    at_tick = {r["native_pts_tick"]: r for r in out_rows}
    samples = index["native_frames"]
    fused: dict[str, dict[str, Any]] = {}
    tally: Counter[str] = Counter()
    for key, record in records.items():
        tick = int(samples[key]["sample"]["native_pts_tick"])
        found = at_tick.get(tick)
        new = dict(record)
        library = [p["roi_px"] for p in record.get("library", [])]
        if found is not None and found.get("map_reference_px"):
            row = found
            near = [p for p in library if math.dist(p, row["roi_px"]) <= 6]
            if library and not near:
                new["chosen"], new["conflict"] = None, True
                tally["conflict_with_library"] += 1
            else:
                new["chosen"] = {"method": "self_marker_track",
                                 "map_reference_px": row["map_reference_px"],
                                 "roi_px": row["roi_px"],
                                 "methods_agreeing": sorted(
                                     {"self_marker_track"} | ({"map_library_rim"} if near
                                                              else set()))}
                if record.get("registration") is None:
                    new["registration"] = {"kind": "trajectory_mode",
                                           "mode": row["registration_mode"]}
                tally["track"] += 1
        else:
            chosen = record.get("chosen")
            if chosen and "self_ring" in chosen.get("methods_agreeing", []):
                if chosen["methods_agreeing"] == ["self_ring"]:
                    new["chosen"] = None
                    tally["ring_only_not_tracked"] += 1
                else:
                    new["chosen"] = {**chosen, "method": "map_library_rim",
                                     "methods_agreeing": ["map_library_rim"]}
                    tally["library_kept"] += 1
            elif chosen:
                tally["library_kept"] += 1
        fused[key] = new
    receipt = old["canonical_pass"]["decode_receipt_sha256"]
    provenance = {key: value for key, value in old["canonical_pass"].items()
                  if key not in {"version", "ring_method", "ring_parameters_sha256",
                                 "decode_receipt_sha256", "registration_modes", "counts",
                                 "continuous_time_assumed"}}
    provenance.update(trajectory_sha256=hashlib.sha256(args.trajectory.read_bytes()).hexdigest(),
                      marker_model_sha256=model.sha256, fusion=dict(tally))
    report = build_report({"seconds": index["seconds"], "native_frames": samples},
                          index["input_sha256"], fused, modes, receipt_sha256=receipt,
                          provenance=provenance)
    args.report.write_text(json.dumps(report, separators=(",", ":")), encoding="utf-8")
    print(json.dumps({"summary": summary, "fusion": dict(tally),
                      "positions": report["canonical_pass"]["counts"].get("positions", 0),
                      "own_live": report["canonical_pass"]["counts"].get(
                          "own_live_frames_measured", 0)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
