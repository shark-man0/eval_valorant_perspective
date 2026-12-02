"""A scoped episode cannot prove elimination ordering across the round."""
from copy import deepcopy

import pytest

from tests.unit.test_fact_builder import load_case
from valorant_ai_coach.facts import FactBuilder


@pytest.mark.parametrize("earlier_kill", [False, True])
def test_self_death_only_retains_death_without_elimination_order(earlier_kill):
    package = load_case("TC-029")
    death = next(e for e in package["events"] if e["type"] == "player_death")
    death["attributes"]["evidence_provenance"] = {"elimination_coverage": "self_death_only"}
    package["events"] = [death]
    if earlier_kill:
        package["events"].insert(0, {
            "event_id": "earlier-kill", "type": "kill", "actor": "player",
            "time_sec": death["time_sec"] - 1, "confidence": .9, "attributes": {},
        })
    package["deterministic_facts"] = []
    before = deepcopy(package)
    facts = FactBuilder().build(package)
    died = next(f for f in facts if f.key == "player_died")
    assert died.value is True and died.confidence == death["confidence"]
    assert died.time_sec == death["time_sec"]
    assert died.provenance_event_ids == (death["event_id"],)
    assert not any(f.key == "first_death_by_player" for f in facts)
    assert package == before


@pytest.mark.parametrize("proof", [None, {}, "self_death_only", {"other": "self_death_only"}])
def test_unscoped_legacy_events_keep_existing_fact_contract(proof):
    package = load_case("TC-029")
    death = next(e for e in package["events"] if e["type"] == "player_death")
    death["attributes"]["evidence_provenance"] = proof
    package["events"] = [death]
    package["deterministic_facts"] = []
    first = next(f for f in FactBuilder().build(package) if f.key == "first_death_by_player")
    assert first.value is True
    assert first.confidence == min(death["confidence"], .9)


def _round(death_attributes, kills):
    package = load_case("TC-029")
    death = next(e for e in package["events"] if e["type"] == "player_death")
    death = deepcopy(death)
    death["time_sec"] = 77.0
    death["attributes"].update(death_attributes)
    package["events"] = [*kills, death]
    package["deterministic_facts"] = []
    return package, death


def _drop(event_id, high, victim="ally"):
    return {"event_id": event_id, "type": "kill", "actor": "unknown" if victim == "enemy"
            else "enemy", "time_sec": float(high), "confidence": 0.85,
            "attributes": {"victim_team": victim, "drop_bracket_sec": [high - 1, high],
                           "evidence_provenance": {"elimination_coverage": "top_bar_partial"}}}


SELF_ONLY = {"evidence_provenance": {"elimination_coverage": "self_death_only"},
             "last_self_alive_sec": 73}


@pytest.mark.parametrize("victim", ["ally", "enemy"])
def test_a_drop_read_while_the_recorder_was_seen_alive_means_not_the_first_death(victim):
    package, death = _round(SELF_ONLY, [_drop("drop-62", 62, victim)])
    first = [f for f in FactBuilder().build(package) if f.key == "first_death_by_player"]
    assert [f.value for f in first] == [False]
    assert "drop-62" in first[0].provenance_event_ids
    assert first[0].confidence == min(death["confidence"], 0.9, 0.85)


def test_a_kill_feed_conflict_on_the_death_blocks_the_inference():
    package, _ = _round({**SELF_ONLY, "kill_feed_attribution": "conflict"},
                        [_drop("drop-62", 62)])
    assert not any(f.key == "first_death_by_player" for f in FactBuilder().build(package))


def test_a_drop_read_after_the_last_alive_reading_proves_nothing():
    package, _ = _round(SELF_ONLY, [_drop("drop-75", 75)])
    assert not any(f.key == "first_death_by_player" for f in FactBuilder().build(package))


def test_a_revive_in_the_round_blocks_the_inference():
    revived = {"event_id": "death-50", "type": "player_death", "actor": "player",
               "time_sec": 50.0, "confidence": 0.9,
               "attributes": {"revived_at_sec": 58,
                              "evidence_provenance": {"elimination_coverage": "self_death_only"}}}
    package, _ = _round(SELF_ONLY, [revived, _drop("drop-62", 62)])
    assert not any(f.key == "first_death_by_player" for f in FactBuilder().build(package))


COMPLETE = {"evidence_provenance": {"elimination_coverage": "top_bar_alive_counts"},
            "last_self_alive_sec": 76}


def test_the_recorder_dying_first_in_a_complete_round_means_not_the_first_kill():
    package, _ = _round(COMPLETE, [])
    facts = FactBuilder().build(package)
    assert [f.value for f in facts if f.key == "first_death_by_player"] == [True]
    assert [f.value for f in facts if f.key == "first_kill_by_player"] == [False]


@pytest.mark.parametrize("change", ["revived", "partial", "earlier"])
def test_no_first_kill_inference_without_a_complete_first_death(change):
    attributes = deepcopy(COMPLETE)
    kills = []
    if change == "revived":
        attributes["revived_at_sec"] = 90
    elif change == "partial":
        attributes["evidence_provenance"] = {"elimination_coverage": "top_bar_partial"}
    else:
        kills = [_drop("drop-62", 62, "enemy")]
    package, _ = _round(attributes, kills)
    facts = FactBuilder().build(package)
    assert not [f for f in facts if f.key == "first_kill_by_player" and f.value is False]


def _kill(event_id, time, actor, feed_sec, victim="enemy"):
    return {"event_id": event_id, "type": "kill", "actor": actor, "time_sec": float(time),
            "confidence": 0.85,
            "attributes": {"victim_team": victim, "feed_sec": feed_sec,
                           "drop_bracket_sec": [time - 1, time],
                           "evidence_provenance": {"elimination_coverage":
                                                   "top_bar_alive_counts"}}}


def _first_kill_facts(kills):
    package = load_case("TC-029")
    package["events"] = kills
    package["deterministic_facts"] = []
    return [f.value for f in FactBuilder().build(package) if f.key == "first_kill_by_player"]


def test_a_teammate_kill_first_in_a_complete_round_means_not_the_first_kill():
    assert _first_kill_facts([_kill("mate", 40, "ally", 40.5),
                              _kill("mine", 45, "player", 45.5)]) == [False, False]


def test_kills_of_one_kill_feed_read_at_the_same_time_have_no_order():
    # Two drops in one top-bar interval, both entries first read together.
    assert _first_kill_facts([_kill("mine", 40, "player", 40.5),
                              _kill("mate", 40, "ally", 40.5)]) == []


def test_a_kill_feed_order_against_the_top_bar_order_leaves_it_unknown():
    # The top bar reads the recorder's kill first, the kill feed the ally's death.
    assert _first_kill_facts([_kill("mine", 40, "player", 41.5),
                              _kill("ally-death", 42, "enemy", 39.5, victim="ally")]) == []
