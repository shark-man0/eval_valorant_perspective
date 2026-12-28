"""The remote copy of a Round is smaller, and says no more and nothing else."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from valorant_ai_coach.ai.coach import MAX_RULES_PER_CALL
from valorant_ai_coach.ai.payload import (
    PAYLOAD_NOTES,
    payload_notes,
    remote_package,
    remote_rule,
)
from valorant_ai_coach.application.round_analyzer import COACH_RULES_PER_CALL

ROOT = Path(__file__).resolve().parents[2]
RULES = json.loads(
    (ROOT / "config" / "valorant_evaluation_rules_v4.json").read_text(encoding="utf-8"))["rules"]
HASH = "ab" * 32


def _fact(number: int, key: str, value: Any, time_sec: float | None, **extra: Any) -> dict:
    return {"fact_id": f"FB{number:04d}", "key": key, "value": value, "confidence": 0.9,
            "source": "hud", "provenance_event_ids": [], "time_sec": time_sec,
            "time_range": None, **extra}


def _remote(keep: tuple[str, ...] = (), images: tuple[int, ...] = (), **parts: Any) -> dict:
    package = {
        "match_id": "M", "round_no": 3, "source_video": {"path": "/private/me.mp4"},
        "round_window": {"start_sec": 0, "end_sec": 100}, "previous_round_context": None,
        "events": [], "state_snapshots": [], "deterministic_facts": [], "frames": [], **parts,
    }
    return remote_package(package, image_indexes=images, keep_fact_ids=keep)


def test_hashes_and_promotion_bookkeeping_are_left_out_but_the_scene_stays() -> None:
    death = {
        "event_id": "tl-player_death-R3-78", "time_sec": 78.0, "type": "player_death",
        "actor": "player", "confidence": 0.7, "attributes": {
            "qualification": "promoted_from_shared_timeline", "producer": "p",
            "promotion_rule": "r", "spectator_view_sec": 83.0,
            "evidence_provenance": {"source": "shared_timeline", "feed_sec": 78.3667,
                                    "evidence_refs": [HASH, f"frame:{HASH}"],
                                    "timeline_candidate_ids": [HASH]},
        },
    }
    sent = _remote(events=[death])
    assert sent["events"] == [{
        "event_id": "tl-player_death-R3-78", "time_sec": 78.0, "type": "player_death",
        "actor": "player", "confidence": 0.7,
        "attributes": {"spectator_view_sec": 83.0, "feed_sec": 78.367},
    }]
    assert "source_video" not in sent and "previous_round_context" not in sent
    assert death["attributes"]["evidence_provenance"]["evidence_refs"]  # the original stays


def test_unknown_values_are_left_out_but_false_zero_and_places_in_lists_stay() -> None:
    event = {"event_id": "e", "time_sec": 5.0, "type": "shot", "attributes": {
        "first_shot": False, "count": 0, "site": "unknown", "zone": None, "magazine": [None, 23]}}
    (sent,) = _remote(events=[event])["events"]
    assert sent["attributes"] == {"first_shot": False, "count": 0, "magazine": [None, 23]}


def test_a_snapshot_event_goes_only_when_its_snapshot_is_sent() -> None:
    def event(second: float, name: str) -> dict:
        return {"event_id": name, "time_sec": second, "type": "state_snapshot", "attributes": {}}

    sent = _remote(
        events=[event(5.0, "with"), event(9.0, "alone"), event(12.0, "cited")],
        state_snapshots=[{"time_sec": 5.0, "hp": 100}, {"time_sec": 12.0, "hp": 40}],
        deterministic_facts=[_fact(1, "hp", 40, 12.0, provenance_event_ids=["cited"])],
    )
    assert [item["event_id"] for item in sent["events"]] == ["alone", "cited"]
    assert sent["state_snapshots"][1] == {"time_sec": 12.0, "hp": 40}


def test_the_same_reading_again_and_again_is_one_fact() -> None:
    facts = [
        _fact(1, "numbers_state", "even", 10.0),
        _fact(2, "weapon", "Vandal", 10.0),
        _fact(3, "numbers_state", "even", 15.0, confidence=0.8127),
        _fact(4, "numbers_state", "advantage", 20.0),
        _fact(5, "numbers_state", "even", 25.0),
        _fact(6, "numbers_state", "even", 60.0),  # nothing was read for 35 seconds
    ]
    sent = [item for item in _remote(deterministic_facts=facts)["deterministic_facts"]
            if item["key"] == "numbers_state"]
    assert sent == [
        {"fact_id": "FB0001", "key": "numbers_state", "value": "even", "time_sec": 10.0,
         "last_time_sec": 15.0, "confidence": 0.812},
        {"fact_id": "FB0004", "key": "numbers_state", "value": "advantage", "time_sec": 20.0,
         "confidence": 0.9},
        {"fact_id": "FB0005", "key": "numbers_state", "value": "even", "time_sec": 25.0,
         "confidence": 0.9},
        {"fact_id": "FB0006", "key": "numbers_state", "value": "even", "time_sec": 60.0,
         "confidence": 0.9},
    ]


def test_a_second_at_which_the_value_was_not_read_splits_a_run() -> None:
    facts = [_fact(n, "weapon", "Vandal", t) for n, t in enumerate((10.0, 12.0, 16.0), 1)]
    snapshots = [{"time_sec": t, "weapon": "Vandal"} for t in (10.0, 12.0, 16.0)]
    whole = _remote(deterministic_facts=facts, state_snapshots=snapshots)
    assert [f["last_time_sec"] for f in whole["deterministic_facts"]] == [16.0]
    snapshots.append({"time_sec": 14.0, "weapon": None})
    split = _remote(deterministic_facts=facts, state_snapshots=snapshots)
    assert [(f["time_sec"], f.get("last_time_sec")) for f in split["deterministic_facts"]] == [
        (10.0, 12.0), (16.0, None)]


def test_an_unknown_reading_ends_a_run_and_cited_facts_stay_on_their_own() -> None:
    facts = [_fact(1, "side", "attack", 10.0), _fact(2, "side", "unknown", 12.0),
             _fact(3, "side", "attack", 14.0), _fact(4, "side", "attack", 16.0),
             _fact(5, "side", "attack", 18.0), _fact(6, "won", True, 10.0),
             _fact(7, "won", 1, 12.0)]
    sent = _remote(("FB0004",), deterministic_facts=facts)["deterministic_facts"]
    assert [item["fact_id"] for item in sent] == [
        "FB0001", "FB0003", "FB0004", "FB0005", "FB0006", "FB0007"]


def test_the_frames_are_those_of_the_images_sent() -> None:
    frames = [{"time_sec": t, "path": f"/private/{t}.jpg", "purpose": "hud_evidence"}
              for t in (1.0, 2.0, 3.0)]
    assert _remote(images=(0, 2), frames=frames)["frames"] == [
        {"time_sec": 1.0}, {"time_sec": 3.0}]


def test_an_enlarged_minimap_is_named_and_explained_with_the_maps_places() -> None:
    frames = [{"time_sec": 1.0, "path": "1.jpg", "purpose": "hud_evidence"},
              {"time_sec": 2.0, "path": "2.jpg", "purpose": "minimap_evidence"}]
    notes = {}
    for name in ("Lotus", "Summit", "unknown"):
        sent = _remote(images=(0, 1), frames=frames, round_meta={"map": name})
        assert sent["frames"] == [
            {"time_sec": 1.0}, {"time_sec": 2.0, "view": "minimap_enlarged"}]
        shown = payload_notes(sent)
        assert shown[:len(PAYLOAD_NOTES)] == PAYLOAD_NOTES
        notes[name] = shown[len(PAYLOAD_NOTES):]
    assert [len(notes[name]) for name in ("Lotus", "Summit", "unknown")] == [2, 2, 1]
    assert "minimap_enlarged" in notes["unknown"][0]
    assert "C（" in notes["Lotus"][1] and "ミッドの条件は使わない" in notes["Lotus"][1]
    assert "中央（" in notes["Summit"][1] and "ミッドの条件" not in notes["Summit"][1]
    # Without such an image nothing is added.
    plain = _remote(images=(0,), frames=frames, round_meta={"map": "Lotus"})
    assert payload_notes(plain) == PAYLOAD_NOTES


def test_a_rule_keeps_what_judges_it() -> None:
    for rule in RULES:
        sent = remote_rule(rule)
        assert sent["human_policy"] == rule["human_policy"]
        assert sent.get("human_exceptions") == rule["human_exceptions"]
        assert "evaluation_instruction" not in sent  # the fixed sentence around the policy
        assert not {"trigger", "automation_policy", "test_tolerance_seconds"} & set(sent)
    own = {**RULES[0], "evaluation_instruction": "この場合だけは別に扱う。"}
    assert remote_rule(own)["evaluation_instruction"] == "この場合だけは別に扱う。"


def test_the_analyzer_and_the_coach_agree_on_the_rules_per_call() -> None:
    assert COACH_RULES_PER_CALL == MAX_RULES_PER_CALL
