"""Explicit, reviewed minimap enemy presence inside the shared confirmed Round."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .enemy_review import QUALITY_TARGET, ReviewedEnemyQuality
from .second_feature_promotion import _event_order
from .timeline_promotion import FORMAL_QUALIFICATION, PromotionResult

VERSION = "reviewed_enemy_presence_promotion_v1"


def _own_active(row: Mapping[str, Any] | None) -> bool:
    return row is not None and all(
        (row.get(key) or {}).get("value") == value
        and (row.get(key) or {}).get("status") == "OBSERVED"
        for key, value in (("camera_state", "SELF"), ("life_state", "ALIVE"),
                           ("round_state", "ACTIVE")))


def _native_claim(value: Mapping[str, Any], expected: str) -> bool:
    return (value.get("value") == expected and value.get("hypotheses") == [expected]
            and value.get("reason") == "current_observation"
            and value.get("origin") == "observation_projection"
            and bool(value.get("evidence_ids")))


@dataclass(frozen=True)
class ReviewedEnemyPromoter:
    quality: ReviewedEnemyQuality
    timeline_sha256: str

    def augment(self, bundle: Mapping[str, Any], promotion: PromotionResult) -> dict[str, Any]:
        sha = (bundle.get("source") or {}).get("source_sha256")
        if not isinstance(sha, str):
            raise ValueError("Enemy review source hash required")
        binding = self.quality.bindings.get(sha)
        if (binding is None or binding["timeline_sha256"] != self.timeline_sha256
                or self.quality.lower < QUALITY_TARGET):
            raise ValueError("Enemy review does not belong to this timeline/source")
        seconds = {row["timestamp"]: row for row in bundle["seconds"]}
        rounds = {row.round_no: row for row in promotion.rounds if row.confirmed}
        counts: Counter[str] = Counter()
        pending: dict[int, list[dict[str, Any]]] = {}
        for point in self.quality.points:
            if point.source_sha256 != sha:
                continue
            sec, key = point.sec, point.sample["sample_sha256"]
            round_ = rounds.get(point.round_no)
            if (round_ is None or round_.start is None or round_.end is None
                    or not round_.start.time_sec <= sec < round_.end.time_sec
                    or not _own_active(seconds.get(sec))
                    or not _own_active(seconds.get(sec + 1))
                    or key not in seconds.get(sec, {}).get("sample_refs", [])):
                counts["not_confirmed_observed_own_active"] += 1
                continue
            native = bundle.get("native_frames", {}).get(key, {})
            if (native.get("sample") != point.sample
                    or native.get("camera") != point.native_claims.get("camera")
                    or native.get("life") != point.native_claims.get("life")
                    or not _native_claim(native.get("camera", {}), "SELF")
                    or not _native_claim(native.get("life", {}), "ALIVE")):
                counts["native_claim_or_binding_unverified"] += 1
                continue
            if (point.round_no in pending
                    or any(e["type"] == "enemy_spotted" for e in round_.events)):
                counts["round_already_has_enemy_observation"] += 1
                continue
            eid = f"tl-enemy-spotted-{sha[:12]}-R{point.round_no}-{sec}"
            event = {
                "event_id": eid, "type": "enemy_spotted", "time_sec": float(sec), "actor": "player",
                "confidence": min(self.quality.lower, promotion.policy.boundary_confidence),
                "attributes": {
                    "qualification": FORMAL_QUALIFICATION, "producer": VERSION,
                    # No identity GT: even multiple portraits establish only a
                    # conservative one-enemy lower bound, never distinct-team size.
                    "count": 1, "count_is_lower_bound": True,
                    "count_scope": "at_least_one_visible_enemy_portrait",
                    "information_channel": "minimap", "agent_identity_asserted": False,
                    "reviewed_portrait_candidates": point.portrait_count,
                    "reviewed_centres_roi_px": [list(p) for p in point.centres],
                    "evidence_refs": [f"sample:{key}",
                                      f"enemy-review:{self.quality.receipt_sha256}"],
                    "source_sha256": sha, "timeline_sha256": self.timeline_sha256,
                    "native_sample": point.sample,
                    "native_pixel_sha256": point.sample["native_pixel_sha256"],
                    "native_index_sha256": binding["index_sha256"],
                    "reference_sha256": binding["reference_sha256"],
                    "reader_model_sha256": self.quality.model_sha256,
                    "quality_review_sha256": self.quality.receipt_sha256,
                    "quality_label_source": self.quality.label_source,
                    "independently_qualified": 0, "continuous_path_inferred": False,
                },
            }
            pending[point.round_no] = [event]
        for number, events in pending.items():
            rounds[number].events.extend(events)
            rounds[number].events.sort(key=_event_order)
            counts["enemy_spotted"] += len(events)
        return {"version": VERSION, "qualification": FORMAL_QUALIFICATION,
                "quality_review_sha256": self.quality.receipt_sha256,
                "quality_wilson95_lower": self.quality.lower,
                "quality_metrics": self.quality.metrics, "independently_qualified": 0,
                "counts": dict(counts)}
