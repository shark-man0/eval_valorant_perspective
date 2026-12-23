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
    assert {294.4, 295.0}.issubset(times) and 210.47 in times
