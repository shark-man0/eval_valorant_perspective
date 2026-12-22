"""Synthetic tests for the ally-entry candidate logic.

These tests use hand-built observations only. They verify the contract
conditions from the handoff (no interpolation, no identity swap after
overlap, SELF/ALIVE/OBSERVED only, per-frame verified registration
only, first-seen-inside is not an entry, no formal output). They say
nothing about pixel-level detection quality, which needs DEVELOPMENT
recordings and is measured separately.
"""
from __future__ import annotations

from valorant_ai_coach.ally_entry.crossing import CrossingConfig, find_entries
from valorant_ai_coach.ally_entry.models import (
    Evidence,
    MarkerObservation,
    ObservedTeam,
    RegistrationMethod,
    TriState,
    ZoneStatus,
)
from valorant_ai_coach.ally_entry.tracking import associate

SITE = "zone_a_main"
CFG = CrossingConfig(site_zone_ids=frozenset({SITE}))
EV = (Evidence(kind="portrait", detail="ally portrait matched", confidence=0.95),)
EV_REC = (
    Evidence(kind="recorder_reference", detail="differs from recorder marker", confidence=0.9),
)


def obs(
    oid: str,
    t: float,
    zone: ZoneStatus,
    zone_id: str | None,
    pos: tuple[float, float],
    *,
    round_no: int = 3,
    team: ObservedTeam = ObservedTeam.ALLY,
    recorder: TriState = TriState.FALSE,
    registration: RegistrationMethod = RegistrationMethod.PER_FRAME_VERIFIED,
    camera: str = "SELF",
    observed: bool = True,
    pixel_match: bool | None = True,
    occluded: bool = False,
    overlap_with: tuple[str, ...] = (),
) -> MarkerObservation:
    return MarkerObservation(
        observation_id=oid,
        acquisition_id="acq-1",
        epoch=1,
        native_pts_tick=int(t * 90000),
        native_time_base="1/90000",
        time_sec=t,
        round_no=round_no,
        sample_sha256=None,
        decoded_full_pixel_sha256="a" * 64,
        minimap_roi_pixel_sha256="b" * 64,
        timeline_pixel_match=pixel_match,
        roi_box_1080p=(0, 0, 300, 300),
        observed_team=team,
        team_evidence=EV,
        is_recorder=recorder,
        recorder_evidence=EV_REC,
        agent_uuid=None,
        identity_method="portrait+temporal",
        roi_center_px=pos,
        map_reference_px=pos,
        position_uncertainty_px=4.0,
        registration_method=registration,
        registration_fit=0.98,
        zone_id=zone_id,
        zone_status=zone,
        occluded=occluded,
        overlap_with=overlap_with,
        camera_state=camera,
        life_state="ALIVE",
        state_observed=observed,
    )


def run(observations):
    tracks, t_abs = associate(observations)
    candidates, c_abs = find_entries(tracks, CFG)
    return tracks, candidates, t_abs + c_abs


def test_normal_entry_produces_candidate_with_interval():
    _, candidates, _ = run(
        [
            obs("o1", 10.0, ZoneStatus.OUTSIDE_SITE, "zone_a_link", (100.0, 100.0)),
            obs("o2", 11.0, ZoneStatus.INSIDE_SITE, SITE, (120.0, 105.0)),
        ]
    )
    assert len(candidates) == 1
    c = candidates[0]
    assert c.proposed_type == "ally_entry_start"
    assert c.crossing_interval_sec == (10.0, 11.0)  # interval kept, not interpolated
    assert c.tactical_intent == "UNKNOWN"


def test_first_seen_inside_is_not_an_entry():
    _, candidates, abstentions = run(
        [obs("o1", 10.0, ZoneStatus.INSIDE_SITE, SITE, (120.0, 105.0))]
    )
    assert candidates == []
    assert any(a.reason_code == "first_seen_inside_site" for a in abstentions)


def test_recorder_marker_never_enters():
    _, candidates, abstentions = run(
        [
            obs(
                "o1",
                10.0,
                ZoneStatus.OUTSIDE_SITE,
                "zone_a_link",
                (100.0, 100.0),
                recorder=TriState.TRUE,
            ),
            obs("o2", 11.0, ZoneStatus.INSIDE_SITE, SITE, (120.0, 105.0), recorder=TriState.TRUE),
        ]
    )
    assert candidates == []
    assert any(a.reason_code == "recorder_not_excluded" for a in abstentions)


def test_majority_vote_registration_is_not_a_basis():
    _, candidates, abstentions = run(
        [
            obs("o1", 10.0, ZoneStatus.OUTSIDE_SITE, "zone_a_link", (100.0, 100.0)),
            obs(
                "o2", 11.0, ZoneStatus.INSIDE_SITE, SITE, (120.0, 105.0),
                registration=RegistrationMethod.INTERVAL_MAJORITY_PROVISIONAL,
            ),
        ]
    )
    assert candidates == []
    assert any(a.reason_code == "registration_not_verified" for a in abstentions)


def test_spectator_interval_is_rejected():
    _, candidates, abstentions = run(
        [
            obs(
                "o1",
                10.0,
                ZoneStatus.OUTSIDE_SITE,
                "zone_a_link",
                (100.0, 100.0),
                camera="SPECTATOR",
            ),
            obs("o2", 11.0, ZoneStatus.INSIDE_SITE, SITE, (120.0, 105.0), camera="SPECTATOR"),
        ]
    )
    assert candidates == []
    assert any(a.reason_code == "not_self_alive_observed" for a in abstentions)


def test_pixel_lineage_mismatch_is_rejected():
    _, candidates, abstentions = run(
        [
            obs(
                "o1",
                10.0,
                ZoneStatus.OUTSIDE_SITE,
                "zone_a_link",
                (100.0, 100.0),
                pixel_match=None,
            ),
            obs("o2", 11.0, ZoneStatus.INSIDE_SITE, SITE, (120.0, 105.0), pixel_match=None),
        ]
    )
    assert candidates == []
    assert any(a.reason_code == "pixel_lineage_mismatch" for a in abstentions)


def test_gap_is_not_bridged():
    # 10 s of absence: tracking must not join the two sightings into one
    # track, so no crossing can be claimed across the gap.
    tracks, candidates, _ = run(
        [
            obs("o1", 10.0, ZoneStatus.OUTSIDE_SITE, "zone_a_link", (100.0, 100.0)),
            obs("o2", 20.0, ZoneStatus.INSIDE_SITE, SITE, (120.0, 105.0)),
        ]
    )
    assert len(tracks) == 2
    assert candidates == []


def test_round_boundary_is_not_crossed():
    tracks, candidates, _ = run(
        [
            obs("o1", 10.0, ZoneStatus.OUTSIDE_SITE, "zone_a_link", (100.0, 100.0), round_no=3),
            obs("o2", 11.0, ZoneStatus.INSIDE_SITE, SITE, (120.0, 105.0), round_no=4),
        ]
    )
    assert len(tracks) == 2
    assert candidates == []


def test_post_overlap_ambiguity_closes_tracks():
    # Two ally markers overlap; afterwards a single sighting could
    # continue either track. It must not be assigned to one of them.
    tracks, _, abstentions = run(
        [
            obs("a1", 10.0, ZoneStatus.OUTSIDE_SITE, "zone_a_link", (100.0, 100.0), occluded=True),
            obs("b1", 10.0, ZoneStatus.OUTSIDE_SITE, "zone_a_link", (112.0, 100.0), occluded=True),
            obs(
                "x1",
                11.0,
                ZoneStatus.OUTSIDE_SITE,
                "zone_a_link",
                (106.0, 100.0),
                overlap_with=("a1", "b1"),
            ),
        ]
    )
    assert any(a.reason_code == "identity_swap_ambiguous" for a in abstentions)
    # x1 starts its own track instead of extending a1 or b1.
    assert all(len(t.observations) == 1 for t in tracks)


def test_bundle_never_claims_formal_output():
    from valorant_ai_coach.ally_entry.models import OutputBundle

    bundle = OutputBundle(
        source_sha256="s", timeline_sha256="t", map_id="m", reference_sha256="r",
        decoder_fingerprint="d", zone_version="z1", zone_hash="zh",
    )
    d = bundle.to_dict()
    assert d["qualified"] is False
    assert d["formal_outputs"] == 0
