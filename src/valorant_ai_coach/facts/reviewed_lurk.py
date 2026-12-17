"""Explicit, reviewed lurk context: the recorder apart from every visible ally.

``lurk_context_observed`` (ADV-04) is the observed situation in which a lurk can
be judged, not a judgement that the player lurked or that it was good or bad.
Here it is set only on a canonical frame where

* the recorder's own position is a formal Map position (``--formal-map-positions``)
  whose zone names a site region (A/B/C);
* a blind review of that exact minimap crop labelled every ally marker, without
  any uncertain region, and the frozen ally reader matched all of them (no wrong,
  no missed, no unknown marker);
* at least two allies are visible, every one of them is in a zone that names a
  site region, and none of them is in the recorder's region.

A region split is a coarse, categorical reading of "the team is elsewhere". It
uses the existing zone names only; no distance threshold is introduced. Absence
of a marker is trusted only on such fully labelled frames. Tactical intent,
timing and information are left to the evaluator.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from valorant_ai_coach.recordings.catalog import RecordingCatalog

from .ally_entry_review import QUALITY_TARGET, load_marker_review
from .map_position_promotion import zone_role
from .reviewed_enemy import _native_claim, _own_active
from .timeline_promotion import FORMAL_QUALIFICATION, PromotionResult

SCHEMA = "reviewed_lurk_context_v1"
VERSION = "reviewed_lurk_context_promotion_v1"
MIN_VISIBLE_ALLIES = 2


def region(zone_id: str | None) -> str | None:
    """Site letter a zone name belongs to, or None (mid, spawn, unknown)."""
    if not zone_id:
        return None
    if zone_id.startswith("site_") and zone_id[5:] in {"A", "B", "C"}:
        return zone_id[5:]
    return zone_role(zone_id)[1]


@dataclass(frozen=True)
class LurkFrame:
    source_sha256: str
    sample_sha256: str
    sec: int
    round_no: int
    ally_zones: tuple[str, ...]
    ally_regions: tuple[str | None, ...]


@dataclass(frozen=True)
class ReviewedLurkQuality:
    receipt_sha256: str
    label_source: str
    bindings: dict[str, dict[str, Any]]
    frames: tuple[LurkFrame, ...]
    metrics: dict[str, int]
    lower: float

    @classmethod
    def load(cls, path: Path, catalog: RecordingCatalog) -> ReviewedLurkQuality:
        review = load_marker_review(path, catalog, SCHEMA)
        metrics = Counter(review.metrics)
        metrics.update(fully_resolved_frames=0)
        frames: list[LurkFrame] = []
        for frame in review.frames:
            a, label = frame.agreement, frame.label
            if (a.incorrect or a.missed or a.unknown or label["frame_unknown"]
                    or label["unknown_boxes"]):
                continue
            secs = {o["time_sec"] for o in frame.scored}
            rounds = {o["round_no"] for o in frame.scored}
            if len(secs) != 1 or len(rounds) != 1:
                raise ValueError("One reviewed frame must have one time and Round")
            sec = secs.pop()
            if type(sec) not in (int, float) or sec != int(sec):
                raise ValueError("Lurk frames must be integer canonical seconds")
            metrics["fully_resolved_frames"] += 1
            zones = tuple(o["zone_id"] if o["zone_status"] != "UNKNOWN" else ""
                          for o in frame.scored)
            frames.append(LurkFrame(frame.source_sha256, frame.case["sample_sha256"], int(sec),
                                    int(rounds.pop()), zones,
                                    tuple(region(z) for z in zones)))
        quality = cls(review.receipt_sha256, review.label_source, review.bindings,
                      tuple(frames), dict(metrics), review.lower)
        if quality.lower < QUALITY_TARGET:
            raise ValueError("Raw ally review fails the Wilson 95% lower target")
        return quality


@dataclass(frozen=True)
class ReviewedLurkPromoter:
    quality: ReviewedLurkQuality
    timeline_sha256: str

    def augment(self, bundle: Mapping[str, Any], promotion: PromotionResult,
                map_items: dict[int, dict[str, list[dict[str, Any]]]]) -> dict[str, Any]:
        """Add ``lurk_context_observed`` facts to the formal Map items of confirmed Rounds."""
        sha = (bundle.get("source") or {}).get("source_sha256")
        if not isinstance(sha, str):
            raise ValueError("Lurk review source hash required")
        binding = self.quality.bindings.get(sha)
        if (binding is None or binding["timeline_sha256"] != self.timeline_sha256
                or self.quality.lower < QUALITY_TARGET):
            raise ValueError("Lurk review does not belong to this timeline/source")
        seconds = {row["timestamp"]: row for row in bundle["seconds"]}
        native_frames = bundle.get("native_frames", {})
        rounds = {row.round_no: row for row in promotion.rounds if row.confirmed}
        counts: Counter[str] = Counter()
        added: set[int] = set()
        for frame in sorted((f for f in self.quality.frames if f.source_sha256 == sha),
                            key=lambda f: (f.sec, f.sample_sha256)):
            round_ = rounds.get(frame.round_no)
            native = native_frames.get(frame.sample_sha256, {})
            if (round_ is None or round_.start is None or round_.end is None
                    or not round_.start.time_sec <= frame.sec < round_.end.time_sec
                    or not _own_active(seconds.get(frame.sec))
                    or not _own_active(seconds.get(frame.sec + 1))
                    or frame.sample_sha256
                    not in seconds.get(frame.sec, {}).get("sample_refs", [])
                    or not _native_claim(native.get("camera", {}), "SELF")
                    or not _native_claim(native.get("life", {}), "ALIVE")):
                counts["not_confirmed_observed_own_active"] += 1
                continue
            items = map_items.get(frame.round_no, {"events": [], "facts": []})
            parents = [e["event_id"] for e in items["events"]
                       if any(o.get("sample_sha256") == frame.sample_sha256
                              for o in e["attributes"].get("observations", []))]
            own_zone = next((f for f in items["facts"] if f["key"] == "zone_id"
                             and f["time_sec"] == float(frame.sec)), None)
            if not parents or own_zone is None:
                counts["no_formal_own_position"] += 1
                continue
            own = region(own_zone["value"])
            if own is None:
                counts["own_region_unknown"] += 1
                continue
            if len(frame.ally_regions) < MIN_VISIBLE_ALLIES:
                counts["fewer_than_two_visible_allies"] += 1
                continue
            if any(r is None for r in frame.ally_regions):
                counts["ally_region_unknown"] += 1
                continue
            if own in frame.ally_regions:
                counts["with_an_ally_region"] += 1
                continue
            if frame.round_no in added:
                counts["round_already_has_lurk_context"] += 1
                continue
            added.add(frame.round_no)
            items = map_items.setdefault(frame.round_no, {"events": [], "facts": []})
            items["facts"].append({
                "fact_id": f"tl-lurk-F-R{frame.round_no}-{frame.sec}",
                "key": "lurk_context_observed", "value": True,
                "confidence": min(self.quality.lower, own_zone["confidence"]),
                "source": "visual", "time_sec": float(frame.sec),
                "provenance_event_ids": parents,
            })
            counts["lurk_context_observed"] += 1
        return {"version": VERSION, "qualification": FORMAL_QUALIFICATION,
                "quality_review_sha256": self.quality.receipt_sha256,
                "quality_wilson95_lower": self.quality.lower,
                "quality_metrics": self.quality.metrics, "independently_qualified": 0,
                "definition": "own formal Map region (A/B/C) differs from every one of at "
                              f"least {MIN_VISIBLE_ALLIES} fully reviewed visible allies",
                "counts": dict(counts)}


def own_region_samples(map_items: Mapping[int, Mapping[str, list[dict[str, Any]]]],
                       ) -> dict[str, dict[str, Any]]:
    """Sample -> (Round, second, own zone) of formal Map positions, for cohort selection."""
    result: dict[str, dict[str, Any]] = {}
    for number, items in map_items.items():
        zones = {f["time_sec"]: f["value"] for f in items["facts"]
                 if f["key"] == "zone_id" and str(f.get("fact_id", "")).startswith("tl-map-")}
        for event in items["events"]:
            if not str(event.get("event_id", "")).startswith("tl-map-"):
                continue
            for o in event["attributes"].get("observations", []):
                zone = zones.get(float(o["sec"]))
                if zone is not None:
                    result[o["sample_sha256"]] = {"round_no": number, "sec": int(o["sec"]),
                                                  "zone_id": zone, "region": region(zone)}
    return result


def own_regions_from_packages(packages: Any) -> dict[str, dict[str, Any]]:
    """The same listing from evaluated Round packages (``evaluate_timeline(...).packages``)."""
    return own_region_samples({p["round_no"]: {"events": p["events"],
                                               "facts": p["deterministic_facts"]}
                               for p in packages})
