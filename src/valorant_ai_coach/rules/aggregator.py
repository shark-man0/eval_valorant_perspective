from __future__ import annotations

from copy import deepcopy
from typing import Any


class EvaluationAggregator:
    def __init__(self, rule_config: dict[str, Any], trigger_registry: dict[str, Any]):
        self.rules = {item["id"]: item for item in rule_config["rules"]}
        self.groups = trigger_registry.get("dedup_groups", {})

    def aggregate(self, evaluations: list[dict[str, Any]]) -> list[dict[str, Any]]:
        ordered = sorted(
            (deepcopy(item) for item in evaluations),
            key=lambda item: (self._time(item), -float(item.get("confidence", 0))),
        )
        kept: list[dict[str, Any]] = []
        # A merged item cites the union of its members' facts, so it may not claim more than
        # its weakest member (D-1). Which member *represents* the group is still decided by the
        # strongest original confidence, so both are tracked apart from the stored value.
        strongest: dict[int, float] = {}
        weakest: dict[int, float] = {}
        for item in ordered:
            policy = self.rules.get(item["primary_rule_id"], {}).get("aggregation_policy", {})
            window = float(policy.get("deduplicate_same_rule_within_seconds", 0))
            # Scenes of a Match verdict are counted, so only rows of one fight are merged.
            counted = policy.get("match_verdict") is not None
            duplicate = next(
                (
                    existing
                    for existing in kept
                    if existing["primary_rule_id"] == item["primary_rule_id"]
                    and existing.get("label") == item.get("label")
                    and existing.get("_aggregation_scope") == item.get("_aggregation_scope")
                    and (
                        self._same_scene(existing, item)
                        or self._same_unscored_basis(existing, item)
                        if counted
                        else abs(self._time(existing) - self._time(item)) <= window
                    )
                ),
                None,
            )
            if duplicate:
                confidence = float(item["confidence"])
                floor = min(weakest[id(duplicate)], confidence)
                ceiling = max(strongest[id(duplicate)], confidence)
                self._merge_same_label(duplicate, item)
                survivor = duplicate
                if confidence > strongest[id(duplicate)]:
                    survivor = item
                    self._merge_same_label(survivor, duplicate)
                    kept[kept.index(duplicate)] = survivor
                survivor["confidence"] = floor
                weakest[id(survivor)], strongest[id(survivor)] = floor, ceiling
                continue
            kept.append(item)
            weakest[id(item)] = strongest[id(item)] = float(item["confidence"])
        for group in self.groups.values():
            members = set(group["members"])
            order = {rule_id: index for index, rule_id in enumerate(group["primary_order"])}
            merge_keys = list(
                dict.fromkeys(
                    (item.get("_aggregation_scope"), item.get("label"))
                    for item in kept
                    if item["primary_rule_id"] in members
                )
            )
            for scope, label in merge_keys:
                present = [
                    item
                    for item in kept
                    if item["primary_rule_id"] in members and item.get("label") == label
                    and item.get("_aggregation_scope") == scope
                ]
                removed_ids: set[int] = set()
                while present:
                    seed = present.pop(0)
                    if id(seed) in removed_ids:
                        continue
                    same_scene = [
                        item
                        for item in present
                        if id(item) not in removed_ids
                        and (
                            self._same_scene(seed, item)
                            or self._same_unscored_basis(seed, item)
                        )
                    ]
                    if not same_scene:
                        continue
                    cluster = [seed, *same_scene]
                    primary = min(
                        cluster,
                        key=lambda item: order.get(item["primary_rule_id"], len(order)),
                    )
                    # same rule as above: the union of facts is capped by the weakest member
                    primary["confidence"] = min(float(item["confidence"]) for item in cluster)
                    for item in cluster:
                        if item is primary:
                            continue
                        self._merge_same_label(primary, item)
                        related = list(primary.get("related_rule_ids", []))
                        related_ids = [item["primary_rule_id"], *item.get("related_rule_ids", [])]
                        for related_id in related_ids:
                            if (
                                related_id != primary["primary_rule_id"]
                                and related_id not in related
                                and len(related) < 2
                            ):
                                related.append(related_id)
                        primary["related_rule_ids"] = related
                        removed_ids.add(id(item))
                if removed_ids:
                    kept = [item for item in kept if id(item) not in removed_ids]
        # This is the canonical, *unbounded* set after legitimate deduplication.
        # UI and clip budgets must never affect what is persisted or counted.
        return kept

    def select_display_exemplars(
        self, evaluations: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Select a bounded UI-only sample without mutating the complete set."""
        return self._select_exemplars(evaluations, clip_only=False, clip_limit=0)

    def select_clip_exemplars(
        self, evaluations: list[dict[str, Any]], *, max_clips_per_rule: int = 3
    ) -> list[dict[str, Any]]:
        """Independent generation budget; never limits the stored evaluations."""
        if max_clips_per_rule < 0:
            raise ValueError("max_clips_per_rule must be non-negative")
        return self._select_exemplars(
            evaluations, clip_only=True, clip_limit=max_clips_per_rule
        )

    def _select_exemplars(
        self, evaluations: list[dict[str, Any]], *, clip_only: bool, clip_limit: int
    ) -> list[dict[str, Any]]:
        priorities = {"improve": 0, "good": 1, "unscored": 2}
        candidates = [
            index
            for index, item in enumerate(evaluations)
            if not clip_only or (
                item.get("label") in {"good", "improve"}
                and item.get("clip_id") is not None
                and item.get("display_clip") is not None
            )
        ]
        # Give scored/strong evidence precedence over UNSCORED, then preserve
        # chronology for equally important examples. Stable IDs break ties.
        candidates.sort(
            key=lambda index: (
                priorities.get(str(evaluations[index].get("label")), 3),
                -float(evaluations[index].get("confidence", 0.0)),
                self._time(evaluations[index]),
                str(evaluations[index].get("evaluation_id", "")),
            )
        )
        selected: set[int] = set()
        used: dict[str, int] = {}
        for index in candidates:
            item = evaluations[index]
            rule_id = str(item["primary_rule_id"])
            maximum = (
                clip_limit
                if clip_only
                else int(
                    self.rules.get(rule_id, {})
                    .get("aggregation_policy", {})
                    .get("max_display_exemplars_per_match", 3)
                )
            )
            if used.get(rule_id, 0) >= max(0, maximum):
                continue
            used[rule_id] = used.get(rule_id, 0) + 1
            selected.add(index)
        return [deepcopy(item) for index, item in enumerate(evaluations) if index in selected]

    @staticmethod
    def _merge_same_label(target: dict[str, Any], source: dict[str, Any]) -> None:
        """Retain supporting references when two same-label examples are combined."""
        fact_refs = list(target.get("fact_refs", []))
        for fact_ref in source.get("fact_refs", []):
            if fact_ref not in fact_refs:
                fact_refs.append(fact_ref)
        if fact_refs:
            target["fact_refs"] = fact_refs

        evidence_range = target.get("evidence_range") or {}
        start = float(evidence_range.get("start_sec", float("-inf")))
        end = float(evidence_range.get("end_sec", float("inf")))
        evidence = list(target.get("evidence", []))
        for item in source.get("evidence", []):
            timestamp = float(item.get("time_sec", float("nan")))
            if start <= timestamp <= end and item not in evidence and len(evidence) < 8:
                evidence.append(item)
        if evidence:
            target["evidence"] = evidence

        missing = list(target.get("missing_information", []))
        for item in source.get("missing_information", []):
            if item not in missing:
                missing.append(item)
        if missing:
            target["missing_information"] = missing

    @staticmethod
    def _same_unscored_basis(first: dict[str, Any], second: dict[str, Any]) -> bool:
        if first.get("label") != "unscored" or second.get("label") != "unscored":
            return False
        reason = first.get("unscored_reason_code")
        if reason is None or reason != second.get("unscored_reason_code"):
            return False
        first_refs = tuple(sorted(str(value) for value in first.get("fact_refs", [])))
        second_refs = tuple(sorted(str(value) for value in second.get("fact_refs", [])))
        return bool(first_refs) and first_refs == second_refs

    @staticmethod
    def _time(item: dict[str, Any]) -> float:
        evidence_range = item.get("evidence_range") or {}
        return float(evidence_range.get("start_sec", 0))

    @staticmethod
    def _same_scene(first: dict[str, Any], second: dict[str, Any]) -> bool:
        first_range = first.get("evidence_range") or first.get("display_clip") or {}
        second_range = second.get("evidence_range") or second.get("display_clip") or {}
        if not first_range or not second_range:
            return False
        first_start = float(first_range.get("start_sec", 0))
        first_end = float(first_range.get("end_sec", first_start))
        second_start = float(second_range.get("start_sec", 0))
        second_end = float(second_range.get("end_sec", second_start))
        return max(first_start, second_start) <= min(first_end, second_end) + 0.5
