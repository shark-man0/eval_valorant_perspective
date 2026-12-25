"""Reconstruct a conservative MatchAggregator view from canonical SQLite rows.

Only persisted Round Packages and evaluations are considered. No missing output,
expected Round number, temporal scope, confidence, or score is inferred.
"""
from __future__ import annotations

import json
from functools import lru_cache
from typing import Any

from valorant_ai_coach.resources import resource_path
from valorant_ai_coach.rules import RuleSelector
from valorant_ai_coach.rules.policy_runtime import ProvisionalAdmissionTable
from valorant_ai_coach.storage import SQLiteRepository

from .match_aggregation import (
    PROVISIONAL_WITHHELD_REASON,
    MatchAggregationError,
    MatchAggregator,
    RoundInput,
)
from .round_analyzer import RoundAnalyzer

_FULL_SET_MARKER = "full_post_dedup_v1"
# Checkpoint marker written only when the #25 opt-in policy produced the stored rows.
PROVISIONAL_PARTIAL_MARKER = "boundary_independent_v1"


def _provisional_rows_admissible(stored: list[dict[str, Any]]) -> bool:
    admissible = ProvisionalAdmissionTable.load().admissible_rule_ids()
    return all(
        str(row.get("primary_rule_id")) in admissible
        and all(str(rule) in admissible for rule in row.get("related_rule_ids", []) or [])
        for row in stored
    )


@lru_cache(maxsize=1)
def _selector() -> RuleSelector:
    registry = json.loads(
        resource_path("config/rule_trigger_registry_v2.json").read_text(encoding="utf-8")
    )
    return RuleSelector(registry)


def _stored_rule_ids(stored: list[dict[str, Any]]) -> frozenset[str]:
    return frozenset(
        str(rule_id)
        for row in stored
        for rule_id in (row.get("primary_rule_id"), *(row.get("related_rule_ids") or []))
    )


def _round_numbers(value: object) -> set[int]:
    if not isinstance(value, list):
        return set()
    return {
        number
        for number in value
        if isinstance(number, int) and not isinstance(number, bool) and number >= 1
    }


def _boundary_uncertain_or_invalid(package: dict[str, Any]) -> bool:
    """Malformed lifecycle must not crash history/JSON report read paths."""
    try:
        return RoundAnalyzer.boundary_context_is_uncertain(package)
    except (KeyError, TypeError, ValueError):
        return True


def aggregate_saved_match(repository: SQLiteRepository, match_id: str) -> dict[str, Any]:
    """Recalculate from stored rows and explicitly expose any unverifiable state.

    Output envelopes lost by SQLite's v1 row-wise storage are reconstructed solely
    for contract validation, using the same RESTORED envelope as Pipeline._restore_round.
    An absent evaluation is never reconstructed. A saved Round lacking a checkpoint
    and any evaluations is *not_evaluated*, not an assumed empty successful Round.
    """
    if repository.get_match(match_id) is None:
        raise KeyError(f"matchがありません: {match_id}")
    packages = repository.list_round_packages(match_id)
    evaluations = repository.list_evaluations(match_id)
    checkpoint_row = repository.get_job_checkpoint(match_id)
    checkpoint = (checkpoint_row or {}).get("checkpoint", {})
    if not isinstance(checkpoint, dict):
        checkpoint = {}
    completed = _round_numbers(checkpoint.get("completed_rounds"))
    failed = _round_numbers(checkpoint.get("failed_rounds"))
    inputs: list[RoundInput] = []
    seen: set[int] = set()
    # Whether every Round with stored evaluations had its rule candidates re-selected,
    # so each rule's time scope is the live one (otherwise the view says so).
    scopes_restored = True
    for package in packages:
        if not isinstance(package, dict) or package.get("match_id") != match_id:
            raise MatchAggregationError("保存済みRound Packageのmatch_idが不正です")
        round_no = package.get("round_no")
        if (
            isinstance(round_no, bool)
            or not isinstance(round_no, int)
            or round_no < 1
            or round_no in seen
        ):
            raise MatchAggregationError("保存済みRound Packageのround_noが不正です")
        seen.add(round_no)
        stored = repository.list_round_evaluations(match_id, round_no)
        reason: str | None = None
        output: dict[str, Any] | None = None
        if round_no in failed:
            reason = "失敗したRoundの保存済み評価は採用しません"
        elif _boundary_uncertain_or_invalid(package):
            if (
                stored
                and checkpoint.get("provisional_evaluation") == PROVISIONAL_PARTIAL_MARKER
                and "round_lifecycle" in package
                and _provisional_rows_admissible(stored)
            ):
                # #25 opt-in rows: only boundary-independent rules, recorded as such.
                output = {
                    "schema_version": "3.0",
                    "analysis_id": f"RESTORED-{match_id}-R{round_no}",
                    "match_id": match_id,
                    "round_no": round_no,
                    "evaluations": stored,
                }
                inputs.append(RoundInput(round_package=package, output=output))
                scopes_restored = False
                continue
            if stored:
                # A valid Practical Round with scores is a storage-contract violation.
                raise MatchAggregationError(
                    f"R{round_no}: 境界未確定または不正なのに採点済み評価が保存されています"
                )
            reason = PROVISIONAL_WITHHELD_REASON
        elif stored or round_no in completed:
            output = {
                "schema_version": "3.0",
                "analysis_id": f"RESTORED-{match_id}-R{round_no}",
                "match_id": match_id,
                "round_no": round_no,
                "evaluations": stored,
            }
            # The stored package is the enriched one, so selecting again yields the
            # live candidates; the aggregator resolves each rule's time scope from
            # them exactly as the live view does (as Pipeline._restore_round does).
            # Without this the stored view reported every scope as "unknown".
            candidates = tuple(_selector().select(package))
            candidate_ids = frozenset(c.rule_id for c in candidates)
            # Each stored rule was a candidate of the version that saved it, but the
            # triggers may have changed since. It stays a candidate; only its time scope
            # is lost. A rule that no longer exists is still a contract violation.
            older = (_stored_rule_ids(stored) & _selector().registry["rules"].keys()
                     ) - candidate_ids
            if older:
                scopes_restored = False
            inputs.append(
                RoundInput(
                    round_package=package,
                    output=output,
                    candidates=candidates,
                    candidate_rule_ids=candidate_ids | older,
                )
            )
            continue
        else:
            reason = "評価結果または完了チェックポイントがありません"
        if round_no in failed:
            reason = "保存済みRoundの解析失敗（詳細はジョブ診断に記録）"
        inputs.append(
            RoundInput(round_package=package, output=output, evaluation_failure=reason)
        )
    orphan = [
        str(row.get("evaluation_id", "unknown"))
        for row in evaluations
        if row.get("round_no") not in seen
    ]
    if orphan:
        raise MatchAggregationError(
            "対応するRound Packageのない評価が保存されています: "
            + ", ".join(sorted(orphan)[:8])
        )
    view = MatchAggregator().aggregate(
        inputs, match_id=match_id, expected_round_numbers=None
    ).to_dict()
    # On post-L5 data, reaching the UI budget cannot imply missing stored
    # records. Keep the measured per-rule counts/limit flags unchanged, but
    # remove the *legacy truncation* warning for this proven complete input.
    if checkpoint.get("canonical_evaluation_set") == _FULL_SET_MARKER:
        view["issues"] = [
            item for item in view["issues"]
            if item["code"] != "display_limit_reached"
        ]
    missing_failed = sorted(failed - seen)
    missing_completed = sorted(completed - seen)
    for code, missing, detail in (
        (
            "failed_round_package_missing",
            missing_failed,
            "失敗したRoundの保存済みPackageがありません",
        ),
        (
            "completed_round_package_missing",
            missing_completed,
            "完了記録のあるRoundの保存済みPackageがありません",
        ),
    ):
        if not missing:
            continue
        # Never infer the data of a Round whose existence is only checkpointed.
        completeness = view["completeness"]
        completeness["status"] = "incomplete"
        completeness["blocking_reasons"] = sorted(
            set(completeness["blocking_reasons"]) | {code}
        )
        view["issues"].extend({
            "code": code,
            "round_no": number,
            "rule_id": None,
            "evaluation_id": None,
            "detail": detail,
        } for number in missing)
    view["storage_provenance"] = {
        "source": "sqlite_recomputed",
        "saved_evaluation_set": (
            _FULL_SET_MARKER
            if checkpoint.get("canonical_evaluation_set") == _FULL_SET_MARKER
            else "legacy_or_unverified"
        ),
        "candidate_scopes_restored": scopes_restored,
        "missing_failed_round_packages": missing_failed,
        "missing_completed_round_packages": missing_completed,
    }
    return view
