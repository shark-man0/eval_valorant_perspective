"""Synthetic checks of static map fixture detection (development only)."""

from __future__ import annotations

from valorant_ai_coach.ally_entry.models import (
    MarkerObservation,
    ObservedTeam,
    RegistrationMethod,
    TriState,
    ZoneStatus,
)
from valorant_ai_coach.ally_entry.static_fixtures import (
    FixtureParameters,
    find_fixtures,
    near_fixture,
)

PPM = 10.0  # reference px per metre


def _reading(oid: str, round_no: int, pos: tuple[float, float],
             frame: str) -> MarkerObservation:
    return MarkerObservation(
        observation_id=oid, acquisition_id="acq", epoch=0, native_pts_tick=0,
        native_time_base="1/90000", time_sec=1.0, round_no=round_no, sample_sha256=frame,
        decoded_full_pixel_sha256="a" * 64, minimap_roi_pixel_sha256="b" * 64,
        timeline_pixel_match=True, roi_box_1080p=(0, 0, 300, 300),
        observed_team=ObservedTeam.ALLY, team_evidence=(), is_recorder=TriState.FALSE,
        recorder_evidence=(), agent_uuid=None, identity_method="test",
        roi_center_px=pos, map_reference_px=pos, position_uncertainty_px=4.0,
        registration_method=RegistrationMethod.PER_FRAME_VERIFIED, registration_fit=0.9,
        zone_id=None, zone_status=ZoneStatus.OUTSIDE_SITE)


def test_spot_read_in_every_round_is_a_fixture_and_moving_allies_are_not() -> None:
    readings = []
    for r in range(1, 7):
        for k in range(5):
            frame = f"r{r}f{k}"
            readings.append(_reading(f"fix{r}{k}", r, (100.0 + 0.3 * k, 200.0), frame))
            readings.append(_reading(f"ally{r}{k}", r, (300.0 + 40 * k + 7 * r, 50.0), frame))
    fixtures = find_fixtures(readings, frames_read=30, px_per_m=PPM)
    assert len(fixtures) == 1
    assert abs(fixtures[0]["x"] - 100.6) < 1 and fixtures[0]["round_share"] == 1.0
    assert near_fixture((105.0, 200.0), fixtures, px_per_m=PPM)
    assert not near_fixture((120.0, 200.0), fixtures, px_per_m=PPM)
    assert not near_fixture(None, fixtures, px_per_m=PPM)


def test_too_few_rounds_or_rare_spot_finds_nothing() -> None:
    few = [_reading(f"a{r}", r, (100.0, 200.0), f"f{r}") for r in range(1, 4)]
    assert find_fixtures(few, frames_read=3, px_per_m=PPM) == []
    rare = [_reading(f"b{r}", r, (100.0, 200.0), f"f{r}") for r in range(1, 7)]
    assert find_fixtures(rare, frames_read=600, px_per_m=PPM) == []


def test_fixture_parameters_hash_changes_with_values() -> None:
    assert FixtureParameters().sha256() == FixtureParameters().sha256()
    assert FixtureParameters().sha256() != FixtureParameters(exclusion_radius_m=2.0).sha256()
