from __future__ import annotations

from typing import Any

from valorant_ai_coach.rounds.previous_round import attach_previous_round_context, round_results


def package(number: int, score: tuple[int, int] | None, result: str = "unknown") -> dict[str, Any]:
    return {
        "round_no": number,
        "round_meta": {
            "round_result": result,
            "score_before": None if score is None else {"ally": score[0], "enemy": score[1]},
        },
        "previous_round_context": None,
    }


def test_first_round_has_no_previous_round() -> None:
    first = package(1, (0, 0), "win")
    attach_previous_round_context([first])
    assert first["previous_round_context"] is None


def test_result_comes_from_the_round_or_from_the_scores_around_it() -> None:
    # R7 was not confirmed; its result follows from the scores before R6 and R8.
    packages = [package(6, (5, 0), "loss"), package(7, None), package(8, (6, 1), "win")]
    assert round_results(packages) == {6: "loss", 7: "win", 8: "win"}
    attach_previous_round_context(packages)
    assert packages[2]["previous_round_context"] == {
        "round_no": 7,
        "result": "win",
        "economy": {"recent_results": [
            {"round_no": 7, "result": "win"}, {"round_no": 6, "result": "loss"},
        ]},
    }


def test_disagreeing_or_missing_readings_stay_unknown() -> None:
    disagree = [package(2, (1, 0), "win"), package(3, (1, 1))]
    assert 2 not in round_results(disagree)
    jump = [package(2, (1, 0)), package(3, (3, 0))]
    assert 2 not in round_results(jump)
    unread = [package(2, None), package(3, None)]
    attach_previous_round_context(unread)
    assert unread[1]["previous_round_context"] is None
