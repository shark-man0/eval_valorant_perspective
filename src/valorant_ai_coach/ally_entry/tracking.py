"""Time-series association of ally marker observations into tracks.

Rules taken from the handoff:
- Hidden positions are never filled by interpolation. A gap longer than
  max_gap_sec ends the track; a later sighting starts a new track.
- When two markers overlap, the association after the overlap must not
  silently swap identities. If the post-overlap assignment is ambiguous
  (both continuations are within the distance gate), both tracks are
  closed at the overlap and an abstention is recorded instead.
- Tracks never cross a round boundary.
- A track keeps a single identity only while every observation agrees on
  team/recorder classification; a contradiction splits the track and is
  recorded as an abstention.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .models import Abstention, MarkerObservation, ObservedTeam, Track, TriState


class ReasonCode:
    IDENTITY_SWAP_AMBIGUOUS = "identity_swap_ambiguous"
    IDENTITY_CONTRADICTION = "identity_contradiction"
    UNREGISTERED_POSITION = "unregistered_position"


@dataclass(frozen=True)
class TrackingConfig:
    max_step_px: float = 90.0  # max map-reference movement between samples
    max_gap_sec: float = 3.0  # longer absence ends the track (no bridging)
    ambiguity_ratio: float = 1.5  # second-best within ratio*best => ambiguous


def _dist(a: MarkerObservation, b: MarkerObservation) -> float | None:
    if a.map_reference_px is None or b.map_reference_px is None:
        return None
    return math.hypot(
        a.map_reference_px[0] - b.map_reference_px[0],
        a.map_reference_px[1] - b.map_reference_px[1],
    )


def _identity_key(obs: MarkerObservation) -> tuple[ObservedTeam, TriState]:
    return (obs.observed_team, obs.is_recorder)


def associate(
    observations: list[MarkerObservation],
    config: TrackingConfig | None = None,
) -> tuple[list[Track], list[Abstention]]:
    """Group time-ordered observations into tracks, abstaining on ambiguity."""
    cfg = config or TrackingConfig()
    abstentions: list[Abstention] = []
    ordered = sorted(observations, key=lambda o: (o.round_no, o.time_sec))

    open_tracks: list[list[MarkerObservation]] = []
    finished: list[Track] = []
    counter = 0

    def close(track_obs: list[MarkerObservation]) -> None:
        nonlocal counter
        if not track_obs:
            return
        counter += 1
        finished.append(Track(track_id=f"track-{counter:04d}", observations=tuple(track_obs)))

    i = 0
    while i < len(ordered):
        obs = ordered[i]
        if obs.map_reference_px is None:
            abstentions.append(
                Abstention(
                    reason_code=ReasonCode.UNREGISTERED_POSITION,
                    detail="observation has no verified map position and cannot be tracked",
                    observation_ids=(obs.observation_id,),
                )
            )
            i += 1
            continue

        # Candidate continuations: last observation of each open track in
        # the same round, within the time gap and the distance gate, with
        # a consistent identity classification.
        candidates: list[tuple[float, int]] = []  # (distance, track index)
        for idx, track_obs in enumerate(open_tracks):
            last = track_obs[-1]
            if last.round_no != obs.round_no:
                continue
            # Two observations from the same frame (or out of order) are
            # distinct markers: never chain them into one track.
            if obs.time_sec <= last.time_sec:
                continue
            if obs.time_sec - last.time_sec > cfg.max_gap_sec:
                continue
            if _identity_key(last) != _identity_key(obs):
                continue
            d = _dist(last, obs)
            if d is not None and d <= cfg.max_step_px:
                candidates.append((d, idx))

        if not candidates:
            # Identity contradiction against an otherwise-perfect spatial
            # continuation is worth an explicit abstention.
            for track_obs in open_tracks:
                last = track_obs[-1]
                if (
                    last.round_no == obs.round_no
                    and obs.time_sec > last.time_sec
                    and obs.time_sec - last.time_sec <= cfg.max_gap_sec
                    and (_dist(last, obs) or 1e9) <= cfg.max_step_px
                    and _identity_key(last) != _identity_key(obs)
                ):
                    abstentions.append(
                        Abstention(
                            reason_code=ReasonCode.IDENTITY_CONTRADICTION,
                            detail="spatial continuation changes team/recorder classification",
                            observation_ids=(last.observation_id, obs.observation_id),
                        )
                    )
                    break
            open_tracks.append([obs])
            i += 1
            continue

        candidates.sort()
        best_d, best_idx = candidates[0]
        ambiguous = (
            len(candidates) > 1 and candidates[1][0] <= best_d * cfg.ambiguity_ratio
        )
        overlapped = bool(obs.overlap_with) or any(
            open_tracks[idx][-1].occluded for _, idx in candidates
        )
        if ambiguous and overlapped:
            # Two markers overlapped and either continuation is plausible:
            # assigning would risk an identity swap. Close both tracks.
            involved = [idx for _, idx in candidates[:2]]
            abstentions.append(
                Abstention(
                    reason_code=ReasonCode.IDENTITY_SWAP_AMBIGUOUS,
                    detail=(
                        "post-overlap continuation is ambiguous; "
                        "tracks closed without assignment"
                    ),
                    observation_ids=tuple(
                        [open_tracks[idx][-1].observation_id for idx in involved]
                        + [obs.observation_id]
                    ),
                )
            )
            remaining: list[list[MarkerObservation]] = []
            for idx, track_obs in enumerate(open_tracks):
                if idx in involved:
                    close(track_obs)
                else:
                    remaining.append(track_obs)
            open_tracks = remaining
            open_tracks.append([obs])
            i += 1
            continue

        open_tracks[best_idx].append(obs)
        i += 1

    for track_obs in open_tracks:
        close(track_obs)
    return finished, abstentions
