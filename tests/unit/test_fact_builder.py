from __future__ import annotations

import json
from pathlib import Path

import pytest

from valorant_ai_coach.facts import FactBuilder

ROOT = Path(__file__).resolve().parents[2]


def load_case(case_id: str) -> dict:
    path = ROOT / "tests" / "cases" / case_id / "input.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_builder_derives_missing_snapshot_and_event_facts_without_conclusions() -> None:
    package = load_case("TC-006")
    package["deterministic_facts"] = []
    facts = FactBuilder().build(package)
    values = {(fact.key, fact.value) for fact in facts}
    assert ("side", "attack") in values
    assert ("player_role", "controller") in values
    assert ("numbers_state", "even") in values
    assert ("preaim_lead_sec", 0.7) in values
    valid_sources = {"hud", "visual", "event_normalization", "derived_code", "config", "audio"}
    assert all(fact.source in valid_sources for fact in facts)
    serialized = json.dumps([fact.to_dict() for fact in facts], ensure_ascii=False).lower()
    assert all(term not in serialized for term in ("good", "bad", "improve", "unscored"))


def test_enrich_preserves_input_and_does_not_duplicate_existing_facts() -> None:
    package = load_case("TC-003")
    original_count = len(package["deterministic_facts"])
    enriched = FactBuilder().enrich(package)
    assert len(package["deterministic_facts"]) == original_count
    identities = [
        (fact["key"], json.dumps(fact["value"], sort_keys=True), fact.get("time_sec"))
        for fact in enriched["deterministic_facts"]
    ]
    assert len(identities) == len(set(identities))


def test_unknown_spatial_values_are_not_invented() -> None:
    package = load_case("TC-038")
    package["deterministic_facts"] = []
    facts = FactBuilder().build(package)
    keys = {fact.key for fact in facts}
    assert "spatial_context_available" not in keys
    assert "cover_available" not in keys
    assert "escape_route_available" not in keys
    assert "line_of_sight_state" not in keys


def test_generated_ids_do_not_collide_and_observable_context_is_derived() -> None:
    package = load_case("TC-029")
    package["deterministic_facts"] = [
        {
            "fact_id": "FB0001",
            "key": "custom_observation",
            "value": True,
            "time_sec": None,
            "time_range": None,
            "confidence": 1.0,
            "source": "config",
            "provenance_event_ids": [],
        }
    ]
    facts = FactBuilder().build(package)
    assert all(fact.fact_id != "FB0001" for fact in facts)
    values = {(fact.key, fact.value) for fact in facts}
    assert ("first_death_by_player", True) in values
    assert ("clutch_state", False) in values


def test_builder_emits_ultimate_without_agent_metadata() -> None:
    package = load_case("TC-029")
    package["events"].append(
        {
            "event_id": "E-ULT",
            "time_sec": 20.0,
            "type": "ability_state",
            "actor": "player",
            "attributes": {
                "slot": 3,
                "keybind_role": "X",
                "semantic_role": "ultimate",
                "ability_name": None,
                "available": True,
                "charges_remaining": None,
            },
            "confidence": 0.93,
        }
    )

    facts = FactBuilder().build(package)

    ultimate = next(fact for fact in facts if fact.key == "ultimate_available")
    assert ultimate.value is True
    assert ultimate.confidence == 0.93
    assert ultimate.provenance_event_ids == ("E-ULT",)


def _shot(event_id: str, confidence: float, weapon: str = "vandal") -> dict:
    return {
        "event_id": event_id,
        "time_sec": 5.0,
        "type": "shot",
        "actor": "player",
        "attributes": {"weapon": weapon},
        "confidence": confidence,
    }


def _weapon_facts(events: list[dict], *, snapshot: float | None = None, given=()) -> list:
    snapshots = [] if snapshot is None else [
        {"time_sec": 5.0, "weapon": "vandal", "source_confidence": {"weapon": snapshot}}
    ]
    package = {
        "events": events, "state_snapshots": snapshots, "deterministic_facts": list(given),
    }
    return [fact for fact in FactBuilder().build(package) if fact.key == "weapon"]


@pytest.mark.parametrize("order", [("weak", "strong"), ("strong", "weak")])
def test_repeated_fact_keeps_its_strongest_reading_in_any_order(order) -> None:
    confidence = {"weak": 0.7, "strong": 0.99}
    (fact,) = _weapon_facts([_shot(name, confidence[name]) for name in order])
    assert fact.confidence == 0.99
    assert fact.provenance_event_ids == ("strong",)


def test_repeated_fact_takes_confidence_source_and_provenance_from_one_reading() -> None:
    (stronger_event,) = _weapon_facts([_shot("E1", 0.99)], snapshot=0.7)
    assert stronger_event.confidence == 0.99
    assert stronger_event.source == "event_normalization"
    assert stronger_event.provenance_event_ids == ("E1",)
    (stronger_snapshot,) = _weapon_facts([_shot("E1", 0.7)], snapshot=0.99)
    assert stronger_snapshot.confidence == 0.99
    assert stronger_snapshot.source == "hud"
    assert stronger_snapshot.provenance_event_ids == ()


def test_equal_readings_are_not_added_up_and_conflicts_stay_separate() -> None:
    (fact,) = _weapon_facts([_shot("E1", 0.7), _shot("E2", 0.7)])
    assert (fact.confidence, fact.provenance_event_ids) == (0.7, ("E1",))
    conflict = _weapon_facts([_shot("E1", 0.7), _shot("E2", 0.99, "phantom")])
    assert [(f.value, f.confidence) for f in conflict] == [("vandal", 0.7), ("phantom", 0.99)]


def test_fact_supplied_with_the_package_keeps_its_own_bound() -> None:
    # A stored Fact is not lifted by a later reading (e.g. zone Facts of older packages).
    given = {
        "fact_id": "MZ0001", "key": "weapon", "value": "vandal", "time_sec": 5.0,
        "confidence": 0.4, "source": "visual", "provenance_event_ids": [],
    }
    assert _weapon_facts([_shot("E1", 0.99)], given=[given]) == []


def _alive(time_sec: float, ally: int, enemy: int) -> dict:
    return {
        "time_sec": time_sec, "ally_alive": ally, "enemy_alive": enemy,
        "source_confidence": {"ally_alive": 0.9, "enemy_alive": 0.9},
    }


def _brief(snapshots: list[dict], events: list[dict] | None = None) -> list:
    facts = FactBuilder().build({"state_snapshots": snapshots, "events": events or []})
    return [fact.value for fact in facts if fact.key == "numbers_imbalance_only_brief"]


def test_brief_numbers_difference_is_told_from_a_lasting_one() -> None:
    even, short, back = _alive(10, 5, 5), _alive(20, 5, 4), _alive(24, 4, 4)
    assert _brief([even]) == []
    assert _brief([even, short, back]) == [True]
    # Never seen to end, or long enough to act on: not brief.
    assert _brief([even, short]) == [False]
    assert _brief([even, short, _alive(40, 4, 4)]) == [False]
    assert _brief([even, short, back, _alive(30, 4, 3), _alive(50, 3, 3)]) == [False]


def test_numbers_difference_ends_with_the_players_own_death() -> None:
    death = {
        "event_id": "d", "time_sec": 22.0, "type": "player_death", "actor": "player",
        "attributes": {}, "confidence": 0.9,
    }
    assert _brief([_alive(10, 5, 5), _alive(20, 4, 5)], [death]) == [True]


def test_only_the_players_ultimate_slot_makes_ultimate_used() -> None:
    def used(actor: str, slot: int | str) -> list:
        event = {
            "event_id": "u", "time_sec": 5.0, "type": "utility_used", "actor": actor,
            "attributes": {"slot": slot}, "confidence": 0.8,
        }
        facts = FactBuilder().build({"state_snapshots": [], "events": [event]})
        return [fact.value for fact in facts if fact.key == "ultimate_used"]

    assert used("player", 3) == [True]
    assert used("player", 1) == [] and used("enemy", 3) == []
    # The visual engine of the real HUD path names the slot by its key.
    assert used("player", "X") == [True]
    assert used("player", "E") == [] and used("enemy", "X") == []
