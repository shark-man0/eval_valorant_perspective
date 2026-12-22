"""Development-only ally marker observations and site-entry candidates.

Implements the minimum output contract from the 2026-12-11 handoff
("味方位置とサイト進入の読み取り（開発用）").

Invariants enforced here, by construction:
- qualified is always False and formal_outputs is always 0. These types
  describe development candidates only; nothing in this package may emit
  a formal Event or Fact.
- Unknown stays unknown: team / recorder identity use tri-state values and
  are never coerced from colour alone by this layer.
- No interpolation: crossing candidates keep the interval between the
  last outside observation and the first inside observation.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

SCHEMA_NAME = "ally_entry_observation_v1"
SCHEMA_VERSION = 1
PRODUCER_VERSION = "ally-entry-reader/0.1.0"


class TriState(Enum):
    TRUE = "true"
    FALSE = "false"
    UNKNOWN = "UNKNOWN"


class ObservedTeam(Enum):
    ALLY = "ALLY"
    UNKNOWN = "UNKNOWN"


class ZoneStatus(Enum):
    INSIDE_SITE = "INSIDE_SITE"
    OUTSIDE_SITE = "OUTSIDE_SITE"
    UNKNOWN = "UNKNOWN"


class RegistrationMethod(Enum):
    # Verified per frame against the canonical reference.
    PER_FRAME_VERIFIED = "per_frame_verified"
    # Interval majority vote only. Never sufficient for an entry candidate.
    INTERVAL_MAJORITY_PROVISIONAL = "interval_majority_provisional"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class Evidence:
    """One piece of identity/position evidence, kept with its source."""

    kind: str  # e.g. "portrait", "frame", "uniqueness", "recorder_reference", "temporal"
    detail: str
    confidence: float  # 0.0 - 1.0
    ref: str | None = None  # evidence_ref that can restore the source pixels

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "detail": self.detail,
            "confidence": self.confidence,
            "ref": self.ref,
        }


@dataclass(frozen=True)
class MarkerObservation:
    observation_id: str
    acquisition_id: str
    epoch: int
    native_pts_tick: int
    native_time_base: str  # e.g. "1/90000"
    time_sec: float
    round_no: int
    # Pixel lineage. A failed comparison is recorded as False, never as match.
    sample_sha256: str | None
    decoded_full_pixel_sha256: str
    minimap_roi_pixel_sha256: str
    timeline_pixel_match: bool | None  # None = could not be compared
    roi_box_1080p: tuple[int, int, int, int]  # x, y, w, h of the minimap ROI used
    # Identity. Colour alone must not decide these; evidence lists say why.
    observed_team: ObservedTeam
    team_evidence: tuple[Evidence, ...]
    is_recorder: TriState
    recorder_evidence: tuple[Evidence, ...]
    agent_uuid: str | None  # None means UNKNOWN; never guess a person/agent
    identity_method: str
    # Geometry.
    roi_center_px: tuple[float, float]
    map_reference_px: tuple[float, float] | None  # None = registration failed
    position_uncertainty_px: float | None
    registration_method: RegistrationMethod
    registration_fit: float | None  # residual/fit score of the registration
    zone_id: str | None
    zone_status: ZoneStatus
    # Overlap / occlusion state at this sample.
    occluded: bool = False
    overlap_with: tuple[str, ...] = ()  # observation_ids of overlapping markers
    # View state of the recording at this sample (from the shared timeline).
    camera_state: str = "UNKNOWN"  # SELF / SPECTATOR / REMOTE / UNKNOWN
    life_state: str = "UNKNOWN"  # ALIVE / DEAD / UNKNOWN
    state_observed: bool = False  # True only when OBSERVED, not inferred
    evidence_refs: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "observation_id": self.observation_id,
            "acquisition_id": self.acquisition_id,
            "epoch": self.epoch,
            "native_pts_tick": self.native_pts_tick,
            "native_time_base": self.native_time_base,
            "time_sec": self.time_sec,
            "round_no": self.round_no,
            "sample_sha256": self.sample_sha256,
            "decoded_full_pixel_sha256": self.decoded_full_pixel_sha256,
            "minimap_roi_pixel_sha256": self.minimap_roi_pixel_sha256,
            "timeline_pixel_match": self.timeline_pixel_match,
            "roi_box_1080p": list(self.roi_box_1080p),
            "observed_team": self.observed_team.value,
            "team_evidence": [e.to_dict() for e in self.team_evidence],
            "is_recorder": self.is_recorder.value,
            "recorder_evidence": [e.to_dict() for e in self.recorder_evidence],
            "agent_uuid": self.agent_uuid,
            "identity_method": self.identity_method,
            "roi_center_px": list(self.roi_center_px),
            "map_reference_px": list(self.map_reference_px) if self.map_reference_px else None,
            "position_uncertainty_px": self.position_uncertainty_px,
            "registration_method": self.registration_method.value,
            "registration_fit": self.registration_fit,
            "zone_id": self.zone_id,
            "zone_status": self.zone_status.value,
            "occluded": self.occluded,
            "overlap_with": list(self.overlap_with),
            "camera_state": self.camera_state,
            "life_state": self.life_state,
            "state_observed": self.state_observed,
            "evidence_refs": list(self.evidence_refs),
        }


@dataclass(frozen=True)
class Track:
    """A provisional series of observations believed to be one marker.

    track_id is a series identifier only. It is not evidence of an agent
    UUID or a person.
    """

    track_id: str
    observations: tuple[MarkerObservation, ...]  # time-ordered, single round

    @property
    def round_no(self) -> int:
        return self.observations[0].round_no


@dataclass(frozen=True)
class EntryCandidate:
    candidate_id: str
    track_id: str
    round_no: int
    before_observation_id: str  # last observation outside the site
    after_observation_id: str  # first observation inside the site
    from_zone_id: str | None
    to_zone_id: str
    site: str
    # The crossing moment is NOT interpolated: this interval is the answer.
    crossing_interval_sec: tuple[float, float]
    entry_evidence: tuple[Evidence, ...]
    # Tactical intent is a separate judgement; movement alone never sets it.
    tactical_intent: str = "UNKNOWN"

    @property
    def proposed_type(self) -> str:
        return "ally_entry_start"

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "proposed_type": self.proposed_type,
            "track_id": self.track_id,
            "round_no": self.round_no,
            "before_observation_id": self.before_observation_id,
            "after_observation_id": self.after_observation_id,
            "from_zone_id": self.from_zone_id,
            "to_zone_id": self.to_zone_id,
            "site": self.site,
            "crossing_interval_sec": list(self.crossing_interval_sec),
            "entry_evidence": [e.to_dict() for e in self.entry_evidence],
            "tactical_intent": self.tactical_intent,
        }


@dataclass(frozen=True)
class Abstention:
    reason_code: str  # see crossing.ReasonCode / tracking.ReasonCode values
    detail: str
    observation_ids: tuple[str, ...] = ()
    track_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason_code": self.reason_code,
            "detail": self.detail,
            "observation_ids": list(self.observation_ids),
            "track_id": self.track_id,
        }


@dataclass
class OutputBundle:
    source_sha256: str
    timeline_sha256: str
    map_id: str
    reference_sha256: str
    decoder_fingerprint: str
    zone_version: str
    zone_hash: str
    model_sha256: str | None = None
    observations: list[MarkerObservation] = field(default_factory=list)
    candidates: list[EntryCandidate] = field(default_factory=list)
    abstentions: list[Abstention] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        # qualified / formal_outputs are constants of this development
        # contract. They are written literally so a reader can never
        # mistake this bundle for a formal supply.
        return {
            "schema": SCHEMA_NAME,
            "schema_version": SCHEMA_VERSION,
            "producer_version": PRODUCER_VERSION,
            "qualified": False,
            "formal_outputs": 0,
            "source_sha256": self.source_sha256,
            "timeline_sha256": self.timeline_sha256,
            "map_id": self.map_id,
            "reference_sha256": self.reference_sha256,
            "decoder_fingerprint": self.decoder_fingerprint,
            "model_sha256": self.model_sha256,
            "zone_version": self.zone_version,
            "zone_hash": self.zone_hash,
            "counts": {
                "observations": len(self.observations),
                "entry_candidates": len(self.candidates),
                "abstentions": len(self.abstentions),
            },
            "observations": [o.to_dict() for o in self.observations],
            "entry_candidates": [c.to_dict() for c in self.candidates],
            "abstentions": [a.to_dict() for a in self.abstentions],
        }
