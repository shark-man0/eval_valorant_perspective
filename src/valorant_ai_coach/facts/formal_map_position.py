"""Opt-in promotion of reviewed, individually pixel-verified Map observations."""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from valorant_ai_coach.temporal.evidence import freeze_native_sample
from valorant_ai_coach.temporal.map_timeline_report import bind_map_timeline

from .map_review import (
    LOWER_TARGET,
    ReviewedMapQuality,
    checked_json,
    read_pixels,
    self_reader,
)
from .timeline_promotion import FORMAL_QUALIFICATION, PromotionResult

VERSION = "formal_map_position_promotion_v1"


def _own(row: Mapping[str, Any] | None) -> bool:
    return row is not None and all(
        (row.get(key) or {}).get("value") == value
        and (row.get(key) or {}).get("status") == "OBSERVED"
        for key, value in (("camera_state", "SELF"), ("life_state", "ALIVE")))


def _confidence(value: Any) -> float | None:
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
        return None
    return float(value)


@dataclass(frozen=True)
class FormalMapPositionPromoter:
    source_sha256: str
    timeline_sha256: str
    candidates: dict[str, Any]
    points: dict[str, dict[str, Any]]
    pixels: dict[str, dict[str, str]]
    quality: ReviewedMapQuality
    evidence_sha256: str

    @classmethod
    def load(
        cls, *, report_path: Path, candidates_path: Path, evidence_path: Path,
        quality: ReviewedMapQuality, timeline_sha256: str, bundle: dict[str, Any],
    ) -> FormalMapPositionPromoter:
        source = bundle["source"]["source_sha256"]
        binding = quality.bindings.get(source)
        if binding is None or quality.lower < LOWER_TARGET:
            raise ValueError("This Map source has no accepted development review")
        report_data, candidate_data = report_path.read_bytes(), candidates_path.read_bytes()
        if (hashlib.sha256(report_data).hexdigest() != binding["report"]["sha256"]
                or hashlib.sha256(candidate_data).hexdigest() != binding["candidates"]["sha256"]):
            raise ValueError("Map artifacts changed after their quality review")
        report, candidates = json.loads(report_data), json.loads(candidate_data)
        bind_map_timeline(report, timeline_sha256, bundle)
        if (candidates.get("qualification") != "development_candidate"
                or candidates.get("formal_outputs") != 0
                or candidates.get("continuous_path_inferred") is not False
                or candidates.get("instantaneous_speed_inferred") is not False
                or candidates.get("timeline_sha256") != timeline_sha256
                or candidates.get("provenance", {}).get("report_sha256")
                != binding["report"]["sha256"]):
            raise ValueError("Exactly bound development Map candidates required")
        raw = evidence_path.read_bytes()
        evidence = json.loads(raw)
        if (evidence.get("schema") != "formal_map_native_evidence_v1"
                or evidence.get("source_sha256") != source
                or evidence.get("timeline_sha256") != timeline_sha256
                or evidence.get("report_sha256") != binding["report"]["sha256"]
                or evidence.get("candidates_sha256") != binding["candidates"]["sha256"]):
            raise ValueError("Native Map evidence belongs to another input")
        index = checked_json(evidence_path.parent, evidence["index"])
        if (index["input_sha256"] != timeline_sha256
                or index["source"]["source_sha256"] != source):
            raise ValueError("Native pixel index belongs to another timeline")
        points = {p["sample"]["sample_sha256"]: p for segment in report["segments"]
                  for p in segment if p.get("kind") == "selected"}
        pixels: dict[str, dict[str, str]] = {}
        frames_root = (evidence_path.parent / evidence["frames_directory"]).resolve()
        for row in evidence["frames"]:
            key = row["sample_sha256"]
            if key in pixels or key not in points:
                raise ValueError("Unique measured native Map evidence required")
            sample = freeze_native_sample(points[key]["sample"])
            frozen = index["native_frames"].get(key, {}).get("sample")
            image_path = (frames_root / row["roi_path"]).resolve()
            native_path = (frames_root / row["native_path"]).resolve()
            if (not image_path.is_relative_to(frames_root)
                    or not native_path.is_relative_to(frames_root) or sample != frozen):
                raise ValueError("Map crop is outside its evidence or native sample scope")
            native = read_pixels(native_path)
            if (native is None or native.shape != (1080, 1920, 3)
                    or hashlib.sha256(native.tobytes()).hexdigest()
                    != sample["native_pixel_sha256"]):
                raise ValueError("Original native Map pixels are missing or changed")
            roi = read_pixels(image_path)
            expected = hashlib.sha256(native[48:475, 20:475].tobytes()).hexdigest()
            original_roi = (index.get("minimap_roi_pixel_sha256") or {}).get(key)
            if (roi is None or roi.shape != (427, 455, 3)
                    or hashlib.sha256(roi.tobytes()).hexdigest() != expected
                    or (original_roi is not None and original_roi != expected)
                    or row.get("roi_pixel_sha256") != expected
                    or row.get("full_pixel_sha256") != sample["native_pixel_sha256"]):
                raise ValueError("Canonical Map pixels are missing or changed")
            pixels[key] = {"roi_pixel_sha256": expected,
                           "native_pixel_sha256": sample["native_pixel_sha256"]}
        return cls(source, timeline_sha256, candidates, points, pixels, quality,
                   hashlib.sha256(raw).hexdigest())

    def promote(
        self, bundle: Mapping[str, Any], promotion: PromotionResult,
    ) -> tuple[dict[int, dict[str, list[dict[str, Any]]]], dict[str, Any]]:
        if bundle["source"]["source_sha256"] != self.source_sha256:
            raise ValueError("Map promotion source differs from the shared timeline")
        states = {r["timestamp"]: r for r in bundle["seconds"]}
        rounds = {r.round_no: r for r in promotion.rounds if r.confirmed}
        positions: dict[str, dict[str, Any]] = {}
        counts: Counter[str] = Counter()
        collisions = Counter((p.get("round_no"), p.get("sec"))
                             for p in self.candidates["positions"])
        for position in self.candidates["positions"]:
            sec, number = position.get("sec"), position.get("round_no")
            refs = position.get("evidence_refs") or []
            if (type(sec) is not int or type(number) is not int or len(refs) != 1
                    or not isinstance(refs[0], str) or not refs[0].startswith("sample:")
                    or collisions[(number, sec)] != 1):
                counts["ambiguous_position"] += 1
                continue
            key = refs[0].removeprefix("sample:")
            point, round_ = self.points.get(key), rounds.get(number)
            native = bundle.get("native_frames", {}).get(key, {})
            confidence = _confidence(position.get("confidence"))
            reader = self_reader(point.get("methods_agreeing")) if point is not None else None
            if (position.get("eligible") is not True
                    or position.get("support_detail") != "corroborated"
                    or confidence is None or point is None or key not in self.pixels
                    or reader is None):
                counts["position_not_reviewed_or_pixel_verified"] += 1
                continue
            reader_lower = self.quality.reader_lower(reader)
            if reader_lower < LOWER_TARGET:
                counts[f"position_reader_not_reviewed:{reader}"] += 1
                continue
            if (native.get("sample") != point["sample"]
                    or native.get("camera", {}).get("value") != "SELF"
                    or native.get("life", {}).get("value") != "ALIVE"):
                counts["position_native_binding_changed"] += 1
                continue
            if (round_ is None or round_.start is None or round_.end is None
                    or not round_.start.time_sec <= sec < round_.end.time_sec
                    or (states.get(sec, {}).get("round_state") or {}).get("value") != "ACTIVE"
                    or not _own(states.get(sec)) or not _own(states.get(sec + 1))
                    or key not in states.get(sec, {}).get("sample_refs", [])):
                counts["position_not_confirmed_own_combat"] += 1
                continue
            if (position.get("map_id") != point["map_id"]
                    or point["reference_sha256"]
                    != self.quality.bindings[self.source_sha256]["reference_sha256"]
                    or position.get("map_reference_px")
                    != [round(float(v), 2) for v in point["map_reference_px"]]):
                counts["position_reference_differs"] += 1
                continue
            positions[refs[0]] = {**position, "confidence": min(
                confidence, self.quality.lower, reader_lower, promotion.policy.boundary_confidence)}
        output: dict[int, dict[str, list[dict[str, Any]]]] = {}
        parents: dict[str, list[str]] = defaultdict(list)
        event_ids: set[str] = set()
        for item in self.candidates["events"]:
            kind, number = item.get("type"), item.get("round_no")
            if kind not in {"position_hold", "position_change"}:
                continue
            refs = item.get("evidence_refs") or []
            members = [positions.get(ref) for ref in refs]
            if (not refs or len(set(refs)) != len(refs) or any(p is None for p in members)
                    or any(p["round_no"] != number for p in members if p is not None)):
                counts["event_parent_unverified"] += 1
                continue
            admitted = [p for p in members if p is not None]
            seconds = sorted(p["sec"] for p in admitted)
            first, last = seconds[0], seconds[-1]
            if (item.get("start_sec") != first or item.get("end_sec") != last
                    or item.get("observed_seconds") != len(seconds)
                    or first >= last or any(b - a > 2 for a, b in zip(
                        seconds, seconds[1:], strict=False))
                    or not all(_own(states.get(t)) for t in range(first, last + 2))):
                counts["event_span_or_view_differs"] += 1
                continue
            eid = f"tl-map-{kind}-R{number}-{first}-{last}"
            if eid in event_ids:
                raise ValueError("Duplicate formal Map event identity")
            event_ids.add(eid)
            observations = [{"sec": p["sec"], "map_reference_px": p["map_reference_px"],
                             "sample_sha256": ref.removeprefix("sample:"),
                             "native_pts_tick": self.points[ref.removeprefix("sample:")][
                                 "sample"]["native_pts_tick"],
                             "native_time_base": self.points[ref.removeprefix("sample:")][
                                 "sample"]["native_time_base"],
                             **self.pixels[ref.removeprefix("sample:")]}
                            for ref, p in zip(refs, admitted, strict=True)]
            attributes = {k: v for k, v in item.items()
                          if k not in {"type", "round_no", "confidence", "evidence_refs"}}
            attributes.update({"qualification": FORMAL_QUALIFICATION, "producer": VERSION,
                               "evidence_refs": refs, "observations": observations,
                               "source_sha256": self.source_sha256,
                               "timeline_sha256": self.timeline_sha256,
                               "map_report_sha256": self.quality.bindings[self.source_sha256][
                                   "report"]["sha256"],
                               "map_candidates_sha256": self.quality.bindings[self.source_sha256][
                                   "candidates"]["sha256"],
                               "map_id": self.candidates["map_id"],
                               "reference_sha256": self.quality.bindings[self.source_sha256][
                                   "reference_sha256"],
                               "quality_review_sha256": self.quality.receipt_sha256,
                               "quality_label_source": self.quality.label_source,
                               "independently_qualified": 0,
                               "pixel_evidence_sha256": self.evidence_sha256,
                               "continuous_path_inferred": False,
                               "instantaneous_speed_inferred": False})
            event = {"event_id": eid, "type": kind, "time_sec": float(first),
                     "actor": "player", "confidence": min(p["confidence"] for p in admitted),
                     "attributes": attributes}
            output.setdefault(number, {"events": [], "facts": []})["events"].append(event)
            counts[kind] += 1
            for ref in refs:
                parents[ref].append(eid)
        for ref, ids in parents.items():
            p = positions[ref]
            values: list[tuple[str, Any]] = [("spatial_context_available", True)]
            if p.get("zone_status") == "inside" and p.get("zone_id"):
                values.append(("zone_id", p["zone_id"]))
            for key, value in values:
                output[p["round_no"]]["facts"].append({
                    "fact_id": f"tl-map-F-R{p['round_no']}-{p['sec']}-{key}", "key": key,
                    "value": value, "confidence": p["confidence"], "source": "visual",
                    "time_sec": float(p["sec"]), "provenance_event_ids": ids,
                })
                counts[key] += 1
        return output, {"version": VERSION, "qualification": FORMAL_QUALIFICATION,
                        "quality_wilson95_lower": self.quality.lower,
                        "quality_review_sha256": self.quality.receipt_sha256,
                        "independently_qualified": 0, "counts": dict(counts)}
