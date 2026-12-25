from __future__ import annotations

import json
from pathlib import Path

import pytest

from valorant_ai_coach.application import MockCoachAdapter, RoundAnalyzer
from valorant_ai_coach.facts import FactBuilder
from valorant_ai_coach.models import RuleCandidate
from valorant_ai_coach.resources import resource_path
from valorant_ai_coach.rules import DeterministicRuleEngine, RuleSelector
from valorant_ai_coach.schema_validation import ContractValidationError, SchemaValidator

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def analyzer() -> RoundAnalyzer:
    return RoundAnalyzer(
        fact_builder=FactBuilder(),
        selector=RuleSelector(resource_path("config/rule_trigger_registry_v2.json")),
        rule_engine=DeterministicRuleEngine(),
        coach=MockCoachAdapter(),
        validator=SchemaValidator(),
    )


def load_case(case_id: str) -> dict[str, object]:
    path = ROOT / "tests" / "cases" / case_id / "input.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_good_and_improve_can_coexist_in_one_round(analyzer: RoundAnalyzer) -> None:
    result = analyzer.analyze(load_case("TC-029"))
    assert [(item["primary_rule_id"], item["label"]) for item in result.output["evaluations"]] == [
        ("AIM-02", "good"),
        ("DEC-01", "improve"),
    ]
    assert result.deterministic_decisions["AIM-02"]["label"] == "good"


def test_normal_round_has_no_candidates_or_evaluations(analyzer: RoundAnalyzer) -> None:
    result = analyzer.analyze(load_case("TC-037"))
    assert result.candidates == ()
    assert result.output["evaluations"] == []


def test_missing_required_fact_becomes_unscored_not_excluded(
    analyzer: RoundAnalyzer,
) -> None:
    result = analyzer.analyze(load_case("TC-025"))
    assert "INFO-03" in {candidate.rule_id for candidate in result.candidates}
    evaluation = result.output["evaluations"][0]
    assert evaluation["label"] == "unscored"
    assert evaluation["display_clip"] is None
    assert evaluation["missing_information"]


@pytest.mark.parametrize(
    ("case_id", "forbidden"),
    [("TC-031", "ROLE-06"), ("TC-036", "ROLE-02")],
)
def test_role_mismatch_is_not_a_candidate(
    analyzer: RoundAnalyzer, case_id: str, forbidden: str
) -> None:
    result = analyzer.analyze(load_case(case_id))
    assert forbidden not in {candidate.rule_id for candidate in result.candidates}


def test_round_boundary_rejects_coach_that_overrides_deterministic_label() -> None:
    mock = MockCoachAdapter()

    class ConflictingCoach:
        @staticmethod
        def evaluate(*args: object, **kwargs: object) -> dict[str, object]:
            value = mock.evaluate(*args, **kwargs)  # type: ignore[arg-type]
            evaluation = value["evaluations"][0]
            evaluation["label"] = "improve"
            evaluation["improvement"] = "決定論的基準と異なる出力"
            return value

    value = RoundAnalyzer(
        fact_builder=FactBuilder(),
        selector=RuleSelector(resource_path("config/rule_trigger_registry_v2.json")),
        rule_engine=DeterministicRuleEngine(),
        coach=ConflictingCoach(),  # type: ignore[arg-type]
        validator=SchemaValidator(),
    )
    with pytest.raises(ContractValidationError, match="決定論的判定と一致"):
        value.analyze(load_case("TC-006"))


def test_a_round_may_have_every_rule_and_every_scene_of_a_match_rule() -> None:
    """Several coach calls are joined into one output, with up to four AIM-01 scenes."""
    rules = json.loads(
        resource_path("config/valorant_evaluation_rules_v4.json").read_text(encoding="utf-8")
    )["rules"]

    class EveryRule(RuleSelector):
        def select(self, round_package: dict[str, object]) -> list[RuleCandidate]:
            return [RuleCandidate(rule["id"], "important", "round", "llm") for rule in rules]

    class NoDecision(DeterministicRuleEngine):
        def evaluate(self, *args: object, **kwargs: object) -> None:
            return None

    class ThoroughCoach:
        calls = 0

        def evaluate(self, package: dict[str, object], rule_ids: list[str],
                     **kwargs: object) -> dict[str, object]:
            self.calls += 1
            names = [name for rule_id in rule_ids
                     for name in [rule_id] * (4 if rule_id == "AIM-01" else 1)]
            return {
                "schema_version": "3.0", "analysis_id": f"a-{self.calls}",
                "match_id": package["match_id"], "round_no": package["round_no"],
                "evaluations": [{
                    "evaluation_id": f"e-{self.calls}-{number}", "clip_id": None,
                    "primary_rule_id": name, "related_rule_ids": [], "label": "unscored",
                    "decision_source": "llm", "fact_refs": [], "concept_tags": ["tag"],
                    "title": "題", "situation": "場面", "reason": "理由", "improvement": None,
                    "confidence": 0.5, "evidence": [], "evidence_range": None,
                    "display_clip": None, "missing_information": ["不足"],
                    "unscored_reason_code": "other",
                } for number, name in enumerate(names)],
            }

    coach = ThoroughCoach()
    result = RoundAnalyzer(
        fact_builder=FactBuilder(),
        selector=EveryRule(resource_path("config/rule_trigger_registry_v2.json")),
        rule_engine=NoDecision(),
        coach=coach,  # type: ignore[arg-type]
        validator=SchemaValidator(),
    ).analyze(load_case("TC-006"))
    assert coach.calls == 3
    assert len(result.output["evaluations"]) == len(rules) + 3
