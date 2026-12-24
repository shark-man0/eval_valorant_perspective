"""Result view-model contract tests (Qt-free)."""

from __future__ import annotations

import json
import math
from dataclasses import replace
from datetime import timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from valorant_ai_coach.resources import resource_path
from valorant_ai_coach.rules import MockEvaluator
from valorant_ai_coach.settings import AppSettings, SettingsStore
from valorant_ai_coach.ui.backend import BackendFacade
from valorant_ai_coach.ui.contracts import EvaluationView, RoundPartitionView, SourceJump
from valorant_ai_coach.ui.view_model import (
    clip_status,
    display_count_note,
    evidence_moment,
    filter_evaluations,
    format_clock,
    format_match_summary,
    history_label,
    initial_label_filter,
    label_counts,
    local_time_text,
    parse_time_range,
    result_video_note,
    source_jumps,
    time_range_text,
)
from valorant_ai_coach.ui.wording import (
    completeness_text,
    fact_name,
    fact_names,
    incomplete_reason_text,
    readable_text,
    unscored_reason_text,
)


def view(
    label: str = "good",
    *,
    evaluation_id: str = "e1",
    category: str = "Aim",
    round_no: int | None = 1,
    needs_review: bool = False,
    clip_path: str | None = None,
) -> EvaluationView:
    return EvaluationView(
        evaluation_id=evaluation_id,
        label=label,
        title="t",
        rule_id="AIM-02",
        related_rule_ids=(),
        situation="s",
        evidence=(),
        missing_information=("x",) if label == "unscored" else (),
        reason="r",
        improvement="i" if label == "improve" else None,
        confidence=0.9,
        category=category,
        round_no=round_no,
        requires_round_context=False,
        decision_source="deterministic",
        clip_path=clip_path,
        needs_review=needs_review,
        unscored_reason_code="low_confidence" if label == "unscored" else None,
    )


SAMPLE = (
    view("good", evaluation_id="g1", category="Aim", round_no=1),
    view("improve", evaluation_id="i1", category="Move", round_no=1, needs_review=True),
    view("improve", evaluation_id="i2", category="Aim", round_no=2),
    view("unscored", evaluation_id="u1", category="Aim", round_no=2),
    view("unscored", evaluation_id="u2", category="Move", round_no=None),
)


def ids(items: list[EvaluationView]) -> list[str]:
    return [item.evaluation_id for item in items]


# --- counts -------------------------------------------------------------------------------


def test_label_counts_partition_every_evaluation() -> None:
    counts = label_counts(SAMPLE)
    assert counts == {"good": 1, "improve": 2, "unscored": 2}
    assert sum(counts.values()) == len(SAMPLE)


def test_label_counts_of_nothing_are_zero() -> None:
    assert label_counts(()) == {"good": 0, "improve": 0, "unscored": 0}


# --- filters ------------------------------------------------------------------------------


def test_default_filter_shows_scored_only_and_never_unscored() -> None:
    assert ids(filter_evaluations(SAMPLE)) == ["g1", "i1", "i2"]


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("good", ["g1"]),
        ("improve", ["i1", "i2"]),
        ("unscored", ["u1", "u2"]),
        ("review", ["i1"]),
        ("all", ["g1", "i1", "i2", "u1", "u2"]),
        ("scored", ["g1", "i1", "i2"]),
        ("not-a-label", []),
    ],
)
def test_label_filters(label: str, expected: list[str]) -> None:
    assert ids(filter_evaluations(SAMPLE, label=label)) == expected


def test_category_and_round_filters_combine_with_the_label_filter() -> None:
    assert ids(filter_evaluations(SAMPLE, label="all", category="Aim")) == ["g1", "i2", "u1"]
    assert ids(filter_evaluations(SAMPLE, label="all", round_no=2)) == ["i2", "u1"]
    assert ids(filter_evaluations(SAMPLE, label="improve", category="Aim", round_no=2)) == ["i2"]
    assert filter_evaluations(SAMPLE, label="good", category="Move") == []


def test_filtering_neither_mutates_nor_reorders_nor_alters_evaluations() -> None:
    before = tuple(SAMPLE)
    shown = filter_evaluations(SAMPLE, label="all")
    assert tuple(SAMPLE) == before
    assert shown == list(SAMPLE)
    assert all(a is b for a, b in zip(shown, SAMPLE, strict=True))


def test_filtered_counts_never_exceed_the_total() -> None:
    total = label_counts(SAMPLE)
    for label in ("good", "improve", "unscored"):
        assert len(filter_evaluations(SAMPLE, label=label)) == total[label]


# --- timestamp / clip presentation --------------------------------------------------------


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(0, "00:00"), (59.4, "00:59"), (60, "01:00"), (3725, "62:05"), (-3, "00:00")],
)
def test_format_clock(seconds: float, text: str) -> None:
    assert format_clock(seconds) == text


def test_time_range_is_parsed_only_from_a_usable_stored_range() -> None:
    assert parse_time_range({"start_sec": 30, "end_sec": 31.5}) == (30.0, 31.5)
    assert parse_time_range({"start_sec": 5, "end_sec": 5}) == (5.0, 5.0)
    for bad in (
        None,
        {},
        "30-31",
        {"start_sec": 31, "end_sec": 30},
        {"start_sec": True, "end_sec": 3},
        {"start_sec": "1", "end_sec": 3},
        {"start_sec": math.nan, "end_sec": 3},
        {"start_sec": 1, "end_sec": math.inf},
        {"start_sec": 1},
    ):
        assert parse_time_range(bad) is None


def test_time_range_text() -> None:
    assert time_range_text(None) is None
    assert time_range_text((30.0, 31.5)) == "00:30–00:32（30.0–31.5秒）"


def test_clip_status_never_claims_a_clip_that_is_not_stored() -> None:
    assert clip_status(view("good", clip_path="/c/a.mp4")) == "クリップあり"
    assert clip_status(view("improve")) == "クリップなし"
    assert "評価対象外" in clip_status(view("unscored"))
    assert clip_status(replace(view("unscored"), clip_path="/c/a.mp4")) == "クリップあり"


# --- backend mapping from stored output ----------------------------------------------------


class MemoryCredentials:
    def get_password(self, _service: str, _username: str) -> str | None:
        return None

    def set_password(self, _service: str, _username: str, _password: str) -> None:
        return None

    def delete_password(self, _service: str, _username: str) -> None:
        return None


def stored_result(tmp_path: Path, case_id: str, match_id: str) -> Any:
    store = SettingsStore(tmp_path / "settings.json", credential_backend=MemoryCredentials())
    store.save(AppSettings.defaults(tmp_path))
    backend = BackendFacade(store)
    package = json.loads(
        resource_path(f"tests/cases/{case_id}/input.json").read_text(encoding="utf-8")
    )
    package["match_id"] = match_id
    package["source_video"]["path"] = str(tmp_path / "match.mp4")
    repository = backend.services.repository
    repository.create_match(
        match_id, package["source_video"]["path"], {"duration_sec": 120}, "completed"
    )
    repository.save_round_package(package)
    repository.save_analysis_result(MockEvaluator().evaluate(package))
    return backend.get_match_result(match_id), package


def test_scored_evaluations_expose_facts_and_the_stored_time_range(tmp_path: Path) -> None:
    result, package = stored_result(tmp_path, "TC-029", "M-VM-1")
    window = package["round_window"]
    assert result.evaluations
    for item in result.evaluations:
        assert item.label in {"good", "improve"}
        assert item.fact_refs
        assert item.time_range is not None
        start, end = item.time_range
        assert window["start_sec"] <= start <= end <= window["end_sec"]


def test_header_counts_equal_the_evaluations_actually_listed(tmp_path: Path) -> None:
    for case_id, match_id in (("TC-029", "M-VM-2"), ("TC-025", "M-VM-3")):
        result, _ = stored_result(tmp_path / case_id, case_id, match_id)
        counts = label_counts(result.evaluations)
        assert (result.good_count, result.improve_count, result.unscored_count) == (
            counts["good"],
            counts["improve"],
            counts["unscored"],
        )


def test_unscored_evaluation_carries_no_clip_improvement_or_time_range(tmp_path: Path) -> None:
    result, _ = stored_result(tmp_path, "TC-025", "M-VM-4")
    unscored = [item for item in result.evaluations if item.label == "unscored"]
    assert unscored
    for item in unscored:
        assert item.clip_path is None
        assert item.improvement is None
        assert item.time_range is None
        assert item.missing_information
        assert item.unscored_reason_code


def test_missing_provenance_stays_empty_instead_of_being_invented(tmp_path: Path) -> None:
    backend = BackendFacade.__new__(BackendFacade)
    backend._rule_category = {}
    backend._round_context = {}
    mapped = backend._evaluation_view({"evaluation_id": "x", "label": "good", "confidence": 0.9})
    assert mapped.fact_refs == ()
    assert mapped.time_range is None
    assert mapped.clip_path is None


def test_history_shows_local_time_and_the_kind_of_analysis() -> None:
    japan = timezone(timedelta(hours=9))
    assert local_time_text("2026-12-22T18:30:05+00:00", japan) == "2026-12-23 03:30:05"
    assert local_time_text("2026-12-22T18:30:05", japan) == "2026-12-23 03:30:05"  # stored as UTC
    assert local_time_text("unknown", japan) == "unknown"
    assert history_label({}) == history_label(None) == ""
    assert history_label({"qualification": "development_only"}) == "[開発用] "
    assert history_label({"analysis_origin": "timeline_experimental_v1"}) == "[試験中] "


def test_a_match_without_scores_opens_on_its_unscored_evaluations() -> None:
    assert initial_label_filter([]) == "scored"
    assert initial_label_filter([view("unscored")]) == "unscored"
    assert initial_label_filter([view("unscored"), view("improve")]) == "scored"


# --- jump to the source recording ---------------------------------------------------------


def partition(start_sec: float, *, practical: bool = False) -> RoundPartitionView:
    return RoundPartitionView(3, start_sec, start_sec + 90, "confirmed", "confirmed", (), practical)


def test_the_jump_uses_the_raw_start_of_the_evidence_range_not_the_display_clip() -> None:
    row = {
        "evidence_range": {"start_sec": 754.321, "end_sec": 756.0},
        "display_clip": {"start_sec": 749.0, "end_sec": 761.0},
        "evidence": [{"time_sec": 755.0}],
    }
    assert evidence_moment(row) == 754.321
    assert source_jumps(row, partition(700.0)) == (
        SourceJump("元動画で根拠の場面を見る（12:34）", 754.321),
    )


@pytest.mark.parametrize("bad_range", [
    None, {"start_sec": 31, "end_sec": 30}, {"start_sec": math.nan, "end_sec": 3},
    {"start_sec": -5, "end_sec": 3}, {"start_sec": "1", "end_sec": 3},
])
def test_an_unusable_range_falls_back_to_the_earliest_usable_evidence_time(
    bad_range: object,
) -> None:
    times = [{"time_sec": value} for value in (40.5, 12.25, -1, math.inf, True, None)]
    assert evidence_moment({"evidence_range": bad_range, "evidence": times}) == 12.25
    assert evidence_moment({"evidence_range": bad_range, "evidence": []}) is None


def test_without_evidence_the_jump_is_the_start_of_the_round_and_says_so() -> None:
    row = {"evidence_range": None, "evidence": []}
    assert source_jumps(row, partition(492.5)) == (
        SourceJump("元動画で Round 3 の始まりを見る（08:12）", 492.5),
    )
    assert "区間 3 の始まり" in source_jumps(row, partition(5.0, practical=True))[0].text
    assert source_jumps(row) == ()
    assert source_jumps(row, partition(math.nan)) == ()


def test_stored_results_carry_their_jumps_and_fact_names(tmp_path: Path) -> None:
    result, package = stored_result(tmp_path, "TC-029", "M-VM-5")
    for item in result.evaluations:
        assert item.time_range is not None
        assert [jump.time_sec for jump in item.source_jumps] == [item.time_range[0]]
        assert item.fact_names
        assert not set(item.fact_names) & {
            fact["key"] for fact in package["deterministic_facts"]
        }
    result, package = stored_result(tmp_path / "unscored", "TC-025", "M-VM-6")
    unscored = [item for item in result.evaluations if item.label == "unscored"]
    assert [jump.time_sec for item in unscored for jump in item.source_jumps] == [
        package["round_window"]["start_sec"]
    ] * len(unscored)


# --- wording ------------------------------------------------------------------------------


def test_every_stored_code_shown_on_the_screen_has_wording() -> None:
    from valorant_ai_coach.application.match_aggregation import COMPLETENESS_BLOCKING

    schema = json.loads(
        resource_path("schemas/ai_coach_output_schema_v3.json").read_text(encoding="utf-8")
    )
    codes = schema["$defs"]["evaluation"]["properties"]["unscored_reason_code"]["enum"]
    assert all(unscored_reason_text(code) != code for code in codes if code)
    assert all(incomplete_reason_text(code) != code for code in COMPLETENESS_BLOCKING)
    assert all(
        completeness_text(code) != code
        for code in ("verified_complete", "incomplete", "unverifiable")
    )
    registry = json.loads(
        resource_path("config/rule_trigger_registry_v2.json").read_text(encoding="utf-8")
    )
    for rule in registry["rules"].values():
        keys = [item["fact_key"] for item in rule.get("required_state_predicates", [])]
        assert all(fact_name(key) != key for key in (*keys, *rule["supporting_fact_keys"]))


def test_fact_keys_in_a_stored_sentence_become_names_and_other_text_stays() -> None:
    assert readable_text("utility_available_count を観測できません") == (
        "残っているアビリティの数を観測できません"
    )
    assert readable_text("weapon を観測できません") == "武器を観測できません"
    assert readable_text("numbers_stateが不明") == "人数の状況が不明"
    gate = readable_text("round_timeline_not_complete:partial")
    assert gate == "ラウンド全体を観測できていません"
    for text in ("weapon swap", "my_numbers_state_x", "new_code を観測できません"):
        assert readable_text(text) == text
    assert unscored_reason_text("new_code") == "new_code"
    assert fact_names(("a", "b", "c", "x"), {"a": "weapon", "b": "side", "c": "weapon"}) == (
        "武器", "攻守",
    )


def test_the_match_summary_shows_neither_codes_nor_evaluation_ids() -> None:
    text = format_match_summary({
        "completeness": {
            "status": "incomplete", "rounds_not_evaluated": [2], "rounds_excluded_invalid": [],
            "blocking_reasons": ["round_not_evaluated", "round_number_gap"],
        },
        "rules": [{
            "rule_id": "ADV-01", "counts": {"good": 0, "improve": 0, "unscored": 1},
            "context_by_round": [{"missing_context": ["previous_round_context"]}],
        }],
        "evaluations": [{"evaluation_id": "abstain-M-20261223-000000-R1-ADV-01"}],
    })
    assert "abstain-" not in text
    assert "一部のラウンドが不完全です / 未評価 1 / 除外 0" in text
    assert "不完全の理由: 評価していないラウンドがある、ラウンド番号が飛んでいる" in text
    assert "足りない情報: 前のラウンドの情報" in text


def test_the_count_note_appears_only_when_some_evaluations_are_not_shown() -> None:
    assert display_count_note(5, 5) == ""
    assert "保存した47件のうち、代表の9件を出しています" in display_count_note(9, 47)


def test_the_video_area_says_why_it_is_empty_and_what_can_be_played() -> None:
    none = result_video_note(has_clips=False, has_jumps=True, source_found=True)
    assert "この試合にはクリップがありません" in none and "元動画の場面をここで再生" in none
    lost = result_video_note(has_clips=True, has_jumps=True, source_found=False)
    assert "元動画が見つからない" in lost and "根拠クリップをここで再生" in lost
    nothing = result_video_note(has_clips=False, has_jumps=True, source_found=False)
    assert "ここで再生します" not in nothing
