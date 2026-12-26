"""Formal promotion of shared-timeline candidates (#16/#20/#21/#32/#138)."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from valorant_ai_coach.application.match_aggregation_service import aggregate_saved_match
from valorant_ai_coach.application.timeline_evaluation import (
    check_consistency,
    evaluate_timeline,
    main,
    persist_evaluation,
    segment_rounds,
)
from valorant_ai_coach.facts.timeline_promotion import (
    FORMAL_QUALIFICATION,
    PromotionError,
    PromotionPolicy,
    TimelinePromoter,
    TimelineView,
    observation_quality,
    timeline_view_from_replay,
    verify_promotion,
)
from valorant_ai_coach.rules.policy_runtime import enforce_confidence_floor
from valorant_ai_coach.schema_validation import SchemaValidator
from valorant_ai_coach.storage import SQLiteRepository

SOURCE_VIDEO = {"path": "private:synthetic", "fps": 1.0, "width": 1, "height": 1,
                "duration_sec": 400.0}


# ------------------------------------------------------------------ fixtures


def _state(value: str, status: str = "OBSERVED") -> dict[str, Any]:
    return {"value": value, "status": status, "evidence_refs": []}


def _hud(**values: Any) -> dict[str, Any]:
    return {
        key: {"status": "CANDIDATE",
              "candidates": [{"value": value, "confidence": 0.97, "evidence_ref": f"{key}-ref"}]}
        for key, value in values.items()
    }


class Timeline:
    """Builder for a synthetic application bundle with per-second states."""

    def __init__(self, length: int) -> None:
        self.rows = [
            {
                "timestamp": i,
                "observation_present": True,
                "round_state": _state("UNKNOWN", "UNKNOWN"),
                "round_number": {"value": None, "status": "UNKNOWN", "candidates": []},
                "life_state": _state("UNKNOWN", "UNKNOWN"),
                "camera_state": _state("UNKNOWN", "UNKNOWN"),
                "hud_observations": {},
                "event_candidates": [],
                "evidence_refs": [f"obs-{i}"],
            }
            for i in range(length)
        ]
        self.events: dict[str, dict[str, Any]] = {}

    def phase(self, low: int, high: int, value: str, round_no: int | None,
              status: str = "OBSERVED") -> Timeline:
        for row in self.rows[low:high]:
            row["round_state"] = _state(value, status)
            if round_no is not None:
                row["round_number"] = {"value": round_no, "status": "CANDIDATE",
                                       "candidates": [round_no]}
        return self

    def player(self, low: int, high: int, life: str, camera: str,
               status: str = "OBSERVED") -> Timeline:
        for row in self.rows[low:high]:
            row["life_state"] = _state(life, status if life != "UNKNOWN" else "UNKNOWN")
            row["camera_state"] = _state(camera, status if camera != "UNKNOWN" else "UNKNOWN")
        return self

    def hud(self, low: int, high: int, **values: Any) -> Timeline:
        for row in self.rows[low:high]:
            row["hud_observations"].update(_hud(**values))
        return self

    def transition(self, kind: str, lower: float, upper: float, before: str | None,
                   after: str | None, members: list[int]) -> Timeline:
        event_id = f"{kind}-{lower}-{upper}"
        self.events[event_id] = {
            "kind": kind, "status": "CANDIDATE", "lower_timestamp": lower,
            "upper_timestamp": upper,
            "native_transition": {"before": before, "after": after},
            "round_membership": {"candidates": members, "status": "CANDIDATE"},
            "evidence_refs": [f"ev-{event_id}"], "qualified": False,
        }
        for second in range(int(lower), int(upper) + 1):
            self.rows[second]["event_candidates"].append(event_id)
        return self

    def bundle(self) -> dict[str, Any]:
        return {
            "version": "development_application_timeline_v1",
            "qualification": "development_only",
            "formal_outputs": 0,
            "source": {"source_id": "synthetic", "source_sha256": "a" * 64,
                       "physical_match_id": "physical"},
            "recording": {"end_timestamp": float(len(self.rows))},
            "seconds": self.rows,
            "events": self.events,
        }


def add_round(t: Timeline, round_no: int, base: int, *, ally: int, enemy: int,
              won: bool, death_at: int | None = None) -> None:
    """Buy 20 s, combat 40 s, ENDED 6 s, all observed, starting at ``base``."""
    start, end = base + 20, base + 60
    t.phase(base, start, "BUY", round_no).phase(start, end, "ACTIVE", round_no)
    t.phase(end, end + 6, "ENDED", None)
    t.player(base, end if death_at is None else death_at, "ALIVE", "SELF")
    t.hud(base, end + 6, ally_score=str(ally), enemy_score=str(enemy))
    t.hud(base, start, hp="100", armor="50", weapon="ヴァンダル")
    t.hud(start, start + 5, timer="1:39", hp="100", armor="50", weapon="ヴァンダル")
    after = (ally + 1, enemy) if won else (ally, enemy + 1)
    t.hud(end + 1, end + 6, ally_score=str(after[0]), enemy_score=str(after[1]))
    t.transition("round_start", start - 1, start, "BUY", "ACTIVE", [round_no])
    t.transition("round_end", end - 1, end, "ACTIVE", "ENDED", [round_no])
    if death_at is not None:
        t.player(death_at, death_at + 1, "UNKNOWN", "UNKNOWN")
        t.player(death_at + 1, end, "UNKNOWN", "SPECTATOR")
        t.transition("spectator", death_at, death_at + 1, "SELF", "SPECTATOR", [round_no])


def two_rounds() -> dict[str, Any]:
    t = Timeline(140)
    add_round(t, 1, 0, ally=0, enemy=0, won=False, death_at=45)
    add_round(t, 2, 66, ally=0, enemy=1, won=True)
    return t.bundle()


def promote(bundle: dict[str, Any]):
    rounds, _ = segment_rounds(bundle)
    return TimelinePromoter().promote(
        bundle, [(r.round_no, r.start_sec, r.end_sec) for r in rounds]
    )


# ----------------------------------------------------------------- promotion


def test_clean_rounds_are_promoted_with_evidence_and_valid_events():
    result = promote(two_rounds())
    first, second = result.rounds
    assert first.confirmed and second.confirmed
    assert (first.start.time_sec, first.end.time_sec) == (20, 60)
    assert first.window == (0, 66) and second.window[0] == 66
    kinds = sorted({e["type"] for e in first.events})
    assert kinds == ["buy_phase", "player_death", "round_end", "round_start", "state_snapshot"]
    death = next(e for e in first.events if e["type"] == "player_death")
    assert death["time_sec"] == 46.0 and death["actor"] == "player"
    for event in first.events:
        attributes = event["attributes"]
        assert attributes["qualification"] == FORMAL_QUALIFICATION
        assert attributes["evidence_provenance"]["source"] == "shared_timeline"
        assert event["event_id"].startswith("tl-")
    assert first.round_meta == {"round_result": "loss", "score_before": {"ally": 0, "enemy": 0}}
    assert second.round_meta["round_result"] == "win"
    snapshot = first.snapshots[0]
    assert snapshot["weapon"] == "Vandal"  # resolved by the shared game knowledge (#96)
    assert snapshot["hp"] == 100 and set(snapshot["source_confidence"]) <= {
        "hp", "armor", "weapon", "round_time_remaining_sec", "score_ally", "score_enemy"
    }
    event = next(
        e for e in first.events
        if e["type"] == "state_snapshot" and e["time_sec"] == snapshot["time_sec"]
    )
    field_confidence = event["attributes"]["field_confidence"]
    assert snapshot["source_confidence"]["hp"] == field_confidence["hp"]
    report = result.report()
    assert report["rounds_confirmed"] == 2 and report["formal_events"] > 0


def test_hp_and_armor_confidence_does_not_change_the_package_quality():
    bundle = two_rounds()
    item = promote(bundle).rounds[0]
    without = deepcopy(item.snapshots)
    for snapshot in without:
        snapshot["source_confidence"].pop("hp", None)
        snapshot["source_confidence"].pop("armor", None)
    lowered = deepcopy(item.snapshots)
    for snapshot in lowered:
        snapshot["source_confidence"]["hp"] = snapshot["source_confidence"]["armor"] = 0.01
    view = TimelineView(bundle)
    quality = observation_quality(view, item.window, item.snapshots)
    assert quality["hud_confidence"] > 0
    assert observation_quality(view, item.window, without) == quality
    assert observation_quality(view, item.window, lowered) == quality


def test_inferred_flicker_inside_buy_phase_is_not_a_round_start():
    t = Timeline(80)
    add_round(t, 1, 0, ally=0, enemy=0, won=True)
    t.phase(10, 11, "ACTIVE", None, status="INFERRED").phase(11, 12, "BUY", 1)
    t.transition("round_start", 9, 10, "BUY", "ACTIVE", [1])
    result = promote(t.bundle())
    # Two candidates more than 3 s apart -> competing evidence; or the flicker is
    # rejected outright. Either way nothing is promoted at 10 s.
    item = result.rounds[0]
    assert item.start is None or item.start.time_sec == 20
    assert item.rejected.get("round_start_phase_not_corroborated", 0) + item.abstentions.get(
        "round_start_competing_candidates", 0
    ) >= 1


def test_round_start_without_observed_buy_phase_abstains_and_stays_provisional():
    t = Timeline(80)
    add_round(t, 1, 0, ally=0, enemy=0, won=True)
    t.phase(0, 20, "UNKNOWN", None, status="UNKNOWN")
    del t.events["round_start-19-20"]
    for row in t.rows:
        row["event_candidates"] = [e for e in row["event_candidates"] if e in t.events]
    bundle = t.bundle()
    result = promote(bundle)
    assert result.rounds[0].start is None and not result.rounds[0].confirmed
    evaluation = evaluate_timeline(bundle, match_id="DEV-a", source_video=SOURCE_VIDEO,
                                   promoter=TimelinePromoter())
    assert evaluation.analyses[0].admission == "provisional_withheld"
    lifecycle = evaluation.packages[0]["round_lifecycle"]
    assert lifecycle["start"]["status"] == "provisional"


def test_observed_state_pair_is_used_only_when_no_transition_exists():
    t = Timeline(80)
    add_round(t, 1, 0, ally=0, enemy=0, won=True)
    del t.events["round_start-19-20"]
    for row in t.rows:
        row["event_candidates"] = [e for e in row["event_candidates"] if e in t.events]
    t.phase(19, 21, "UNKNOWN", None, status="UNKNOWN")
    result = promote(t.bundle())
    start = result.rounds[0].start
    assert start is not None and start.time_sec == 21
    assert start.basis == "shared_timeline_observed_state_pair_buy_to_active"
    # Too wide a gap between the observed phases -> abstain.
    t.phase(12, 21, "UNKNOWN", None, status="UNKNOWN")
    assert promote(t.bundle()).rounds[0].start is None


def countdown(t: Timeline, low: int, high: int, zero: int) -> None:
    """The Round clock reads ``m:ss`` down to 0:00 at second ``zero``."""
    for second in range(low, high):
        minute, rest = divmod(zero - second, 60)
        t.hud(second, second + 1, timer=f"{minute}:{rest:02d}")


def unread_banner_round() -> Timeline:
    """A Round whose purchase and result banners were never read (match point, overtime)."""
    t = Timeline(110)
    add_round(t, 1, 0, ally=0, enemy=0, won=True)
    t.phase(0, 20, "BUY", None, status="INFERRED")
    t.phase(60, 66, "UNKNOWN", None, status="UNKNOWN")
    for row in t.rows:
        row["hud_observations"].pop("timer", None)
    countdown(t, 0, 20, 19)
    countdown(t, 20, 60, 119)
    countdown(t, 60, 66, 66)
    return t


def test_round_clock_confirms_a_round_whose_banners_were_not_read():
    t = unread_banner_round()
    item = promote(t.bundle()).rounds[0]
    assert item.confirmed
    assert (item.start.time_sec, item.end.time_sec) == (20, 60)
    assert item.start.basis == "round_clock_counts_down_from_combat_start"
    assert item.end.basis == "post_round_clock_counts_down_from_round_end"
    assert item.start.evidence_refs and item.end.evidence_refs
    counts = verify_promotion(t.bundle(), promote(t.bundle()))["counts"]
    assert counts["round_start"] == {"from_clock": 1}


def test_the_purchase_clock_shows_a_buy_phase_whose_banner_was_not_read():
    t = unread_banner_round()
    event = next(e for e in promote(t.bundle()).rounds[0].events if e["type"] == "buy_phase")
    assert event["time_sec"] == 0 and event["attributes"]["observed_buy_seconds"] == 19
    assert event["attributes"]["promotion_rule"] == "purchase_clock_counts_down_to_round_start"
    # A clock that runs out at another second is not this Round's purchase phase.
    for row in t.rows[:20]:
        row["hud_observations"].pop("timer", None)
    countdown(t, 0, 14, 14)
    item = promote(t.bundle()).rounds[0]
    assert item.confirmed and not [e for e in item.events if e["type"] == "buy_phase"]


def test_round_clock_start_needs_agreeing_and_uncontradicted_readings():
    few = unread_banner_round()
    for row in few.rows[24:60]:
        row["hud_observations"].pop("timer", None)
    assert promote(few.bundle()).rounds[0].start is None
    # A second countdown from 1:40 inside the same Round: neither is chosen.
    two = unread_banner_round()
    countdown(two, 40, 50, 129)
    item = promote(two.bundle()).rounds[0]
    assert item.start is None
    assert item.rejected["round_start_clock_competing_readings"] == 1
    # The purchase banner is still read while the clock is said to run.
    buying = unread_banner_round()
    buying.phase(30, 31, "BUY", 1)
    item = promote(buying.bundle()).rounds[0]
    assert item.start is None and item.rejected["round_start_clock_phase_contradicted"] == 1


def test_purchase_countdown_alone_is_never_a_round_start_or_end():
    t = unread_banner_round()
    for row in t.rows:
        row["hud_observations"].pop("timer", None)
    countdown(t, 0, 20, 44)  # 0:44 ... 0:25
    assert promote(t.bundle()).rounds[0].start is None
    # The last seven seconds of the next purchase phase are not a post-Round clock.
    t = unread_banner_round()
    for row in t.rows[60:66]:
        row["hud_observations"].pop("timer", None)
    countdown(t, 70, 100, 99)
    item = promote(t.bundle()).rounds[0]
    assert item.start is not None and item.end is None


def test_clock_replaces_a_boundary_read_seconds_late():
    t = Timeline(80)
    add_round(t, 1, 0, ally=0, enemy=0, won=True)
    t.phase(20, 24, "UNKNOWN", None, status="UNKNOWN")
    t.phase(60, 63, "ACTIVE", 1, status="INFERRED")
    t.events.clear()
    for row in t.rows:
        row["event_candidates"] = []
        row["hud_observations"].pop("timer", None)
    t.transition("round_start", 19, 24, "BUY", "ACTIVE", [1])
    t.transition("round_end", 59, 63, "ACTIVE", "ENDED", [1])
    late = promote(t.bundle()).rounds[0]
    assert (late.start.time_sec, late.end.time_sec) == (24, 63)
    countdown(t, 20, 60, 119)
    countdown(t, 60, 66, 66)
    item = promote(t.bundle()).rounds[0]
    assert (item.start.time_sec, item.end.time_sec) == (20, 60)


def test_end_candidate_followed_by_a_purchase_phase_is_confirmed():
    t = Timeline(140)
    add_round(t, 1, 0, ally=0, enemy=0, won=False)
    add_round(t, 2, 66, ally=0, enemy=1, won=True)
    t.phase(60, 66, "UNKNOWN", None, status="UNKNOWN")
    item = promote(t.bundle()).rounds[0]
    assert item.confirmed and item.end.time_sec == 60
    # The next resolved phase is ACTIVE again: the score reading was wrong.
    t.phase(64, 65, "ACTIVE", None, status="INFERRED")
    item = promote(t.bundle()).rounds[0]
    assert item.end is None and item.rejected["round_end_phase_not_corroborated"] == 1


def returned(t: Timeline, low: int, high: int) -> None:
    """The recorder's own HUD is measured, but not when they came back after a death."""
    t.player(low, high, "ALIVE", "SELF")
    for row in t.rows[low:high]:
        row["life_state"].update(status="INFERRED", uncertainty=["return_time_unverified"])


def test_a_confirmed_round_start_settles_the_return_after_an_earlier_death():
    t = Timeline(110)
    add_round(t, 1, 0, ally=0, enemy=0, won=True)
    t.hud(20, 60, hp="100")
    returned(t, 5, 40)
    t.player(40, 60, "DEAD", "SPECTATOR")
    t.transition("spectator", 39, 40, "SELF", "SPECTATOR", [1])
    result = promote(t.bundle())
    item = result.rounds[0]
    assert item.returned_alive == tuple(range(5, 40))
    assert [e["time_sec"] for e in item.events if e["type"] == "player_death"] == [40]
    assert any(20 <= s["time_sec"] < 40 for s in item.snapshots)
    assert result.report()["returned_alive_seconds"] == 35
    assert result.view(t.bundle()).row(30).life_status == "OBSERVED"
    assert TimelineView(t.bundle()).row(30).life_status == "INFERRED"
    # An inferred DEAD or unread second between own views does not end the life.
    t.player(25, 26, "DEAD", "SELF", status="INFERRED")
    t.rows[30]["life_state"] = _state("UNKNOWN", "UNKNOWN")
    assert promote(t.bundle()).rounds[0].returned_alive == (*range(5, 25), *range(26, 40))
    # After the last own view with health nothing is filled in.
    t.rows[39]["life_state"] = _state("UNKNOWN", "UNKNOWN")
    assert promote(t.bundle()).rounds[0].returned_alive == (*range(5, 25), *range(26, 39))


def test_a_return_after_a_death_in_the_same_round_stays_unverified():
    t = Timeline(110)
    add_round(t, 1, 0, ally=0, enemy=0, won=True)
    t.player(0, 3, "DEAD", "SPECTATOR")
    returned(t, 3, 30)
    t.player(30, 40, "DEAD", "SPECTATOR")
    returned(t, 40, 60)
    assert promote(t.bundle()).rounds[0].returned_alive == tuple(range(3, 30))
    # Without a confirmed start nothing says when the recorder came back.
    t.phase(0, 20, "UNKNOWN", None, status="UNKNOWN")
    t.events.clear()
    for row in t.rows:
        row["event_candidates"] = []
        row["hud_observations"].pop("timer", None)
    item = promote(t.bundle()).rounds[0]
    assert item.start is None and item.returned_alive == ()


def test_brief_spectator_view_returning_to_self_is_not_a_death():
    t = Timeline(80)
    add_round(t, 1, 0, ally=0, enemy=0, won=True)
    t.player(40, 41, "UNKNOWN", "SPECTATOR").player(41, 60, "ALIVE", "SELF")
    t.transition("spectator", 39, 40, "SELF", "SPECTATOR", [1])
    item = promote(t.bundle()).rounds[0]
    assert not [e for e in item.events if e["type"] == "player_death"]
    assert item.rejected["player_death_life_not_corroborated"] == 1


def test_snapshot_score_must_match_the_round_number_and_unknown_weapons_are_rejected():
    t = Timeline(80)
    add_round(t, 1, 0, ally=0, enemy=0, won=True)
    t.hud(30, 35, ally_score="3", enemy_score="1", weapon="存在しない武器")
    item = promote(t.bundle()).rounds[0]
    assert item.rejected["snapshot_score_inconsistent_with_round"] >= 1
    assert item.rejected["snapshot_weapon_unmapped"] >= 1
    assert all(s["score_ally"] in {None, 0} for s in item.snapshots)


def test_round_search_never_reaches_into_an_earlier_unconfirmed_round():
    t = Timeline(140)
    add_round(t, 1, 0, ally=0, enemy=0, won=False)
    add_round(t, 2, 66, ally=0, enemy=1, won=True)
    # R1 loses its end; R2's start search must still begin after R1's segment.
    del t.events["round_end-59-60"]
    t.phase(60, 66, "UNKNOWN", None, status="UNKNOWN")
    for row in t.rows:
        row["event_candidates"] = [e for e in row["event_candidates"] if e in t.events]
    t.transition("round_start", 19, 20, "BUY", "ACTIVE", [1, 2])
    result = promote(t.bundle())
    assert result.rounds[1].start is not None and result.rounds[1].start.time_sec == 86


def test_policy_rejects_invalid_confidence(tmp_path: Path):
    raw = json.loads(Path("config/timeline_promotion_v1.json").read_text(encoding="utf-8"))
    raw["player_death"]["confidence"] = 1.5
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(PromotionError):
        PromotionPolicy.load(path)


# -------------------------------------------------------------- evaluation path


def test_confirmed_rounds_reach_scoring_storage_and_agree_with_the_stored_view(
    tmp_path: Path,
):
    bundle = two_rounds()
    before = deepcopy(bundle)
    evaluation = evaluate_timeline(bundle, match_id="DEV-promoted", source_video=SOURCE_VIDEO,
                                   promoter=TimelinePromoter())
    assert bundle == before
    assert {a.admission for a in evaluation.analyses} == {"confirmed"}
    for package in evaluation.packages:
        SchemaValidator().validate_round_package(package)
        assert package["round_lifecycle"]["start"]["status"] == "confirmed"
        assert package["round_lifecycle"]["start"]["formal_event_id"].startswith("tl-round_start")
        assert package["observation_quality"]["timeline_completeness"] == 1.0
    facts = evaluation.analyses[0].round_package["deterministic_facts"]
    assert {"buy_phase_observed", "player_died"} <= {f["key"] for f in facts}
    evaluations = [e for a in evaluation.analyses for e in a.output["evaluations"]]
    # Rules triggered by the formal events with facts that are not observable yet are
    # explicit UNSCORED with their missing facts, not "no evaluation".
    assert evaluations and {e["label"] for e in evaluations} == {"unscored"}
    assert all(e["missing_information"] for e in evaluations)
    repository = SQLiteRepository(tmp_path / "app.db")
    stored = persist_evaluation(repository, evaluation, source_video_path=tmp_path / "v.mp4",
                                source=bundle["source"])
    assert check_consistency(evaluation, stored) == []
    assert aggregate_saved_match(repository, "DEV-promoted")["rules"] == (
        evaluation.aggregation["rules"]
    )


def test_confidence_floor_is_shared_and_idempotent():
    item = {"label": "good", "confidence": 0.5, "clip_id": "c", "display_clip": {},
            "improvement": None, "missing_information": [], "unscored_reason_code": None}
    once = enforce_confidence_floor(item)
    assert once["label"] == "unscored" and once["unscored_reason_code"] == "low_confidence"
    assert enforce_confidence_floor(once) == once
    assert item["label"] == "good"


def test_cli_writes_the_promotion_report_and_independent_checks(tmp_path: Path):
    path = tmp_path / "timeline.json"
    path.write_text(json.dumps(two_rounds()), encoding="utf-8")
    out = tmp_path / "out"
    assert main(["evaluate", "--timeline", str(path), "--output", str(out),
                 "--match-id", "DEV-cli", "--database", str(tmp_path / "a.db")]) == 0
    report = json.loads((out / "match_evaluation_PRIVATE.json").read_text(encoding="utf-8"))
    assert report["formal_input_counts"]["rounds_confirmed"] == 2
    assert report["formal_input_counts"]["formal_events"] > 0
    tiers = report["result_tiers"]
    promoted = tiers["promoted_from_shared_timeline"]
    assert promoted["events"] == promoted["events_labelled"] == (
        report["formal_input_counts"]["formal_events"]
    )
    assert tiers["independently_qualified"] == {"events": 0, "facts": 0}
    checks = report["independent_signal_checks"]["counts"]
    assert checks["round_start"] == {"correct": 2}
    assert checks["round_result"] == {"correct": 1, "undetermined": 1}
    assert checks["player_death"] == {"correct": 1}
    out2 = tmp_path / "out2"
    assert main(["evaluate", "--timeline", str(path), "--output", str(out2),
                 "--match-id", "DEV-cli2", "--no-promotion"]) == 0
    report = json.loads((out2 / "match_evaluation_PRIVATE.json").read_text(encoding="utf-8"))
    assert report["formal_promotion"] is None
    assert report["formal_input_counts"]["formal_events"] == 0


def test_independent_check_flags_a_promoted_start_inside_the_buy_phase():
    bundle = two_rounds()
    result = promote(bundle)
    for row in bundle["seconds"][20:25]:
        row["hud_observations"]["timer"]["candidates"][0]["value"] = "0:12"
    counts = verify_promotion(bundle, result)["counts"]
    assert counts["round_start"]["false"] == 1


# ---------------------------------------------------------------- replay input


def _sample(tick: int) -> dict[str, Any]:
    return {"source_id": "s", "source_sha256": "b" * 64, "acquisition_id": "a",
            "native_epoch": "a", "native_pts_tick": tick, "native_time_base": "1/10",
            "sample_sha256": f"{tick:064d}"}


def test_replay_projection_bins_engine_states_without_hud_values():
    states = []
    for second in range(30):
        phase = "BUY" if second < 10 else "ACTIVE" if second < 25 else "ENDED"
        estimate = {"value": phase, "hypotheses": [phase],
                    "reason": "current_observation", "evidence_ids": [f"e{second}"],
                    "origin": "observation_projection", "uncertainty": "x"}
        states.append({
            "sample": _sample(second * 10),
            "round": estimate,
            "round_number": {"value": 1, "candidates": [1], "status": "CANDIDATE",
                             "phase": phase, "evidence_ids": [], "unknown_possible": False},
            "life": {**estimate, "value": "ALIVE", "hypotheses": ["ALIVE"]},
            "camera": {**estimate, "value": "SELF", "hypotheses": ["SELF"]},
            "observation_ids": [f"o{second}"],
        })
    replay = {"formal_outputs": 0, "native_states": states, "events": [
        {"kind": "round_start", "lower_sample": _sample(90), "lower_timestamp": 9.0,
         "upper_timestamp": 10.0, "endpoint_states": [{"round": "BUY"}, {"round": "ACTIVE"}],
         "round_membership": {"candidates": [1], "status": "CANDIDATE"}},
    ]}
    bundle = timeline_view_from_replay(replay)
    assert bundle["projection"] == "replay_events_and_states_without_hud_values"
    assert len(bundle["seconds"]) == 30
    assert bundle["seconds"][12]["round_state"]["value"] == "ACTIVE"
    event = next(iter(bundle["events"].values()))
    assert event["native_transition"] == {"before": "BUY", "after": "ACTIVE"}
    with pytest.raises(PromotionError):
        timeline_view_from_replay({**replay, "formal_outputs": 1})


# ----------------------------------------------------------------- buy phase


def _buy_event(bundle: dict[str, Any], round_no: int) -> tuple[Any, dict[str, Any]]:
    item = next(r for r in promote(bundle).rounds if r.round_no == round_no)
    return item, next(e for e in item.events if e["type"] == "buy_phase")


def test_buy_seconds_with_an_ambiguous_number_belong_to_the_round_that_follows():
    bundle = two_rounds()
    for second in range(66, 80):  # R2 buys at 66-86; its number is read from 80 on only
        bundle["seconds"][second]["round_number"] = {
            "value": None, "status": "AMBIGUOUS", "candidates": [1, 2]}
    item, _ = _buy_event(bundle, 2)
    assert item.window[0] == 66
    # A number that is neither this Round nor the last one still stops the search.
    bundle["seconds"][75]["round_number"]["candidates"] = [2, 5]
    item, _ = _buy_event(bundle, 2)
    assert item.window[0] == 76


def test_buy_phase_carries_the_displayed_credits_and_the_purchases():
    bundle = two_rounds()
    shown = {60: 5400, 66: 5700, 67: 5700, 72: 4200, 80: 4700}
    for second, credits in shown.items():
        bundle["seconds"][second]["hud_observations"]["credits"] = {
            "status": "CANDIDATES", "candidates": [
                {"value": credits, "confidence": 0.95, "evidence_ref": "credits-ref"}]}
    _, event = _buy_event(bundle, 2)
    attributes = event["attributes"]
    assert attributes["displayed_credits"] == [
        {"time_sec": 66.0, "credits": 5700}, {"time_sec": 72.0, "credits": 4200},
        {"time_sec": 80.0, "credits": 4700},
    ]
    assert attributes["displayed_credits_scope"] == "viewed_hud_unattributed"
    # 5400 at 60 s is the last Round's value; rising credits (a payout, a sale) are no
    # purchase.
    assert attributes["purchase_intervals"] == [
        {"from_sec": 67.0, "to_sec": 72.0, "credits_before": 5700, "credits_after": 4200}]
    assert attributes["last_buy_sec"] == 85.0


def test_a_second_read_active_inside_the_start_bracket_does_not_hide_the_buy_phase():
    t = Timeline(140)
    add_round(t, 1, 0, ally=0, enemy=0, won=False, death_at=45)
    add_round(t, 2, 66, ally=0, enemy=1, won=True)
    for row in t.rows[66:86]:  # no number is read before the Round starts
        row["round_number"] = {"value": None, "status": "UNKNOWN", "candidates": []}
    t.phase(85, 86, "ACTIVE", None)
    t.rows[85]["round_number"] = {"value": None, "status": "AMBIGUOUS", "candidates": [1, 2]}
    for event in t.events.values():
        if event["kind"] == "round_start" and event["upper_timestamp"] == 86:
            event["lower_timestamp"] = 84.0
    item, event = _buy_event(t.bundle(), 2)
    assert item.start.time_sec == 86 and item.start.bracket[0] == 84
    assert item.window[0] == 66 and event["attributes"]["last_buy_sec"] == 84.0
