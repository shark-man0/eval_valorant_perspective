from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass, field
from pathlib import Path
from threading import Event
from typing import Any, Protocol

from valorant_ai_coach.facts import FactBuilder
from valorant_ai_coach.models import RuleCandidate
from valorant_ai_coach.rules import DeterministicRuleEngine, MockEvaluator, RuleSelector
from valorant_ai_coach.rules.match_verdict import keep_scenes_separate, match_scene_rule_ids
from valorant_ai_coach.rules.policy_runtime import (
    GATE_REPORT_ONLY,
    GateRecord,
    ProvisionalEvaluationPolicy,
    RoundTimelineGate,
    cap_display_clips,
    split_development_candidates,
)
from valorant_ai_coach.rules.temporal_contract import TemporalPolicyTable
from valorant_ai_coach.rules.temporal_scope import (
    AnalysisScope,
    TemporalScopeResolver,
    scope_round_package,
    validate_output_scope,
)
from valorant_ai_coach.schema_validation import (
    ContractValidationError,
    SchemaValidator,
    evaluated_rule_ids,
)


class RoundCoach(Protocol):
    def evaluate(
        self,
        round_package: dict[str, Any],
        candidate_rule_ids: list[str],
        *,
        frame_paths: list[Path] | None = None,
        deterministic_decisions: dict[str, dict[str, Any]] | None = None,
        analysis_scopes: dict[str, dict[str, Any]] | None = None,
        cancel_event: Event | None = None,
    ) -> dict[str, Any]: ...


class MockCoachAdapter:
    """Give the deterministic demo evaluator the same boundary as the API coach."""

    def __init__(self, evaluator: MockEvaluator | None = None) -> None:
        self.evaluator = evaluator or MockEvaluator()

    def evaluate(
        self,
        round_package: dict[str, Any],
        candidate_rule_ids: list[str],
        *,
        frame_paths: list[Path] | None = None,
        deterministic_decisions: dict[str, dict[str, Any]] | None = None,
        analysis_scopes: dict[str, dict[str, Any]] | None = None,
        cancel_event: Event | None = None,
    ) -> dict[str, Any]:
        del frame_paths, deterministic_decisions, analysis_scopes
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("AI評価がキャンセルされました")
        return self.evaluator.evaluate(round_package, candidate_rule_ids)


@dataclass(frozen=True, slots=True)
class RoundAnalysis:
    round_package: dict[str, Any]
    candidates: tuple[RuleCandidate, ...]
    deterministic_decisions: dict[str, dict[str, Any]]
    output: dict[str, Any]
    analysis_scopes: dict[str, AnalysisScope] = field(default_factory=dict)
    # How the Round was admitted: "confirmed" boundaries, "provisional_withheld"
    # (historical safe path, no scoring) or "provisional_partial" (opt-in #25 path).
    admission: str = "confirmed"
    timeline_gate: tuple[GateRecord, ...] = ()
    clip_adjustments: tuple[dict[str, Any], ...] = ()
    # One entry per coach call: its rules, evaluation count, uncovered rules and those of
    # them the coach gave no reason for.
    ai_calls: tuple[dict[str, Any], ...] = ()


def unjudged_candidates(analysis: RoundAnalysis) -> list[dict[str, Any]]:
    """Every candidate no evaluation names, with the coach's reason or ``None``.

    Empty for a coach that is not asked for reasons (the offline one).
    """
    if "not_evaluated" not in analysis.output:
        return []
    judged = evaluated_rule_ids(analysis.output["evaluations"])
    reasons = {str(item["rule_id"]): item for item in analysis.output["not_evaluated"]}
    return [
        {
            "rule_id": candidate.rule_id,
            "reason_code": reasons.get(candidate.rule_id, {}).get("reason_code"),
            "detail": reasons.get(candidate.rule_id, {}).get("detail"),
        }
        for candidate in analysis.candidates
        if candidate.rule_id not in judged
    ]


ADMISSION_CONFIRMED = "confirmed"
ADMISSION_PROVISIONAL_WITHHELD = "provisional_withheld"
ADMISSION_PROVISIONAL_PARTIAL = "provisional_partial"


# The coach contract (``MAX_RULES_PER_CALL`` in ai/coach.py): at most this many candidate
# rules per call.
COACH_RULES_PER_CALL = 20


class RoundAnalyzer:
    """Canonical Fact Builder -> selector -> Rule Engine -> coach flow."""

    def __init__(
        self,
        *,
        fact_builder: FactBuilder,
        selector: RuleSelector,
        rule_engine: DeterministicRuleEngine,
        coach: RoundCoach,
        validator: SchemaValidator,
        scope_resolver: TemporalScopeResolver | None = None,
        provisional_policy: ProvisionalEvaluationPolicy | None = None,
        round_timeline_gate: RoundTimelineGate | None = None,
    ) -> None:
        self.scope_resolver = scope_resolver or TemporalScopeResolver()
        # Both default to the historical behaviour: provisional Rounds are not scored
        # and the Round-timeline policy is reported only. Turning either on changes
        # evaluation semantics and is an approval item (#25, #31 §6-1).
        self.provisional_policy = provisional_policy
        # The Round-timeline gate always runs; by default it only reports (approved
        # 2026-11-17). The Match view recomputes the same report from stored rows.
        self.round_timeline_gate = round_timeline_gate or RoundTimelineGate(
            TemporalPolicyTable.load()
        )
        self.scene_rule_ids = match_scene_rule_ids(self.round_timeline_gate.policies)
        self.fact_builder = fact_builder
        self.selector = selector
        self.rule_engine = rule_engine
        self.coach = coach
        self.validator = validator

    def analyze(
        self, round_package: dict[str, Any], *, cancel_event: Event | None = None
    ) -> RoundAnalysis:
        self.validator.validate_round_package(round_package)
        # Development candidates are kept out of every scoring and storage step.
        round_package, _ = split_development_candidates(round_package)
        enriched = self.fact_builder.enrich(round_package)
        self.validator.validate_round_package(enriched)
        admission = ADMISSION_CONFIRMED
        uncertain = self.boundary_context_is_uncertain(enriched)
        if uncertain and (self.provisional_policy is None or not self.provisional_policy.enabled):
            # Persist and expose observed facts, but do not let an incomplete
            # round denominator become scored coaching. Individual rules may be
            # admitted later after proving independence from uncertain boundaries.
            output = {
                "schema_version": "3.0",
                "analysis_id": f"partial-{enriched['match_id']}-R{enriched['round_no']}",
                "match_id": enriched["match_id"],
                "round_no": enriched["round_no"],
                "evaluations": [],
            }
            self.validator.validate_ai_output(output, round_package=enriched)
            return RoundAnalysis(
                enriched, (), {}, output, {}, admission=ADMISSION_PROVISIONAL_WITHHELD
            )
        candidates = self.selector.select(enriched)
        if uncertain:
            admission = ADMISSION_PROVISIONAL_PARTIAL
            candidates = self._admit_provisional_candidates(candidates, enriched)
        candidate_ids = [candidate.rule_id for candidate in candidates]
        if uncertain and not candidates:
            output = {
                "schema_version": "3.0",
                "analysis_id": f"partial-{enriched['match_id']}-R{enriched['round_no']}",
                "match_id": enriched["match_id"],
                "round_no": enriched["round_no"],
                "evaluations": [],
            }
            self.validator.validate_ai_output(output, round_package=enriched)
            return RoundAnalysis(enriched, (), {}, output, {}, admission=admission)
        decisions: dict[str, dict[str, Any]] = {}
        for candidate in candidates:
            decision = self.rule_engine.evaluate(
                candidate.rule_id,
                enriched["deterministic_facts"],
                enriched["events"],
            )
            if decision is not None:
                serialized = asdict(decision)
                serialized["fact_refs"] = list(decision.fact_refs)
                serialized["missing_information"] = list(decision.missing_information)
                decisions[candidate.rule_id] = serialized
        scopes = {
            candidate.rule_id: self.scope_resolver.resolve(candidate, enriched)
            for candidate in candidates
        }
        if uncertain:
            # A deterministic decision may only cite facts inside its own event
            # window: the uncertain Round window must never become the evidence range.
            for rule_id in list(decisions):
                if not self._facts_inside_scope(decisions[rule_id], enriched, scopes[rule_id]):
                    del decisions[rule_id]
                    candidates = [c for c in candidates if c.rule_id != rule_id]
                    del scopes[rule_id]
            candidate_ids = [candidate.rule_id for candidate in candidates]
        bound_fact_ids = {
            str(ref) for decision in decisions.values() for ref in decision.get("fact_refs", [])
        }
        scoped_package, kept_frames = scope_round_package(
            enriched, list(scopes.values()), keep_fact_ids=bound_fact_ids
        )
        all_frame_paths = [Path(frame["path"]) for frame in enriched["frames"]]
        frame_paths = [all_frame_paths[index] for index in kept_frames]
        output, ai_calls = self._evaluate_in_batches(
            scoped_package,
            candidate_ids,
            frame_paths=frame_paths,
            deterministic_decisions=decisions,
            analysis_scopes={rule_id: scope.to_prompt() for rule_id, scope in scopes.items()},
            cancel_event=cancel_event,
        )
        keep_scenes_separate(output["evaluations"], self.scene_rule_ids)
        # Display length follows display_clip_policy; analysis ranges do not change.
        output, clip_adjustments = cap_display_clips(output, self.round_timeline_gate.policies)
        self.validator.validate_ai_output(
            output,
            round_package=enriched,
            candidate_rule_ids=set(candidate_ids),
        )
        validate_output_scope(output, scopes)
        output = self._deduplicate_same_basis_unscored(output)
        self.validator.validate_ai_output(
            output,
            round_package=enriched,
            candidate_rule_ids=set(candidate_ids),
        )
        self._validate_deterministic_authority(output, decisions)
        gate_records: tuple[GateRecord, ...] = ()
        if self.round_timeline_gate is not None:
            output, gate_records = self.round_timeline_gate.apply(output, enriched)
            if self.round_timeline_gate.mode != GATE_REPORT_ONLY and gate_records:
                self.validator.validate_ai_output(
                    output,
                    round_package=enriched,
                    candidate_rule_ids=set(candidate_ids),
                )
        return RoundAnalysis(
            enriched,
            tuple(candidates),
            decisions,
            output,
            scopes,
            admission=admission,
            timeline_gate=gate_records,
            clip_adjustments=clip_adjustments,
            ai_calls=ai_calls,
        )

    def _evaluate_in_batches(
        self,
        package: dict[str, Any],
        candidate_ids: list[str],
        *,
        frame_paths: list[Path],
        deterministic_decisions: dict[str, dict[str, Any]],
        analysis_scopes: dict[str, dict[str, Any]],
        cancel_event: Event | None,
    ) -> tuple[dict[str, Any], tuple[dict[str, Any], ...]]:
        """Every candidate is judged, ``COACH_RULES_PER_CALL`` at most in one coach call.

        Candidates keep their ranked order; each call gets only its own rules'
        decisions and scopes, and the evaluations are joined into one Round output.

        * A failed or cancelled call fails the whole Round: no partial output is
          returned, so nothing of the Round is saved and it is retried as a whole
          (the coach cache keeps calls that already succeeded).
        * An evaluation may only name rules of its own call, and a rule is the primary
          rule of at most one call's evaluations; anything else is a contract error.
        * A candidate no evaluation names is not filled in: it is reported per call
          as ``uncovered_rule_ids``. The coach's reasons for them are joined into the
          output's ``not_evaluated``; one without a reason is in ``unexplained_rule_ids``.
        """
        batches = [
            candidate_ids[index : index + COACH_RULES_PER_CALL]
            for index in range(0, len(candidate_ids), COACH_RULES_PER_CALL)
        ] or [[]]
        output: dict[str, Any] | None = None
        primary_batch: dict[str, int] = {}
        report: list[dict[str, Any]] = []
        for number, batch in enumerate(batches):
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("AI評価がキャンセルされました")
            part = self.coach.evaluate(
                package,
                batch,
                frame_paths=frame_paths,
                deterministic_decisions={
                    rule_id: deterministic_decisions[rule_id]
                    for rule_id in batch
                    if rule_id in deterministic_decisions
                },
                analysis_scopes={
                    rule_id: analysis_scopes[rule_id]
                    for rule_id in batch
                    if rule_id in analysis_scopes
                },
                cancel_event=cancel_event,
            )
            allowed = set(batch)
            named: set[str] = set()
            evaluations = list(part.get("evaluations", []))
            for evaluation in evaluations:
                primary = str(evaluation.get("primary_rule_id"))
                related = {str(rule_id) for rule_id in evaluation.get("related_rule_ids", [])}
                if primary not in allowed or not related <= allowed:
                    raise ContractValidationError(
                        f"AI評価の{number + 1}回目に、その回の候補でないルールがあります: "
                        f"{sorted(({primary} | related) - allowed)}"
                    )
                if primary_batch.setdefault(primary, number) != number:
                    raise ContractValidationError(f"同じルールが複数回の評価に出ました: {primary}")
                named |= {primary} | related
            uncovered = [rule_id for rule_id in batch if rule_id not in named]
            reasons = [
                item for item in part.get("not_evaluated", []) if item["rule_id"] in uncovered
            ]
            explained = {str(item["rule_id"]) for item in reasons}
            report.append(
                {
                    "call": number + 1,
                    "rule_ids": list(batch),
                    "evaluations": len(evaluations),
                    "uncovered_rule_ids": uncovered,
                    "unexplained_rule_ids": [
                        rule_id for rule_id in uncovered if rule_id not in explained
                    ],
                }
            )
            if output is None:
                output = part
            else:
                output["evaluations"] = [*output.get("evaluations", []), *evaluations]
                if "not_evaluated" in part:
                    output["not_evaluated"] = [*output.get("not_evaluated", []), *reasons]
        assert output is not None
        return output, tuple(report)

    def _admit_provisional_candidates(
        self, candidates: list[RuleCandidate], package: dict[str, Any]
    ) -> list[RuleCandidate]:
        """#25 opt-in: keep only self-contained rules pinned to an observed pivot."""
        assert self.provisional_policy is not None
        missing = [
            (float(item["start_sec"]), float(item["end_sec"]))
            for item in package.get("observation_quality", {}).get("missing_intervals", [])
        ]
        admitted: list[RuleCandidate] = []
        for candidate in candidates:
            if not self.provisional_policy.admits(candidate.rule_id):
                continue
            scope = self.scope_resolver.resolve(candidate, package)
            if scope.whole_round or not scope.windows or scope.missing_context:
                continue
            if any(
                low < gap_end and gap_start < high
                for low, high in scope.windows
                for gap_start, gap_end in missing
            ):
                continue
            admitted.append(candidate)
        return admitted

    @staticmethod
    def _facts_inside_scope(
        decision: dict[str, Any], package: dict[str, Any], scope: AnalysisScope
    ) -> bool:
        facts = {str(fact["fact_id"]): fact for fact in package.get("deterministic_facts", [])}
        for ref in decision.get("fact_refs", []):
            fact = facts.get(str(ref))
            if fact is None:
                return False
            if fact.get("time_range") is not None:
                start = float(fact["time_range"]["start_sec"])
                end = float(fact["time_range"]["end_sec"])
            elif fact.get("time_sec") is not None:
                start = end = float(fact["time_sec"])
            else:
                # A timeless fact (config, agent) is not evidence of *when*; it
                # cannot anchor an occurrence inside an uncertain Round.
                return False
            if not scope.contains(start, end):
                return False
        return True

    @staticmethod
    def boundary_context_is_uncertain(package: dict[str, Any]) -> bool:
        lifecycle = package.get("round_lifecycle")
        return lifecycle is not None and any(
            lifecycle[name]["status"] != "confirmed" for name in ("start", "end")
        )

    def _deduplicate_same_basis_unscored(self, output: dict[str, Any]) -> dict[str, Any]:
        """Merge only UNSCORED items that are demonstrably the same missing evidence.

        Scored examples still use their normal aggregation path. UNSCORED has no
        evidence_range/display_clip, so scene overlap cannot prove identity; require
        a configured dedup group plus identical reason code and non-empty fact refs.
        """

        value = deepcopy(output)
        evaluations = value.get("evaluations")
        if not isinstance(evaluations, list):
            return value
        groups = self.selector.registry.get("dedup_groups", {})
        for group in groups.values():
            members = {str(rule_id) for rule_id in group.get("members", [])}
            order = {
                str(rule_id): index
                for index, rule_id in enumerate(group.get("primary_order", []))
            }
            candidates = [
                item
                for item in evaluations
                if isinstance(item, dict)
                and item.get("label") == "unscored"
                and str(item.get("primary_rule_id")) in members
                and item.get("unscored_reason_code") is not None
                and item.get("fact_refs")
            ]
            clusters: dict[tuple[str, tuple[str, ...]], list[dict[str, Any]]] = {}
            for item in candidates:
                key = (
                    str(item["unscored_reason_code"]),
                    tuple(sorted(str(ref) for ref in item.get("fact_refs", []))),
                )
                clusters.setdefault(key, []).append(item)
            for cluster in clusters.values():
                if len(cluster) < 2:
                    continue
                primary = min(
                    cluster,
                    key=lambda item: order.get(str(item["primary_rule_id"]), len(order)),
                )
                related = [str(rule_id) for rule_id in primary.get("related_rule_ids", [])]
                for item in cluster:
                    if item is primary:
                        continue
                    for rule_id in [
                        str(item["primary_rule_id"]),
                        *[str(value) for value in item.get("related_rule_ids", [])],
                    ]:
                        if rule_id != primary["primary_rule_id"] and rule_id not in related:
                            related.append(rule_id)
                # Schema v3 allows at most two related rules. Do not deduplicate if
                # doing so would erase an existing rule identity.
                if len(related) > 2:
                    continue
                missing = [str(text) for text in primary.get("missing_information", [])]
                primary["confidence"] = min(float(item["confidence"]) for item in cluster)
                for item in cluster:
                    if item is primary:
                        continue
                    for text in item.get("missing_information", []):
                        text = str(text)
                        if text not in missing:
                            missing.append(text)
                primary["related_rule_ids"] = related
                primary["missing_information"] = missing
                removed = {id(item) for item in cluster if item is not primary}
                evaluations[:] = [item for item in evaluations if id(item) not in removed]
        return value

    @staticmethod
    def _validate_deterministic_authority(
        output: dict[str, Any], decisions: dict[str, dict[str, Any]]
    ) -> None:
        for rule_id, decision in decisions.items():
            evaluation = next(
                (
                    item
                    for item in output["evaluations"]
                    if item["primary_rule_id"] == rule_id
                    or rule_id in item.get("related_rule_ids", [])
                ),
                None,
            )
            if evaluation is None:
                raise ContractValidationError(
                    f"決定論的評価が出力から欠落しています: {rule_id}"
                )
            if evaluation["label"] != decision["label"]:
                raise ContractValidationError(
                    f"{rule_id} のlabelが決定論的判定と一致しません"
                )
            expected = set(decision.get("fact_refs", []))
            if not expected.issubset(evaluation["fact_refs"]):
                raise ContractValidationError(
                    f"{rule_id} の決定論的fact_refsが出力にありません"
                )
