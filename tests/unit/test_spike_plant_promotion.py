"""Spike plant time and site on confirmed Rounds (draft, opt-in)."""

from __future__ import annotations

import csv
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests.unit.test_timeline_formal_promotion import SOURCE_VIDEO, promote, two_rounds
from valorant_ai_coach.application.timeline_evaluation import evaluate_timeline
from valorant_ai_coach.facts.spike_plant_promotion import (
    CONFLICT_REASON,
    UNKNOWN,
    PlantRow,
    SpikePlantPolicy,
    SpikePlantPromoter,
    decide_site,
    load_plant_rows,
    round_context_source,
)
from valorant_ai_coach.facts.timeline_promotion import (
    FORMAL_QUALIFICATION,
    PromotionError,
    TimelinePromoter,
)
from valorant_ai_coach.rules.development_readiness import Observation
from valorant_ai_coach.rules.second_series import SecondRecord
from valorant_ai_coach.schema_validation import SchemaValidator

SHA = "a" * 64  # the synthetic timeline's source


def row(**values: Any) -> PlantRow:
    base: dict[str, str] = {
        "source_id": "synthetic", "round_index": "1", "side": "attack",
        "plant_after_sec": "40", "plant_by_sec": "41", "plant_site": "B",
        "plant_site_reason": "gold_icon", "audio_spike": "True", "audio_first_beep_sec": "41.5",
        "audio_site": "B", "audio_site_reason": "beep_loudness", "audio_site_margin": "3.0",
        "plant_check": "both", "qualification": "development_only",
    }
    base.update({k: str(v) for k, v in values.items()})
    return PlantRow.from_csv(base)


def policy(**enabled: bool) -> SpikePlantPolicy:
    return SpikePlantPolicy.load().with_sources(**enabled)


# ------------------------------------------------------------------ site priority


def test_default_policy_uses_the_beeps_but_not_the_recorder_position():
    loaded = SpikePlantPolicy.load()
    assert dict(loaded.site_sources) == {
        "gold_icon": True, "defender_marker": True,
        "audio_beeps": True, "recorder_on_site": False}


def test_minimap_and_beeps_disagreeing_give_unknown_by_default():
    decision = decide_site(row(audio_site="A"), policy())
    assert (decision.site, decision.source, decision.audio_disagrees) == (
        UNKNOWN, "minimap_audio_conflict", True)


def test_minimap_icon_wins_over_the_beeps_when_configured(tmp_path: Path):
    raw = json.loads(Path("config/timeline_promotion_v1.json").read_text(encoding="utf-8"))
    raw["spike_plant"]["minimap_audio_conflict"] = "minimap"
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    decision = decide_site(row(audio_site="A"), SpikePlantPolicy.load(path))
    assert (decision.site, decision.source, decision.audio_disagrees) == ("B", "gold_icon", True)
    marker = decide_site(
        row(plant_site_reason="defender_marker", plant_site="A", audio_site="A"), policy())
    assert (marker.site, marker.source) == ("A", "defender_marker")


def test_audio_site_is_withheld_while_switched_off_and_used_once_switched_on():
    unheld = row(plant_site="UNKNOWN", plant_site_reason="icon_not_held", audio_site="C")
    off = decide_site(unheld, policy(audio_beeps=False))
    assert (off.site, off.source, off.withheld) == (UNKNOWN, "audio_beeps_disabled", "audio_beeps")
    on = decide_site(unheld, policy(audio_beeps=True))
    assert (on.site, on.source, on.withheld) == ("C", "audio_beeps", None)


def test_beeps_and_recorder_position_naming_different_sites_give_unknown():
    conflict = row(plant_site="A", plant_site_reason="recorder_on_site", audio_site="B")
    decision = decide_site(conflict, policy(audio_beeps=True, recorder_on_site=True))
    assert (decision.site, decision.source) == (UNKNOWN, CONFLICT_REASON)
    agree = decide_site(replace(conflict, audio_site="A"),
                        policy(audio_beeps=True, recorder_on_site=True))
    assert (agree.site, agree.source) == ("A", "audio_beeps")
    alone = decide_site(replace(conflict, audio_site=UNKNOWN), policy(recorder_on_site=True))
    assert (alone.site, alone.source) == ("A", "recorder_on_site")


def test_audio_margin_gate_drops_a_weak_audio_site(tmp_path: Path):
    raw = json.loads(Path("config/timeline_promotion_v1.json").read_text(encoding="utf-8"))
    raw["spike_plant"]["min_audio_margin"] = 2.0
    raw["spike_plant"]["site_sources"]["audio_beeps"] = True
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    weak = row(plant_site="UNKNOWN", plant_site_reason="icon_not_held", audio_site_margin="1.0")
    assert decide_site(weak, SpikePlantPolicy.load(path)).site == UNKNOWN


# ---------------------------------------------------------------------- promotion


def test_plant_becomes_a_formal_event_on_the_confirmed_round():
    result = promote(two_rounds())
    report = SpikePlantPromoter().augment(result, [row()], timeline_sha256=SHA, rows_sha256=SHA)
    first = result.rounds[0]
    plant = next(e for e in first.events if e["type"] == "spike_planted")
    assert plant["event_id"] == "tl-spike_planted-R1-41"
    assert plant["time_sec"] == 41.0 and plant["actor"] == "unknown"
    assert plant["attributes"]["site"] == "B"
    assert plant["attributes"]["qualification"] == FORMAL_QUALIFICATION
    assert plant["attributes"]["plant_bracket_sec"] == [40.0, 41.0]
    assert first.round_meta["plant_site"] == "B"
    assert first.round_meta["plant_site_source"] == "gold_icon"
    times = [e["time_sec"] for e in first.events]
    assert times == sorted(times)
    assert report.to_dict()["counts"]["spike_planted_events"] == 1


def test_plant_without_a_site_is_still_promoted_without_the_site_attribute():
    result = promote(two_rounds())
    unheld = row(plant_site="UNKNOWN", plant_site_reason="icon_not_held", audio_site="C")
    report = SpikePlantPromoter(policy(audio_beeps=False)).augment(
        result, [unheld], timeline_sha256=SHA, rows_sha256=SHA)
    plant = next(e for e in result.rounds[0].events if e["type"] == "spike_planted")
    assert "site" not in plant["attributes"]
    assert "plant_site" not in result.rounds[0].round_meta
    assert report.to_dict()["withheld_site_sources"] == {"audio_beeps": 1}


@pytest.mark.parametrize(("values", "reason"), [
    ({"audio_spike": "False", "plant_check": "top_bar_only"}, "no_beeps_heard"),
    ({"plant_after_sec": "36"}, "plant_bracket_too_wide"),
    ({"plant_after_sec": "UNKNOWN"}, "no_plant_bracket"),
    ({"plant_after_sec": "18", "plant_by_sec": "19"}, "plant_before_round_start"),
])
def test_plants_failing_a_gate_are_counted_not_promoted(values: dict[str, str], reason: str):
    result = promote(two_rounds())
    report = SpikePlantPromoter().augment(
        result, [row(**values)], timeline_sha256=SHA, rows_sha256=SHA)
    assert not any(e["type"] in {"spike_planted", "objective_state"}
                   for e in result.rounds[0].events)
    assert report.to_dict()["abstentions"] == {reason: 1}


def test_audio_only_plants_and_several_plants_in_one_round_are_not_promoted():
    result = promote(two_rounds())
    audio_only = row(round_index="2", plant_after_sec="UNKNOWN", plant_by_sec="UNKNOWN",
                     plant_check="audio_only", audio_first_beep_sec="100")
    twice = [row(), row(round_index="9", plant_after_sec="49", plant_by_sec="50")]
    report = SpikePlantPromoter().augment(
        result, [audio_only, *twice], timeline_sha256=SHA, rows_sha256=SHA)
    assert report.to_dict()["abstentions"] == {
        "audio_only_plant": 1, "several_plants_in_window": 1}
    assert not any(e["type"] == "spike_planted" for r in result.rounds for e in r.events)


def test_rows_from_another_source_video_are_refused():
    with pytest.raises(PromotionError):
        SpikePlantPromoter().augment(
            promote(two_rounds()), [row()], timeline_sha256=SHA, rows_sha256="b" * 64)


# ----------------------------------------------------------------------- inputs


def test_inputs_are_read_per_recording_and_must_be_development(tmp_path: Path):
    table = tmp_path / "rounds.csv"
    fields = ["source_id", "round_index", "plant_by_sec", "qualification"]
    with table.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerow({"source_id": "synthetic", "round_index": "1", "plant_by_sec": "41",
                         "qualification": "development_only_held_out"})
        writer.writerow({"source_id": "other", "round_index": "1", "plant_by_sec": "9",
                         "qualification": "formal"})
    assert [r.plant_by_sec for r in load_plant_rows(table, "synthetic")] == [41.0]
    with pytest.raises(PromotionError):
        load_plant_rows(table, "other")
    summary = tmp_path / "round_context_summary_PRIVATE.json"
    summary.write_text(json.dumps({"source_id": "synthetic", "source_sha256": SHA,
                                   "timeline_source_sha256": SHA, "formal_outputs": 0}),
                       encoding="utf-8")
    assert round_context_source(summary) == ("synthetic", SHA)


# ------------------------------------------------------------------- evaluation


def test_promoted_plant_reaches_the_round_package_and_the_fact_builder():
    evaluation = evaluate_timeline(
        two_rounds(), match_id="DEV-plant", source_video=SOURCE_VIDEO,
        promoter=TimelinePromoter(), spike_plants=([row()], SHA))
    package = evaluation.packages[0]
    SchemaValidator().validate_round_package(package)
    assert any(e["type"] == "spike_planted" and e["attributes"]["site"] == "B"
               for e in package["events"])
    facts = evaluation.analyses[0].round_package["deterministic_facts"]
    assert any(f["key"] == "spike_planted" and f["value"] is True for f in facts)
    assert evaluation.spike_plant is not None
    assert evaluation.spike_plant["counts"]["spike_planted_events"] == 1


def test_without_the_option_no_plant_is_promoted():
    evaluation = evaluate_timeline(two_rounds(), match_id="DEV-none", source_video=SOURCE_VIDEO,
                                   promoter=TimelinePromoter())
    assert evaluation.spike_plant is None
    assert not any(e["type"] == "spike_planted" for p in evaluation.packages for e in p["events"])


@pytest.mark.parametrize(("clock_confidence", "has_clock"), [(0.9, True), (0.89, False)])
def test_objective_state_uses_only_the_confident_same_second_clock(clock_confidence, has_clock):
    result = promote(two_rounds())
    first = result.rounds[0]
    first.snapshots.append({"time_sec": 41.0, "round_time_remaining_sec": 79,
                            "source_confidence": {"round_time_remaining_sec": clock_confidence}})
    SpikePlantPromoter().augment(result, [row()], timeline_sha256=SHA, rows_sha256=SHA)
    objectives = [e for e in first.events if e["type"] == "objective_state"]
    assert len(objectives) == 1
    event = objectives[0]
    assert event["time_sec"] == 41
    assert event["attributes"]["qualification"] == FORMAL_QUALIFICATION
    assert event["attributes"]["evidence_provenance"]["evidence_refs"]
    assert ("round_time_remaining_sec" in event["attributes"]) is has_clock


def test_plant_makes_all_three_objective_rules_available_without_a_clock():
    evaluation = evaluate_timeline(
        two_rounds(), match_id="DEV-objective", source_video=SOURCE_VIDEO,
        promoter=TimelinePromoter(), spike_plants=([row()], SHA))
    from valorant_ai_coach.application.timeline_evaluation import default_round_analyzer

    candidates = default_round_analyzer().selector.select(evaluation.analyses[0].round_package)
    ready = {c.rule_id for c in candidates if not c.missing_fact_keys}
    assert {"POS-04", "OBJ-03", "DEC-05"} <= ready
    objectives = [e for e in evaluation.packages[0]["events"] if e["type"] == "objective_state"]
    assert len(objectives) == 1
    assert "round_time_remaining_sec" not in objectives[0]["attributes"]


def test_optional_spike_audio_cue_makes_info02_evaluable_with_audio_evidence():
    evaluation = evaluate_timeline(
        two_rounds(), match_id="DEV-audio", source_video=SOURCE_VIDEO,
        promoter=TimelinePromoter(), spike_plants=([row()], SHA), spike_audio_cues=True)
    cues = [e for e in evaluation.packages[0]["events"] if e["type"] == "audio_cue"]
    assert len(cues) == 1
    assert cues[0]["time_sec"] == 41.5
    assert cues[0]["attributes"]["cue_type"] == "spike_beep"
    assert cues[0]["attributes"]["qualification"] == FORMAL_QUALIFICATION
    assert cues[0]["attributes"]["evidence_provenance"]["evidence_refs"]
    candidate = next(c for c in evaluation.analyses[0].candidates if c.rule_id == "INFO-02")
    assert not candidate.missing_fact_keys


@pytest.mark.parametrize("second", ["UNKNOWN", "10", "60"])
def test_audio_cue_requires_a_heard_time_in_the_active_round(second):
    evaluation = evaluate_timeline(
        two_rounds(), match_id="DEV-audio", source_video=SOURCE_VIDEO,
        promoter=TimelinePromoter(), spike_plants=([row(audio_first_beep_sec=second)], SHA),
        spike_audio_cues=True)
    assert not any(e["type"] == "audio_cue" for p in evaluation.packages for e in p["events"])


def test_audio_cue_is_opt_in_and_withheld_during_spectating():
    bundle = two_rounds()
    for r in bundle["seconds"][40:44]:
        r["camera_state"]["value"] = "SPECTATOR"
    evaluation = evaluate_timeline(
        bundle, match_id="DEV-audio", source_video=SOURCE_VIDEO,
        promoter=TimelinePromoter(), spike_plants=([row()], SHA), spike_audio_cues=True)
    assert not any(e["type"] == "audio_cue" for p in evaluation.packages for e in p["events"])
    off = evaluate_timeline(
        two_rounds(), match_id="DEV-off", source_video=SOURCE_VIDEO,
        promoter=TimelinePromoter(), spike_plants=([row()], SHA))
    assert not any(e["type"] == "audio_cue" for p in off.packages for e in p["events"])
    with pytest.raises(ValueError):
        evaluate_timeline(two_rounds(), match_id="DEV-invalid", source_video=SOURCE_VIDEO,
                          promoter=TimelinePromoter(), spike_audio_cues=True)


# ------------------------------------------------------------ top bar alone


def icon(*seconds: int, last: int = 140) -> list[Observation]:
    """One reading a second; the red spike icon stands at ``seconds``."""
    return [
        Observation(second + 0.5, True, "ソーヴァ", 0.9, (1, 1, 1, 0), 5, 5,
                    spike_planted=second in seconds)
        for second in range(last)
    ]


def from_screen(readings: list[Observation], clock: range = range(0)):
    """Round 1 of ``two_rounds`` fights during [20, 60); ``clock`` seconds show its timer."""
    bundle = two_rounds()
    for second in clock:
        minute, rest = divmod(119 - second, 60)
        bundle["seconds"][second]["hud_observations"]["timer"] = {
            "status": "CANDIDATE", "candidates": [
                {"value": f"{minute}:{rest:02d}", "confidence": 0.97, "evidence_ref": "t"}]}
    result = promote(bundle)
    report = SpikePlantPromoter().augment_from_screen(
        result.view(bundle), result, readings, source_sha256=SHA,
        frame_refs={o.sec: f"frame-{o.sec}" for o in readings})
    return result.rounds, report


def planted(rounds: Any) -> list[tuple[int, float]]:
    return [(r.round_no, e["time_sec"]) for r in rounds for e in r.events
            if e["type"] == "spike_planted"]


def test_the_icon_that_replaces_the_round_clock_is_a_plant_without_a_site():
    rounds, report = from_screen(icon(*range(41, 60)), clock=range(20, 41))
    assert planted(rounds) == [(1, 41)]
    event = next(e for e in rounds[0].events if e["type"] == "spike_planted")
    assert "site" not in event["attributes"]
    assert event["attributes"]["qualification"] == FORMAL_QUALIFICATION
    assert "frame-41.5" in event["attributes"]["evidence_provenance"]["evidence_refs"]
    assert report.counts["screen_icon_runs"] == 1


def test_a_red_screen_over_a_running_clock_or_for_a_moment_is_not_a_plant():
    rounds, report = from_screen(icon(*range(41, 52)), clock=range(20, 60))
    assert planted(rounds) == [] and report.abstentions["round_clock_still_read"] == 1
    rounds, _ = from_screen(icon(41, 42, 43))
    assert planted(rounds) == []


def test_a_flash_over_the_icon_does_not_move_the_plant():
    seconds = [41, 42, *range(46, 60)]
    assert planted(from_screen(icon(*seconds))[0]) == [(1, 41)]
    # The clock is back in between: the first two readings were something else.
    assert planted(from_screen(icon(*seconds), clock=range(43, 46))[0]) == [(1, 46)]


def test_the_icon_outside_the_confirmed_combat_is_not_a_plant():
    assert planted(from_screen(icon(*range(5, 15), *range(60, 66)))[0]) == []


def test_the_app_path_uses_the_screen_and_the_audio_table_comes_first():
    records = [SecondRecord(o, None, None, 0) for o in icon(*range(43, 60))]

    def times(**options: Any) -> list[float]:
        evaluation = evaluate_timeline(
            two_rounds(), match_id="DEV-screen", source_video=SOURCE_VIDEO,
            promoter=TimelinePromoter(), second_features=(records, SHA), **options)
        return [e["time_sec"] for e in evaluation.packages[0]["events"]
                if e["type"] == "spike_planted"]

    assert times() == [43]
    assert times(spike_plants=([row()], SHA)) == [41]
