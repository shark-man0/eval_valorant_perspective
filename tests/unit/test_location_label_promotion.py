"""The recorder's place and the map, from the region name printed above the minimap."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests.unit.test_second_feature_promotion import SHA, observation
from tests.unit.test_timeline_formal_promotion import SOURCE_VIDEO, Timeline, add_round
from valorant_ai_coach.ai.payload import remote_package
from valorant_ai_coach.application.timeline_evaluation import prepare_timeline
from valorant_ai_coach.facts import FactBuilder
from valorant_ai_coach.facts.location_label_promotion import (
    LocationLabelReport,
    Place,
    _respawn,
    drop_contradicted_zones,
    match_map,
)
from valorant_ai_coach.facts.timeline_promotion import TimelinePromoter
from valorant_ai_coach.rules.second_series import SecondRecord, load_second_records

MAIN = {"Corrode": "A メイン", "Ascent": "A メイン"}  # printed on both maps
LOBBY = {"Corrode": "A ロビー", "Ascent": "A ロビー"}
STAIRS = {"Corrode": "中央 階段"}


def rows(places: Mapping[int, Mapping[str, str]], length: int = 140) -> list[SecondRecord]:
    return [replace(observation(s), location=places.get(s, {})) for s in range(length)]


def package(records: list[SecondRecord], *, death_at: int | None = None,
            ) -> tuple[dict[str, Any], dict[str, Any] | None]:
    timeline = Timeline(140)
    add_round(timeline, 1, 0, ally=0, enemy=0, won=True, death_at=death_at)
    add_round(timeline, 2, 70, ally=1, enemy=0, won=True)
    prepared = prepare_timeline(
        timeline.bundle(), match_id="DEV-place", source_video=SOURCE_VIDEO,
        promoter=TimelinePromoter(), second_features=(records, SHA))
    return prepared.packages[0], prepared.reports["location_labels"]


def zones(value: Mapping[str, Any]) -> dict[int, str]:
    return {int(s["time_sec"]): s["player_location"]["zone_id"]
            for s in value["state_snapshots"] if s["player_location"]["zone_id"]}


def walk() -> dict[int, Mapping[str, str]]:
    """Main until 27, stairs from 28; 33 shows the lobby for a single second."""
    return {**dict.fromkeys(range(20, 28), MAIN), **dict.fromkeys(range(28, 60), STAIRS),
            33: LOBBY}


def test_printed_names_give_the_map_and_the_place_with_its_changes() -> None:
    value, report = package(rows(walk()))
    assert value["round_meta"]["map"] == "Corrode"
    seen = zones(value)
    assert seen[28] == "corrode_mid_stairs"  # a snapshot where the place changed
    assert 33 not in seen and set(seen.values()) == {"corrode_a_main", "corrode_mid_stairs"}
    assert report is not None and report["counts"]["place_seconds"] == 40
    facts = [f for f in FactBuilder().build(value) if f.key == "zone_id"]
    assert {f.time_sec for f in facts} == set(seen) and {f.confidence for f in facts} == {0.9}
    sent = remote_package(
        {**value, "deterministic_facts": [f.to_dict() for f in facts]}, image_indexes=())
    assert [(f["value"], f["zone_name"]) for f in sent["deterministic_facts"]] == [
        ("corrode_a_main", "A メイン"), ("corrode_mid_stairs", "中央 階段")]
    assert not any("player_location" in s for s in sent["state_snapshots"])


def test_a_teammates_or_a_dead_recorders_view_gives_no_place() -> None:
    records = rows(walk())
    records[40:45] = [replace(r, observation=replace(r.observation, viewed_agent="Jett"))
                      for r in records[40:45]]
    value, report = package(records, death_at=50)
    assert report is not None and report["rejected"] == {
        "hud_not_recorder": 5, "not_own_live_view": 10}
    assert not set(zones(value)) & {*range(40, 45), *range(50, 60)}


def test_without_label_readings_nothing_changes() -> None:
    value, report = package([observation(s) for s in range(140)])
    assert report is None and value["round_meta"]["map"] == "unknown" and not zones(value)


def test_the_map_must_be_clear_and_foreign_names_are_dropped() -> None:
    assert match_map([MAIN] * 60) is None  # two maps print it
    assert match_map([STAIRS] * 19) is None
    assert match_map([MAIN] * 60 + [STAIRS] * 10) == "Corrode"
    assert match_map([STAIRS] * 60 + [{"Bind": "A ランプ"}] * 5) is None
    value, report = package(rows({**walk(), 45: {"Bind": "A ランプ"}}))
    assert report is not None and report["rejected"] == {"not_on_the_map": 1}
    assert value["round_meta"]["map"] == "Corrode" and 45 not in zones(value)


def test_the_respawn_for_the_next_round_is_not_a_place_of_this_round() -> None:
    site = Place("corrode_b_site", "B サイト")
    spawn = Place("corrode_attacker_side_spawn", "アタッカーサイド スポーン")
    walked = {8: spawn, 9: spawn, 30: site, 40: spawn, 41: site, 55: site, 56: spawn}
    assert _respawn(walked, 50) == 56
    assert _respawn(walked, None) is None and _respawn({49: spawn, 51: spawn}, 50) is None


def test_a_polygon_zone_yields_to_another_printed_name() -> None:
    report = LocationLabelReport("Corrode", places={1: {
        30: Place("corrode_mid_stairs", "中央 階段"), 31: Place("corrode_a_site", "A サイト")}})

    def fact(second: int, value: str, key: str = "zone_id") -> dict[str, Any]:
        return {"key": key, "value": value, "time_sec": float(second)}

    facts = [fact(30, "corrode_mid_bottom"), fact(31, "corrode_a_plant"),
             fact(32, "corrode_mid_bottom"), fact(30, "True", "spatial_context_available")]
    items = {1: {"events": [], "facts": list(facts)}}
    drop_contradicted_zones(items, report)
    assert items[1]["facts"] == facts[1:]


@pytest.mark.parametrize(("read", "expected"), [
    ({"text": "A メイン", "maps": ["Corrode", "Ascent"]}, MAIN),
    ({"text": None, "maps": [], "by_map": {"Summit": "中央 ベンド"}}, {"Summit": "中央 ベンド"}),
    ({"text": None, "maps": []}, {}),
])
def test_labels_can_be_added_to_older_features(
    tmp_path: Path, read: dict[str, Any], expected: dict[str, str],
) -> None:
    sample = {"native_pts_tick": 7, "acquired_frame_sha256": "b" * 64}
    features, labels = tmp_path / "f.jsonl", tmp_path / "l.jsonl"
    features.write_text(json.dumps({"sec": 1.0, "sample": sample}), encoding="utf-8")
    labels.write_text(json.dumps({"sec": 1.0, "sample": sample, "location": read}),
                      encoding="utf-8")
    assert load_second_records(features)[0].location is None
    assert load_second_records(features, labels_path=labels)[0].location == expected
