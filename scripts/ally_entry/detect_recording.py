"""Read ally markers from one DEVELOPMENT recording's canonical minimap crops.

Development only: the bundle says qualified=false and formal_outputs=0. Reads no video.
It uses the pixel-verified minimap crops of the canonical pass, the 1-second timeline
index, the canonical report's registration modes, the zone registry, the callout cells
and the confirmed Rounds of the match evaluation. Only own-live samples (SELF/ALIVE
observed on the frame and both bracketing seconds) inside a confirmed Round are read.

The recording must be a DEVELOPMENT recording authorised for development in the
catalog; anything else is refused before a file of it is opened.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from valorant_ai_coach.ally_entry.crossing import CrossingConfig, find_entries
from valorant_ai_coach.ally_entry.detector import FrameInput
from valorant_ai_coach.ally_entry.minimap_markers import MarkerParameters, static_teal_overlay
from valorant_ai_coach.ally_entry.models import (
    Abstention,
    MarkerObservation,
    OutputBundle,
    RegistrationMethod,
    ZoneStatus,
)
from valorant_ai_coach.ally_entry.pixel_detector import (
    FrameRegistration,
    MinimapMarkerDetector,
    RecorderReference,
)
from valorant_ai_coach.ally_entry.static_fixtures import (
    FixtureParameters,
    find_fixtures,
    near_fixture,
)
from valorant_ai_coach.ally_entry.tracking import associate
from valorant_ai_coach.facts.map_position_promotion import (
    CalloutCells,
    _site_place,
    _Zones,
    zone_role,
)
from valorant_ai_coach.temporal.map_canonical_pass import (
    ROI_1080P,
    RegistrationModes,
    own_live_samples,
)
from valorant_ai_coach.temporal.map_self_ring import read_self_ring

TIME_BASE = "1/15360"
TICKS_PER_SECOND = 15360
SITE_ZONE_IDS = frozenset({"site_A", "site_B", "site_C"})
ZONE_MARGIN_M = 1.25  # same zone boundary margin as map_position_promotion


def _load(path: Path) -> Any:
    return json.loads(path.read_bytes().decode("utf-8"))


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def admitted(catalog: Path, recording_id: str) -> dict[str, Any]:
    rows = _load(catalog)["recordings"]
    row = next((r for r in rows if r["recording_id"] == recording_id), None)
    if row is None or row.get("split") != "DEVELOPMENT" or not row.get("development_authorised"):
        raise SystemExit(f"{recording_id} is not an authorised DEVELOPMENT recording")
    return {"recording_id": recording_id, "split": row["split"],
            "source_sha256": row["source_sha256"]}


def confirmed_rounds(evaluation: dict[str, Any]) -> list[tuple[int, float, float]]:
    rows = evaluation["formal_promotion"]["rounds"]
    return [(int(r["round_no"]), float(r["start"]["time_sec"]), float(r["end"]["time_sec"]))
            for r in rows if r.get("start") and r.get("end")]


class ZoneReader:
    """Inside a site / outside / unknown, with the same Zones and margin as the promotion."""

    def __init__(self, registry: dict[str, Any], cells: CalloutCells | None,
                 reference_sha256: str, margin_px: float) -> None:
        polygons = {m["reference_sha256"]: m["polygons"] for m in registry["maps"]}
        self._zones = _Zones(polygons)
        self._cells = cells
        self._reference = reference_sha256
        self._margin = margin_px

    def __call__(self, point: tuple[float, float]) -> tuple[ZoneStatus, str | None]:
        position: dict[str, Any] = {}
        status, name, _ = self._zones.classify(
            {"reference_sha256": self._reference, "map_reference_px": list(point)},
            self._margin)
        position["zone_status"] = status
        if name:
            position["zone_role"], position["zone_site"] = zone_role(name)
        callout = None
        if self._cells is not None:
            c_status, callout, _ = self._cells.classify(point, self._margin)
            position["callout_zone_status"] = c_status
            if callout:
                position["callout_zone_role"], position["callout_site"] = zone_role(callout)
        place, letter = _site_place(position)
        if place == "site" and letter:
            return ZoneStatus.INSIDE_SITE, f"site_{letter}"
        if place == "outside":
            return ZoneStatus.OUTSIDE_SITE, callout or name or "outside"
        return ZoneStatus.UNKNOWN, None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--recording", required=True)
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--index", type=Path, required=True, help="1-second timeline index")
    parser.add_argument("--decode", type=Path, required=True,
                        help="canonical pass run folder (crops/ and done/)")
    parser.add_argument("--report", type=Path, required=True, help="canonical report")
    parser.add_argument("--atlas", type=Path, required=True)
    parser.add_argument("--zones", type=Path, required=True)
    parser.add_argument("--callout-cells", type=Path, required=True)
    parser.add_argument("--evaluation", type=Path, required=True)
    parser.add_argument("--px-per-m", type=float, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--fixtures", type=Path,
                        help="static map fixtures from find_fixtures.py (second pass)")
    parser.add_argument("--overlay-out", type=Path,
                        help="optional .npy of the static teal overlay (for a later review)")
    parser.add_argument("--candidates-out", type=Path,
                        help="optional JSON lines of every pixel candidate per sample")
    args = parser.parse_args(argv)
    started = time.time()

    admission = admitted(args.catalog, args.recording)
    index = _load(args.index)
    report = _load(args.report)
    if index["source"]["source_sha256"] != admission["source_sha256"]:
        raise SystemExit("timeline index belongs to another source")
    if report.get("timeline_sha256") != index.get("input_sha256"):
        raise SystemExit("canonical report and timeline index differ")
    evaluation = _load(args.evaluation)
    if evaluation.get("source", {}).get("source_id") != args.recording:
        raise SystemExit("confirmed Rounds come from another recording")
    canonical = report["canonical_pass"]
    reference_sha256 = canonical["atlas_sha256"]
    if _sha(args.atlas) != reference_sha256:
        raise SystemExit("atlas is not the canonical reference")
    map_id = next(p["map_id"] for seg in report["segments"] for p in seg)

    atlas = cv2.imread(str(args.atlas), cv2.IMREAD_UNCHANGED)
    modes = RegistrationModes.from_fits(map_id, reference_sha256, atlas, [])
    for mode in canonical["registration_modes"]:
        modes.modes.append(np.asarray(mode["matrix"], dtype=np.float64))
        modes.support.append(int(mode["support"]))

    rows: dict[str, dict[str, Any]] = {}
    for path in sorted((args.decode / "done").glob("*.json"), key=lambda p: int(p.stem)):
        for row in _load(path):
            rows[row["sample_sha256"]] = row
    own = own_live_samples(index)
    rounds = confirmed_rounds(evaluation)
    cells = CalloutCells.load_index(args.callout_cells).get(reference_sha256)
    zone = ZoneReader(_load(args.zones), cells, reference_sha256,
                      ZONE_MARGIN_M * args.px_per_m)
    p = MarkerParameters()

    def load_roi(frame: FrameInput) -> np.ndarray:
        image = cv2.imread(str(args.decode / "crops" / f"{frame.sample_sha256}.png"),
                           cv2.IMREAD_COLOR)
        if image is None:
            raise FileNotFoundError(frame.sample_sha256)
        return image

    def register(frame: FrameInput, roi: np.ndarray) -> FrameRegistration:
        checked = modes.verify(roi)
        if checked is None:
            return FrameRegistration(RegistrationMethod.UNKNOWN, None, None,
                                     "floor agreement with no mode is clear on this frame")
        mode, score, runner = checked
        return FrameRegistration(RegistrationMethod.PER_FRAME_VERIFIED, modes.modes[mode],
                                 round(score, 4),
                                 f"mode {mode} floor IoU {score:.3f} vs {runner:.3f}")

    def read_recorder(roi: np.ndarray) -> RecorderReference:
        ring = read_self_ring(roi)
        centre = ring.get("center_roi_px")
        return RecorderReference(ring["status"], tuple(centre) if centre else None,
                                 ring["parameters_sha256"])

    observations: list[MarkerObservation] = []
    abstentions: list[Abstention] = []
    counts: dict[str, int] = {"own_live_samples": len(own), "read": 0, "no_round": 0,
                              "no_crop": 0, "pixel_mismatch": 0}
    log = args.candidates_out.open("w", encoding="utf-8") if args.candidates_out else None
    frames = index["native_frames"]
    to_read: list[FrameInput] = []
    for key in sorted(own, key=lambda k: int(frames[k]["sample"]["native_pts_tick"])):
        sample = frames[key]["sample"]
        row = rows.get(key)
        if row is None:
            counts["no_crop"] += 1
            continue
        tick = int(sample["native_pts_tick"])
        if sample["native_time_base"] != TIME_BASE:
            raise SystemExit("unexpected time base")
        seconds = tick / TICKS_PER_SECOND
        round_no = next((n for n, start, end in rounds if start <= seconds <= end), None)
        if round_no is None:
            counts["no_round"] += 1
            continue
        if not row.get("pixel_identical"):
            counts["pixel_mismatch"] += 1
        frame = FrameInput(
            acquisition_id=sample["acquisition_id"], epoch=0, native_pts_tick=tick,
            native_time_base=TIME_BASE, time_sec=seconds, round_no=round_no,
            decoded_full_pixel_sha256=sample["native_pixel_sha256"],
            minimap_roi_pixel_sha256=row["roi_pixel_sha256"], sample_sha256=key,
            timeline_pixel_match=bool(row.get("pixel_identical")),
            roi_box_1080p=(ROI_1080P[0], ROI_1080P[1], ROI_1080P[2] - ROI_1080P[0],
                           ROI_1080P[3] - ROI_1080P[1]),
            camera_state="SELF", life_state="ALIVE", state_observed=True)
        to_read.append(frame)

    # Map-drawn teal (teleporter/path lines): pixels teal on most frames of this recording.
    step = max(1, math.ceil(len(to_read) / p.overlay_sample_frames))
    overlay_frames = to_read[::step]
    static_teal = static_teal_overlay([load_roi(f) for f in overlay_frames], p)
    overlay_sha256 = (hashlib.sha256(static_teal.tobytes()).hexdigest()
                      if static_teal is not None else None)
    if args.overlay_out is not None and static_teal is not None:
        np.save(args.overlay_out, static_teal, allow_pickle=False)
    detector = MinimapMarkerDetector(load_roi=load_roi, register=register,
                                     read_recorder=read_recorder, zone=zone, parameters=p,
                                     static_teal=static_teal)
    for frame in to_read:
        found, skipped = detector.detect(frame)
        counts["read"] += 1
        observations.extend(found)
        abstentions.extend(a for a in skipped if a.reason_code != "no_marker_read")
        if log is not None:
            log.write(json.dumps({"sample_sha256": frame.sample_sha256,
                                  "tick": frame.native_pts_tick,
                                  "candidates": detector.last_candidates}) + "\n")
    if log is not None:
        log.close()

    fixture_parameters = FixtureParameters()
    own_fixtures = find_fixtures(observations, frames_read=counts["read"],
                                 px_per_m=args.px_per_m, parameters=fixture_parameters)
    model_sha256 = p.sha256()
    fixtures_used: list[dict[str, Any]] = []
    if args.fixtures is not None:
        catalog = _load(args.fixtures)
        if catalog["parameters_sha256"] != fixture_parameters.sha256():
            raise SystemExit("fixtures were found with other parameters")
        fixtures_used = catalog["maps"].get(reference_sha256, [])
        model_sha256 = hashlib.sha256(
            f"{p.sha256()}:{_sha(args.fixtures)}".encode("utf-8")).hexdigest()  # noqa: UP012
        kept: list[MarkerObservation] = []
        for obs in observations:
            if near_fixture(obs.map_reference_px, fixtures_used, px_per_m=args.px_per_m,
                            parameters=fixture_parameters):
                counts["static_map_fixture"] = counts.get("static_map_fixture", 0) + 1
                abstentions.append(Abstention(
                    "static_map_fixture", "reading on a map fixture position",
                    (obs.observation_id,)))
            else:
                kept.append(obs)
        dropped = {o.observation_id for o in observations} - {o.observation_id for o in kept}
        observations = [replace(o, overlap_with=tuple(i for i in o.overlap_with
                                                      if i not in dropped))
                        for o in kept]

    tracks, track_abstentions = associate(observations)
    entries, crossing_abstentions = find_entries(
        tracks, CrossingConfig(site_zone_ids=SITE_ZONE_IDS))
    bundle = OutputBundle(
        source_sha256=admission["source_sha256"], timeline_sha256=index["input_sha256"],
        map_id=map_id, reference_sha256=reference_sha256,
        decoder_fingerprint=canonical["decode_receipt_sha256"],
        zone_version="expanded_zones+callout_cells", zone_hash=_sha(args.zones),
        model_sha256=model_sha256, observations=observations, candidates=entries,
        abstentions=abstentions + track_abstentions + crossing_abstentions)
    result = bundle.to_dict()
    result["development_run"] = {
        "recording_id": args.recording,
        "split": admission["split"],
        "detector": "minimap_markers " + p.sha256(),
        "fixture_parameters_sha256": fixture_parameters.sha256(),
        "static_teal_overlay": {"frames_used": len(overlay_frames),
                                "sha256": overlay_sha256},
        "fixtures_found": own_fixtures,
        "fixtures_used": fixtures_used,
        "counts": counts,
        "tracks": len(tracks),
        "registration": {m.value: sum(o.registration_method is m for o in observations)
                         for m in RegistrationMethod},
        "zone_status": {z.value: sum(o.zone_status is z for o in observations)
                        for z in ZoneStatus},
        "inputs_sha256": {name: _sha(path) for name, path in (
            ("index", args.index), ("report", args.report), ("zones", args.zones),
            ("callout_cells", args.callout_cells), ("evaluation", args.evaluation))},
        "elapsed_seconds": round(time.time() - started, 1),
    }
    args.out.write_text(json.dumps(result, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"recording": args.recording, **counts,
                      "observations": len(observations), "tracks": len(tracks),
                      "entry_candidates": len(entries)}), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
