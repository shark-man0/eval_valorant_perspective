"""MarkerDetector that reads ally markers from the canonical minimap pixels.

Development only. It plugs the pixel reader (``minimap_markers``) into the observation
contract of this package. The pieces that need recording data (the ROI pixels, the
per-frame registration and the zone lookup) are passed in as callables, so the
detector itself holds no paths and can be tested with synthetic frames.

What each observation states, and on what evidence:

* ``observed_team``: ALLY only for a candidate the pixel reader accepted, i.e. a thin
  teal ring around most of a textured portrait. The evidence names the ring coverage
  and the interior texture, not only the colour.
* ``is_recorder``: FALSE only when the existing self-ring reader found exactly one
  recorder marker on the same frame and the candidate is clearly apart from it.
  Otherwise UNKNOWN, with the reason as evidence.
* ``registration_method``: PER_FRAME_VERIFIED only when the frame's own floor pixels
  were checked against the recording's registration mode on this frame. A frame that
  could not be checked has no map position and an UNKNOWN zone.
* Overlapping candidates are flagged ``occluded`` and point at each other.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np
from numpy.typing import NDArray

from .detector import FrameInput
from .minimap_markers import (
    VERSION,
    MarkerCandidate,
    MarkerParameters,
    accepted_markers,
    read_markers,
)
from .models import (
    Abstention,
    Evidence,
    MarkerObservation,
    ObservedTeam,
    RegistrationMethod,
    TriState,
    ZoneStatus,
)

IDENTITY_METHOD = f"{VERSION}:teal_ring_portrait+self_ring_exclusion"


@dataclass(frozen=True)
class FrameRegistration:
    """How this frame's minimap maps to the reference image, or why it does not."""

    method: RegistrationMethod
    reference_to_roi: NDArray[np.float64] | None  # homography, reference px -> ROI px
    fit: float | None  # agreement score of the check
    detail: str

    def to_reference(self, point: tuple[float, float]) -> tuple[float, float] | None:
        if self.reference_to_roi is None:
            return None
        h = np.linalg.solve(self.reference_to_roi, np.asarray([point[0], point[1], 1.0]))
        return float(h[0] / h[2]), float(h[1] / h[2])


@dataclass(frozen=True)
class RecorderReference:
    status: str  # UNIQUE / AMBIGUOUS / ABSENT
    center_roi_px: tuple[float, float] | None
    parameters_sha256: str


RoiLoader = Callable[[FrameInput], NDArray[np.uint8]]
Registrar = Callable[[FrameInput, NDArray[np.uint8]], FrameRegistration]
RecorderReader = Callable[[NDArray[np.uint8]], RecorderReference]
ZoneLookup = Callable[[tuple[float, float]], tuple[ZoneStatus, str | None]]


def _observation_id(frame: FrameInput, index: int) -> str:
    digest = hashlib.sha256(
        f"{frame.acquisition_id}:{frame.native_pts_tick}:{index}".encode("utf-8")).hexdigest()  # noqa: UP012
    return f"obs-{digest[:16]}"


def _team_evidence(candidate: MarkerCandidate, p: MarkerParameters) -> tuple[Evidence, ...]:
    ring = candidate.ring_directions / p.directions
    return (
        Evidence("ring", f"teal ring in {candidate.ring_directions}/{p.directions} "
                         f"directions, outer teal {candidate.outer_teal:.2f}",
                 round(ring, 3)),
        Evidence("portrait", f"textured interior (value std {candidate.interior_value_std:.1f},"
                             f" dark {candidate.interior_dark:.2f}, floor grey "
                             f"{candidate.interior_floor_grey:.2f})",
                 round(min(1.0, candidate.interior_value_std / 50.0), 3)),
    )


def _recorder(candidate: MarkerCandidate, ref: RecorderReference, p: MarkerParameters,
              ) -> tuple[TriState, tuple[Evidence, ...]]:
    if ref.status != "UNIQUE" or ref.center_roi_px is None:
        return TriState.UNKNOWN, (Evidence(
            "recorder_reference", f"self ring {ref.status}; recorder cannot be excluded",
            0.0, ref.parameters_sha256),)
    distance = math.dist(candidate.roi_center_px, ref.center_roi_px)
    if candidate.touches_recorder or distance <= p.recorder_apart_px + 4:
        return TriState.UNKNOWN, (Evidence(
            "recorder_reference", f"candidate {distance:.1f} px from the unique self ring;"
                                  " shares pixels with it", 0.0, ref.parameters_sha256),)
    return TriState.FALSE, (Evidence(
        "recorder_reference", f"unique self ring {distance:.1f} px away on the same frame",
        1.0, ref.parameters_sha256),)


class MinimapMarkerDetector:
    """Reads ally markers on one frame. See the module docstring for the rules."""

    def __init__(self, *, load_roi: RoiLoader, register: Registrar,
                 read_recorder: RecorderReader, zone: ZoneLookup,
                 parameters: MarkerParameters | None = None,
                 position_uncertainty_px: float | None = None,
                 static_teal: NDArray[np.float32] | None = None) -> None:
        self.parameters = parameters or MarkerParameters()
        self._load_roi = load_roi
        self._register = register
        self._read_recorder = read_recorder
        self._zone = zone
        self._uncertainty = position_uncertainty_px
        self._static_teal = static_teal
        self.last_candidates: list[dict[str, Any]] = []

    def detect(self, frame: FrameInput) -> tuple[list[MarkerObservation], list[Abstention]]:
        p = self.parameters
        roi = self._load_roi(frame)
        recorder = self._read_recorder(roi)
        candidates = read_markers(roi, recorder_center_px=recorder.center_roi_px,
                                  parameters=p, static_teal=self._static_teal)
        self.last_candidates = [c.to_dict() for c in candidates]
        accepted = accepted_markers(candidates)
        if not accepted:
            return [], [Abstention("no_marker_read",
                                   f"no accepted ally marker on frame {frame.native_pts_tick}")]
        registration = self._register(frame, roi)
        ids = [_observation_id(frame, i) for i in range(len(accepted))]
        observations: list[MarkerObservation] = []
        for index, candidate in enumerate(accepted):
            is_recorder, recorder_evidence = _recorder(candidate, recorder, p)
            reference = registration.to_reference(candidate.roi_center_px)
            verified = registration.method is RegistrationMethod.PER_FRAME_VERIFIED
            if reference is None or not verified:
                zone_status, zone_id = ZoneStatus.UNKNOWN, None
            else:
                zone_status, zone_id = self._zone(reference)
            overlap = tuple(ids[j] for j in candidate.overlap_with)
            observations.append(MarkerObservation(
                observation_id=ids[index],
                acquisition_id=frame.acquisition_id,
                epoch=frame.epoch,
                native_pts_tick=frame.native_pts_tick,
                native_time_base=frame.native_time_base,
                time_sec=frame.time_sec,
                round_no=frame.round_no,
                sample_sha256=frame.sample_sha256,
                decoded_full_pixel_sha256=frame.decoded_full_pixel_sha256,
                minimap_roi_pixel_sha256=frame.minimap_roi_pixel_sha256,
                timeline_pixel_match=frame.timeline_pixel_match,
                roi_box_1080p=frame.roi_box_1080p,
                observed_team=ObservedTeam.ALLY,
                team_evidence=_team_evidence(candidate, p),
                is_recorder=is_recorder,
                recorder_evidence=recorder_evidence,
                agent_uuid=None,
                identity_method=IDENTITY_METHOD,
                roi_center_px=candidate.roi_center_px,
                map_reference_px=reference,
                position_uncertainty_px=self._uncertainty if reference else None,
                registration_method=registration.method,
                registration_fit=registration.fit,
                zone_id=zone_id,
                zone_status=zone_status,
                occluded=bool(overlap) or candidate.touches_recorder,
                overlap_with=overlap,
                camera_state=frame.camera_state,
                life_state=frame.life_state,
                state_observed=frame.state_observed,
                evidence_refs=(f"sample:{frame.sample_sha256}",
                               f"roi:{frame.minimap_roi_pixel_sha256}",
                               f"params:{p.sha256()}"),
            ))
        return observations, []
