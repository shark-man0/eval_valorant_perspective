"""A rule judged over the whole Match: single fights are scenes, the Match has one verdict."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from valorant_ai_coach.non_video.features import NonVideoFeatures
from valorant_ai_coach.resources import resource_path
from valorant_ai_coach.rules.aggregator import EvaluationAggregator
from valorant_ai_coach.rules.match_verdict import (
    keep_scenes_separate,
    match_scene_rule_ids,
    match_verdicts,
    verdict_label_counts,
)
from valorant_ai_coach.rules.temporal_contract import TemporalPolicyTable
from valorant_ai_coach.schema_validation import ContractValidationError
from valorant_ai_coach.storage.repository import SQLiteRepository
from valorant_ai_coach.ui.view_model import format_match_summary, match_verdict_view

POLICIES = TemporalPolicyTable.load()
SCENES = match_scene_rule_ids(POLICIES)


def rules_config() -> dict[str, Any]:
    return json.loads(
        resource_path("config/valorant_evaluation_rules_v4.json").read_text(encoding="utf-8")
    )


def scene(
    round_no: int, label: str, start: float | None = None, *, rule: str = "AIM-01",
    confidence: float = 0.8, end: float | None = None,
) -> dict[str, Any]:
    start = round_no * 100.0 if start is None else start
    scored = label != "unscored"
    return {
        "evaluation_id": f"{rule}-{round_no}-{start}-{label}",
        "clip_id": f"clip-{rule}-{round_no}-{start}" if scored else None,
        "round_no": round_no,
        "primary_rule_id": rule,
        "related_rule_ids": [],
        "label": label,
        "decision_source": "llm",
        "fact_refs": [],
        "concept_tags": ["head_level"],
        "title": "場面",
        "reason": f"R{round_no} の場面",
        "improvement": "頭の高さに合わせる" if label == "improve" else None,
        "confidence": confidence,
        "evidence": [],
        "evidence_range": {"start_sec": start, "end_sec": end or start + 2} if scored else None,
        "display_clip": {"start_sec": start - 4, "end_sec": start + 4} if scored else None,
        "missing_information": [] if scored else ["照準が見えない"],
        "unscored_reason_code": None if scored else "missing_visual_evidence",
    }


def only(rows: list[dict[str, Any]]) -> dict[str, Any]:
    (verdict,) = match_verdicts(POLICIES, rows)
    return verdict


def test_only_the_match_level_rule_has_scenes() -> None:
    assert {"AIM-01"} == SCENES
    assert match_verdicts(POLICIES, [scene(1, "improve", rule="AIM-02")]) == []


def test_one_fight_never_makes_a_verdict() -> None:
    verdict = only([scene(1, "improve")])
    assert (verdict["label"], verdict["status"]) == ("unscored", "too_few_scenes")
    assert verdict["scene_counts"] == {"good": 0, "improve": 1, "unscored": 0}


def test_many_fights_of_few_rounds_do_not_speak_for_the_match() -> None:
    rows = [scene(1, "improve", 100 + 20 * i) for i in range(5)] + [scene(2, "improve")]
    assert only(rows)["status"] == "too_few_scenes"


@pytest.mark.parametrize(
    ("improve", "good", "label", "status"),
    [
        (5, 5, "improve", "judged"),  # the limit itself counts
        (4, 6, None, "between"),
        (3, 7, None, "between"),
        (2, 8, "good", "judged"),
        (0, 3, "good", "judged"),
        (3, 0, "improve", "judged"),
    ],
)
def test_the_share_of_improve_scenes_decides(
    improve: int, good: int, label: str | None, status: str
) -> None:
    labels = ["improve"] * improve + ["good"] * good
    verdict = only([scene(index + 1, value) for index, value in enumerate(labels)])
    assert (verdict["label"], verdict["status"]) == (label, status)


def test_unscored_scenes_are_reported_but_do_not_move_the_share() -> None:
    rows = [scene(n, "good") for n in (1, 2, 3)] + [scene(n, "unscored") for n in range(4, 12)]
    verdict = only(rows)
    assert verdict["label"] == "good" and verdict["improve_share"] == 0
    assert verdict["scene_counts"]["unscored"] == 8
    assert verdict["judged_rounds"] == [1, 2, 3]


def test_rows_of_one_fight_are_one_scene_and_a_contradiction_is_not_judged() -> None:
    same = [scene(1, "improve", 100), scene(1, "improve", 101.5)]
    assert only(same)["scene_counts"]["improve"] == 1
    split = [scene(1, "improve", 100), scene(1, "good", 101)]
    assert only(split)["scene_counts"] == {"good": 0, "improve": 0, "unscored": 1}
    apart = [scene(1, "improve", 100), scene(1, "improve", 110)]
    assert only(apart)["scene_counts"]["improve"] == 2


def test_examples_have_the_label_of_the_verdict_and_are_limited() -> None:
    rows = [scene(n, "improve", confidence=0.6 + n / 100) for n in range(1, 6)]
    rows += [scene(n, "good", confidence=0.99) for n in range(6, 9)]
    verdict = only(rows)
    assert verdict["example_evaluation_ids"] == [
        rows[index]["evaluation_id"] for index in (4, 3, 2)
    ]
    assert only(list(reversed(rows))) == verdict


@pytest.mark.parametrize(
    "change",
    [
        {"min_scenes": 0},
        {"min_rounds": True},
        {"improve_if_share_at_least": 0.2},
        {"improve_if_share_at_least": 1.5},
        {"good_if_share_at_most": -0.1},
        {"good_if_share_at_most": None},
    ],
)
def test_a_wrong_policy_is_refused(change: dict[str, Any]) -> None:
    config = rules_config()
    rule = next(item for item in config["rules"] if item["id"] == "AIM-01")
    rule["aggregation_policy"]["match_verdict"].update(change)
    with pytest.raises(ContractValidationError, match="AIM-01"):
        TemporalPolicyTable.from_config(config)


def test_only_a_match_level_rule_may_have_the_policy() -> None:
    config = rules_config()
    rules = {item["id"]: item for item in config["rules"]}
    rules["AIM-02"]["aggregation_policy"]["match_verdict"] = deepcopy(
        rules["AIM-01"]["aggregation_policy"]["match_verdict"]
    )
    with pytest.raises(ContractValidationError, match="AIM-02"):
        TemporalPolicyTable.from_config(config)


def test_the_limits_come_from_the_config() -> None:
    config = rules_config()
    rule = next(item for item in config["rules"] if item["id"] == "AIM-01")
    rule["aggregation_policy"]["match_verdict"]["improve_if_share_at_least"] = 0.3
    rows = [scene(n, "improve" if n < 4 else "good") for n in range(1, 11)]
    assert only(rows)["label"] is None
    (verdict,) = match_verdicts(TemporalPolicyTable.from_config(config), rows)
    assert verdict["label"] == "improve"


def test_scenes_are_not_linked_to_other_rules() -> None:
    rows = [scene(1, "improve"), scene(1, "improve", rule="AIM-02")]
    rows[0]["related_rule_ids"] = ["AIM-03"]
    rows[1]["related_rule_ids"] = ["AIM-01", "AIM-03"]
    keep_scenes_separate(rows, SCENES)
    assert [row["related_rule_ids"] for row in rows] == [[], ["AIM-03"]]


def test_the_aggregator_keeps_every_fight_of_a_counted_rule() -> None:
    aggregator = EvaluationAggregator(rules_config(), {"dedup_groups": {}})
    rows = [scene(1, "improve", start) for start in (100, 101, 110, 130)]
    others = [scene(1, "improve", start, rule="AIM-02") for start in (100, 110)]
    kept = aggregator.aggregate([*rows, *others])
    assert [row["primary_rule_id"] for row in kept].count("AIM-01") == 3
    assert [row["primary_rule_id"] for row in kept].count("AIM-02") == 1


def match_rows() -> list[dict[str, Any]]:
    return [
        *(scene(n, "improve") for n in (1, 2, 3)), scene(4, "good"),
        scene(5, "good", 520, rule="AIM-02"),
    ]


def test_the_rule_is_counted_once_per_match() -> None:
    rows = match_rows()
    assert verdict_label_counts(rows, match_verdicts(POLICIES, rows), SCENES) == {
        "good": 1, "improve": 1, "unscored": 0,
    }
    between = [scene(n, "improve" if n < 4 else "good") for n in range(1, 11)]
    assert set(
        verdict_label_counts(between, match_verdicts(POLICIES, between), SCENES).values()
    ) == {0}


def test_statistics_and_search_tell_scenes_from_evaluations(tmp_path: Path) -> None:
    repository = SQLiteRepository(tmp_path / "app.db")
    repository.create_match("M-1", tmp_path / "match.mp4", metadata={}, status="completed")
    for number in range(1, 6):
        repository.save_analysis_result({
            "schema_version": "3.0", "analysis_id": f"a{number}", "match_id": "M-1",
            "round_no": number,
            "evaluations": [row for row in match_rows() if row["round_no"] == number],
        })
    features = NonVideoFeatures(repository)
    stats = features.statistics()
    assert stats["counts"] == {"good": 1, "improve": 1, "unscored": 0}
    assert stats["by_rule"] == {"AIM-01": 1, "AIM-02": 1}
    assert stats["by_improve_rule"] == {"AIM-01": 1}
    assert sum(stats["by_day"].values()) == 2
    found = features.search(match_id="M-1")
    assert {row["primary_rule_id"] for row in found if row["match_scene"]} == {"AIM-01"}
    summary = features.summarize(found)
    assert summary["counts"] == stats["counts"] and summary["by_rule"] == stats["by_rule"]


def test_the_card_shows_counts_examples_and_their_clips() -> None:
    rows = {row["evaluation_id"]: row for row in match_rows()}
    first = next(iter(rows.values()))
    first["clip"] = {"file_path": "/clips/one.mp4"}
    card = match_verdict_view(only(list(rows.values())), rows, item="ヘッドライン維持",
                              category="Aim")
    assert card is not None
    assert (card.label, card.round_no, card.confidence) == ("improve", None, None)
    assert "4 Round の 4 場面" in card.situation and "75%" in card.reason
    assert len(card.evidence) == 3 and card.evidence[0].startswith("Round 1 01:40")
    assert card.improvement is not None
    assert card.improvement.splitlines()[:2] == [
        "代表の場面ごとの直し方", "Round 1 01:40  頭の高さに合わせる",
    ]
    assert len(card.improvement.splitlines()) == 4
    assert card.example_clips == (("Round 1 01:40 のクリップを再生", "/clips/one.mp4"),)
    few = match_verdict_view(only([scene(1, "improve")]), {}, item="x", category="Aim")
    assert few is not None and few.label == "unscored" and few.missing_information
    between = [scene(n, "improve" if n < 4 else "good") for n in range(1, 11)]
    assert match_verdict_view(only(between), {}, item="x", category="Aim") is None


def test_the_summary_counts_the_verdict_and_not_its_scenes() -> None:
    rows = match_rows()
    value = {
        "completeness": {"status": "unverifiable"},
        "rounds": [{"status": "included",
                    "label_counts": {"good": 2, "improve": 3, "unscored": 0}}],
        "rules": [
            {"rule_id": "AIM-01", "counts": {"good": 1, "improve": 3, "unscored": 0}},
            {"rule_id": "AIM-02", "counts": {"good": 1, "improve": 0, "unscored": 0}},
        ],
        "evaluations": rows,
        "match_verdicts": match_verdicts(POLICIES, rows),
    }
    text = format_match_summary(value)
    assert "GOOD 1 / IMPROVE 1 / UNSCORED 0" in text
    assert "試合全体の判定: AIM-01 IMPROVE（4 Round の 4 場面のうち、良い 1・改善したい 3）" in text
