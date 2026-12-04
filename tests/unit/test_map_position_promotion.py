from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from valorant_ai_coach.facts.map_position_promotion import (
    MapGeometry,
    PromotionSettings,
    position_candidates,
    zone_role,
)

GEO = MapGeometry("map-a", "test_map", 10.0)  # 10 reference px per metre
CAL = {
    "corroborated": 0.86,
    "temporally_supported:self_ring": 0.80,
    "temporally_supported:map_library_rim": 0.69,
    "isolated:self_ring": 0.55,
    "isolated:map_library_rim": 0.86,
}


def _point(sec: int, xy: tuple[float, float], methods: list[str], zone: str | None = None):
    return {
        "kind": "selected", "map_id": "map-a", "map_reference_px": list(xy),
        "methods_agreeing": methods, "selection_method": methods[0],
        "zone_candidate": zone, "sample": {"sample_sha256": f"s{sec}"},
        "canonical_pixel_verification": "native_frame_pixels",
    }


def _report(points: dict[int, dict]) -> dict:
    return {
        "schema": "development_recorder_map_path_v1", "qualified": False,
        "formal_outputs": 0, "canonical_pass": {}, "timeline_sha256": "t",
        "second_rows": [
            {"timestamp": sec, "recorder_map_observations": [p]} for sec, p in points.items()
        ],
    }


def _timeline(seconds: range, ended: set[int] = frozenset(),
              views: dict[int, tuple[str, str]] | None = None) -> dict:
    views = views or {}

    def state(value: str) -> dict:
        return {"value": value, "status": "OBSERVED"}

    return {"seconds": [
        {"timestamp": s, "round_state": {"value": "ENDED" if s in ended else "ACTIVE"},
         "camera_state": state(views.get(s, ("SELF", "ALIVE"))[0]),
         "life_state": state(views.get(s, ("SELF", "ALIVE"))[1])}
        for s in seconds
    ]}


BOTH = ["self_ring", "map_library_rim"]


def test_isolated_reading_is_never_eligible_even_with_high_confidence() -> None:
    report = _report({10: _point(10, (0, 0), ["map_library_rim"])})
    result = position_candidates(report, _timeline(range(0, 30)), [(1, 0, 29)], GEO,
                                 calibration=CAL)
    (position,) = result["positions"]
    assert position["support"] == "isolated"
    assert position["confidence"] == 0.86
    assert position["eligible"] is False


def test_temporal_support_needs_a_reachable_neighbour_in_the_same_round() -> None:
    points = {
        10: _point(10, (0, 0), ["self_ring"]),
        11: _point(11, (50, 0), ["self_ring"]),   # 5 m: reachable
        20: _point(20, (0, 0), ["self_ring"]),
        21: _point(21, (200, 0), ["self_ring"]),  # 20 m in one second: impossible
        30: _point(30, (0, 0), ["self_ring"]),    # neighbour 31 is in another round
        31: _point(31, (10, 0), ["self_ring"]),
    }
    rounds = [(1, 0, 30), (2, 31, 40)]
    result = position_candidates(_report(points), _timeline(range(0, 41)), rounds, GEO,
                                 calibration=CAL)
    support = {p["sec"]: p["support"] for p in result["positions"]}
    assert support[10] == support[11] == "temporally_supported"
    assert support[20] == support[21] == "isolated"
    assert support[30] == support[31] == "isolated"


def test_uncalibrated_or_low_confidence_support_is_not_eligible() -> None:
    points = {10: _point(10, (0, 0), BOTH), 11: _point(11, (5, 0), ["map_library_rim"])}
    calibration = {"corroborated": 0.86, "temporally_supported:map_library_rim": 0.5}
    result = position_candidates(_report(points), _timeline(range(0, 20)), [(1, 0, 19)],
                                 GEO, calibration=calibration)
    eligible = {p["sec"]: p["eligible"] for p in result["positions"]}
    assert eligible == {10: True, 11: False}
    result = position_candidates(_report(points), _timeline(range(0, 20)), [(1, 0, 19)],
                                 GEO, calibration={})
    assert not any(p["eligible"] for p in result["positions"])


def test_seconds_outside_confirmed_or_playable_rounds_are_dropped() -> None:
    points = {s: _point(s, (0, 0), BOTH) for s in (5, 15, 16)}
    result = position_candidates(_report(points), _timeline(range(0, 20), ended={16}),
                                 [(1, 10, 19)], GEO, calibration=CAL)
    assert [p["sec"] for p in result["positions"]] == [15]


def test_hold_change_and_site_entry_without_path_or_speed() -> None:
    points = {s: _point(s, (0, 0), BOTH, "A Main") for s in range(10, 15)}
    points.update({
        15: _point(15, (60, 0), BOTH, "A Main"),
        16: _point(16, (120, 0), BOTH, "A Site (plant)"),
    })
    result = position_candidates(_report(points), _timeline(range(0, 20)), [(1, 0, 19)],
                                 GEO, calibration=CAL, aliases={"A Site (plant)": "A Plant"})
    events = {e["type"]: e for e in result["events"]}
    hold = events["position_hold"]
    assert (hold["start_sec"], hold["end_sec"]) == (10, 14)
    assert hold["zone_id"] == "test_map_a_main"
    change = events["position_change"]
    assert (change["start_sec"], change["end_sec"]) == (14, 16)
    assert change["displacement_m"] == 12.0
    assert change["to_zone_id"] == "test_map_a_plant"
    assert events["site_arrival"]["zone_id"] == "test_map_a_plant"
    assert result["continuous_path_inferred"] is False
    assert result["instantaneous_speed_inferred"] is False
    forbidden = {"path", "trajectory", "speed", "velocity", "speed_mps", "interpolated"}
    for event in result["events"]:
        assert not forbidden & set(event)
    assert result["formal_outputs"] == 0
    assert result["qualification"] == "development_candidate"


def test_gap_longer_than_allowed_splits_holds() -> None:
    points = {s: _point(s, (0, 0), BOTH) for s in (10, 11, 12, 16, 17, 18)}
    result = position_candidates(_report(points), _timeline(range(0, 20)), [(1, 0, 19)],
                                 GEO, calibration=CAL,
                                 settings=PromotionSettings(min_hold_seconds=2))
    holds = [(e["start_sec"], e["end_sec"]) for e in result["events"]
             if e["type"] == "position_hold"]
    assert holds == [(10, 12), (16, 18)]


@pytest.mark.parametrize("view", [("SPECTATING", "DEAD"), ("SELF", "DEAD"),
                                  ("REPLAY", "ALIVE")])
def test_death_spectating_or_replay_inside_the_gap_splits_runs(view: tuple[str, str]) -> None:
    points = {s: _point(s, (0, 0), BOTH) for s in (10, 11, 12, 15, 16, 17)}
    settings = PromotionSettings(min_hold_seconds=2, max_gap_seconds=3)
    joined = position_candidates(_report(points), _timeline(range(0, 20)), [(1, 0, 19)],
                                 GEO, calibration=CAL, settings=settings)
    assert [(e["start_sec"], e["end_sec"]) for e in joined["events"]] == [(10, 17)]
    split = position_candidates(_report(points), _timeline(range(0, 20), views={14: view}),
                                [(1, 0, 19)], GEO, calibration=CAL, settings=settings)
    assert [(e["start_sec"], e["end_sec"]) for e in split["events"]] == [(10, 12), (15, 17)]
    assert split["counts"]["runs_split_by_view_change"] == 1


def test_change_does_not_join_positions_across_a_revive() -> None:
    points = {10: _point(10, (0, 0), BOTH), 12: _point(12, (100, 0), BOTH)}
    result = position_candidates(
        _report(points), _timeline(range(0, 20), views={11: ("SELF", "DEAD")}),
        [(1, 0, 19)], GEO, calibration=CAL)
    assert not [e for e in result["events"] if e["type"] == "position_change"]


def test_arrival_in_a_plant_zone_from_an_unknown_zone_is_not_a_site_entry() -> None:
    points = {10: _point(10, (0, 0), BOTH), 11: _point(11, (20, 0), BOTH, "A Site (plant)"),
              20: _point(20, (0, 0), BOTH, "A Main"),
              21: _point(21, (20, 0), BOTH, "A Site (plant)")}
    result = position_candidates(_report(points), _timeline(range(0, 30)), [(1, 0, 29)],
                                 GEO, calibration=CAL)
    entries = [e for e in result["events"] if e["type"] == "site_arrival"]
    assert [(e["before_sec"], e["from_zone_id"]) for e in entries] == [(20, "test_map_a_main")]
    assert result["diagnostics"]["site_arrival_unconfirmed"] == {"from_unknown_zone": 1}


def test_zone_needs_the_metric_margin_from_every_boundary() -> None:
    square = [[0, 0], [100, 0], [100, 100], [0, 100]]
    zones = {"ref": {"A Main": square, "A Site (plant)": [[100, 0], [200, 0], [200, 100],
                                                          [100, 100]]}}
    points = {s: _point(s, xy, BOTH) for s, xy in
              ((10, (50, 50)), (11, (95, 50)), (12, (150, 50)), (13, (300, 50)))}
    for point in points.values():
        point["reference_sha256"] = "ref"
    result = position_candidates(_report(points), _timeline(range(0, 20)), [(1, 0, 19)],
                                 GEO, calibration=CAL, zones=zones,
                                 settings=PromotionSettings(method_disagreement_m=1.25))
    status = {p["sec"]: (p["zone_status"], p["zone_id"]) for p in result["positions"]}
    assert status == {10: ("inside", "test_map_a_main"), 11: ("boundary", None),
                      12: ("inside", "test_map_a_site_plant"),
                      13: ("outside_registered", None)}
    # 10 -> 11 -> 12 crosses the boundary; the reading before the boundary decides.
    entries = [e for e in result["events"] if e["type"] == "site_arrival"]
    assert [(e["before_sec"], e["after_sec"], e["from_zone_id"]) for e in entries] == [
        (10, 12, "test_map_a_main")]
    # From outside every registered Zone, through the boundary: not an entry.
    points = {s: _point(s, xy, BOTH) for s, xy in
              ((10, (50, 150)), (11, (150, 105)), (12, (150, 50)))}
    for point in points.values():
        point["reference_sha256"] = "ref"
    result = position_candidates(_report(points), _timeline(range(0, 20)), [(1, 0, 19)],
                                 GEO, calibration=CAL, zones=zones)
    assert not [e for e in result["events"] if e["type"] == "site_arrival"]
    assert result["diagnostics"]["site_arrival_unconfirmed"] == {"from_unknown_zone": 1}


def test_change_within_the_method_disagreement_of_the_threshold_is_dropped() -> None:
    points = {10: _point(10, (0, 0), BOTH), 11: _point(11, (55, 0), BOTH),
              20: _point(20, (0, 0), BOTH), 21: _point(21, (70, 0), BOTH)}
    result = position_candidates(_report(points), _timeline(range(0, 30)), [(1, 0, 29)],
                                 GEO, calibration=CAL)
    changes = [e for e in result["events"] if e["type"] == "position_change"]
    assert [(e["start_sec"], e["displacement_m"]) for e in changes] == [(20, 7.0)]
    assert result["diagnostics"]["position_change_within_method_disagreement"] == 1


@pytest.mark.parametrize(("name", "role"), [
    ("A Main", ("approach", "A")), ("B Lobby", ("approach", "B")),
    ("A Link / Hall / Art", ("approach", "A")), ("bind_b_long_interior", ("approach", "B")),
    ("bind_a_shower_interior", ("approach", "A")), ("Mid Courtyard", ("mid", None)),
    ("Mid / Transit", ("mid", None)), ("Defender Side Spawn", ("spawn", None)),
    ("Attacker Side Cave", ("spawn", None)), ("bind_defender_spawn_interior", ("spawn", None)),
    ("A plant core", ("plant", "A")), ("haven_c_plant", ("plant", "C")),
    ("A Tree", ("site_side", "A")), ("bind_a_lamps_interior", ("site_side", "A")),
])
def test_zone_roles_come_from_the_name(name: str, role: tuple) -> None:
    assert zone_role(name) == role


@pytest.mark.parametrize(("origin", "confirmed"), [
    ("A Main", True), ("Mid Top", True), ("B Main", True), ("Defender Side Spawn", True),
    ("A Tree", False)])
def test_site_entry_needs_a_known_zone_outside_the_site(origin: str, confirmed: bool) -> None:
    points = {10: _point(10, (0, 0), BOTH, origin), 11: _point(11, (10, 0), BOTH),
              12: _point(12, (20, 0), BOTH, "A plant core")}
    result = position_candidates(_report(points), _timeline(range(0, 20)), [(1, 0, 19)],
                                 GEO, calibration=CAL)
    entries = [e for e in result["events"] if e["type"] == "site_arrival"]
    if confirmed:
        assert [(e["before_sec"], e["after_sec"], e["site"]) for e in entries] == [
            (10, 12, "A")]
    else:
        assert not entries
        assert result["diagnostics"]["site_arrival_unconfirmed"] == {"from_site_side_zone": 1}


def test_entry_origin_older_than_the_lookback_is_unknown() -> None:
    points = {s: _point(s, (0, 0), BOTH) for s in range(10, 17)}
    points[10] = _point(10, (0, 0), BOTH, "A Main")
    points[17] = _point(17, (10, 0), BOTH, "A plant core")
    result = position_candidates(_report(points), _timeline(range(0, 20)), [(1, 0, 19)],
                                 GEO, calibration=CAL)
    assert not [e for e in result["events"] if e["type"] == "site_arrival"]


def test_a_walk_without_any_large_step_is_a_change_between_holds() -> None:
    points = {s: _point(s, (0, 0), BOTH) for s in range(10, 14)}          # hold 10..13
    points.update({s: _point(s, (30 * (s - 13), 0), BOTH) for s in range(14, 18)})  # 3 m/s
    points.update({s: _point(s, (120, 0), BOTH) for s in range(18, 22)})  # hold 17..21
    result = position_candidates(_report(points), _timeline(range(0, 30)), [(1, 0, 29)],
                                 GEO, calibration=CAL)
    changes = [e for e in result["events"] if e["type"] == "position_change"]
    assert [(e["start_sec"], e["end_sec"], e["displacement_m"]) for e in changes] == [
        (13, 17, 12.0)]
    assert {k for e in result["events"] for k in e} & {"path", "speed_mps", "velocity"} == set()


def test_a_dash_is_counted_but_does_not_end_the_run() -> None:
    points = {s: _point(s, (0, 0), BOTH) for s in range(10, 14)}
    points.update({s: _point(s, (500, 0), BOTH) for s in range(14, 18)})  # 50 m in 1 s
    result = position_candidates(_report(points), _timeline(range(0, 30)), [(1, 0, 29)],
                                 GEO, calibration=CAL)
    assert result["counts"]["steps_faster_than_running"] == 1
    assert result["counts"]["runs"] == 1
    holds = [(e["start_sec"], e["end_sec"]) for e in result["events"]
             if e["type"] == "position_hold"]
    assert holds == [(10, 13), (14, 17)]


def test_unbound_report_is_refused() -> None:
    report = _report({})
    report["formal_outputs"] = 1
    with pytest.raises(ValueError):
        position_candidates(report, _timeline(range(0, 5)), [], GEO, calibration=CAL)


def _calibrate_module():
    path = Path(__file__).resolve().parents[2] / "scripts/map_canonical/calibrate_positions.py"
    spec = importlib.util.spec_from_file_location("calibrate_positions", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_calibration_counts_unclear_as_wrong_and_requires_full_labels() -> None:
    module = _calibrate_module()
    sample = [{"id": i, "tier": "corroborated" if i < 4 else "isolated:self_ring"}
              for i in range(8)]
    result = module.calibrate(sample, {"correct": [0, 1, 2, 3, 4, 5], "wrong": [6],
                                       "unclear": [7]})
    assert result["tiers"]["isolated:self_ring"]["precision_excluding_unclear"] == 0.6667
    assert result["confidence"]["isolated:self_ring"] == round(module.wilson_lower(2, 4), 4)
    assert result["confidence"]["corroborated"] == round(module.wilson_lower(4, 4), 4)
    with pytest.raises(ValueError):
        module.calibrate(sample, {"correct": [0, 1]})


def _cells():
    import numpy as np

    from valorant_ai_coach.facts.map_position_promotion import CalloutCells

    labels = np.zeros((40, 120), np.int16)
    labels[:, 40:80] = 1
    labels[:, 80:] = 2
    boundary = np.minimum.reduce([np.abs(np.arange(120) - 40) - 0.5,
                                  np.abs(np.arange(120) - 80) - 0.5]).astype(np.float32)
    boundary = np.tile(np.abs(boundary), (40, 1))
    regions = [{"name": "A Main"}, {"name": "A Site"}, {"name": "Mid Top", "unreliable": True}]
    return {"ref": CalloutCells(labels, boundary, regions)}


def _cell_points(xs: dict[int, float]) -> dict:
    points = {}
    for sec, x in xs.items():
        point = _point(sec, (x, 20), BOTH)
        point["reference_sha256"] = "ref"
        points[sec] = point
    return points


def test_callout_regions_give_zones_and_confirm_an_entry_from_an_approach() -> None:
    points = _cell_points({10: 20, 11: 30, 12: 45, 13: 60})
    result = position_candidates(_report(points), _timeline(range(0, 20)), [(1, 0, 19)],
                                 GEO, calibration=CAL, callout_cells=_cells())
    status = {p["sec"]: (p["callout_zone_status"], p["callout_zone_id"])
              for p in result["positions"]}
    assert status[10] == ("inside", "test_map_a_main")
    assert status[12][0] == "boundary"  # 0.45 m from the A Main / A Site boundary
    assert status[13] == ("inside", "test_map_a_site")
    entries = [e for e in result["events"] if e["type"] == "site_arrival"]
    assert [(e["before_sec"], e["after_sec"], e["site"], e["from_zone_role"])
            for e in entries] == [(10, 13, "A", "approach")]  # 11 is 0.95 m from a boundary


def test_an_unreliable_callout_region_gives_no_zone() -> None:
    points = _cell_points({10: 100})
    result = position_candidates(_report(points), _timeline(range(0, 20)), [(1, 0, 19)],
                                 GEO, calibration=CAL, callout_cells=_cells())
    (position,) = result["positions"]
    assert (position["callout_zone_status"], position["callout_zone_id"]) == (
        "unreliable_region", None)


def test_callout_regions_follow_the_floor_and_never_cross_a_wall() -> None:
    import numpy as np

    path = (Path(__file__).resolve().parents[2]
            / "scripts/map_canonical/build_callout_cells.py")
    spec = importlib.util.spec_from_file_location("build_callout_cells", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    floor = np.zeros((30, 60), bool)
    floor[5:25, 5:25] = True       # room of seed 0
    floor[5:25, 35:55] = True      # room of seed 1
    floor[22:25, 25:35] = True     # corridor at the bottom joins them
    labels = module.callout_cells(floor, [(15, 15), (15, 45)])
    # Straight-line nearest would split at x = 30; along the floor, the wall at x 25..35
    # (rows 5..21) is never crossed, and every floor pixel belongs to its own room's seed.
    assert (labels[5:25, 5:25] == 0).all() and (labels[5:25, 35:55] == 1).all()
    assert set(np.unique(labels)) == {0, 1}
    boundary = module.boundary_distance(labels)
    assert boundary[15, 15] > boundary[23, 30]


def _areas(tmp_path: Path):
    import json

    from valorant_ai_coach.facts.map_position_promotion import SiteAreas

    zones = {"maps": [{"map_id": "map-a", "reference_sha256": "ref", "polygons": {
        "A Main": [[0, 0], [40, 0], [40, 40], [0, 40]],
        "A Site": [[40, 0], [80, 0], [80, 40], [40, 40]],
        "A Site (part 02)": [[80, 0], [100, 0], [100, 40], [80, 40]],
        "a_plant": [[60, 10], [70, 10], [70, 30], [60, 30]],
        "Mid Hall": [[200, 0], [240, 0], [240, 40], [200, 40]],
        "A Site [v5 completion] (v5)": [[100, 0], [110, 0], [110, 40], [100, 40]],
        "Mid Top": [[240, 0], [280, 0], [280, 40], [240, 40]],
    }}]}
    roles = {
        "maps": [{"map": "Test", "map_id": "map-a"}],
        "groups": [
            {"map": "Test", "name": "A Main", "role": "approach", "site": "A",
             "polygon_keys": ["A Main"]},
            {"map": "Test", "name": "A Site", "role": "site", "site": "A",
             "polygon_keys": ["A Site", "A Site (part 02)"]},
            {"map": "Test", "name": "Mid Hall", "role": "approach", "site": None,
             "polygon_keys": ["Mid Hall"]},
            {"map": "Test", "name": "Mid Top", "role": "mid", "site": None,
             "polygon_keys": ["Mid Top"]},
            {"map": "Test", "name": "A Site [v5 completion]", "role": "site", "site": "A",
             "semantic_parent": "A Site", "polygon_keys": ["A Site [v5 completion] (v5)"]},
        ],
        "polygon_roles": [{"map_id": "map-a", "name": "Mid Hall", "role": "approach",
                           "site": "A"}],
    }
    (tmp_path / "zones.json").write_text(json.dumps(zones), encoding="utf-8")
    (tmp_path / "roles.json").write_text(json.dumps(roles), encoding="utf-8")
    return SiteAreas.load(tmp_path / "roles.json", tmp_path / "zones.json")


def test_whole_site_regions_are_a_hierarchy_over_the_plant_zone(tmp_path: Path) -> None:
    areas, overrides = _areas(tmp_path)
    layer = areas["ref"]
    # The line between the two parts of A Site is not an outline: 80 is inside.
    assert layer.classify((80, 20), 5)[0:2] == ("inside", ("A Site", "site", "A"))
    # The shared outline of A Main and A Site is uncertain ground.
    assert layer.classify((38, 20), 5)[0] == "boundary"
    assert layer.classify((10, 20), 5)[0:2] == ("inside", ("A Main", "approach", "A"))
    assert layer.classify((150, 20), 5)[0] == "outside_registered"
    assert overrides[("map-a", "Mid Hall")] == ("approach", "A")
    # A completion is merged into its parent: no outline at x = 100.
    assert layer.classify((100, 20), 5)[0:2] == ("inside", ("A Site", "site", "A"))
    assert len(layer.regions) == 4
    # A line shared by two regions away from any site goes to the first in file order.
    assert layer.classify((240, 20), 5)[0:2] == ("inside", ("Mid Hall", "approach", None))


def test_entry_from_an_approach_region_into_a_whole_site_region(tmp_path: Path) -> None:
    areas, overrides = _areas(tmp_path)
    points = {}
    for sec, x in {10: 10, 11: 20, 12: 55}.items():
        point = _point(sec, (x, 20), BOTH)
        point["reference_sha256"] = "ref"
        points[sec] = point
    result = position_candidates(_report(points), _timeline(range(0, 20)), [(1, 0, 19)],
                                 GEO, calibration=CAL, site_areas=areas,
                                 role_overrides=overrides)
    entries = [e for e in result["events"] if e["type"] == "site_arrival"]
    assert [(e["before_sec"], e["after_sec"], e["site"], e["from_zone_role"])
            for e in entries] == [(11, 12, "A", "approach")]
    assert {p["sec"]: p["area_status"] for p in result["positions"]} == {
        10: "inside", 11: "inside", 12: "inside"}


def test_tracked_positions_use_the_narrower_track_margin(tmp_path: Path) -> None:
    areas, overrides = _areas(tmp_path)
    points = {}
    for sec, methods in ((10, ["self_marker_track"]), (11, ["map_library_rim"])):
        point = _point(sec, (31, 20), methods)  # 0.9 m from the A Main / A Site outline
        point["reference_sha256"] = "ref"
        points[sec] = point
    cal = {**CAL, "temporally_supported:self_marker_track": 0.83}
    result = position_candidates(_report(points), _timeline(range(0, 20)), [(1, 0, 19)],
                                 GEO, calibration=cal, site_areas=areas,
                                 role_overrides=overrides)
    status = {p["sec"]: (p["area_status"], p["zone_margin_m"]) for p in result["positions"]}
    assert status[10] == ("inside", 0.6)
    assert status[11] == ("boundary", 1.25)


def _entry_run(tmp_path: Path, context: dict[str, str], *, stay: int = 3,
               result: str = "loss") -> dict:
    areas, overrides = _areas(tmp_path)
    points = {}
    path = {10: 10, 11: 20, 12: 55} | {12 + k: 55 + k for k in range(1, stay + 1)}
    for sec, x in path.items():
        point = _point(sec, (x, 20), BOTH)
        point["reference_sha256"] = "ref"
        points[sec] = point
    row = {"start_second": "0", "end_second": "19", "plant_after_sec": "UNKNOWN",
           "plant_by_sec": "UNKNOWN", "plant_site": "UNKNOWN"} | context
    return position_candidates(_report(points), _timeline(range(0, 20)), [(1, 0, 19)],
                               GEO, calibration=CAL, site_areas=areas,
                               role_overrides=overrides, round_context=[row],
                               round_results={1: result})


def test_attack_arrival_before_the_plant_held_three_seconds_is_an_entry(tmp_path: Path) -> None:
    result = _entry_run(tmp_path, {"side": "attack"})
    entries = [e for e in result["events"] if e["type"] == "entry"]
    assert [(e["kind"], e["site"], e["secured_by"]) for e in entries] == [
        ("attack", "A", ["held_3s"])]
    assert result["counts"]["site_arrival"] == 1 and result["counts"]["entry_attack"] == 1


def test_attack_entry_secured_by_a_later_plant_at_that_site(tmp_path: Path) -> None:
    result = _entry_run(tmp_path, {"side": "attack", "plant_after_sec": "14",
                                   "plant_by_sec": "15", "plant_site": "A"}, stay=1)
    entries = [e for e in result["events"] if e["type"] == "entry"]
    assert [e["secured_by"] for e in entries] == [["planted_here"]]


def test_short_attack_arrival_without_plant_is_not_secured(tmp_path: Path) -> None:
    result = _entry_run(tmp_path, {"side": "attack"}, stay=1)
    assert not [e for e in result["events"] if e["type"] == "entry"]
    assert [r["reason"] for r in result["diagnostics"]["arrivals_not_entry"]] == [
        "not_secured"]


@pytest.mark.parametrize(("context", "reason"), [
    ({"side": "attack", "plant_after_sec": "5", "plant_by_sec": "6", "plant_site": "B"},
     "attack_after_plant"),
    ({"side": "defense"}, "defense_before_plant"),
    ({"side": "defense", "plant_after_sec": "5", "plant_by_sec": "6", "plant_site": "B"},
     "not_the_planted_site"),
    ({"side": "defense", "plant_after_sec": "5", "plant_by_sec": "6"},
     "planted_site_unknown"),
    ({"side": "UNKNOWN"}, "side_unknown"),
    ({"side": "attack", "plant_after_sec": "11", "plant_by_sec": "13", "plant_site": "A"},
     "during_plant_time_range"),
])
def test_moves_into_a_site_that_are_not_entries(tmp_path: Path, context: dict[str, str],
                                                 reason: str) -> None:
    result = _entry_run(tmp_path, context)
    assert not [e for e in result["events"] if e["type"] == "entry"]
    assert [r["reason"] for r in result["diagnostics"]["arrivals_not_entry"]] == [reason]


def test_retake_of_the_planted_site_secured_by_winning_the_round(tmp_path: Path) -> None:
    context = {"side": "defense", "plant_after_sec": "5", "plant_by_sec": "6",
               "plant_site": "A"}
    result = _entry_run(tmp_path, context, stay=1, result="win")
    entries = [e for e in result["events"] if e["type"] == "entry"]
    assert [(e["kind"], e["secured_by"]) for e in entries] == [("retake", ["round_won"])]
