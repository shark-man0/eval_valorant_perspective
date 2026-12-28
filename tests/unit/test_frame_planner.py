from __future__ import annotations

import json
from pathlib import Path

from valorant_ai_coach.application import FramePlanner
from valorant_ai_coach.models import RuleCandidate

ROOT = Path(__file__).resolve().parents[2]


def package(case_id: str) -> dict[str, object]:
    path = ROOT / "tests" / "cases" / case_id / "input.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_sparse_and_dense_context_are_separate_and_bounded() -> None:
    candidate = RuleCandidate(
        rule_id="AIM-02",
        priority="mvp_required",
        temporal_level="micro",
        label_mode="deterministic_if_confident_else_llm",
        matched_event_types=("peek", "preaim_started"),
    )
    frames = FramePlanner(max_sparse=4, max_dense=5).plan(package("TC-006"), [candidate])
    assert len([frame for frame in frames if frame.purpose == "dense_candidate_context"]) <= 5
    assert len([frame for frame in frames if frame.purpose == "sparse_round_context"]) <= 4
    assert all(0 <= frame.time_sec <= 100 for frame in frames)
    assert any(abs(frame.time_sec - 30.7) <= 0.01 for frame in frames)
    assert {round(frame.time_sec) for frame in frames}.issuperset({0, 100})


def test_frame_plan_never_uses_the_whole_source_video_window() -> None:
    value = package("TC-006")
    value["round_window"] = {"start_sec": 20, "end_sec": 40}
    frames = FramePlanner(max_sparse=3, max_dense=0).plan(value, [])
    assert [frame.time_sec for frame in frames] == [20.0, 30.0, 40.0]
    assert value["source_video"]["duration_sec"] == 120


def test_default_plan_fits_single_api_image_budget() -> None:
    candidate = RuleCandidate(
        rule_id="AIM-02",
        priority="mvp_required",
        temporal_level="micro",
        label_mode="deterministic_if_confident_else_llm",
        matched_event_types=("peek", "preaim_started"),
    )

    frames = FramePlanner().plan(package("TC-006"), [candidate])

    assert len(frames) <= 32


def _candidate(rule_id: str, level: str, *types: str) -> RuleCandidate:
    return RuleCandidate(
        rule_id=rule_id, priority="mvp_required", temporal_level=level,
        label_mode="llm_contextual", matched_event_types=types,
    )


def _plan(events: list[dict], *candidates: RuleCandidate) -> list[float]:
    value = {"round_window": {"start_sec": 200, "end_sec": 300}, "events": events}
    frames = FramePlanner().plan(value, list(candidates))
    assert len(frames) <= 32
    assert all(200 <= frame.time_sec <= 300 for frame in frames)
    return [frame.time_sec for frame in frames if frame.purpose == "dense_candidate_context"]


def test_images_sit_just_before_a_first_shot_whose_frame_is_known() -> None:
    shot = {"type": "shot", "time_sec": 254.0, "attributes": {"first_shot_frame_sec": 254.1667}}
    times = _plan([shot], _candidate("MOV-02", "micro", "shot"))
    assert {253.917, 254.047, 254.137}.issubset(times)
    # Without the frame the second of the Event is all there is.
    coarse = _plan([{**shot, "attributes": {}}], _candidate("MOV-02", "micro", "shot"))
    assert 254.137 not in coarse and 254.0 in coarse


def _before(times: list[float], shot: float) -> bool:
    return any(shot - 1.5 <= time <= shot - 0.5 for time in times)


def test_every_fight_keeps_an_image_from_before_it() -> None:
    """The crosshair before the enemy shows decides AIM-02, however crowded the Round."""
    fights = (212.0, 230.0, 251.0, 270.0)
    # A burst every 0.7 s, each called a first shot and without its frame.
    bursts = [
        {"type": "shot", "time_sec": fight + n * 0.7, "attributes": {"first_shot": True}}
        for fight in fights for n in range(5)
    ]
    death = {"type": "player_death", "time_sec": 290.0, "attributes": {}}
    candidates = (_candidate("AIM-02", "micro", "shot"),
                  _candidate("UTL-01", "local", "player_death"))
    times = _plan([*bursts, death], *candidates)
    assert all(_before(times, fight) for fight in fights)

    # First shots whose frames are known, and later shots of the same fights: the least
    # telling images of the first shots make room, the later shots keep theirs.
    seconds = (212.0, 240.0, 266.0)
    later = [second + n for second in seconds for n in (2.0, 4.0)]
    times = _plan(
        [*(_first_shot(second, second + 0.5) for second in seconds), death,
         *({"type": "shot", "time_sec": second, "attributes": {}} for second in later)],
        *candidates)
    assert all(_before(times, second + 0.5) for second in seconds)
    assert all(any(abs(time - second) <= 0.6 for time in times) for second in later)
    assert all(round(second + offset, 3) in times
               for second in seconds for offset in (0.47, 0.25))


def test_every_fight_shows_when_its_enemy_comes_into_view() -> None:
    """An image from before the enemy shows does not tell where the crosshair met him."""
    seconds = (212.0, 240.0, 266.0)
    fights = [_first_shot(second, second + 0.5) for second in seconds]
    later = [{"type": "shot", "time_sec": second + 2.0, "attributes": {}} for second in seconds]
    death = {"type": "player_death", "time_sec": 290.0, "attributes": {}}
    times = _plan([*fights, *later, death], _candidate("AIM-02", "micro", "shot"),
                  _candidate("UTL-01", "local", "player_death"))
    for second in seconds:
        shot = second + 0.5
        assert _before(times, shot)
        assert any(abs(time - (shot - 0.6)) <= 0.2 for time in times)
        assert {round(shot - 0.03, 3), round(shot - 0.25, 3)}.issubset(times)


def test_the_moment_the_enemy_was_seen_first_replaces_the_usual_one() -> None:
    def start(shot: dict, seen: float) -> dict:
        return {"type": "engagement_start", "time_sec": shot["time_sec"], "attributes": {
            "first_shot_event_id": shot["event_id"], "enemy_in_view_from_sec": seen}}

    seconds = (212.0, 240.0, 266.0)
    seen = {212.0: 212.35, 240.0: 239.25, 266.0: None}  # 0.15 s and 1.25 s before the shot
    fights = [{**_first_shot(second, second + 0.5), "event_id": f"shot-{second}"}
              for second in seconds]
    starts = [start(shot, moment) for shot in fights
              if (moment := seen[shot["time_sec"]]) is not None]
    times = _plan([*fights, *starts], _candidate("AIM-02", "micro", "shot"))
    for second, moment in seen.items():
        if moment is None:  # unknown: about when enemies come into view
            assert any(abs(time - (second - 0.1)) <= 0.2 for time in times)
            continue
        assert any(abs(time - moment) <= 0.1 for time in times)
        # And where the crosshair waited about half a second before that.
        assert any(abs(time - (moment - 0.5)) <= 0.2 for time in times)


def test_an_enemy_seen_without_a_fight_is_shown_while_on_the_screen() -> None:
    def seen(start: float, last: float) -> dict:
        return {"type": "enemy_spotted", "time_sec": float(int(start)),
                "attributes": {"start_sec": start, "last_seen_sec": last}}

    looks = [(215.9, 216.2), (229.6, 232.0), (251.8, 252.1), (284.7, 285.0)]
    fights = [_first_shot(second, second + 0.5) for second in (222.0, 240.0, 266.0)]
    times = _plan([*fights, *(seen(*look) for look in looks)],
                  _candidate("AIM-02", "micro", "shot"),
                  _candidate("INFO-04", "local", "enemy_spotted"))
    assert all(any(start <= time <= last for time in times) for start, last in looks)
    # The fights keep their most telling images.
    assert all(round(fight + 0.5 + offset, 3) in times
               for fight in (222.0, 240.0, 266.0) for offset in (-0.03, -0.25, 0.6))


def test_a_shot_somewhere_in_a_gap_gets_images_at_both_ends() -> None:
    shot = {"type": "shot", "time_sec": 251.0,
            "attributes": {"first_shot": True, "time_uncertain_sec": [250.0, 258.0]}}
    assert {250.5, 258.0}.issubset(_plan([shot], _candidate("MOV-02", "micro", "shot")))


def test_images_show_the_open_shop_of_the_last_purchase() -> None:
    buy = {"type": "buy_phase", "time_sec": 209.0, "attributes": {
        "last_buy_sec": 238.0,
        "purchase_intervals": [{"from_sec": 210.0, "to_sec": 212.0},
                               {"from_sec": 220.0, "to_sec": 228.0}],
    }}
    eco = _candidate("ECO-01", "cross_round", "buy_phase")
    assert {224.0, 226.0}.issubset(_plan([buy], eco))
    unread = {**buy, "attributes": {"last_buy_sec": 238.0, "purchase_intervals": []}}
    assert {232.0, 236.0}.issubset(_plan([unread], eco))


def test_images_surround_a_smoke_and_events_of_other_rules_get_none() -> None:
    smoke = {"type": "utility_used", "time_sec": 218.0, "attributes": {
        "promotion_rule": "own_hud_smoke_charge_fell", "reading_interval_sec": [217.5, 218.5],
    }}
    role = _candidate("ROLE-02", "local", "utility_used")
    assert {217.5, 218.0, 218.8, 220.0, 221.5, 223.0}.issubset(_plan([smoke], role))
    assert _plan([smoke], _candidate("AIM-01", "match", "shot")) == []


def test_many_moments_share_the_budget() -> None:
    shots = [
        {"type": "shot", "time_sec": float(t), "attributes": {"first_shot_frame_sec": t + 0.5}}
        for t in range(210, 290, 10)
    ]
    death = {"type": "player_death", "time_sec": 295.0, "attributes": {}}
    times = _plan(
        [*shots, death],
        _candidate("MOV-02", "micro", "shot"), _candidate("UTL-01", "local", "player_death"),
    )
    assert len(times) <= 22
    assert {294.4, 294.8}.issubset(times)  # who kills the player may show only at the end
    assert all(round(t + 0.47, 3) in times for t in range(210, 290, 10))


def _first_shot(second: float, frame: float) -> dict:
    return {"type": "shot", "time_sec": second,
            "attributes": {"first_shot": True, "first_shot_frame_sec": frame}}


def test_every_fight_the_death_and_the_smoke_keep_images_in_a_crowded_round() -> None:
    smoke = {"type": "utility_used", "time_sec": 218.0, "attributes": {
        "promotion_rule": "own_hud_smoke_charge_fell", "reading_interval_sec": [217.5, 218.5]}}
    fights = [_first_shot(second, second + 0.5) for second in (224.0, 237.0, 245.0, 266.0)]
    death = {"type": "player_death", "time_sec": 270.0,
             "attributes": {"evidence_provenance": {"feed_sec": 270.4}}}
    times = _plan(
        [smoke, *fights, death],
        _candidate("MOV-02", "micro", "shot"),
        _candidate("ROLE-02", "local", "utility_used", "player_death"),
    )
    for fight in fights:
        frame = fight["attributes"]["first_shot_frame_sec"]
        assert {round(frame - 0.03, 3), round(frame - 0.25, 3)}.issubset(times)
    assert {217.5, 220.0, 268.4, 269.8}.issubset(times)


def test_a_kill_feed_entry_far_from_the_death_does_not_move_its_images() -> None:
    death = {"type": "player_death", "time_sec": 270.0,
             "attributes": {"evidence_provenance": {"feed_sec": 272.6}}}
    times = _plan([death], _candidate("UTL-01", "local", "player_death"))
    assert 269.4 in times and max(times) == 270.0


def test_a_death_dated_by_the_top_bar_keeps_an_image_after_it() -> None:
    """The lower count was read somewhere in second 270: the player may live at its start."""
    def plan(evidence: dict) -> list[float]:
        death = {"type": "player_death", "time_sec": 270.0,
                 "attributes": {"evidence_provenance": evidence}}
        return _plan([death], _candidate("UTL-01", "local", "player_death"))

    late = plan({"elimination_sec": 270, "feed_sec": 271.6})
    assert {269.0, 270.4, 271.0}.issubset(late) and max(late) == 271.0
    assert max(plan({"elimination_sec": 270})) == 271.0
    # The feed's own frame is finer.
    assert max(plan({"elimination_sec": 270, "feed_sec": 270.4})) == 270.4


def test_no_image_shows_the_time_after_the_death_or_before_the_buy_phase() -> None:
    events = [
        {"type": "buy_phase", "time_sec": 204.0, "attributes": {"last_buy_sec": 230.0}},
        _first_shot(250.0, 250.2),
        {"type": "player_death", "time_sec": 260.0, "attributes": {}},
        {"type": "kill", "time_sec": 280.0, "attributes": {}},
        {"type": "round_end", "time_sec": 292.0, "attributes": {}},
    ]
    value = {"round_window": {"start_sec": 200, "end_sec": 300}, "events": events}
    candidates = [_candidate("DEC-01", "round", "kill", "shot"),
                  _candidate("ECO-01", "cross_round", "buy_phase")]
    times = [frame.time_sec for frame in FramePlanner().plan(value, candidates)]
    assert min(times) == 204.0 and max(times) == 260.0
    # A shot after the death: the player was revived, so the Round goes on for them.
    value["events"] = [*events, _first_shot(285.0, 285.1)]
    times = [frame.time_sec for frame in FramePlanner().plan(value, candidates)]
    assert max(times) == 292.0


def test_a_smoke_just_before_the_death_places_no_image_after_it() -> None:
    smoke = {"type": "utility_used", "time_sec": 258.0, "attributes": {
        "promotion_rule": "own_hud_smoke_charge_fell", "reading_interval_sec": [257.6, 258.6]}}
    death = {"type": "player_death", "time_sec": 260.0,
             "attributes": {"evidence_provenance": {"feed_sec": 260.4}}}
    times = _plan([smoke, death], _candidate("ROLE-02", "local", "utility_used", "player_death"))
    assert {257.6, 258.9, 259.8}.issubset(times) and max(times) == 260.4


def test_images_after_an_own_kill_show_whether_the_player_falls_back() -> None:
    kill = {"type": "kill", "actor": "player", "time_sec": 255.0, "attributes": {}}
    opening = _candidate("ADV-02", "phase", "kill")
    assert {256.5, 258.0, 260.0}.issubset(_plan([kill], opening))
    assert 256.5 not in _plan([{**kill, "actor": "ally"}], opening)


def test_a_fight_that_goes_on_keeps_images_before_seconds_without_a_fight() -> None:
    fights = [_first_shot(second, second + 0.3) for second in (215.0, 240.0, 270.0)]
    later = [{"type": "shot", "time_sec": second, "attributes": {"first_shot": False}}
             for second in (217.0, 219.0, 272.0, 274.0)]
    states = [{"type": "state_snapshot", "time_sec": float(second), "attributes": {}}
              for second in range(202, 299, 3)]
    others = [{"type": "kill", "actor": "ally", "time_sec": 285.0, "attributes": {}}]
    times = _plan(
        [*fights, *later, *states, *others],
        _candidate("AIM-01", "match", "shot"),
        _candidate("INFO-03", "phase", "state_snapshot", "kill"),
    )
    assert len(times) == 22
    for shot in later:
        assert any(abs(shot["time_sec"] - time) <= 0.6 for time in times)


def test_more_fight_seconds_than_images_are_spread_over_the_round() -> None:
    shots = [{"type": "shot", "time_sec": float(second), "attributes": {"first_shot": False}}
             for second in range(202, 298, 2)]
    times = _plan(shots, _candidate("AIM-01", "match", "shot"))
    assert len(times) == 22
    assert max(b - a for a, b in zip(times, times[1:], strict=False)) <= 8


def test_the_minimap_as_the_barriers_fall_is_added_for_the_defenders_places() -> None:
    value = {
        "round_window": {"start_sec": 0, "end_sec": 100},
        "events": [{"type": "round_start", "time_sec": 30.0,
                    "attributes": {"barriers_down_sec": 29.6}}],
    }
    places, other = (_candidate(rule, "round", "round_start") for rule in ("POS-05", "UTL-01"))
    planner = FramePlanner()
    assert [(frame.time_sec, frame.purpose) for frame in planner.minimaps(value, [other, places])
            ] == [(29.7, "minimap_evidence"), (30.6, "minimap_evidence")]
    assert planner.minimaps(value, [other]) == []
    value["events"][0]["attributes"] = {}  # the moment is not known
    assert planner.minimaps(value, [places]) == []
