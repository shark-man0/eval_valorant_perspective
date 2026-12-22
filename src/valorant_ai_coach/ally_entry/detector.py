"""Pixel-level marker detection interface.

The handoff separates concerns: this package owns candidate logic
(tracking + crossing). Turning minimap pixels into MarkerObservations
needs iterative tuning against DEVELOPMENT frames (marker appearance,
portraits, pins, ability objects, corpses, screen effects), which must
be measured, not guessed. Implementations therefore plug in here.

The bundled NullDetector abstains on every frame: it exists so the
pipeline shape (observations -> tracks -> entries -> bundle) can be
exercised end to end without fabricating a single observation.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .models import Abstention, MarkerObservation


@dataclass(frozen=True)
class FrameInput:
    acquisition_id: str
    epoch: int
    native_pts_tick: int
    native_time_base: str
    time_sec: float
    round_no: int
    decoded_full_pixel_sha256: str
    minimap_roi_pixel_sha256: str
    sample_sha256: str | None
    timeline_pixel_match: bool | None
    roi_box_1080p: tuple[int, int, int, int]
    camera_state: str
    life_state: str
    state_observed: bool


class MarkerDetector(Protocol):
    """Reads one frame's minimap ROI and returns marker observations.

    Implementations must keep the distinctions from the handoff:
    recorder vs other allies (never colour alone), ally portraits vs
    ability objects / pins / corpse marks, alive vs post-death display,
    and registration verified per frame vs provisional majority vote.
    Anything undecidable is UNKNOWN, with the evidence (or its absence)
    recorded on the observation.
    """

    def detect(self, frame: FrameInput) -> tuple[list[MarkerObservation], list[Abstention]]:
        ...


class NullDetector:
    """Abstains on every frame. Placeholder, not a detector."""

    def detect(self, frame: FrameInput) -> tuple[list[MarkerObservation], list[Abstention]]:
        return [], [
            Abstention(
                reason_code="detector_not_implemented",
                detail="pixel-level marker detector is not plugged in; no observation fabricated",
                observation_ids=(),
            )
        ]
