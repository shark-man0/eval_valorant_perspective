"""Site-entry candidate generation from tracks.

A candidate (proposed_type=ally_entry_start) is produced only when every
condition from the handoff holds for the before/after pair:
- both observations are ALLY and is_recorder == false, each backed by
  evidence (an empty evidence list never qualifies);
- the track identity is one continuous series (tracking.py guarantees
  no round crossing, no gap bridging, no ambiguous post-overlap swap);
- both ends are SELF / ALIVE and OBSERVED in the shared timeline;
- map registration is per-frame verified at both ends (an interval
  majority vote is not a basis for a candidate);
- the zone is known at both ends, the after zone is a site zone, and the
  before zone is a different, non-site zone;
- the marker was seen outside first: a marker that is inside the site at
  its first sighting is not an entry.

The crossing moment is not interpolated: the candidate carries the
interval [last outside time, first inside time]. Tactical intent is left
UNKNOWN; movement alone says nothing about a site take or a fight.
"""
from __future__ import annotations

from dataclasses import dataclass

from .models import (
    Abstention,
    EntryCandidate,
    MarkerObservation,
    ObservedTeam,
    RegistrationMethod,
    Track,
    TriState,
    ZoneStatus,
)


class ReasonCode:
    FIRST_SEEN_INSIDE = "first_seen_inside_site"
    TEAM_NOT_ALLY = "team_not_ally"
    RECORDER_NOT_EXCLUDED = "recorder_not_excluded"
    MISSING_EVIDENCE = "missing_identity_evidence"
    NOT_SELF_ALIVE_OBSERVED = "not_self_alive_observed"
    REGISTRATION_NOT_VERIFIED = "registration_not_verified"
    PIXEL_LINEAGE_MISMATCH = "pixel_lineage_mismatch"
    ZONE_UNKNOWN = "zone_unknown"
    ZONE_NOT_SITE = "zone_not_site"


@dataclass(frozen=True)
class CrossingConfig:
    site_zone_ids: frozenset[str]  # zone_ids that count as "inside a site"
    max_crossing_gap_sec: float = 3.0  # same bound as tracking gap


def _pair_problem(obs: MarkerObservation, cfg: CrossingConfig) -> str | None:
    """Return a reason code if this observation cannot anchor a candidate."""
    if obs.observed_team is not ObservedTeam.ALLY:
        return ReasonCode.TEAM_NOT_ALLY
    if obs.is_recorder is not TriState.FALSE:
        return ReasonCode.RECORDER_NOT_EXCLUDED
    if not obs.team_evidence or not obs.recorder_evidence:
        return ReasonCode.MISSING_EVIDENCE
    if not (obs.camera_state == "SELF" and obs.life_state == "ALIVE" and obs.state_observed):
        return ReasonCode.NOT_SELF_ALIVE_OBSERVED
    if obs.registration_method is not RegistrationMethod.PER_FRAME_VERIFIED:
        return ReasonCode.REGISTRATION_NOT_VERIFIED
    if obs.timeline_pixel_match is not True:
        return ReasonCode.PIXEL_LINEAGE_MISMATCH
    if obs.zone_status is ZoneStatus.UNKNOWN or obs.zone_id is None:
        return ReasonCode.ZONE_UNKNOWN
    return None


def find_entries(
    tracks: list[Track],
    cfg: CrossingConfig,
) -> tuple[list[EntryCandidate], list[Abstention]]:
    candidates: list[EntryCandidate] = []
    abstentions: list[Abstention] = []
    counter = 0

    for track in tracks:
        obs_list = track.observations
        if not obs_list:
            continue
        first = obs_list[0]
        if first.zone_status is ZoneStatus.INSIDE_SITE:
            # Visible inside from the start: this is presence, not entry.
            abstentions.append(
                Abstention(
                    reason_code=ReasonCode.FIRST_SEEN_INSIDE,
                    detail="marker is inside a site at its first sighting; not an entry",
                    observation_ids=(first.observation_id,),
                    track_id=track.track_id,
                )
            )
            continue

        last_outside: MarkerObservation | None = None
        for obs in obs_list:
            if obs.zone_status is ZoneStatus.OUTSIDE_SITE:
                last_outside = obs
                continue
            if obs.zone_status is not ZoneStatus.INSIDE_SITE:
                # Unknown zone breaks the chain: what follows cannot be
                # shown to be a crossing from a known outside position.
                last_outside = None
                continue
            if last_outside is None:
                continue
            # A potential crossing: last_outside -> obs.
            if obs.zone_id not in cfg.site_zone_ids:
                abstentions.append(
                    Abstention(
                        reason_code=ReasonCode.ZONE_NOT_SITE,
                        detail="inside zone is not a registered site zone",
                        observation_ids=(last_outside.observation_id, obs.observation_id),
                        track_id=track.track_id,
                    )
                )
                last_outside = None
                continue
            if obs.time_sec - last_outside.time_sec > cfg.max_crossing_gap_sec:
                last_outside = None
                continue
            problem = _pair_problem(last_outside, cfg) or _pair_problem(obs, cfg)
            if problem is not None:
                abstentions.append(
                    Abstention(
                        reason_code=problem,
                        detail="crossing pair does not meet the connection conditions",
                        observation_ids=(last_outside.observation_id, obs.observation_id),
                        track_id=track.track_id,
                    )
                )
                last_outside = None
                continue
            counter += 1
            candidates.append(
                EntryCandidate(
                    candidate_id=f"entry-{counter:04d}",
                    track_id=track.track_id,
                    round_no=track.round_no,
                    before_observation_id=last_outside.observation_id,
                    after_observation_id=obs.observation_id,
                    from_zone_id=last_outside.zone_id,
                    to_zone_id=obs.zone_id,
                    site=obs.zone_id,
                    crossing_interval_sec=(last_outside.time_sec, obs.time_sec),
                    entry_evidence=last_outside.team_evidence + obs.team_evidence,
                )
            )
            last_outside = None
    return candidates, abstentions
