"""Knowledge-reader facts on Rounds confirmed by the shared timeline."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests.unit.test_timeline_formal_promotion import SOURCE_VIDEO, Timeline, add_round, promote
from valorant_ai_coach.application.timeline_evaluation import (
    API_NOT_RUN_MESSAGE,
    MissingFactAbstentionCoach,
    TimelineEvaluationError,
    evaluate_timeline,
)
from valorant_ai_coach.facts import FactBuilder
from valorant_ai_coach.facts.second_feature_promotion import (
    SecondFeaturePromoter,
    _event_order,
    feed_arrivals,
)
from valorant_ai_coach.facts.timeline_promotion import PromotionError, TimelinePromoter
from valorant_ai_coach.rules.development_readiness import FeedKill, Observation
from valorant_ai_coach.rules.second_series import SecondRecord

SHA = "a" * 64
Bar = Callable[[int], tuple[int, int] | None]


def observation(second: int, *, bar: tuple[int, int] | None = (5, 5), agent: str = "Sova",
                charges: tuple[float, float, float, float] = (1.0, 1.0, 0.0, 0.0),
                spike: bool = False, feed: tuple[FeedKill, ...] = (),
                score: tuple[int, int] | None = None) -> SecondRecord:
    return SecondRecord(
        observation=Observation(
            sec=second + 0.4, hud_present=True, viewed_agent=agent, viewed_score=0.9,
            charges=charges, ally_alive=None if bar is None else bar[0],
            enemy_alive=None if bar is None else bar[1], feed=feed,
            spike_carried=spike, spike_score=0.95 if spike else None, score=score,
        ),
        magazine=None, residual_p90=None, tracked=0,
    )


def records(length: int, bar: Bar, **kwargs: Any) -> list[SecondRecord]:
    return [observation(s, bar=bar(s), **kwargs) for s in range(length)]


def recorder_dies_first(second: int) -> tuple[int, int]:
    # R1 (0-66): the recorder (death at 45/46) is the first elimination.
    if second < 46:
        return (5, 5)
    if second < 52:
        return (4, 5)
    if second < 66:
        return (4, 4)
    return (5, 5)


def augment(bundle: dict[str, Any], feature_records: list[SecondRecord], sha: str = SHA,
            frame_refs: dict[float, str] | None = None, **frames: Any):
    result = promote(bundle)
    report = SecondFeaturePromoter().augment(bundle, result, feature_records,
                                             records_sha256=sha, frame_refs=frame_refs, **frames)
    return result, report


def facts_of(result, round_no: int) -> dict[str, list[Any]]:
    item = next(r for r in result.rounds if r.round_no == round_no)
    package = {
        "events": item.events, "state_snapshots": item.snapshots,
        "round_meta": {"side": item.round_meta.get("side", "unknown"),
                       "player_role": item.round_meta.get("player_role", "unknown"),
                       "map": "unknown", "player_agent": "unknown", "round_result": "unknown",
                       "score_before": None, "economy_context": None},
        "deterministic_facts": [],
    }
    out: dict[str, list[Any]] = {}
    for fact in FactBuilder().build(package):
        out.setdefault(fact.key, []).append(fact.value)
    return out


def two_rounds_bundle() -> dict[str, Any]:
    t = Timeline(140)
    add_round(t, 1, 0, ally=0, enemy=0, won=False, death_at=45)
    add_round(t, 2, 66, ally=0, enemy=1, won=True)
    return t.bundle()


def test_features_from_another_recording_are_refused():
    with pytest.raises(PromotionError):
        augment(two_rounds_bundle(), records(140, recorder_dies_first), sha="b" * 64)


def test_alive_counts_utility_role_and_elimination_order_are_promoted():
    result, report = augment(two_rounds_bundle(), records(140, recorder_dies_first))
    assert report.recorder_agent == "Sova" and report.recorder_role == "initiator"
    first = result.rounds[0]
    snapshot = next(s for s in first.snapshots if s["ally_alive"] is not None)
    assert snapshot["source_confidence"]["ally_alive"] == 0.9
    assert any(s.get("utility_available_count") == 2 for s in first.snapshots)
    death = next(e for e in first.events if e["type"] == "player_death")
    proof = death["attributes"]["evidence_provenance"]
    assert proof["elimination_coverage"] == "top_bar_alive_counts"
    assert proof["evidence_refs"]  # timeline refs plus the frame of the drop
    kills = [e for e in first.events if e["type"] == "kill"]
    assert [k["attributes"]["victim_team"] for k in kills] == ["enemy"]
    facts = facts_of(result, 1)
    assert facts["first_death_by_player"] == [True]
    assert facts["numbers_state"] and facts["utility_available_count"]
    assert first.round_meta["player_role"] == "initiator"


ATTACK_SPAWN = dict.fromkeys(("Ascent", "Bind"), "アタック側 スポーン")
DEFENSE_SPAWN = dict.fromkeys(("Ascent", "Bind"), "ディフェンス側 スポーン")


def _located(places: dict[int, dict[str, str]]) -> list[SecondRecord]:
    rows = records(140, recorder_dies_first)
    return [replace(row, location=places.get(second)) for second, row in enumerate(rows)]


def test_the_spawn_named_in_the_purchase_phase_gives_the_side_of_every_round():
    result, report = augment(two_rounds_bundle(), _located(
        {s: DEFENSE_SPAWN for s in range(5, 9)} | {12: {"Bind": "A ショート"}}))
    assert [r.round_meta["side"] for r in result.rounds] == ["defense", "defense"]
    assert report.counts["rounds_with_spawn_name"] == 1
    assert report.side_status == "half_structure"


@pytest.mark.parametrize("places", [
    {5: ATTACK_SPAWN},  # a single reading
    {5: ATTACK_SPAWN, 6: ATTACK_SPAWN, 7: DEFENSE_SPAWN},  # both spawns
    {s: ATTACK_SPAWN for s in range(25, 40)},  # walked there in the combat phase
    {s: {"Bind": "A ショート"} for s in range(5, 15)},
])
def test_other_places_do_not_give_a_side(places):
    result, report = augment(two_rounds_bundle(), _located(places))
    assert all("side" not in r.round_meta for r in result.rounds)
    assert report.counts["rounds_with_spawn_name"] == 0


def _late_spectator_bundle() -> dict[str, Any]:
    """R1: alive to 41, own dead view (life unread) 42-45, spectator from 46."""
    t = Timeline(140)
    add_round(t, 1, 0, ally=0, enemy=0, won=False, death_at=45)
    t.player(42, 45, "UNKNOWN", "SELF")
    add_round(t, 2, 66, ally=0, enemy=1, won=True)
    return t.bundle()


def test_a_death_is_dated_at_its_elimination_not_at_the_spectator_view():
    result, report = augment(
        _late_spectator_bundle(), records(140, lambda s: (5, 5) if s < 42 else (4, 5))
    )
    death = next(e for e in result.rounds[0].events if e["type"] == "player_death")
    assert (death["time_sec"], death["event_id"]) == (42.0, "tl-player_death-R1-42")
    assert death["attributes"]["spectator_view_sec"] == 46.0
    assert report.counts["deaths_dated_at_elimination"] == 1
    assert facts_of(result, 1)["first_death_by_player"] == [True]


def test_an_own_kill_in_the_second_of_the_death_stays_before_it():
    """The enemy falls to the recorder, who dies in the same second; the feed's row for
    the recorder's kill is read only after the row of the death."""
    def bar(second: int) -> tuple[int, int]:
        return (5, 5) if second < 42 else (4, 4)

    died = FeedKill("enemy", "ally", "Sova", False, True)
    killed = FeedKill("ally", "enemy", "Jett", True, False)
    feature_records = records(140, bar)
    for second in range(42, 47):
        feed = (died,) if second < 44 else (died, killed)
        feature_records[second] = observation(second, bar=bar(second), feed=feed)
    t = Timeline(140)
    add_round(t, 1, 0, ally=0, enemy=0, won=False, death_at=45)
    t.player(43, 45, "UNKNOWN", "SELF")  # observed alive up to 42
    add_round(t, 2, 66, ally=0, enemy=1, won=True)
    result, report = augment(t.bundle(), feature_records)

    events = [e for e in result.rounds[0].events if e["type"] in {"kill", "player_death"}]
    assert [(e["type"], e["actor"], e["time_sec"]) for e in events] == [
        ("kill", "player", 42.0), ("player_death", "player", 42.0)]
    assert report.counts["deaths_after_own_kill_in_one_second"] == 1
    facts = facts_of(result, 1)
    assert set(facts["first_death_by_player"]) == {False}
    assert facts["first_kill_by_player"] == [True]
    # Sorting again (the spike promoter does) keeps the order.
    assert sorted(events, key=_event_order) == events


def test_the_recorders_death_takes_the_feed_entry_that_names_them():
    """A teammate falls in the read before; the top bar shows both in one drop."""
    def bar(second: int) -> tuple[int, int]:
        if second == 41:
            return (4, 5)  # read once only: no count of its own
        return (5, 5) if second < 42 else (3, 5)

    teammate = FeedKill("enemy", "ally", "Jett", False, False)
    own = FeedKill("enemy", "ally", "Sova", False, True)
    feature_records = records(140, bar)
    for second, feed in {41: (teammate,), 42: (teammate, own), 43: (teammate, own)}.items():
        feature_records[second] = observation(second, bar=bar(second), feed=feed)
    result, _ = augment(_late_spectator_bundle(), feature_records)

    death = next(e for e in result.rounds[0].events if e["type"] == "player_death")
    assert death["attributes"]["evidence_provenance"]["feed_sec"] == 42.4
    fallen = next(e for e in result.rounds[0].events if e["type"] == "kill")
    assert fallen["attributes"]["feed_sec"] == 41.4
    assert set(facts_of(result, 1)["first_death_by_player"]) == {False}


@pytest.mark.parametrize("own_first", [False, True])
def test_the_mark_orders_the_death_among_entries_first_read_together(own_first):
    """The recorder and a teammate fall between two reads: the upper entry came first."""
    teammate = FeedKill("enemy", "ally", "Jett", False, False)
    own = FeedKill("enemy", "ally", "Sova", False, True)
    feed = (own, teammate) if own_first else (teammate, own)
    feature_records = records(140, lambda s: (5, 5) if s < 42 else (3, 5))
    for second in (42, 43):
        feature_records[second] = observation(second, bar=(3, 5), feed=feed)
    result, _ = augment(_late_spectator_bundle(), feature_records)

    death = next(e for e in result.rounds[0].events if e["type"] == "player_death")
    assert death["time_sec"] == 42.0  # not the spectator second
    assert set(facts_of(result, 1)["first_death_by_player"]) == {own_first}


def test_a_drop_before_the_last_alive_second_does_not_date_the_death():
    # The drop at 43 is matched (within 4 s), but the recorder is alive at 44.
    result, report = augment(two_rounds_bundle(),
                             records(140, lambda s: (5, 5) if s < 43 else (4, 5)))
    death = next(e for e in result.rounds[0].events if e["type"] == "player_death")
    assert death["time_sec"] == 46.0 and "spectator_view_sec" not in death["attributes"]
    assert report.rejected["death_time_before_last_alive"] == 1


def test_an_earlier_enemy_elimination_makes_the_death_not_first():
    def bar(second: int) -> tuple[int, int]:
        if second < 30:
            return (5, 5)
        if second < 46:
            return (5, 4)
        return (4, 4) if second < 66 else (5, 5)

    result, _ = augment(two_rounds_bundle(), records(140, bar))
    facts = facts_of(result, 1)
    # Both the first (enemy) elimination and the death itself say "not first".
    assert set(facts["first_death_by_player"]) == {False}
    # The first elimination was an enemy, killer unknown: no first-kill claim.
    assert "first_kill_by_player" not in facts


def test_simultaneous_drops_leave_the_order_unknown():
    def bar(second: int) -> tuple[int, int]:
        if second < 46:
            return (5, 5)
        return (4, 4) if second < 66 else (5, 5)

    result, report = augment(two_rounds_bundle(), records(140, bar))
    death = next(e for e in result.rounds[0].events if e["type"] == "player_death")
    assert death["attributes"]["evidence_provenance"]["elimination_coverage"] == (
        "self_death_only"
    )
    assert report.rejected["death_top_bar_order_ambiguous"] == 1
    assert "first_death_by_player" not in facts_of(result, 1)


def test_unreadable_top_bar_promotes_no_elimination_order():
    result, report = augment(two_rounds_bundle(), records(140, lambda s: None))
    assert not [e for e in result.rounds[0].events if e["type"] == "kill"]
    assert report.rejected["top_bar_coverage_too_low"] >= 1


def test_recorder_kill_needs_the_own_player_highlight_in_the_kill_feed():
    def bar(second: int) -> tuple[int, int]:
        if second < 30:
            return (5, 5)
        if second < 46:
            return (5, 4)
        return (4, 4) if second < 66 else (5, 5)

    feed = (FeedKill("ally", "enemy", "Jett", True, False),)
    feature_records = records(140, bar)
    feature_records[30] = observation(30, bar=(5, 4), feed=feed)
    result, report = augment(two_rounds_bundle(), feature_records)
    kill = next(e for e in result.rounds[0].events if e["type"] == "kill")
    assert kill["actor"] == "player" and report.counts["kills_by_recorder"] == 1
    assert facts_of(result, 1)["first_kill_by_player"] == [True]


def test_last_ally_alive_death_without_spectator_view_is_recovered():
    t = Timeline(80)
    add_round(t, 1, 0, ally=0, enemy=0, won=False)
    t.player(50, 60, "UNKNOWN", "UNKNOWN")  # own view ends at 49, Round ends at 60

    def bar(second: int) -> tuple[int, int]:
        if second < 30:
            return (5, 5)
        return (1, 3) if second < 50 else (0, 3)

    result, report = augment(t.bundle(), records(80, bar))
    death = [e for e in result.rounds[0].events if e["type"] == "player_death"]
    assert len(death) == 1 and death[0]["time_sec"] == 50.0
    assert death[0]["attributes"]["promotion_rule"].endswith("_team_eliminated")
    assert report.counts["recovered_deaths"] == 1


def test_two_ally_drops_after_the_own_view_ends_are_not_a_recovered_death():
    t = Timeline(80)
    add_round(t, 1, 0, ally=0, enemy=0, won=False)
    t.player(50, 60, "UNKNOWN", "UNKNOWN")

    def bar(second: int) -> tuple[int, int]:
        if second < 49:
            return (2, 3)
        return (1, 3) if second < 51 else (0, 3)

    result, report = augment(t.bundle(), records(80, bar))
    assert not [e for e in result.rounds[0].events if e["type"] == "player_death"]
    assert report.rejected["recovered_death_ambiguous_ally_drops"] == 1


def test_a_teammates_drop_while_the_recorder_still_lives_leaves_one_death():
    t = Timeline(80)
    add_round(t, 1, 0, ally=0, enemy=0, won=False)
    t.player(50, 60, "UNKNOWN", "UNKNOWN")  # last observed alive at 49

    def bar(second: int) -> tuple[int, int]:
        if second < 48:
            return (2, 3)
        return (1, 3) if second < 50 else (0, 3)

    result, report = augment(t.bundle(), records(80, bar))
    death = [e for e in result.rounds[0].events if e["type"] == "player_death"]
    assert [e["time_sec"] for e in death] == [50.0]
    assert report.counts["recovered_deaths"] == 1


@pytest.mark.parametrize(("own_at", "died"), [(49, 49.0), (51, 51.0), (None, None)])
def test_the_feeds_mark_picks_the_recorders_drop_among_several(own_at, died):
    t = Timeline(80)
    add_round(t, 1, 0, ally=0, enemy=0, won=False)
    t.player(50, 60, "UNKNOWN", "UNKNOWN")  # last observed alive at 49

    def bar(second: int) -> tuple[int, int]:
        if second < 49:
            return (2, 3)
        return (1, 3) if second < 51 else (0, 3)

    feature_records = records(80, bar)
    if own_at is not None:
        feature_records[own_at] = observation(
            own_at, bar=bar(own_at), feed=(FeedKill("enemy", "ally", "Sova", False, True),))
    result, _ = augment(t.bundle(), feature_records)
    deaths = [e["time_sec"] for e in result.rounds[0].events if e["type"] == "player_death"]
    assert deaths == ([] if died is None else [died])


def test_revive_is_recorded_on_the_death_not_as_a_new_life_state():
    t = Timeline(80)
    add_round(t, 1, 0, ally=0, enemy=0, won=False, death_at=35)
    t.player(46, 60, "ALIVE", "SELF")  # back in the own live view after a revive
    result, report = augment(t.bundle(), records(80, lambda s: (5, 5)))
    death = next(e for e in result.rounds[0].events if e["type"] == "player_death")
    assert death["attributes"]["revived_at_sec"] == 46
    assert report.counts["revives"] == 1


def test_side_comes_from_own_spike_sightings_and_the_half_structure():
    t = Timeline(140)
    add_round(t, 1, 0, ally=0, enemy=0, won=False)
    add_round(t, 2, 66, ally=0, enemy=1, won=True)
    feature_records = records(140, lambda s: (5, 5))
    for second in (25, 26):
        feature_records[second] = observation(second, spike=True)
    result, report = augment(t.bundle(), feature_records)
    assert report.side_status == "half_structure" and report.first_half_side == "attack"
    assert [r.round_meta.get("side") for r in result.rounds] == ["attack", "attack"]


def test_the_spike_header_in_the_own_hud_makes_the_recorder_the_carrier():
    t = Timeline(140)
    add_round(t, 1, 0, ally=0, enemy=0, won=False)
    add_round(t, 2, 66, ally=0, enemy=1, won=True)
    feature_records = records(140, lambda s: (5, 5))
    for second in (25, 26):
        feature_records[second] = observation(second, spike=True)
    # A single faint sighting proves nothing; another agent's HUD is not the recorder's.
    faint = observation(90, spike=True)
    feature_records[90] = SecondRecord(
        replace(faint.observation, spike_score=0.5), None, None, 0)
    feature_records[100] = observation(100, spike=True, agent="Jett")
    feature_records[101] = observation(101, spike=True, agent="Jett")
    result, report = augment(t.bundle(), feature_records)
    carried = {int(s["time_sec"]) for r in result.rounds for s in r.snapshots
               if s.get("spike_state") == "carried_by_player"}
    assert carried == {25}  # 26 is unchanged and recent: no new snapshot second
    assert report.rejected["spike_carried_unconfirmed"] == 1
    assert report.counts["spike_carried_seconds"] == 2
    assert facts_of(result, 1)["spike_carried_by_player"] == [True]
    assert "spike_carried_by_player" not in facts_of(result, 2)  # never False either


def _spike_rounds(read: Callable[[int], float | None]) -> list[SecondRecord]:
    """Round 1 shows the header (attack); Round 2 HUD seconds get ``read(second)``
    as the spike score (None: unread)."""
    feature_records = records(140, lambda s: (5, 5))
    for second in (25, 26):
        feature_records[second] = observation(second, spike=True)
    for second in range(66, 140):
        base = feature_records[second].observation
        feature_records[second] = SecondRecord(
            replace(base, spike_score=read(second)), None, None, 0)
    return feature_records


def two_attack_rounds() -> dict[str, Any]:
    t = Timeline(140)
    add_round(t, 1, 0, ally=0, enemy=0, won=False)
    add_round(t, 2, 66, ally=0, enemy=1, won=True)
    return t.bundle()


def test_an_action_phase_read_without_the_header_means_the_spike_was_not_carried():
    # The buy phase (66-85) is unread: panels often cover the header there.
    feature_records = _spike_rounds(lambda s: None if s < 86 else 0.3)
    result, report = augment(two_attack_rounds(), feature_records)
    second = result.rounds[1]
    absent = [s for s in second.snapshots if s.get("spike_state") == "not_carried"]
    assert [int(s["time_sec"]) for s in absent] == [86]
    assert absent[0]["source_confidence"]["spike_state"] == 0.8
    assert report.counts["spike_never_carried_rounds"] == 1
    assert facts_of(result, 2)["spike_carried_by_player"] == [False]
    assert facts_of(result, 1)["spike_carried_by_player"] == [True]


def test_unread_seconds_or_a_header_in_any_view_keep_the_spike_unknown():
    gap = _spike_rounds(lambda s: None if s < 86 or 100 <= s < 103 else 0.3)
    result, report = augment(two_attack_rounds(), gap)
    assert report.rejected["spike_absent_hud_unread"] == 1
    assert "spike_carried_by_player" not in facts_of(result, 2)

    seen = _spike_rounds(lambda s: None if s < 86 else 0.3)
    seen[110] = observation(110, spike=True, agent="Jett")  # whose view is unknown
    result, report = augment(two_attack_rounds(), seen)
    assert report.rejected["spike_absent_header_seen"] == 1
    assert "spike_carried_by_player" not in facts_of(result, 2)


def test_utility_on_another_agents_hud_is_not_the_recorders():
    feature_records = records(140, lambda s: (5, 5))
    for second in range(20, 40):
        feature_records[second] = observation(second, agent="Jett")
    result, report = augment(two_rounds_bundle(), feature_records)
    assert report.rejected["utility_hud_not_recorder"] >= 1
    assert all(
        s.get("utility_available_count") is None
        for s in result.rounds[0].snapshots if 20 <= s["time_sec"] < 40
    )


def test_bridge_routes_features_and_keeps_formal_rounds_consistent(tmp_path: Path):
    bundle = two_rounds_bundle()
    evaluation = evaluate_timeline(
        bundle, match_id="DEV-feat", source_video=SOURCE_VIDEO, promoter=TimelinePromoter(),
        second_features=(records(140, recorder_dies_first), SHA),
    )
    assert evaluation.second_features["recorder_agent"] == "Sova"
    package = evaluation.packages[0]
    assert package["round_meta"]["player_role"] == "initiator"
    times = [e["time_sec"] for e in package["events"]]
    assert all(0 <= t < 66 for t in times)


class _ScoringMock:
    def evaluate(self, round_package, candidate_rule_ids, **_: Any) -> dict[str, Any]:
        return {"schema_version": "3.0", "analysis_id": "x", "match_id": "m",
                "round_no": 1, "evaluations": [{
                    "evaluation_id": "e1", "clip_id": "c", "primary_rule_id": "UTL-01",
                    "related_rule_ids": [], "label": "good", "decision_source": "llm",
                    "fact_refs": ["f"], "concept_tags": [], "title": "t", "situation": "s",
                    "reason": "r", "improvement": None, "confidence": 0.9,
                    "evidence": [], "evidence_range": None, "display_clip": {},
                    "missing_information": [], "unscored_reason_code": None,
                }]}


def test_offline_scores_are_not_formal_unless_the_rule_engine_decided_them():
    from valorant_ai_coach.application.timeline_evaluation import default_round_analyzer

    selector = default_round_analyzer().selector
    coach = MissingFactAbstentionCoach(_ScoringMock(), selector)
    package = {"match_id": "m", "round_no": 1, "events": [], "deterministic_facts": []}
    output = coach.evaluate(package, ["UTL-01"])
    item = output["evaluations"][0]
    assert item["label"] == "unscored" and item["missing_information"] == [API_NOT_RUN_MESSAGE]
    decided = coach.evaluate(package, ["UTL-01"],
                             deterministic_decisions={"UTL-01": {"label": "good"}})
    assert decided["evaluations"][0]["label"] == "good"


def test_measurement_counts_each_recording_once(tmp_path: Path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "measure", Path("scripts/measure_formal_promotion.py")
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    path = tmp_path / "t.json"
    path.write_text(json.dumps(two_rounds_bundle()), encoding="utf-8")
    copy = tmp_path / "copy.json"
    copy.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    kept, skipped = module.deduplicate([("A", "timeline", path), ("B", "timeline", copy)])
    assert [k[0] for k in kept] == ["A"] and skipped[0]["name"] == "B"


# ----------------------------------------------------------------- kill feed


def _obs(sec: float, *feed: FeedKill) -> Observation:
    return Observation(sec=sec, hud_present=True, viewed_agent="Sova", viewed_score=0.9,
                       charges=(0.0, 0.0, 0.0, 0.0), ally_alive=5, enemy_alive=5, feed=feed)


def test_feed_arrivals_ignore_victim_colour_and_name_flicker_and_dropouts():
    kill = FeedKill("ally", "enemy", "Jett", False, False)
    flicker = FeedKill("ally", "ally", "Jet", False, False)  # victim colour and name misread
    second = FeedKill("ally", "enemy", "Sage", False, False)
    series = [_obs(10, kill), _obs(11, flicker), _obs(12), _obs(13, kill),
              _obs(14, kill, second)]
    arrivals = [a for a in feed_arrivals(series, 2.0) if a.kind == "elimination"]
    # One entry at 10 (flicker, a single dropout and the re-read are the same entry)
    # and a second one at 14, when two ally-killer rows are shown at once.
    assert [(a.sec, a.killer_team, a.victim_team) for a in arrivals] == [
        (10, "ally", "enemy"), (14, "ally", "enemy")
    ]


def test_an_own_entry_that_replaces_another_is_new():
    own = FeedKill("ally", "enemy", "Jett", True, False)
    # The first entry is last seen at 14, an empty read, and the second one from 16.
    series = [*(_obs(s, own) for s in range(10, 15)), _obs(15),
              *(_obs(s, own) for s in range(16, 21)), _obs(21)]
    arrivals = feed_arrivals(series, 2.0)
    assert [a.sec for a in arrivals if a.recorder_killer] == [10, 16]
    assert [a.sec for a in arrivals if a.kind == "elimination"] == [10, 16]


def test_a_frame_read_late_belongs_to_the_entry_it_is_on():
    plain = FeedKill("ally", "enemy", "Jett", False, False, weapon_px=76)
    own = FeedKill("ally", "enemy", "Jett", True, False)
    # The upper entry is the recorder's; its frame is first read under a newer entry.
    series = [_obs(10, plain), _obs(11, plain), _obs(12, plain, plain),
              _obs(13, own, plain), _obs(14, own, plain)]
    arrivals = feed_arrivals(series, 2.0)
    assert [(a.sec, a.row) for a in arrivals if a.kind == "highlight"] == [(10, 0)]
    # An own entry whose frame was missed at first is not a teammate's.
    assert [(a.sec, a.unframed) for a in arrivals if a.kind == "elimination"] == [
        (10, False), (12, True)]


def test_a_drawn_entry_is_gone_five_seconds_later():
    mate = FeedKill("ally", "enemy", "Jett", False, False, weapon_px=60)
    own = FeedKill("ally", "enemy", "Sage", True, False, weapon_px=60)
    series = [*(_obs(s, mate) for s in range(10, 15)), _obs(15, own), _obs(16, own)]
    arrivals = feed_arrivals(series, 2.0)
    assert [(a.sec, a.unframed) for a in arrivals if a.kind == "elimination"] == [
        (10, True), (15, False)]
    assert [a.sec for a in arrivals if a.kind == "highlight"] == [15]
    # First read while it slides in: the entry is still there after five seconds.
    fresh = [_obs(10, replace(mate, weapon_px=None)), *(_obs(s, mate) for s in range(11, 16))]
    assert [a.sec for a in feed_arrivals(fresh, 2.0)] == [10]


def test_a_revival_is_no_elimination_and_is_gone_five_seconds_later():
    # A Clove revives herself: one team at both ends, no weapon icon.
    revival = FeedKill("ally", "ally", None, False, False)
    own = FeedKill("ally", "enemy", None, True, False, frame_read=True, weapon_px=60)
    series = [*(_obs(s, revival) for s in range(10, 15)), _obs(15, own), _obs(16, own)]
    arrivals = feed_arrivals(series, 2.0)
    assert [(a.sec, a.kind, a.recorder_killer) for a in arrivals] == [
        (15, "elimination", False), (15, "highlight", True)]
    # A kill first read before its victim's half and its weapon were drawn may still be
    # shown five seconds later: the entry below it is the new one.
    kill = replace(own, recorder_killer=False)
    series = [_obs(10, revival), *(_obs(s, kill) for s in range(11, 15)), _obs(15, kill, own)]
    assert [(a.sec, a.kind) for a in feed_arrivals(series, 2.0)] == [
        (10, "elimination"), (15, "elimination"), (15, "highlight")]


def test_a_victim_frame_on_a_teammates_kill_is_ignored():
    odd = FeedKill("ally", "ally", None, False, True)
    plain = FeedKill("ally", "enemy", "Jett", False, False, weapon_px=76)
    arrivals = feed_arrivals([_obs(10, plain), _obs(11, plain), _obs(12, odd)], 2.0)
    assert [(a.kind, a.unframed) for a in arrivals] == [("elimination", True)]


def test_an_entry_read_again_after_an_unreadable_stretch_is_not_new():
    own = FeedKill("ally", "enemy", "Jett", True, False)
    unreadable = [replace(_obs(s), feed=None) for s in (11, 12, 13)]
    arrivals = feed_arrivals([_obs(10, own), *unreadable, _obs(14, own)], 2.0)
    assert [(a.sec, a.kind) for a in arrivals] == [(10, "elimination"), (10, "highlight")]


def test_a_read_that_lost_a_row_marks_nobody():
    plain = FeedKill("ally", "enemy", "Jett", False, False)
    own = FeedKill("ally", "enemy", "Jett", True, False)
    arrivals = feed_arrivals([_obs(10, plain, plain), _obs(11, own)], 2.0)
    assert not [a for a in arrivals if a.kind == "highlight"]
    # Four seconds after its first read a drawn entry must still be shown.
    drawn = replace(plain, weapon_px=60)
    series = [_obs(10, drawn), _obs(11, drawn), _obs(12, drawn, drawn), _obs(14, own)]
    assert not [a for a in feed_arrivals(series, 2.0) if a.kind == "highlight"]


def _one_enemy_then_recorder_bar(second: int) -> tuple[int, int]:
    if second < 30:
        return (5, 5)
    if second < 46:
        return (5, 4)
    return (4, 4) if second < 66 else (5, 5)


def test_one_feed_entry_serves_only_one_elimination():
    def bar(second: int) -> tuple[int, int]:
        if second < 30:
            return (5, 5)
        if second < 33:
            return (5, 4)
        if second < 46:
            return (5, 3)
        return (4, 3) if second < 66 else (5, 5)

    highlighted = (FeedKill("ally", "enemy", "Jett", True, False),)
    feature_records = records(140, bar)
    feature_records[31] = observation(31, bar=(5, 4), feed=highlighted)
    result, report = augment(two_rounds_bundle(), feature_records)
    kills = [e for e in result.rounds[0].events if e["type"] == "kill"]
    # Drops at 30 and 33 are both within the feed delay of the entry at 31, but the
    # entry (and its highlight) is assigned to the earlier drop only.
    assert [k["actor"] for k in kills] == ["player", "unknown"]
    assert report.counts["feed_assigned"] == 1
    assert report.counts["eliminations_without_feed"] == 2  # second enemy, recorder


def test_the_highlight_goes_to_the_elimination_closest_in_time():
    def bar(second: int) -> tuple[int, int]:
        if second < 30:
            return (5, 5)
        if second < 33:
            return (5, 4)
        if second < 46:
            return (5, 3)
        return (4, 3) if second < 66 else (5, 5)

    teammate = FeedKill("ally", "enemy", "Jett", False, False)
    own = FeedKill("ally", "enemy", "Sage", True, False)
    feature_records = records(140, bar)
    feature_records[30] = observation(30, bar=(5, 4), feed=(teammate,))
    feature_records[31] = observation(31, bar=(5, 4), feed=(teammate,))
    feature_records[33] = observation(33, bar=(5, 3), feed=(teammate, own))
    result, _ = augment(two_rounds_bundle(), feature_records)
    kills = [e for e in result.rounds[0].events if e["type"] == "kill"]
    # The highlight at 33 is within the feed delay of the drop at 30 too.
    assert [(k["time_sec"], k["actor"] == "player") for k in kills] == [
        (30.0, False), (33.0, True)]


def test_a_highlight_before_the_count_fell_stays_with_the_earlier_elimination():
    def bar(second: int) -> tuple[int, int]:
        if second < 30:
            return (5, 5)
        if second < 32:
            return (5, 4)
        if second < 46:
            return (5, 3)
        return (4, 3) if second < 66 else (5, 5)

    own = FeedKill("ally", "enemy", "Sage", True, False)
    feature_records = records(140, bar)
    # Read one second late, while the next elimination has not happened yet.
    feature_records[31] = observation(31, bar=(5, 4), feed=(own,))
    result, _ = augment(two_rounds_bundle(), feature_records)
    kills = [e for e in result.rounds[0].events if e["type"] == "kill"]
    assert [(k["time_sec"], k["actor"] == "player") for k in kills] == [
        (30.0, True), (32.0, False)]


def test_an_ally_entry_read_twice_without_the_frame_names_a_teammate():
    def bar(second: int) -> tuple[int, int]:
        if second < 30:
            return (5, 5)
        if second < 46:
            return (5, 4)
        return (4, 4) if second < 66 else (5, 5)

    teammate = (FeedKill("ally", "enemy", "Jett", False, False, weapon_px=76),)
    feature_records = records(140, bar)
    feature_records[30] = observation(30, bar=(5, 4), feed=teammate)
    feature_records[31] = observation(31, bar=(5, 4), feed=teammate)
    result, report = augment(two_rounds_bundle(), feature_records)
    kill = next(e for e in result.rounds[0].events if e["type"] == "kill")
    assert kill["actor"] == "ally" and report.counts["kills_by_teammate"] == 1
    assert kill["attributes"]["kill_feed_attribution"] == "teammate_unframed"
    assert facts_of(result, 1)["first_kill_by_player"] == [False]

    # Read once only, or with the frame in the next read: no teammate attribution.
    once = records(140, bar)
    once[30] = observation(30, bar=(5, 4), feed=teammate)
    framed_later = records(140, bar)
    framed_later[30] = observation(30, bar=(5, 4), feed=teammate)
    framed_later[31] = observation(31, bar=(5, 4), feed=(
        FeedKill("ally", "enemy", "Jett", True, False),))
    # An old read that never looked for the frame does not say it was missing.
    unread = tuple(replace(kill, frame_read=False) for kill in teammate)
    not_looked_for = records(140, bar)
    not_looked_for[30] = observation(30, bar=(5, 4), feed=unread)
    not_looked_for[31] = observation(31, bar=(5, 4), feed=unread)
    # Without a weapon icon it may be an ability's kill, whose frame is easily missed.
    unarmed = records(140, bar)
    for second in (30, 31, 32):
        unarmed[second] = observation(second, bar=(5, 4), feed=(
            FeedKill("ally", "enemy", "Jett", False, False),))
    for feature_records in (once, framed_later, not_looked_for, unarmed):
        result, report = augment(two_rounds_bundle(), feature_records)
        kill = next(e for e in result.rounds[0].events if e["type"] == "kill")
        assert kill["actor"] != "ally" and report.counts["kills_by_teammate"] == 0
        assert "first_kill_by_player" not in facts_of(result, 1) or facts_of(
            result, 1)["first_kill_by_player"] == [True]


def test_a_teammates_kill_is_named_beside_the_recorders_own_and_a_newer_entry():
    def bar(second: int) -> tuple[int, int]:
        if second < 30:
            return (5, 5)
        return (5, 3) if second < 66 else (5, 5)

    own = FeedKill("ally", "enemy", "Jett", True, False, weapon_px=76)
    mate = FeedKill("ally", "enemy", "Sova", False, False, weapon_px=76)
    newer = FeedKill("ally", "enemy", "Sage", False, False, weapon_px=76)
    feature_records = records(140, bar)
    feature_records[30] = observation(30, bar=(5, 3), feed=(own, mate))
    feature_records[31] = observation(31, bar=(5, 3), feed=(own, mate, newer))
    feature_records[32] = observation(32, bar=(5, 3), feed=(own, mate, newer))
    result, _ = augment(two_rounds_bundle(), feature_records)
    kills = [e for e in result.rounds[0].events if e["type"] == "kill"]
    assert sorted(k["actor"] for k in kills) == ["ally", "player"]


def test_an_enemy_who_falls_long_after_the_recorders_death_is_a_teammates():
    def bar(second: int, enemy_falls: int) -> tuple[int, int]:
        if second < 46:
            return (5, 5)
        return (4, 5) if second < enemy_falls else (4, 4) if second < 66 else (5, 5)

    def actor(enemy_falls: int) -> str:
        result, _ = augment(two_rounds_bundle(), records(140, lambda s: bar(s, enemy_falls)))
        return next(e["actor"] for e in result.rounds[0].events
                    if e["type"] == "kill" and e["attributes"]["victim_team"] == "enemy")

    assert actor(56) == "ally"
    # An ability left behind can still kill shortly after.
    assert actor(50) == "unknown"


def test_feed_entries_without_a_top_bar_drop_are_phantom_and_name_nobody():
    phantom = (FeedKill("ally", "enemy", "Jett", True, False),)
    feature_records = records(140, recorder_dies_first)
    feature_records[20] = observation(20, feed=phantom)  # nothing drops near 20
    result, report = augment(two_rounds_bundle(), feature_records)
    assert report.counts["feed_phantom"] == 2  # the row and its highlight
    assert report.counts["kills_by_recorder"] == 0
    assert not [e for e in result.rounds[0].events if e["actor"] == "player"
                and e["type"] == "kill"]


def test_feed_naming_the_recorder_at_another_drop_withholds_the_order():
    # Ally drops at 40 and 46; the timeline death is at 45, but the feed puts the
    # recorder's highlight on the drop at 40, outside the death's window.
    def bar(second: int) -> tuple[int, int]:
        if second < 40:
            return (5, 5)
        if second < 46:
            return (4, 5)
        return (3, 5) if second < 66 else (5, 5)

    feature_records = records(140, bar)
    feature_records[40] = observation(
        40, bar=(4, 5), feed=(FeedKill("enemy", "ally", "Sova", False, True),)
    )
    result, report = augment(two_rounds_bundle(), feature_records)
    death = next(e for e in result.rounds[0].events if e["type"] == "player_death")
    assert death["attributes"]["kill_feed_attribution"] == "conflict"
    assert death["attributes"]["evidence_provenance"]["elimination_coverage"] == (
        "self_death_only"
    )
    kills = [e for e in result.rounds[0].events if e["type"] == "kill"]
    assert {k["attributes"]["evidence_provenance"]["elimination_coverage"] for k in kills} == {
        "top_bar_partial"
    }
    assert "first_death_by_player" not in facts_of(result, 1)
    assert report.checks["recorder_death_vs_kill_feed"] == {"disagree": 1}


def test_feed_order_resolves_eliminations_read_in_the_same_second():
    def bar(second: int) -> tuple[int, int]:
        if second < 46:
            return (5, 5)
        return (4, 4) if second < 66 else (5, 5)

    feature_records = records(140, bar)
    feature_records[44] = observation(
        44, feed=(FeedKill("ally", "enemy", "Jett", False, False),)
    )
    feature_records[46] = observation(46, bar=(4, 4), feed=(
        FeedKill("ally", "enemy", "Jett", False, False),
        FeedKill("enemy", "ally", "Sova", False, True),
    ))
    result, report = augment(two_rounds_bundle(), feature_records)
    death = next(e for e in result.rounds[0].events if e["type"] == "player_death")
    assert death["attributes"]["evidence_provenance"]["elimination_coverage"] == (
        "top_bar_alive_counts"
    )
    assert facts_of(result, 1)["first_death_by_player"] == [False]
    assert report.checks["first_death_vs_kill_feed"] == {"agree": 1}


def test_ambiguous_kill_order_derives_no_first_elimination_fact():
    package = {
        "events": [{
            "event_id": "k1", "type": "kill", "time_sec": 10.0, "actor": "unknown",
            "confidence": 0.85, "attributes": {
                "order_ambiguous": True,
                "evidence_provenance": {"elimination_coverage": "top_bar_alive_counts"},
            },
        }],
        "state_snapshots": [], "round_meta": {}, "deterministic_facts": [],
    }
    keys = {fact.key for fact in FactBuilder().build(package)}
    assert "first_death_by_player" not in keys and "first_kill_by_player" not in keys


def test_a_repeated_frame_image_is_one_piece_of_evidence():
    feature_records = records(140, recorder_dies_first)
    refs = {r.observation.sec: f"frame:{int(r.observation.sec)}" for r in feature_records}
    refs[21.4] = refs[20.4]  # the same acquired frame at a later time
    _, report = augment(two_rounds_bundle(), feature_records, frame_refs=refs)
    assert report.counts["reused_frame_readings_dropped"] == 1


# ----------------------------------------------------------------- economy


def _eco_bundle(won_first: bool) -> dict[str, Any]:
    t = Timeline(140)
    add_round(t, 1, 0, ally=0, enemy=0, won=won_first)
    add_round(t, 2, 66, ally=1 if won_first else 0, enemy=0 if won_first else 1, won=True)
    return t.bundle()


def _eco_records(score: tuple[int, int]) -> list[SecondRecord]:
    out = records(140, lambda s: (5, 5))
    for second in range(66, 96):
        out[second] = observation(second, score=score)
    for second in range(0, 30):
        out[second] = observation(second, score=(0, 0))
    return out


def test_enemy_eco_after_a_won_pistol_round_from_the_credit_upper_bound():
    result, report = augment(_eco_bundle(True), _eco_records((1, 0)))
    buy = next(e for e in result.rounds[1].events if e["type"] == "buy_phase")
    economy = buy["attributes"]["enemy_economy"]
    assert economy["enemy_eco_likely"] is True
    assert economy["enemy_average_credits_upper_bound"] < economy["full_buy_min_cost"] == 3900
    assert economy["evidence_refs"] == [] and economy["rule_source"]
    assert facts_of(result, 2)["enemy_eco_likely"] == [True]
    assert report.counts["enemy_eco_rounds"] == 1
    # The pistol round itself is never called an eco.
    assert facts_of(result, 1)["enemy_eco_likely"] == [False]


def test_no_enemy_eco_after_a_lost_pistol_round_the_enemy_bonus_round():
    result, report = augment(_eco_bundle(False), _eco_records((0, 1)))
    assert report.counts["enemy_eco_rounds"] == 0
    assert report.counts["economy_rounds_not_after_won_pistol"] == 1
    # The enemy won the pistol Round: its next Round is a bonus Round, not an eco.
    assert facts_of(result, 2)["enemy_eco_likely"] == [False]
    assert facts_of(result, 1)["enemy_eco_likely"] == [False]  # the pistol Round


def test_full_buy_bound_matches_the_knowledge_base():
    from valorant_ai_coach.knowledge import load_game_knowledge
    from valorant_ai_coach.resources import resource_path

    knowledge = load_game_knowledge()
    rifles = max(w.cost for w in knowledge.weapons if w.category == "Rifle")
    rules = json.loads(
        resource_path("config/game_knowledge/game_rules_v1.json").read_text(encoding="utf-8")
    )
    assert rifles + knowledge.rule("heavy_shield_cost") == (
        rules["derived_bounds"]["full_buy_min_cost"]["value"]
    )
    assert knowledge.rules["round_loss_credits"].source_id == "community_economy_references"


# ----------------------------------------------------------------- shots (#169)


def _ammo_bundle(readings: dict[int, tuple[int, int | None]], weapon: str | None = None,
                 spectating: tuple[int, int] | None = None) -> dict[str, Any]:
    t = Timeline(140)
    add_round(t, 1, 0, ally=0, enemy=0, won=False, death_at=45)
    add_round(t, 2, 66, ally=0, enemy=1, won=True)
    for second, (magazine, reserve) in readings.items():
        t.hud(second, second + 1, ammo_current=magazine)
        if reserve is not None:
            t.hud(second, second + 1, ammo_reserve=reserve)
        if weapon is not None:
            t.hud(second, second + 1, weapon=weapon)
    if spectating is not None:
        t.player(spectating[0], spectating[1], "ALIVE", "SPECTATOR")
    return t.bundle()


# R2 combat 86-126: a burst, a reload, a switch to the sidearm and two shots.
_AMMO = {90: (25, 50), 91: (25, 50), 92: (22, 50), 93: (22, 50), 95: (25, 47),
         96: (25, 47), 99: (12, 36), 100: (11, 36), 101: (10, 36)}


def _shots(result, round_no: int = 2) -> list[dict[str, Any]]:
    item = next(r for r in result.rounds if r.round_no == round_no)
    return [e for e in item.events if e["type"] == "shot"]


def test_shots_come_from_magazine_drops_and_exclude_reloads_and_switches():
    bundle = _ammo_bundle(_AMMO, weapon="ヴァンダル")
    result, report = augment(bundle, records(140, lambda s: (5, 5)))
    shots = _shots(result)
    assert [(s["time_sec"], s["attributes"]["first_shot"], s["attributes"]["rounds_fired"])
            for s in shots] == [(92.0, True, 3), (100.0, True, 1), (101.0, False, 1)]
    assert report.counts["ammo_reload"] == 1 and report.counts["ammo_weapon_switch"] == 1
    assert all(s["actor"] == "player" and s["event_id"].startswith("tl-shot-R2-") for s in shots)
    assert shots[0]["attributes"]["weapon"] == "Vandal"
    assert shots[0]["attributes"]["evidence_provenance"]["evidence_refs"] == ["ammo_current-ref"]
    facts = facts_of(result, 2)
    assert facts["first_shot_detected"] == [True, True, False]
    assert "first_shot_stationary" not in facts and "shot_while_moving" not in facts


def test_no_shot_outside_own_live_view():
    readings = {90: (25, 50), 91: (20, 50), 100: (20, 50)}
    result, _ = augment(_ammo_bundle(readings, spectating=(90, 92)), records(140, lambda s: (5, 5)))
    assert _shots(result) == []


def test_unread_or_low_confidence_ammo_gives_no_shot():
    bundle = _ammo_bundle({90: (25, 50), 91: (22, 50)})
    for second in (90, 91):
        for name in ("ammo_current", "ammo_reserve"):
            bundle["seconds"][second]["hud_observations"][name]["candidates"][0]["confidence"] = 0.5
    result, _ = augment(bundle, records(140, lambda s: (5, 5)))
    assert _shots(result) == []


def test_shots_are_checked_against_the_feature_magazine_readings():
    # Feature keyframes sit at second + 0.4; only the timeline reads ammo in this test.
    readings = {90: (25, 50), 92: (22, 50), 100: (22, 50), 101: (21, 50), 110: (21, 50),
                111: (20, 50)}

    def with_magazines(values: dict[int, int]) -> list[SecondRecord]:
        from dataclasses import replace

        out = records(140, lambda s: (5, 5))
        for second, magazine in values.items():
            # Agent unread on these keyframes: they cross-check but never fill.
            obs = replace(out[second].observation, viewed_score=0.1)
            out[second] = SecondRecord(obs, magazine, None, 0)
        return out

    feature_records = with_magazines({
        91: 25, 92: 22,          # a drop inside the shot's interval: agree
        98: 22, 99: 22, 102: 22,  # same count before and after 100-101: disagree
        109: 21, 110: 21,          # both before the shot read at 111, none after
    })
    result, report = augment(_ammo_bundle(readings), feature_records)
    checks = [s["attributes"]["feature_ammo_check"] for s in _shots(result)]
    assert checks == ["agree", "disagree", "undetermined"]
    assert report.checks["shot_vs_feature_ammo"] == {
        "agree": 1, "disagree": 1, "undetermined": 1
    }


def test_first_shot_frame_from_engagement_motion():
    from valorant_ai_coach.rules.engagement_motion import MotionFrame

    frames = [MotionFrame(91.0 + k / 60, 100, 80, 0.1, 0.1, 0.0, 0.0,
                          25 if k < 30 else 24) for k in range(60)]
    result = promote(_ammo_bundle(_AMMO))
    SecondFeaturePromoter().augment(_ammo_bundle(_AMMO), result, records(140, lambda s: (5, 5)),
                                    records_sha256=SHA, motion_frames=frames)
    first = _shots(result)[0]
    assert first["attributes"]["first_shot_frame_sec"] == round(91.0 + 30 / 60, 4)


def test_a_first_shot_frame_is_not_placed_past_the_last_own_live_sample():
    from valorant_ai_coach.rules.engagement_motion import MotionFrame

    # The magazine drops at 92.4, after the sample of second 92 that read it.
    frames = [MotionFrame(91.0 + k / 60, 100, 80, 0.1, 0.1, 0.0, 0.0,
                          25 if k < 84 else 24) for k in range(120)]

    def first_shot(bundle):
        result = promote(bundle)
        SecondFeaturePromoter().augment(bundle, result, records(140, lambda s: (5, 5)),
                                        records_sha256=SHA, motion_frames=frames)
        return _shots(result)[0]["attributes"], result

    # The next sample (93) is still the recorder's own live view: placed at 92.4.
    attributes, _ = first_shot(_ammo_bundle(_AMMO))
    assert attributes["first_shot_frame_sec"] == round(91.0 + 84 / 60, 4)
    # The view switches to spectating at 93: the frame could be after the switch,
    # so it is not placed and the engagement starts at the shot's own second.
    attributes, result = first_shot(_ammo_bundle(_AMMO, spectating=(93, 94)))
    assert "first_shot_frame_sec" not in attributes
    start = next(e for e in next(r for r in result.rounds if r.round_no == 2).events
                 if e["type"] == "engagement_start")
    assert start["attributes"]["start_sec"] == 92.0


def _frames(*parts):
    from valorant_ai_coach.rules.engagement_motion import MotionFrame

    return [MotionFrame(start + k / 60, 0, 0, None, None, None, None, magazine, 50)
            for start, count, magazine in parts for k in range(count)]


def _death_shots(readings, frames):
    """The shots of R1, whose recorder dies in second 45 or 46, and the Round's events."""
    bundle = _ammo_bundle(readings)
    result = promote(bundle)
    report = SecondFeaturePromoter().augment(
        bundle, result, records(140, recorder_dies_first), records_sha256=SHA,
        motion_frames=frames)
    return _shots(result, 1), next(r for r in result.rounds if r.round_no == 1).events, report


def test_rounds_fired_just_before_the_death_are_read_on_the_frames():
    frames = _frames((41.5, 165, 25), (44.25, 6, 24), (44.4, 12, 22))
    (shot,), events, report = _death_shots({43: (25, 50), 44: (25, 50)}, frames)
    attributes = shot["attributes"]
    assert (shot["time_sec"], attributes["magazine"], attributes["rounds_fired"]) == (
        44.0, [25, 22], 3)
    assert attributes["first_shot"] is True
    assert attributes["first_shot_frame_sec"] == pytest.approx(44.25)
    assert attributes["promotion_rule"] == "magazine_drop_on_frames_before_death"
    assert report.counts["shots_before_death"] == 1
    kinds = [e["type"] for e in events]
    assert kinds.index("shot") < kinds.index("engagement_start") < kinds.index("player_death")
    # Without the frames nothing shows the shot.
    assert _death_shots({43: (25, 50), 44: (25, 50)}, [])[0] == []


def test_rounds_before_the_death_that_a_shot_holds_are_not_counted_again():
    readings = {42: (25, 50), 43: (23, 50), 44: (23, 50)}
    known = _frames((41.5, 80, 25), (42.9, 80, 23))
    (shot,), _, report = _death_shots(readings, known)
    assert shot["attributes"]["rounds_fired"] == 2
    assert report.counts["rounds_found_before_death"] == 0
    # One more round in the second of the known shot belongs to it; one in the next
    # second is a shot of its own, not the first of a fight.
    (shot,), _, _ = _death_shots(readings, _frames((41.5, 80, 25), (42.9, 54, 23), (43.8, 9, 22)))
    assert (shot["attributes"]["magazine"], shot["attributes"]["rounds_fired"]) == ([25, 22], 3)
    shots, _, _ = _death_shots(readings, [*known, *_frames((44.25, 9, 22))])
    assert [(s["time_sec"], s["attributes"]["first_shot"], s["attributes"]["rounds_fired"])
            for s in shots] == [(43.0, True, 2), (44.0, False, 1)]


def test_a_shot_found_earlier_in_the_fight_becomes_its_first():
    # Second 43 was not read, so the fall to 24 was hidden; the frames show it at 43.5.
    readings = {42: (25, 50), 44: (24, 50), 45: (20, 50)}
    frames = _frames((42.6, 54, 26), (43.5, 60, 25), (44.6, 9, 24))
    shots, events, report = _death_shots(readings, frames)
    assert [(s["time_sec"], s["attributes"]["first_shot"]) for s in shots] == [
        (43.0, True), (44.0, False)]
    assert report.counts["first_shots"] == 1
    assert len([e for e in events if e["type"] == "engagement_start"]) == 1


def test_an_unrecognised_agent_does_not_make_the_hud_a_teammates():
    # The ability icons matched no agent well; the best guess says nothing.
    def shots(score: float) -> list[dict[str, Any]]:
        features = records(140, lambda s: (5, 5))
        for second in (90, 91):
            seen = features[second].observation
            features[second] = replace(features[second], observation=replace(
                seen, viewed_agent="Jett", viewed_score=score))
        return _shots(augment(_ammo_bundle({90: (25, 50), 91: (23, 50)}), features)[0])

    assert [s["time_sec"] for s in shots(0.35)] == [91.0]
    assert shots(0.9) == []


def test_keyframe_ammo_fills_unread_timeline_seconds_in_the_recorders_hud_only():
    feature_records = records(140, lambda s: (5, 5))
    feature_records[91] = SecondRecord(feature_records[91].observation, 21, 50, 0)
    result, _ = augment(_ammo_bundle({90: (25, 50)}), feature_records)
    shot = _shots(result)[0]
    assert shot["attributes"]["ammo_sources"] == ["timeline", "features"]
    assert shot["attributes"]["feature_ammo_check"] == "feature_sourced"
    # Another agent's HUD (a teammate viewed while alive) never fills a reading.
    feature_records[91] = observation(91, agent="Jett")
    feature_records[91] = SecondRecord(feature_records[91].observation, 21, 50, 0)
    result, _ = augment(_ammo_bundle({90: (25, 50)}), feature_records)
    assert _shots(result) == []


def _with_ammo(readings: dict[int, tuple[int, int | None]], agent: str = "Sova",
               ) -> list[SecondRecord]:
    """Feature records whose keyframes (second + 0.4) also read the ammo."""
    out = records(140, lambda s: (5, 5))
    for second, (magazine, reserve) in readings.items():
        out[second] = replace(observation(second, agent=agent), magazine=magazine, reserve=reserve)
    return out


def _infer(bundle: dict[str, Any], *seconds: int, life: str = "ALIVE") -> dict[str, Any]:
    for second in seconds:
        row = bundle["seconds"][second]
        row["life_state"].update(value=life, status="INFERRED")
        row["camera_state"].update(status="INFERRED")
    return bundle


def test_a_burst_over_inferred_seconds_counts_when_the_own_hud_is_read():
    # Seen in a real burst: the timeline observed only some of its seconds directly.
    burst = {90: (25, 50), 91: (21, 50), 92: (17, 50), 93: (12, 50), 94: (7, 50)}
    result, report = augment(_infer(_ammo_bundle({}), 90, 91, 93), _with_ammo(burst))
    assert [(s["time_sec"], s["attributes"]["rounds_fired"]) for s in _shots(result)] == [
        (91.0, 4), (92.0, 4), (93.0, 5), (94.0, 5)]
    assert report.counts["ammo_seconds_confirmed_by_own_hud"] == 3
    # A teammate's HUD, or a life state that is not ALIVE, confirms nothing.
    result, _ = augment(_infer(_ammo_bundle({}), 90, 91, 92, 93, 94), _with_ammo(burst, "Jett"))
    assert _shots(result) == []
    dead = _infer(_ammo_bundle({}), 90, 91, 92, 93, 94, life="UNKNOWN")
    assert _shots(augment(dead, _with_ammo(burst))[0]) == []
    # Without a keyframe HUD the inferred second still separates the readings.
    unread = _with_ammo({})
    unread[91] = replace(unread[91], observation=replace(
        unread[91].observation, hud_present=False, viewed_agent=None))
    timeline = _infer(_ammo_bundle({90: (25, 50), 92: (17, 50)}), 91)
    assert _shots(augment(timeline, unread)[0]) == []


def test_a_reload_or_switch_over_inferred_seconds_is_still_no_shot():
    changes = {90: (20, 50), 91: (25, 45), 93: (12, 36), 94: (12, 36)}
    result, report = augment(_infer(_ammo_bundle({}), 90, 91, 93), _with_ammo(changes))
    assert _shots(result) == []
    assert report.counts["ammo_reload"] == 1 and report.counts["ammo_weapon_switch"] == 1


def test_rounds_fired_between_the_two_samples_of_the_last_live_second():
    # The timeline sampled second 91 before the shot, the keyframe after it; then death.
    timeline = {90: (25, 32), 91: (25, 32)}
    result, report = augment(_ammo_bundle(timeline), _with_ammo({91: (24, 32)}))
    (shot,) = _shots(result)
    assert (shot["time_sec"], shot["attributes"]["magazine"]) == (91.0, [25, 24])
    assert shot["attributes"]["ammo_sources"] == ["timeline", "features"]
    assert report.counts["ammo_drops_within_second"] == 1


@pytest.mark.parametrize("keyframes", [
    {91: (24, None)},  # reserve unread: maybe another weapon
    {91: (12, 36)},  # another reserve: a switch
    {91: (25, 32)},  # no change
    {91: (24, 32), 92: (25, 32)},  # the next second shows the round again: a misread
])
def test_a_keyframe_that_does_not_show_firing_leaves_the_timeline_reading(keyframes):
    result, report = augment(
        _ammo_bundle({90: (25, 32), 91: (25, 32)}), _with_ammo(keyframes))
    assert _shots(result) == []
    assert report.counts["ammo_drops_within_second"] == 0


def test_the_last_reading_before_the_view_changes_to_a_teammate_shows_the_shot():
    # Second 91 was sampled in the recorder's view; its keyframe shows a teammate's HUD.
    def shots(last: tuple[int, int | None], agent: str = "Jett") -> list[dict[str, Any]]:
        features = _with_ammo({90: (25, 32)})
        features[91] = observation(91, agent=agent)
        result, _ = augment(_ammo_bundle({90: (25, 32), 91: last}, spectating=(92, 100)),
                            features)
        return _shots(result)

    (shot,) = shots((23, 32))
    assert (shot["time_sec"], shot["attributes"]["magazine"]) == (91.0, [25, 23])
    assert shot["attributes"]["last_own_view_second"] is True
    # Nothing proves the reading to be the recorder's: another reserve, none, or no drop.
    for last in ((23, 50), (23, None), (25, 32), (27, 32)):
        assert shots(last) == []


def test_a_shot_in_the_second_of_the_death_is_listed_before_the_death():
    from valorant_ai_coach.facts.second_feature_promotion import _event_order

    death = {"type": "player_death", "time_sec": 91.0,
             "attributes": {"evidence_provenance": {"feed_sec": 91.4, "feed_row": 0}}}
    shot = {"type": "shot", "time_sec": 91.0, "attributes": {"last_own_view_second": True}}
    assert sorted([death, shot], key=_event_order) == [shot, death]


def test_a_drop_over_a_long_unread_gap_is_a_shot_with_the_same_reserve():
    result, report = augment(_ammo_bundle({90: (25, 50), 98: (20, 50)}),
                             records(140, lambda s: (5, 5)))
    (shot,) = _shots(result)
    assert shot["time_sec"] == 91.0 and shot["attributes"]["rounds_fired"] == 5
    assert shot["attributes"]["time_uncertain_sec"] == [90.0, 98.0]
    start = next(e for e in result.rounds[1].events if e["type"] == "engagement_start")
    assert start["attributes"]["time_uncertain_sec"] == [90.0, 98.0]
    assert report.counts["shots_over_unread_gap"] == 1

    # A reload or another weapon (the reserve or the weapon differs), or no proof.
    for before, after in (((25, 50), (20, 25)), ((25, 50), (20, None)), ((25, None), (20, 50))):
        result, _ = augment(_ammo_bundle({90: before, 98: after}),
                            records(140, lambda s: (5, 5)))
        assert _shots(result) == []


def test_the_frame_of_a_shot_in_an_unread_gap_lies_before_the_lower_count_was_read():
    from valorant_ai_coach.rules.engagement_motion import MotionFrame

    def attributes(drop_at: float) -> dict[str, Any]:
        bundle = _ammo_bundle({90: (25, 50)})
        frames = [MotionFrame(97.0 + k / 60, 100, 80, 0.1, 0.1, 0.0, 0.0,
                              25 if 97.0 + k / 60 < drop_at else 24) for k in range(120)]
        result = promote(bundle)
        SecondFeaturePromoter().augment(bundle, result, _with_ammo({98: (20, 50)}),
                                        records_sha256=SHA, motion_frames=frames)
        return _shots(result)[0]["attributes"] | {"sec": _shots(result)[0]["time_sec"]}

    # The keyframe that shows the lower count was sampled at 98.4: 98.5 is another shot.
    later = attributes(98.5)
    assert "first_shot_frame_sec" not in later
    assert later["time_uncertain_sec"] == [90.0, 98.4]
    found = attributes(97.5)
    assert found["first_shot_frame_sec"] == 97.5 and found["sec"] == 97.0
    assert "time_uncertain_sec" not in found


def test_the_keyframe_gives_the_reserve_the_timeline_did_not_read():
    for reserve, shots in ((50, 1), (30, 0)):
        result, _ = augment(_ammo_bundle({90: (25, None), 98: (20, 50)}),
                            _with_ammo({90: (25, reserve)}))
        assert len(_shots(result)) == shots


def test_the_recorders_kill_dates_a_shot_in_an_unread_gap():
    def bar(second: int) -> tuple[int, int]:
        return (5, 4) if 94 <= second < 126 else (5, 5)

    features = records(140, bar)
    features[94] = observation(94, bar=(5, 4),
                               feed=(FeedKill("ally", "enemy", "Jett", True, False),))
    result, _ = augment(_ammo_bundle({90: (25, 50), 98: (20, 50)}), features)
    (shot,) = _shots(result)
    assert shot["time_sec"] == 94.0 and "time_uncertain_sec" not in shot["attributes"]


def _own_entry_at(seconds: range, bar: Bar) -> list[SecondRecord]:
    out = records(140, bar)
    for second in seconds:
        out[second] = observation(second, bar=bar(second),
                                  feed=(FeedKill("ally", "enemy", "Jett", True, False),))
    return out


def _own_kills(result, round_no: int = 2) -> list[dict[str, Any]]:
    item = next(r for r in result.rounds if r.round_no == round_no)
    return [e for e in item.events if e["type"] == "kill" and e["actor"] == "player"]


def test_a_late_read_kill_mark_names_the_enemy_drop_before_it():
    # The enemy count falls at 100; the feed is not read before 104.
    def bar(second: int) -> tuple[int, int]:
        return (5, 4) if 100 <= second < 126 else (5, 5)

    result, report = augment(two_rounds_bundle(), _own_entry_at(range(104, 106), bar))
    (kill,) = _own_kills(result)
    assert (kill["time_sec"], kill["attributes"]["feed_sec"]) == (100.0, 104.4)
    assert report.counts["feed_highlights_assigned_late"] == 1
    assert report.counts["kills_without_top_bar_drop"] == 0


def test_a_kill_whose_victim_was_revived_at_once_comes_from_the_feed_alone():
    def full(second: int) -> tuple[int, int]:
        return (5, 5)

    result, report = augment(two_rounds_bundle(), _own_entry_at(range(104, 107), full))
    (kill,) = _own_kills(result)
    assert kill["time_sec"] == 104.0
    assert kill["attributes"]["promotion_rule"] == "own_kill_feed_entry_without_top_bar_drop"
    assert kill["attributes"]["drop_bracket_sec"] == [100, 104]
    assert facts_of(result, 2)["first_kill_by_player"] == [True]
    assert report.counts["kills_without_top_bar_drop"] == 1

    # One read of the frame alone may be a misread.
    result, _ = augment(two_rounds_bundle(), _own_entry_at(range(104, 105), full))
    assert _own_kills(result) == []


def test_a_kill_beside_an_unread_elimination_has_no_known_order():
    def bar(second: int) -> tuple[int, int]:
        return (4, 5) if 102 <= second < 126 else (5, 5)  # an ally falls, no feed entry

    result, _ = augment(two_rounds_bundle(), _own_entry_at(range(104, 107), bar))
    kills = [e for e in result.rounds[1].events if e["type"] == "kill"]
    assert [k["attributes"]["order_ambiguous"] for k in kills] == [True, True]
    assert "first_kill_by_player" not in facts_of(result, 2)


def test_a_revive_needs_the_top_bar_to_explain_live_own_view_after_a_death():
    from valorant_ai_coach.facts.timeline_promotion import verify_promotion

    def revived_bundle() -> dict[str, Any]:
        t = Timeline(140)
        add_round(t, 1, 0, ally=0, enemy=0, won=False, death_at=45)
        add_round(t, 2, 66, ally=0, enemy=1, won=True)
        t.player(46, 52, "DEAD", "SPECTATOR")
        t.player(52, 60, "ALIVE", "SELF")  # own live view again, with HP
        t.hud(52, 60, hp="100")
        return t.bundle()

    def bar(rise: bool) -> Bar:
        def inner(second: int) -> tuple[int, int]:
            if 46 <= second < 51 or (not rise and 46 <= second < 66):
                return (4, 5)
            return (5, 5)
        return inner

    for rise, expected in ((True, "revived"), (False, "false")):
        bundle = revived_bundle()
        result, report = augment(bundle, records(140, bar(rise)))
        death = next(e for e in result.rounds[0].events if e["type"] == "player_death")
        assert death["attributes"]["revive_corroborated_by_top_bar"] is rise
        assert verify_promotion(bundle, result)["counts"]["player_death"].get(expected) == 1


def test_a_switch_read_with_the_reserve_missing_at_one_end_is_not_a_shot():
    # Marshal 5/11, a switch to the Classic 12/36, back to the Marshal with only the
    # magazine read: 12 -> 5 looks like seven shots without the weapon names or the
    # next reserve reading.
    readings = {90: (5, 11), 91: (12, 36), 93: (5, 11)}
    bundle = _ammo_bundle(readings)
    bundle["seconds"][92]["hud_observations"]["ammo_current"] = {
        "status": "CANDIDATES", "candidates": [
            {"value": 5, "confidence": 0.95, "evidence_ref": "ammo_current-ref"}]}
    result, report = augment(bundle, records(140, lambda s: (5, 5)))
    assert _shots(result) == []
    assert report.rejected["shot_reserve_changed"] == 1

    named = _ammo_bundle({91: (12, 36)})
    named["seconds"][92]["hud_observations"]["ammo_current"] = {
        "status": "CANDIDATES", "candidates": [
            {"value": 5, "confidence": 0.95, "evidence_ref": "ammo_current-ref"}]}
    for second, weapon in ((91, "クラシック"), (92, "マーシャル")):
        named["seconds"][second]["hud_observations"]["weapon"] = {
            "status": "CANDIDATES", "candidates": [
                {"value": weapon, "confidence": 0.93, "evidence_ref": "weapon-ref"}]}
    result, report = augment(named, records(140, lambda s: (5, 5)))
    assert _shots(result) == []
    assert report.rejected["shot_weapon_changed"] == 1


# ----------------------------------------------------------------- utility and engagement


def _utility_records(c_values: dict[int, float], x: float = 1.0) -> list[SecondRecord]:
    out = records(140, lambda s: (5, 5), charges=(1.0, 1.0, 0.0, x))
    for second, value in c_values.items():
        out[second] = observation(second, charges=(value, 1.0, 0.0, x))
    return out


def _uses(result, round_no: int = 2) -> list[dict[str, Any]]:
    item = next(r for r in result.rounds if r.round_no == round_no)
    return [e for e in item.events if e["type"] == "utility_used"]


def test_a_held_spent_slot_in_own_combat_is_a_utility_use_with_ultimate_state():
    # R2 combat 86-126: Sova's C slot is spent from 100 on and stays spent.
    spent = _utility_records({s: 0.0 for s in range(100, 140)})
    result, report = augment(_ammo_bundle({}), spent)
    uses = _uses(result)
    assert [(u["time_sec"], u["attributes"]["keybind_role"]) for u in uses] == [(100.0, "C")]
    assert uses[0]["attributes"]["ability"] == "Owl Drone"
    assert uses[0]["actor"] == "player" and uses[0]["event_id"].endswith("-C")
    facts = facts_of(result, 2)
    assert facts["ultimate_available"] == [True]
    assert report.counts["utility_used_ability"] == 1


def _ultimate_records(ready_from: int) -> list[SecondRecord]:
    return [
        observation(s, charges=(1.0, 1.0, 0.0, 0.97 if ready_from <= s < 100 else 0.0))
        for s in range(140)
    ]


def test_an_ultimate_read_ready_only_for_a_moment_is_no_use():
    result, report = augment(_ammo_bundle({}), _ultimate_records(98))
    assert _uses(result) == []
    assert report.rejected["ultimate_use_not_ready_before"] == 1
    (use,) = _uses(augment(_ammo_bundle({}), _ultimate_records(95))[0])
    assert use["attributes"]["semantic_role"] == "ultimate" and use["time_sec"] == 100.0
    # Ready since before the Round, used at once: nothing speaks against it.
    early = [observation(s, charges=(1.0, 1.0, 0.0, 0.97 if s < 88 else 0.0)) for s in range(140)]
    assert [u["time_sec"] for u in _uses(augment(_ammo_bundle({}), early)[0])] == [88.0]


def _smoke_records(values: dict[int, float], agent: str = "Astra") -> list[SecondRecord]:
    return [
        observation(s, agent=agent, charges=(1.0, 1.0, values.get(s, 0.94), 0.0))
        for s in range(140)
    ]


def test_one_of_two_smoke_charges_spent_is_a_use_of_a_checked_agent():
    fallen = {s: 0.48 for s in range(100, 140)}
    result, report = augment(_ammo_bundle({}), _smoke_records(fallen))
    (use,) = _uses(result)
    attributes = use["attributes"]
    assert use["time_sec"] == 100.0 and use["event_id"].endswith("-E")
    assert attributes["ability"] == "Nebula" and attributes["semantic_role"] == "ability"
    assert attributes["reading_interval_sec"] == [99.4, 100.4]
    assert report.counts["utility_used_smoke_charge"] == 1
    # The second charge follows at once: the first use is still seen.
    quick = {100: 0.48, **{s: 0.0 for s in range(101, 140)}}
    assert len(_uses(augment(_ammo_bundle({}), _smoke_records(quick))[0])) == 1


def test_a_smoke_right_after_the_round_start_is_seen_but_none_before_it():
    # R2 starts at 86: only one full reading lies in the combat.
    early = {s: 0.48 for s in range(87, 140)}
    (use,) = _uses(augment(_ammo_bundle({}), _smoke_records(early))[0])
    assert use["time_sec"] == 87.0
    before = {s: 0.48 for s in range(80, 140)}
    assert _uses(augment(_ammo_bundle({}), _smoke_records(before))[0]) == []


def test_a_single_low_reading_or_an_unchecked_agent_is_no_smoke():
    assert _uses(augment(_ammo_bundle({}), _smoke_records({100: 0.48}))[0]) == []
    fallen = {s: 0.48 for s in range(100, 140)}
    assert _uses(augment(_ammo_bundle({}), _smoke_records(fallen, agent="Omen"))[0]) == []


def test_a_slot_that_comes_back_within_the_hold_is_not_a_use():
    flicker = {s: 0.0 for s in range(100, 104)}  # back at 104, inside the 8 s hold
    result, report = augment(_ammo_bundle({}), _utility_records(flicker))
    assert _uses(result) == []
    assert report.rejected["utility_use_not_held"] >= 1


def test_no_utility_use_in_the_buy_phase_or_in_another_agents_hud():
    # Spent from 70 (buy phase of R2, before the Round starts at 86): no use.
    early = _utility_records({s: 0.0 for s in range(70, 140)})
    result, _ = augment(_ammo_bundle({}), early)
    assert _uses(result) == []
    out = _utility_records({s: 0.0 for s in range(100, 140)})
    for second in range(98, 112):
        out[second] = observation(second, agent="Jett", charges=(0.0, 1.0, 0.0, 1.0))
    result, _ = augment(_ammo_bundle({}), out)
    assert _uses(result) == []


def test_each_first_shot_starts_an_engagement():
    result, report = augment(_ammo_bundle(_AMMO), records(140, lambda s: (5, 5)))
    item = next(r for r in result.rounds if r.round_no == 2)
    starts = [e for e in item.events if e["type"] == "engagement_start"]
    firsts = [s for s in _shots(result) if s["attributes"]["first_shot"]]
    assert [e["attributes"]["first_shot_event_id"] for e in starts] == [
        s["event_id"] for s in firsts
    ]
    assert all(e["actor"] == "player" for e in starts)
    assert report.counts["engagement_start_events"] == len(firsts) == 2
    # Nothing about the enemy or a peek is carried or derived from it.
    for start in starts:
        attributes = start["attributes"]
        assert attributes["observed"] == "recorder_started_firing"
        assert not {"visible_enemy_count", "allies_in_trade_range", "exposed_directions",
                    "enemy_spotted"} & set(attributes)
    keys = set(facts_of(result, 2))
    assert not {"preaim_lead_sec", "tradeable_ally_nearby", "exposed_directions_count",
                "enemy_spotted_count"} & keys


def test_an_engagement_tells_since_when_its_enemy_was_in_view():
    from valorant_ai_coach.rules.enemy_in_view import EnemyFrame
    from valorant_ai_coach.rules.engagement_motion import MotionFrame

    motion = [MotionFrame(89.0 + k / 60, 0, 0, None, None, None, None, 25 if k < 90 else 24)
              for k in range(180)]
    bundle = _ammo_bundle({90: (25, 50), 91: (24, 50)})

    def start(shown_from: float) -> tuple[dict[str, Any], Any]:
        enemies = [EnemyFrame(round(89.0 + 0.05 * k, 4),
                              2.0 if 89.0 + 0.05 * k >= shown_from else -9.0)
                   for k in range(31)]
        result, report = augment(bundle, records(140, lambda s: (5, 5)),
                                 motion_frames=motion, enemy_frames=enemies)
        event, = (e for e in result.rounds[1].events if e["type"] == "engagement_start")
        return event["attributes"], report

    seen, report = start(90.099)
    assert seen["start_sec"] == 90.5 and seen["enemy_in_view_from_sec"] == 90.1
    assert "enemy_visible" not in seen["not_inferred"] and "peek" in seen["not_inferred"]
    assert "enemy_in_view_earlier_too" not in seen
    assert report.counts["engagement_starts_with_enemy_in_view"] == 1
    assert start(80.0)[0]["enemy_in_view_earlier_too"] is True
    # None found: nothing is said, a small or half-hidden enemy may be there.
    missed, report = start(200.0)
    assert "enemy_in_view_from_sec" not in missed and "enemy_visible" in missed["not_inferred"]
    assert report.counts["engagement_starts_with_enemy_in_view"] == 0


def test_an_engagement_tells_whether_the_recorder_stood_still():
    from valorant_ai_coach.rules.engagement_motion import MotionFrame
    from valorant_ai_coach.rules.stopping import MovementStep
    from valorant_ai_coach.visual.camera_translation import Translation

    motion = [MotionFrame(89.0 + k / 60, 0, 0, None, None, None, None, 25 if k < 90 else 24)
              for k in range(180)]

    def start(shift: float) -> tuple[dict[str, Any], Any]:
        moved = Translation(200, shift, 1.5 * shift, shift, 0.1, 0.0)
        steps = [MovementStep(90.5 - 0.05 * k + 0.034, 0.05, moved) for k in (4, 3, 2, 1)]
        result, report = augment(
            _ammo_bundle({90: (25, 50), 91: (24, 50)}), records(140, lambda s: (5, 5)),
            motion_frames=motion, movement={90.5: steps})
        event, = (e for e in result.rounds[1].events if e["type"] == "engagement_start")
        return event["attributes"], report

    still, report = start(0.05)
    assert still["movement_at_shot"] == "still"
    assert report.counts["engagement_starts_still"] == 1
    assert start(3.0)[0]["movement_at_shot"] == "moving"
    # Neither is clear: nothing is said.
    assert "movement_at_shot" not in start(0.5)[0]


def test_a_utility_hold_is_traced_and_gaps_or_view_changes_reject_it():
    spent = _utility_records({s: 0.0 for s in range(100, 140)})
    result, _ = augment(_ammo_bundle({}), spent)
    use = _uses(result)[0]
    trace = use["attributes"]["hold_trace"]
    assert [e["sec"] for e in trace] == list(range(98, 109))
    assert {e["state"] for e in trace} == {"available", "spent"}
    assert use["attributes"]["missing_seconds"] == []
    assert len(use["attributes"]["evidence_provenance"]["evidence_refs"]) == 0  # no frame refs

    # Two missing readings in a row inside the hold: unproven.
    gappy = _utility_records({s: 0.0 for s in range(100, 140)})
    for second in (103, 104):
        gappy[second] = observation(second, bar=None, charges=(0.0, 1.0, 0.0, 1.0))
        gappy[second] = SecondRecord(
            replace(gappy[second].observation, hud_present=False), None, None, 0
        )
    result, report = augment(_ammo_bundle({}), gappy)
    assert _uses(result) == [] and report.rejected["utility_hold_missing_readings"] == 1

    # One missing reading is recorded, not filled.
    single = _utility_records({s: 0.0 for s in range(100, 140)})
    single[104] = SecondRecord(replace(single[104].observation, hud_present=False), None, None, 0)
    result, _ = augment(_ammo_bundle({}), single)
    assert _uses(result)[0]["attributes"]["missing_seconds"] == [104]

    # A second whose view is not observed is missing (never filled), not interrupted.
    bundle = _ammo_bundle({})
    bundle["seconds"][105]["camera_state"] = {"value": "UNKNOWN", "status": "UNKNOWN"}
    result, _ = augment(bundle, _utility_records({s: 0.0 for s in range(100, 140)}))
    use = _uses(result)[0]
    assert use["attributes"]["missing_seconds"] == [105]
    traced = {e["sec"]: e for e in use["attributes"]["hold_trace"]}
    assert traced[105]["view"] == "unobserved" and traced[105]["charge"] is None

    # The recorder's view interrupted (drone, spectator) inside the hold: unproven.
    bundle = _ammo_bundle({})
    Timeline_seconds = bundle["seconds"]
    Timeline_seconds[105]["camera_state"] = {"value": "REMOTE", "status": "OBSERVED"}
    result, report = augment(bundle, _utility_records({s: 0.0 for s in range(100, 140)}))
    assert _uses(result) == [] and report.rejected["utility_hold_view_interrupted"] == 1


def test_new_entries_of_one_read_are_ordered_by_row_and_judged_one_by_one():
    from valorant_ai_coach.facts.second_feature_promotion import feed_arrivals

    mine_old = FeedKill("ally", "enemy", "Jett", True, False)  # the recorder's earlier kill
    mate = FeedKill("ally", "enemy", "Sova", False, False, weapon_px=76)
    enemy = FeedKill("enemy", "ally", "Fade", False, False)
    series = [
        observation(10, feed=(mine_old,)).observation,
        observation(11, feed=(mine_old, enemy, mate)).observation,  # two new entries
        observation(12, feed=(mine_old, enemy, mate)).observation,
    ]
    arrivals = [a for a in feed_arrivals(series) if a.kind == "elimination"]
    assert [(a.sec, a.killer_team, a.row) for a in arrivals] == [
        (10.4, "ally", 0), (11.4, "enemy", 1), (11.4, "ally", 2)]
    # The older framed entry on screen does not hide that the new one has no frame.
    assert [a.unframed for a in arrivals] == [False, False, True]
    # Framed in the next read: the recorder's own kill.
    framed = [*series[:2], observation(12, feed=(
        mine_old, enemy, FeedKill("ally", "enemy", "Sova", True, False))).observation]
    assert [a.unframed for a in feed_arrivals(framed) if a.kind == "elimination"] == [
        False, False, False]


def test_enemy_kills_with_sidearms_only_make_an_eco_likely_whatever_the_history():
    def bar(second: int) -> tuple[int, int]:
        return (4, 5) if 104 <= second < 140 else (5, 5)

    def feature_records(px: int) -> list[SecondRecord]:
        out = records(140, bar)
        for second in range(66, 96):
            out[second] = observation(second, score=(0, 1))
        for second in range(0, 30):
            out[second] = observation(second, score=(0, 0))
        killed = (FeedKill("enemy", "ally", "Jett", False, False, px),)
        for second in (104, 105):
            out[second] = observation(second, bar=(4, 5), feed=killed)
        return out

    # The enemy won the pistol Round (its next Round is a bonus Round), but its only
    # kill in the feed was made with a Classic.
    result, report = augment(_eco_bundle(False), feature_records(27))
    buy = next(e for e in result.rounds[1].events if e["type"] == "buy_phase")
    economy = buy["attributes"]["enemy_economy"]
    assert (economy["enemy_eco_likely"], economy["method"]) == (True, "kill_feed_weapons")
    assert economy["enemy_weapon_px"] == [27] and economy["confidence"] == 0.75
    assert report.counts["enemy_eco_history_vs_kill_feed_disagree"] == 1
    # With a rifle the feed agrees with the history: not an eco.
    result, report = augment(_eco_bundle(False), feature_records(78))
    assert facts_of(result, 2)["enemy_eco_likely"] == [False]
    assert report.counts["enemy_eco_history_vs_kill_feed_agree"] == 1


def test_reserve_search_stops_at_a_reload_and_finds_a_switch():
    # A shot at 92 with its reserve unread, then a reload at 94: the lower reserve
    # after the reload does not make the shot a weapon switch.
    readings = {90: (25, 50), 91: (25, 50), 92: (20, None), 94: (25, 45), 95: (25, 45)}
    result, report = augment(_ammo_bundle(readings), records(140, lambda s: (5, 5)))
    assert [s["time_sec"] for s in _shots(result)] == [92.0]
    assert report.rejected["shot_reserve_changed"] == 0
    # The same drop with another reserve and no reload in between is a switch.
    readings = {90: (19, 90), 91: (19, 90), 92: (11, None), 93: (11, 50)}
    result, report = augment(_ammo_bundle(readings), records(140, lambda s: (5, 5)))
    assert _shots(result) == [] and report.rejected["shot_reserve_changed"] == 1


def test_a_count_above_the_magazine_size_is_not_a_reading():
    readings = {90: (12, 36), 91: (14, 36), 92: (12, 36)}  # a Classic holds 12
    result, report = augment(_ammo_bundle(readings, weapon="クラシック"),
                             records(140, lambda s: (5, 5)))
    assert _shots(result) == [] and report.rejected["ammo_above_magazine_size"] == 1
    result, _ = augment(_ammo_bundle(readings), records(140, lambda s: (5, 5)))
    assert [s["attributes"]["rounds_fired"] for s in _shots(result)] == [2]


@pytest.mark.parametrize(("reserve", "warned"), [(50, False), (None, True)])
def test_missing_reserve_readings_are_reported(tmp_path: Path, caplog, reserve, warned):
    from valorant_ai_coach.application.timeline_evaluation import run

    bundle = two_rounds_bundle()
    timeline, features = tmp_path / "timeline.json", tmp_path / "features.jsonl"
    timeline.write_text(json.dumps(bundle), encoding="utf-8")
    row = {"sec": 90.4, "magazine": 25, "reserve": reserve, "alive": [5, 5],
           "sample": {"source_sha256": bundle["source"]["source_sha256"],
                      "pts": 1, "packet_sha256": "p"}}
    features.write_text(json.dumps(row) + "\n", encoding="utf-8")
    report = run(timeline_path=timeline, output=tmp_path / "out", match_id="DEV-reserve",
                 second_features_path=features)
    assert report["input"]["feature_reserve_readings"] == int(not warned)
    assert ("予備弾数がありません" in caplog.text) is warned


def test_a_feed_read_without_the_local_players_frame_stops_the_evaluation(tmp_path: Path):
    from valorant_ai_coach.application.timeline_evaluation import run

    bundle = two_rounds_bundle()
    timeline, features = tmp_path / "timeline.json", tmp_path / "features.jsonl"
    timeline.write_text(json.dumps(bundle), encoding="utf-8")
    entry = {"killer_team": "ally", "victim_team": "enemy", "victim": None,
             "victim_score": 0.0, "recorder_killer": True, "recorder_victim": False}
    row = {"sec": 90.4, "alive": [5, 5], "feed": [entry],
           "sample": {"source_sha256": bundle["source"]["source_sha256"],
                      "native_pts_tick": 1, "acquired_frame_sha256": "p"}}
    features.write_text(json.dumps(row) + "\n", encoding="utf-8")
    arguments = {"timeline_path": timeline, "match_id": "DEV-feed",
                 "second_features_path": features}
    with pytest.raises(TimelineEvaluationError, match="--feed"):
        run(output=tmp_path / "stopped", **arguments)
    with pytest.raises(TimelineEvaluationError, match="ファイルがありません"):
        run(output=tmp_path / "stopped", feed_path=tmp_path / "none.jsonl", **arguments)
    reread = tmp_path / "feed.jsonl"
    reread.write_text(json.dumps({**row, "feed_reader": "kill_feed_v3"}), encoding="utf-8")
    run(output=tmp_path / "out", feed_path=reread, **arguments)


@pytest.mark.parametrize(
    ("entry", "actor"),
    [("none", "ally"), ("itself", "unknown"), ("one read", "ally"), ("misread", "ally")],
)
def test_an_enemy_who_falls_by_their_own_doing_is_no_teammates_kill(entry, actor):
    def bar(second: int) -> tuple[int, int]:
        if second < 46:
            return (5, 5)
        return (4, 5) if second < 58 else (4, 4) if second < 66 else (5, 5)

    # Both ends enemy without a weapon: a failed self-revive, the spike, a fall.
    itself = FeedKill("enemy", "enemy", "Clove", False, False)
    misread = FeedKill("enemy", "enemy", "Clove", False, False, weapon_px=95)
    feeds = {"none": {}, "itself": {58: itself, 59: itself, 60: itself}, "one read": {58: itself},
             "misread": {58: itself, 59: itself, 60: misread}}[entry]
    feature_records = records(140, bar)
    for second, kill in feeds.items():
        feature_records[second] = observation(second, bar=(4, 4), feed=(kill,))
    result, _ = augment(two_rounds_bundle(), feature_records)
    [kill] = [e for e in result.rounds[0].events if e["type"] == "kill"]
    assert (kill["time_sec"], kill["actor"]) == (58.0, actor)


def test_an_enemy_in_the_own_view_is_spotted_and_counts_as_one_or_more():
    from valorant_ai_coach.rules.enemy_in_view import EnemyFrame

    def look(start: float, frames: int = 6) -> list[EnemyFrame]:
        return [EnemyFrame(round(start + 0.1 * k, 4), 2.0) for k in range(frames)]

    def spotted(enemies: list[EnemyFrame], camera: tuple[int, int] | None = None
                ) -> tuple[list[dict[str, Any]], Any, Any]:
        result, report = augment(_ammo_bundle({90: (25, 50), 91: (24, 50)}, spectating=camera),
                                 records(140, lambda s: (5, 5)), round_enemies=enemies)
        return ([e for item in result.rounds for e in item.events
                 if e["type"] == "enemy_spotted"], result, report)

    events, result, report = spotted(look(87.4) + look(95.0))
    assert [(e["time_sec"], e["actor"], e["confidence"]) for e in events] == [
        (87.0, "player", 0.8), (95.0, "player", 0.8)]
    attributes = events[0]["attributes"]
    assert (attributes["start_sec"], attributes["last_seen_sec"]) == (87.4, 87.9)
    assert attributes["count"] == 1 and attributes["count_is_lower_bound"] is True
    assert {"enemy_lost", "noticed"} <= set(attributes["not_inferred"])
    assert report.counts["enemy_spotted_events"] == 2
    assert facts_of(result, 2)["enemy_spotted_count"] == [1, 1]
    # In the buy phase, on another camera, or not steadily seen: nothing is said.
    assert spotted([])[0] == spotted(look(80.4))[0] == spotted(look(87.4, 2))[0] == []
    assert [e["time_sec"] for e in spotted(look(88.4) + look(95.0), (88, 90))[0]] == [95.0]
