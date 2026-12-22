from fractions import Fraction

import pytest

from tests.unit.test_shared_game_timeline import obs
from valorant_ai_coach.temporal import evidence_continuity as ec
from valorant_ai_coach.temporal.evidence import digest, freeze_native_sample
from valorant_ai_coach.temporal.game import DevelopmentGameTimeline, observation


def run(rows, enabled=True, **kwargs):
    engine = DevelopmentGameTimeline(evidence_continuity=enabled, **kwargs)
    for row in rows:
        engine.add(row)
    return engine.rebuild()


def at(second, signals=(), score=None, timer=None):
    context = {}
    if score is not None:
        context["score"] = list(score)
    if timer is not None:
        context["timer_seconds"] = timer
    return obs(second * 10, signals, context=context)


def values(result, domain):
    return [f[domain]["value"] for f in result["frames"]]


def test_same_score_bracket_keeps_the_measured_phase_and_retains_the_rule_estimate():
    rows = [at(0, ["active"], (3, 4))] + [at(s, score=(3, 4)) for s in range(1, 8)]
    rows += [at(8, ["active"], (3, 4))]
    before = run(rows, False)
    assert values(before, "round")[4] == "UNKNOWN"
    after = run(rows)
    assert values(after, "round") == ["ACTIVE"] * 9
    revised = after["frames"][4]["round"]
    assert revised["reason"] == "same_score_phase_bracket"
    assert revised["rule_estimate"]["value"] == "UNKNOWN"
    assert revised["origin"] == "evidence_continuity_projection"
    assert after["evidence_continuity_projection_history"]
    assert after["configuration"]["evidence_continuity"] == "development_evidence_continuity_v1"
    assert after["qualified_facts"] == after["qualified_events"] == []


def test_score_update_lag_keeps_the_last_seconds_before_it_undecided():
    rows = [at(0, ["active"], (3, 4))] + [at(s, score=(3, 4)) for s in range(1, 10)]
    rows += [at(s, score=(4, 4)) for s in (10, 11, 12)] + [at(13, ["result"], (4, 4))]
    result = run(rows)
    rounds = values(result, "round")
    # The decision may be displayed up to DECISION_DISPLAY_LEAD before the score.
    assert rounds[:6] == ["ACTIVE"] * 6
    assert rounds[6:10] == ["UNKNOWN"] * 4
    assert rounds[10:13] == ["ENDED"] * 3
    ends = [t for t in result["transitions"] if t["kind"] == "round_end"]
    # The existing score-update edge keeps its rule lower sample and is widened.
    assert len(ends) == 1
    assert ends[0]["rule_lower_sample"]["native_pts_tick"] == 90
    assert ends[0]["lower_sample"]["native_pts_tick"] == 50
    assert ends[0]["lower_sample_basis"] == "score_display_lead"
    assert values(run(rows, False), "round")[6] == "UNKNOWN"
    # Without an existing edge, the added candidate uses the same bounds.
    rows[-1] = at(13, ["buy"], (4, 4))
    added = [t for t in run(rows)["transitions"] if t.get("basis") == (
        "measured_active_phase_and_one_point_score_increment")]
    assert len(added) == 1
    assert added[0]["lower_sample"]["native_pts_tick"] == 50
    assert added[0]["upper_sample"]["native_pts_tick"] == 100
    assert added[0]["qualified"] is False
    # A measured ACTIVE cue closer to the update moves the lower bound up to it.
    rows[8] = at(8, ["active"], (3, 4))
    closer = [t for t in run(rows)["transitions"] if t.get("basis")]
    assert closer[0]["lower_sample"]["native_pts_tick"] == 80


def test_unread_or_misread_scores_never_bridge_a_bracket():
    # Seconds 1-2 are the engine's existing two-second carry; the rest is the bracket.
    misread = [at(0, ["active"], (3, 4))] + [at(s, score=(3, 4)) for s in range(1, 8)]
    misread[5] = at(5, score=(3, 5))
    misread.append(at(8, ["active"], (3, 4)))
    result = run(misread)
    # Nothing at or after the inconsistent reading is revised, no end is invented.
    assert values(result, "round")[3:6] == ["UNKNOWN"] * 3
    assert not [t for t in result["transitions"] if t.get("basis")]
    # An unread bracket longer than any Round change could fit in is not bridged.
    unread = [at(0, ["active"])] + [at(s) for s in range(1, 40)] + [at(40, ["active"])]
    assert values(run(unread), "round")[3:6] == ["UNKNOWN"] * 3


def test_decode_break_ends_a_continuity_segment():
    rows = [at(0, ["active"], (3, 4))] + [at(s, score=(3, 4)) for s in range(1, 10)]
    rows[5] = obs(50, context={"score": [3, 4]}, continuity={"decode_ok": False})
    rows.append(at(10, ["active"], (3, 4)))
    assert values(run(rows), "round")[3:5] == ["UNKNOWN", "UNKNOWN"]


def test_spectator_panel_during_a_round_is_not_alive_and_purchase_phase_is_alive():
    rows = [at(0, ["active", "owner_hud"], (1, 1)), at(1, ["active", "spectator"], (1, 1)),
            at(2, ["active"], (1, 1)), at(3, ["active", "spectator"], (1, 1))]
    result = run(rows)
    assert values(result, "life") == ["ALIVE", "DEAD", "DEAD", "DEAD"]
    assert result["frames"][1]["life"]["reason"] == "spectator_view_within_round"
    assert result["frames"][2]["life"]["reason"] == "dead_bracket_same_round"
    assert result["frames"][2]["camera"]["value"] == "SPECTATOR"
    assert values(run(rows, False), "life")[1:] == ["UNKNOWN"] * 3
    purchase = run([at(0, ["buy"], (1, 1)), at(1, ["buy", "spectator"], (1, 1))])
    assert values(purchase, "life") == ["ALIVE", "UNKNOWN"]


def test_dead_bracket_does_not_cross_a_round_or_a_current_owner_hud():
    crossing = [at(0, ["active", "spectator"], (1, 1)), at(1, score=(1, 1)),
                at(2, score=(1, 2)), at(3, ["active", "spectator"], (1, 2))]
    assert values(run(crossing), "life")[1:3] == ["UNKNOWN", "UNKNOWN"]
    owner = [at(0, ["active", "spectator"], (1, 1)), at(1, ["owner_hud"], (1, 1)),
             at(2, ["active", "spectator"], (1, 1))]
    assert values(run(owner), "life")[1] != "DEAD"


def test_higher_score_after_death_releases_a_current_owner_hud():
    rows = [at(0, ["buy", "owner_hud"], (0, 0)), at(1, ["active", "owner_hud"], (0, 0)),
            at(2, ["death", "spectator"], (0, 0)), at(3, ["result"], (0, 1))]
    rows += [at(s, score=(0, 1)) for s in range(4, 10)] + [at(10, ["active", "owner_hud"], (0, 1))]
    before = run(rows, False)
    assert before["frames"][-1]["life"]["reason"] == "return_edge_unobserved"
    after = run(rows)
    assert after["frames"][-1]["life"]["value"] == "ALIVE"
    assert after["frames"][-1]["life"]["reason"] == (
        "new_round_since_death_and_current_owner_hud")
    same_round = rows[:3] + [at(s, score=(0, 0)) for s in range(3, 10)]
    same_round.append(at(10, ["active", "owner_hud"], (0, 0)))
    assert run(same_round)["frames"][-1]["life"]["value"] == "UNKNOWN"


def test_start_bracket_from_result_to_active_is_narrowed_by_two_countdown_readings():
    rows = [at(0, ["result"], (1, 1))] + [at(s, score=(1, 1)) for s in range(1, 30)]
    rows += [at(30, ["active"], (1, 1), timer=99), at(31, ["active"], (1, 1), timer=98)]
    starts = [t for t in run(rows)["transitions"] if t["kind"] == "round_start"]
    assert len(starts) == 1
    start = starts[0]
    assert start["basis"].endswith("+active_countdown_projection")
    assert start["lower_sample"]["native_pts_tick"] == 280
    assert start["upper_sample"]["native_pts_tick"] == 300
    assert start["single_boundary_interval"]["lower_sample"]["native_pts_tick"] == 0
    single = rows[:-1]
    unsupported = [t for t in run(single)["transitions"] if t["kind"] == "round_start"]
    assert unsupported[0]["lower_sample"]["native_pts_tick"] == 0
    assert "countdown_projection" not in unsupported[0]


def test_existing_boundary_inside_the_interval_is_not_duplicated():
    rows = [at(0, ["buy"], (2, 2)), at(1, ["active"], (2, 2)), at(2, score=(2, 2)),
            at(3, ["active"], (2, 2))]
    starts = [t for t in run(rows)["transitions"] if t["kind"] == "round_start"]
    assert len(starts) == 1 and "basis" not in starts[0]


def test_offline_only_and_explicit_boolean():
    with pytest.raises(ValueError, match="offline"):
        DevelopmentGameTimeline(evidence_continuity=True, forward_only=True)
    with pytest.raises(ValueError):
        DevelopmentGameTimeline(evidence_continuity=1)  # type: ignore[arg-type]


def test_disabled_flag_keeps_the_previous_output_shape():
    rows = [at(0, ["active"], (3, 4)), at(1, score=(3, 4)), at(2, ["active"], (3, 4))]
    result = run(rows, False)
    assert "evidence_continuity" not in result["configuration"]
    assert "evidence_continuity_projection_history" not in result
    assert Fraction(result["frames"][1]["sample"]["native_pts_tick"], 10) == 1


def test_score_increase_alone_does_not_confirm_a_respawn():
    rows = [at(0, ["buy", "owner_hud"], (0, 0)), at(1, ["active", "owner_hud"], (0, 0)),
            at(2, ["death", "spectator"], (0, 0)), at(3, ["result"], (0, 1))]
    # Owner-like HUD while the Round is still decided (ENDED): no purchase phase
    # or Round start has been seen, so the recorder is not declared alive.
    rows += [at(s, score=(0, 1)) for s in range(4, 7)] + [at(7, ["result", "owner_hud"], (0, 1))]
    assert run(rows)["frames"][-1]["life"]["value"] != "ALIVE"


def test_countdown_later_in_the_round_narrows_both_bounds_and_fills_active():
    rows = [at(0, ["result"], (1, 1))] + [at(s, score=(1, 1)) for s in range(1, 30)]
    rows += [at(30, ["active"], (1, 1))] + [at(s, score=(1, 1)) for s in range(31, 40)]
    rows += [at(40, ["active"], (1, 1), timer=80), at(41, ["active"], (1, 1), timer=79)]
    result = run(rows)
    start = [t for t in result["transitions"] if t["kind"] == "round_start"][0]
    # 1:20 shown at second 40 puts the start at second 20.
    assert start["lower_sample"]["native_pts_tick"] == 190
    assert start["upper_sample"]["native_pts_tick"] == 210
    assert result["frames"][25]["round"]["value"] == "ACTIVE"
    assert result["frames"][25]["round"]["reason"] == "active_countdown_since_projected_start"


def bounds(event):
    return event["lower_sample"]["native_pts_tick"], event["upper_sample"]["native_pts_tick"]


def test_countdown_start_next_to_the_purchase_anchor_uses_that_anchor():
    rows = [at(0, ["buy"], (1, 1))] + [at(s, score=(1, 1)) for s in range(1, 15)]
    rows += [at(15, ["active"], (1, 1), timer=85), at(16, ["active"], (1, 1), timer=84)]
    start = [t for t in run(rows)["transitions"] if t["kind"] == "round_start"][0]
    assert bounds(start) == (0, 10)
    # A countdown placing the start before a measured purchase frame is rejected.
    rows = [at(10, ["buy"], (1, 1))] + [at(s, score=(1, 1)) for s in range(11, 20)]
    rows += [at(20, ["active"], (1, 1), timer=85), at(21, ["active"], (1, 1), timer=84)]
    start = [t for t in run(rows)["transitions"] if t["kind"] == "round_start"][0]
    assert "countdown_projection" not in start
    assert bounds(start) == (100, 200)


def test_revisions_keep_frames_map_and_edges_consistent():
    from valorant_ai_coach.temporal.evidence_continuity import consistency_violations

    rows = [at(0, ["active", "owner_hud"], (1, 1)), at(1, ["active", "spectator"], (1, 1))]
    rows += [at(s, score=(1, 1)) for s in range(2, 6)] + [at(6, ["active", "spectator"], (1, 1))]
    rows += [at(s, ["buy"], (1, 2)) for s in range(40, 43)]
    before = consistency_violations(run(rows, False))
    after = consistency_violations(run(rows))
    assert set(after.values()) == {0}
    # The default path already leaves stale carried edges; the pass archives them.
    assert all(after[k] <= before[k] for k in before)
    summary = run(rows)["evidence_continuity_summary"]
    assert summary["withdrawn_meaning"] == "abstention_not_a_verified_error_count"
    assert summary["revised_frames_by_rule"]


def _flicker(rows, second, start=True):
    """Disabled-pass frames with one unmeasured ACTIVE value and its start edge."""
    from valorant_ai_coach.temporal.game import _estimate

    result = run(rows, False)
    frames = result["frames"]
    k = next(i for i, f in enumerate(frames) if f["sample"]["native_pts_tick"] == second * 10)
    frames[k]["round"] = _estimate(
        "ACTIVE", alternatives=["ACTIVE", "BUY"], reason="observed_purchase_barrier_loss",
        origin="visual_state_projection",
    )
    transitions = []
    if start:
        transitions.append({
            "kind": "round_start", "lower_sample": frames[k - 1]["sample"],
            "upper_sample": frames[k]["sample"], "evidence_ids": [], "candidate_id": "flicker",
        })
    observations = {o["observation_id"]: o for o in result["observations"]}
    return frames, observations, transitions, k


def test_unmeasured_active_between_same_score_purchase_anchors_is_purchase():
    from valorant_ai_coach.temporal.evidence_continuity import apply_evidence_continuity
    from valorant_ai_coach.temporal.game import _estimate

    rows = [at(s, ["buy"], (2, 1)) for s in range(0, 4)] + [at(4, score=(2, 1))]
    rows += [at(s, ["buy"], (2, 1)) for s in range(5, 9)]
    frames, observations, transitions, k = _flicker(rows, 4)
    superseded: list = []
    history, _ = apply_evidence_continuity(frames, observations, _estimate, transitions, superseded)
    assert frames[k]["round"]["value"] == "BUY"
    assert frames[k]["round"]["reason"] == "purchase_resumes_at_same_score"
    assert frames[k]["round"]["rule_estimate"]["value"] == "ACTIVE"
    assert transitions == []
    assert superseded[0]["reason"] == "start_inside_same_score_purchase_bracket"
    assert superseded[0]["rule_transition"]["candidate_id"] == "flicker"
    # A different score inside the bracket stops the rule.
    rows[4] = at(4, score=(2, 2))
    frames, observations, transitions, k = _flicker(rows, 4)
    apply_evidence_continuity(frames, observations, _estimate, transitions, [])
    assert frames[k]["round"]["value"] == "ACTIVE"
    assert len(transitions) == 1


def test_unmeasured_active_before_the_countdown_start_is_purchase():
    from valorant_ai_coach.temporal.evidence_continuity import apply_evidence_continuity
    from valorant_ai_coach.temporal.game import _estimate

    rows = [at(0, ["buy"], (1, 1))] + [at(s, score=(1, 1)) for s in range(1, 20)]
    rows += [at(20, ["active"], (1, 1), timer=97), at(21, ["active"], (1, 1), timer=96)]
    frames, observations, transitions, k = _flicker(rows, 3)
    superseded: list = []
    _, added = apply_evidence_continuity(frames, observations, _estimate, transitions, superseded)
    assert frames[k]["round"]["value"] == "BUY"
    assert [s["reason"] for s in superseded] == ["start_inside_same_score_purchase_bracket"]
    # The start is placed from the countdown instead (displayed 1:37 at 20 s).
    assert [bounds(e) for e in added if e["kind"] == "round_start"] == [(160, 180)]
    # Without countdown readings the unmeasured value is kept.
    rows[-2:] = [at(20, ["active"], (1, 1)), at(21, ["active"], (1, 1))]
    frames, observations, transitions, k = _flicker(rows, 3)
    apply_evidence_continuity(frames, observations, _estimate, transitions, [])
    assert frames[k]["round"]["value"] == "ACTIVE"
    assert len(transitions) == 1


def test_overlapping_round_start_candidates_keep_the_narrower_one():
    from valorant_ai_coach.temporal.evidence_continuity import _merge_overlapping_starts

    def start(lo, hi, cid):
        sample = {"source_id": "s", "source_sha256": "h", "acquisition_id": "a",
                  "native_epoch": 0, "frame_size_px": [1, 1]}
        return {
            "kind": "round_start", "candidate_id": cid,
            "lower_sample": {**sample, "native_pts_tick": lo, "native_time_base": "1/1"},
            "upper_sample": {**sample, "native_pts_tick": hi, "native_time_base": "1/1"},
        }

    transitions = [start(248, 249, "a"), start(250, 255, "b"), start(300, 301, "c")]
    superseded: list = []
    _merge_overlapping_starts(transitions, superseded)
    assert [e["candidate_id"] for e in transitions] == ["a", "c"]
    assert superseded[0]["rule_transition"]["candidate_id"] == "b"
    assert superseded[0]["retained_candidate_id"] == "a"


def test_purchase_countdown_to_the_projected_start_is_purchase_and_alive():
    # Result at 0-1 s, then a purchase countdown (unread phase) reaching the
    # combat start that the ACTIVE countdown projects at 20 s.
    rows = [at(0, ["result"], (5, 3)), at(1, ["result"], (5, 3))]
    rows += [at(s, score=(5, 3)) for s in range(2, 8)]
    rows += [at(s, score=(5, 3), timer=20 - s) for s in range(8, 14)]
    rows += [at(s, score=(5, 3)) for s in range(14, 20)]
    rows += [at(20, ["active"], (5, 3), timer=100), at(21, ["active"], (5, 3), timer=99)]
    result = run(rows)
    rounds = values(result, "round")
    assert rounds[8:20] == ["BUY"] * 12
    assert result["frames"][8]["round"]["reason"] == "purchase_countdown_before_projected_start"
    assert rounds[2:8] == values(run(rows, False), "round")[2:8]
    assert values(result, "life")[8:20] == ["ALIVE"] * 12
    # A reading that does not count down to the projected start stops the rule.
    rows[10] = at(10, score=(5, 3), timer=40)
    assert values(run(rows), "round")[8] != "BUY"
    # One reading is not enough.
    rows = rows[:9] + [at(s, score=(5, 3)) for s in range(9, 20)] + rows[20:]
    assert values(run(rows), "round")[8] != "BUY"


def test_death_hypothesis_survives_the_score_update_until_a_new_round_is_seen():
    # The score rises when the result is shown; the dead recorder keeps
    # spectating until the next purchase phase, so the hypothesis is kept.
    rows = [at(0, ["buy", "owner_hud"], (0, 0)), at(1, ["active", "owner_hud"], (0, 0)),
            at(2, ["spectator", "report", "recorder_elimination_display"], (0, 0)),
            at(3, ["report"], (0, 0)), at(4, ["report", "result"], (0, 1)),
            at(5, ["report"], (0, 1)), at(6, ["report"], (0, 1))]
    result = run(rows)
    assert values(result, "life")[2:] == ["DEAD"] * 5
    assert {f["life"]["reason"] for f in result["frames"][2:]} == {
        "victim_display_and_owned_spectator_hypothesis"}
    # After a measured purchase phase every player is alive again.
    later = run(rows + [at(7, ["buy"], (0, 1)), at(8, ["report"], (0, 1))])
    assert values(later, "life")[7:] == ["ALIVE", "ALIVE"]


def test_zero_width_end_at_the_first_result_display_is_widened_back():
    # The old score is read before the result, then the result appears with an
    # unread score: the visual edge opens and closes on the result frame.
    rows = [at(0, ["active"], (2, 0))]
    rows += [at(s, ["report"], (2, 0) if s % 3 else None) for s in range(1, 9)]
    rows += [at(9, ["report", "result"]), at(10, ["report", "result"], (2, 1))]
    before = run(rows, False, practical_visual_state=True)
    edge = [t for t in before["transitions"] if t["kind"] == "round_end"]
    assert edge and edge[0]["lower_sample"] == edge[0]["upper_sample"]
    result = run(rows, practical_visual_state=True)
    ends = [t for t in result["transitions"] if t["kind"] == "round_end"]
    assert len(ends) == 1
    assert ends[0]["upper_sample"]["native_pts_tick"] == 90
    assert ends[0]["rule_lower_sample"]["native_pts_tick"] == 90
    # The lower bound stops at the display lead before the result.
    assert ends[0]["lower_sample"]["native_pts_tick"] == 40
    assert ends[0]["lower_sample_basis"] == "result_display_lead"
    # A measured ACTIVE cue is the latest frame known undecided.
    rows[7] = at(7, ["active"], (2, 0))
    active = run(rows, practical_visual_state=True)["transitions"]
    lowers = [t["lower_sample"]["native_pts_tick"] for t in active if t["kind"] == "round_end"]
    assert lowers == [70]
    # Without the option the zero-width edge is unchanged.
    assert "rule_lower_sample" not in edge[0]


def test_post_round_countdown_is_ended_and_moves_the_end_edge():
    # Combat clock 45..43, then the short countdown after the decided Round:
    # 6 is shown before the result banner and the new score, 5..3 after.
    rows = [at(0, ["active"], (2, 0), 45), at(1, score=(2, 0), timer=44),
            at(2, score=(2, 0), timer=43), at(3, score=(2, 0), timer=6),
            at(4, ["result"], (2, 1), 5), at(5, ["result"], (2, 1), 4),
            at(6, score=(2, 1), timer=3)]
    before = run(rows, False, practical_visual_state=True)
    assert values(before, "round")[3] == "ACTIVE"
    edge = [t for t in before["transitions"] if t["kind"] == "round_end"]
    assert [e["upper_sample"]["native_pts_tick"] for e in edge] == [40]
    result = run(rows, practical_visual_state=True)
    assert values(result, "round") == ["ACTIVE"] * 3 + ["ENDED"] * 4
    assert result["frames"][3]["round"]["reason"] == "post_round_countdown_after_measured_end"
    ends = [t for t in result["transitions"] if t["kind"] == "round_end"]
    assert len(ends) == 1
    # The combat clock at 2 s is another phase's reading: the exact lower bound.
    assert ends[0]["lower_sample"]["native_pts_tick"] == 20
    assert ends[0]["upper_sample"]["native_pts_tick"] == 30
    assert ends[0]["rule_upper_sample"]["native_pts_tick"] == 40
    assert ends[0]["lower_sample_basis"] == "post_round_countdown"
    # A reading that does not continue the countdown leaves everything as it was.
    rows[3] = at(3, score=(2, 0), timer=42)
    rows[5] = at(5, ["result"], (2, 1), 9)
    rows[6] = at(6, score=(2, 1), timer=8)
    kept = run(rows, practical_visual_state=True)
    assert values(kept, "round")[3] == "ACTIVE"
    assert [t["upper_sample"]["native_pts_tick"] for t in kept["transitions"]
            if t["kind"] == "round_end"] == [40]


def test_unread_clock_between_two_countdown_readings_is_in_the_same_phase():
    rows = [at(0, ["active"], (2, 0), 45), at(1, score=(2, 0), timer=44),
            at(2, score=(2, 0), timer=43), at(3, score=(2, 0), timer=7),
            at(4, score=(2, 0)), at(5, ["result"], (2, 1), 5),
            at(6, score=(2, 1)), at(7, score=(2, 1), timer=3)]
    result = run(rows, practical_visual_state=True)
    rounds = values(result, "round")
    assert rounds[:3] == ["ACTIVE"] * 3
    assert rounds[3:] == ["ENDED"] * 5
    ends = [t for t in result["transitions"] if t["kind"] == "round_end"]
    assert [(e["lower_sample"]["native_pts_tick"], e["upper_sample"]["native_pts_tick"])
            for e in ends] == [(20, 30)]
    # Without a later matching reading the unread row is not revised.
    rows[7] = at(7, score=(2, 1))
    rows[3] = at(3, score=(2, 0), timer=42)
    revised = run(rows, practical_visual_state=True)["frames"][6]["round"]
    assert revised["reason"] != "post_round_countdown_after_measured_end"


def test_zero_width_end_without_a_result_cue_opens_to_the_last_undecided_frame():
    rows = [at(0, ["active"], (2, 0))]
    rows += [at(s, ["report"], (2, 0) if s % 3 else None) for s in range(1, 9)]
    rows += [at(9, ["report"], (2, 1)), at(10, ["report"], (2, 1)), at(11, ["buy"], (2, 1))]
    before = [t for t in run(rows, False, practical_visual_state=True)["transitions"]
              if t["kind"] == "round_end"]
    assert [(t["lower_sample"]["native_pts_tick"], t["upper_sample"]["native_pts_tick"])
            for t in before] == [(90, 90)]
    result = run(rows, practical_visual_state=True)
    ends = [t for t in result["transitions"] if t["kind"] == "round_end"]
    # No ACTIVE value within the display lead: the lead bounds the bracket.
    assert ends[0]["lower_sample"]["native_pts_tick"] == 40
    assert ends[0]["upper_sample"]["native_pts_tick"] == 90
    assert ends[0]["rule_lower_sample"]["native_pts_tick"] == 90
    assert ends[0]["lower_sample_basis"] == "last_frame_not_known_decided"
    assert values(result, "round") == values(run(rows, False, practical_visual_state=True),
                                              "round")
    # An ACTIVE value closer to the edge is the lower bound (the measured cue at
    # 7 s carries ACTIVE to 8 s).
    rows[7] = at(7, ["active"], (2, 0))
    closer = run(rows, practical_visual_state=True)
    assert values(closer, "round")[8] == "ACTIVE"
    ends = [t for t in closer["transitions"] if t["kind"] == "round_end"]
    assert ends[0]["lower_sample"]["native_pts_tick"] == 80


def test_a_carried_death_does_not_outlast_the_post_round_countdown():
    rows = [at(0, ["active"], (2, 0), 45), at(1, ["active"], (2, 0), 44),
            at(2, ["result"], (2, 1), 3), at(3, ["result"], (2, 1), 2),
            at(4, ["death"], (2, 1), 1), at(5, ["report"], (2, 1)), at(6, ["report"], (2, 1)),
            at(7, ["report"], (2, 1)), at(11, ["buy"], (2, 1), 29)]
    before = run(rows, False, practical_visual_state=True)["frames"]
    assert before[6]["life"]["value"] == "DEAD"
    assert before[6]["life"]["reason"] == "bounded_missing_observation"
    frames = run(rows, practical_visual_state=True)["frames"]
    # The countdown read at 2 s expires at 5 s: the carry at 6 s is withdrawn.
    assert frames[5]["life"]["value"] == "DEAD"  # still inside the countdown
    assert frames[6]["life"]["value"] == "UNKNOWN"
    assert frames[6]["life"]["reason"] == "carry_outlasted_the_post_round_countdown"
    assert frames[6]["camera"]["value"] == "UNKNOWN"
    # A latched death is not a carry and stays for the stale-death rules.
    assert frames[7]["life"]["value"] == "DEAD"


def test_short_unread_bracket_between_frames_of_one_phase_is_that_phase():
    # A Round change needs a result phase and a 30 s purchase phase in between.
    rows = [at(0, ["active"])] + [at(s) for s in range(1, 8)] + [at(8, ["active"])]
    result = run(rows)
    assert values(result, "round") == ["ACTIVE"] * 9
    assert result["frames"][5]["round"]["reason"] == "short_same_phase_bracket"
    assert values(run(rows, False), "round")[3:6] == ["UNKNOWN"] * 3
    # A cue of another phase inside the bracket stops the rule.
    rows[5] = at(5, ["result"])
    assert "short_same_phase_bracket" not in {
        f["round"]["reason"] for f in run(rows)["frames"]}


def menu(second, timer, confidence=0.96, present=True):
    """A purchase-menu frame: no calibrated context, the timer glyphs still read."""
    sample = freeze_native_sample({
        "source_id": "a", "source_sha256": "a" * 64, "acquisition_id": "e",
        "native_epoch": "e", "native_pts_tick": second * 10, "native_time_base": "1/10",
        "acquired_frame_sha256": digest(["a", "e", second * 10]),
        "native_pixel_sha256": digest(["a", second * 10]), "frame_size_px": [1920, 1080],
    })
    raw = {"ui": {"buy_menu_grid_present": present},
           "values": {"round_timer": {"value": timer, "confidence": confidence}}}
    return observation(sample=sample, producer="b" * 64, signals=[], raw=raw,
                       context={}, map_candidates=None)


def test_purchase_menu_clock_continues_the_purchase_countdown():
    # The post-round countdown runs out, the purchase menu hides the calibrated
    # clock for five seconds, then the purchase phase is measured.
    rows = [at(0, ["result"], (2, 1), 3), at(1, ["result"], (2, 1), 2),
            at(2, ["result"], (2, 1), 1), at(3, ["result"], (2, 1), 0)]
    rows += [menu(s, f"0:{32 - s:02d}") for s in range(4, 9)]
    rows += [at(9, ["buy"], (2, 1), 23), at(10, ["buy"], (2, 1), 22)]
    before = run(rows, False)
    assert values(before, "round")[6:9] == ["UNKNOWN"] * 3
    result = run(rows)
    rounds = values(result, "round")
    # Seconds 4-5 would be the engine's two-second carry of the result phase; the
    # open purchase menu itself (scene cues) moves them into the purchase phase.
    assert rounds[:4] == ["ENDED"] * 4
    assert rounds[4:] == ["BUY"] * 7
    assert result["frames"][4]["round"]["reason"] == "current_buy_menu"
    assert result["frames"][6]["round"]["reason"] == "countdown_leads_into_later_phase"
    # Every player is alive in the purchase phase.
    assert values(result, "life")[6:9] == ["ALIVE"] * 3
    # Without the menu the glyphs are not read.
    rows[4:9] = [menu(s, f"0:{32 - s:02d}", present=False) for s in range(4, 9)]
    assert values(run(rows), "round")[6:9] == ["UNKNOWN"] * 3
    # Below the acceptance floor only the menu itself speaks for the purchase phase.
    rows[4:9] = [menu(s, f"0:{32 - s:02d}", confidence=0.8) for s in range(4, 9)]
    low = run(rows)["frames"]
    assert [f["round"]["reason"] for f in low[6:9]] == ["current_buy_menu"] * 3


def test_purchase_countdown_before_combat_countdown_is_purchase():
    # Unmeasured rows read the purchase countdown that runs out at the combat start
    # (1:40 at 10 s, read as 1:39 at 11 s).
    rows = [at(0, ["result"], (2, 1), 2)]
    rows += [at(s, timer=10 - s) for s in range(3, 10)]
    rows += [at(11, ["active"], (2, 1), 99), at(12, ["active"], (2, 1), 98)]
    result = run(rows)
    reasons = [f["round"]["reason"] for f in result["frames"]]
    assert "purchase_countdown_before_combat_countdown" in reasons
    buy = [f for f in result["frames"]
           if f["round"]["reason"] == "purchase_countdown_before_combat_countdown"]
    assert all(f["round"]["value"] == "BUY" for f in buy)
    assert values(run(rows, False), "round").count("BUY") == 0
    # Readings that do not run out at that start are left alone.
    rows[1:8] = [at(s, timer=30 - s) for s in range(3, 10)]
    assert "purchase_countdown_before_combat_countdown" not in {
        f["round"]["reason"] for f in run(rows)["frames"]}


def test_end_edge_moves_to_the_first_frame_of_an_ended_run():
    def frame(t, value):
        return {"sample": obs(t * 10)["sample"], "continuity": {"carry_allowed": True},
                "round": {"value": value, "evidence_ids": [f"o{t}"]}}

    states = [frame(t, v) for t, v in enumerate(["ACTIVE", "ACTIVE", "ENDED", "ENDED",
                                                  "ENDED", "ENDED"])]
    edge = {"kind": "round_end", "lower_sample": states[3]["sample"],
            "upper_sample": states[4]["sample"], "evidence_ids": []}
    ec._relocate_end_edges_into_ended_runs(states, [edge])
    assert edge["lower_sample"]["native_pts_tick"] == 10
    assert edge["upper_sample"]["native_pts_tick"] == 20
    assert edge["rule_upper_sample"]["native_pts_tick"] == 40
    assert edge["edge_basis"] == "earliest_frame_of_ended_run"
    # An edge whose lower frame is not yet ENDED keeps its bracket.
    kept = {"kind": "round_end", "lower_sample": states[1]["sample"],
            "upper_sample": states[2]["sample"], "evidence_ids": []}
    ec._relocate_end_edges_into_ended_runs(states, [kept])
    assert "edge_basis" not in kept


def _countdown(start, first, last, score=None, **signals):
    return [at(start + i, signals.get(f"s{v}", ()), score, v)
            for i, v in enumerate(range(first, last - 1, -1))]


def test_the_countdown_after_a_round_is_told_by_the_purchase_clock_after_it():
    rows = _countdown(0, 6, 0) + _countdown(8, 28, 0)
    result = run(rows)
    got = dict(zip([int(f["sample"]["native_pts_tick"]) // 10 for f in result["frames"]],
                   values(result, "round"), strict=True))
    assert [got[s] for s in range(6)] == ["ENDED"] * 6
    assert [got[s] for s in range(8, 36)] == ["BUY"] * 28
    assert got[6] == got[36] == "UNKNOWN"  # 0:00: the phase changes within the second
    assert result["frames"][0]["round"]["reason"] == "countdown_run_phase"


def test_the_last_seconds_before_the_combat_clock_are_the_purchase_phase():
    result = run(_countdown(0, 5, 0) + _countdown(6, 99, 90))
    assert values(result, "round")[:5] == ["BUY"] * 5


def test_a_countdown_that_could_be_two_phases_stays_unknown():
    assert set(values(run(_countdown(0, 40, 20)), "round")) == {"UNKNOWN"}
    assert set(values(run(_countdown(0, 6, 0)), "round")) == {"UNKNOWN"}
    assert set(values(run(_countdown(0, 10, 9)), "round")) == {"UNKNOWN"}  # two readings


def test_a_countdown_corrects_an_inferred_phase_but_not_an_observed_one():
    rows = [at(0, ["result"], (3, 4), 1)] + _countdown(2, 28, 8, (3, 4))
    result = run(rows)
    assert values(result, "round")[1:] == ["BUY"] * 21
    cued = run(_countdown(0, 28, 8, s20=["result"]))
    assert cued["frames"][8]["round"]["value"] == "ENDED"
    twice = run(_countdown(0, 28, 8, s20=["result"], s19=["result"]))
    assert "countdown_run_phase" not in {f["round"]["reason"] for f in twice["frames"]}
