"""One verdict for the whole Match, made from the scenes that the Rounds recorded.

A rule with ``aggregation_policy.match_verdict`` is not judged from one fight: the coach
labels each fight it saw, those rows are kept as *scenes*, and this module turns all scenes
of the Match into one verdict. The shares and minimums come from the rules JSON only.

* ``judged``: the share of ``improve`` scenes is at or beyond one of the two limits.
* ``between``: enough scenes, but the share lies between the limits. There is no label.
* ``too_few_scenes``: not enough judged scenes or Rounds; the verdict is ``unscored``.

The verdict carries no confidence: the scenes keep their own, and none is averaged.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

from .temporal_contract import MatchVerdictPolicy, TemporalPolicyTable

MATCH_VERDICT_VERSION = "match_verdict.v1"
STATUS_JUDGED = "judged"
STATUS_BETWEEN = "between"
STATUS_TOO_FEW = "too_few_scenes"
# Two ranges this close belong to the same fight (as in ``EvaluationAggregator``).
_SAME_SCENE_GAP_SEC = 0.5
_LABELS = ("good", "improve", "unscored")


def match_scene_rule_ids(policies: TemporalPolicyTable) -> frozenset[str]:
    """Rules whose Round evaluations are scenes of a Match verdict, not verdicts."""
    return frozenset(policy.rule_id for policy in policies if policy.match_verdict is not None)


def replaced_scene_rule_ids(verdicts: Iterable[Mapping[str, Any]]) -> frozenset[str]:
    """Scene rules whose rows a verdict stands for.

    Without a verdict (the Match could not be aggregated, or no Round with a scene could be
    used) nothing stands for the rows, so a view must show and count them themselves.
    """
    return frozenset(str(verdict["rule_id"]) for verdict in verdicts)


def is_match_scene(evaluation: Mapping[str, Any], scene_rule_ids: Iterable[str]) -> bool:
    return str(evaluation.get("primary_rule_id")) in scene_rule_ids


def keep_scenes_separate(
    evaluations: Iterable[dict[str, Any]], scene_rule_ids: frozenset[str]
) -> None:
    """Unlink scene rules from other rules in place.

    A scene row is counted and not shown as an evaluation, so another rule may not hide
    behind it, and a scene that is only a related rule would not be counted.
    """
    for item in evaluations:
        related = item.get("related_rule_ids")
        if not related:
            continue
        item["related_rule_ids"] = (
            [] if is_match_scene(item, scene_rule_ids)
            else [rule_id for rule_id in related if str(rule_id) not in scene_rule_ids]
        )


def match_verdicts(
    policies: TemporalPolicyTable, evaluations: Iterable[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """The verdict of each scene rule that has at least one scene, sorted by rule."""
    rows: dict[str, list[Mapping[str, Any]]] = {}
    scene_rules = match_scene_rule_ids(policies)
    for item in evaluations:
        if is_match_scene(item, scene_rules):
            rows.setdefault(str(item["primary_rule_id"]), []).append(item)
    result = []
    for rule_id, items in sorted(rows.items()):
        policy = policies.get(rule_id)
        assert policy is not None and policy.match_verdict is not None
        result.append(
            _verdict(rule_id, policy.match_verdict, policy.max_display_exemplars_per_match, items)
        )
    return result


def verdict_label_counts(
    evaluations: Iterable[Mapping[str, Any]],
    verdicts: Iterable[Mapping[str, Any]],
    scene_rule_ids: frozenset[str],
) -> dict[str, int]:
    """Evaluations per label, with each scene rule counted once by its Match verdict."""
    counts = Counter(
        str(item.get("label")) for item in evaluations if not is_match_scene(item, scene_rule_ids)
    )
    counts.update(str(item["label"]) for item in verdicts if item.get("label") is not None)
    return {label: counts[label] for label in _LABELS}


def _verdict(
    rule_id: str, policy: MatchVerdictPolicy, examples: int, rows: list[Mapping[str, Any]]
) -> dict[str, Any]:
    scenes = _scenes(rows)
    counts = Counter(label for _, label, _ in scenes)
    judged = counts["good"] + counts["improve"]
    judged_rounds = sorted({round_no for round_no, label, _ in scenes if label != "unscored"})
    share = counts["improve"] / judged if judged else None
    label: str | None = None
    if share is None or judged < policy.min_scenes or len(judged_rounds) < policy.min_rounds:
        status, label = STATUS_TOO_FEW, "unscored"
    elif share >= policy.improve_if_share_at_least:
        status, label = STATUS_JUDGED, "improve"
    elif share <= policy.good_if_share_at_most:
        status, label = STATUS_JUDGED, "good"
    else:
        status = STATUS_BETWEEN
    chosen = sorted(
        (
            row
            for _, scene_label, members in scenes if scene_label == label != "unscored"
            for row in members[:1]
        ),
        key=lambda row: (-float(row.get("confidence") or 0.0), _order(row)),
    )[:examples]
    return {
        "schema_version": MATCH_VERDICT_VERSION,
        "rule_id": rule_id,
        "label": label,
        "status": status,
        "scene_counts": {name: counts[name] for name in _LABELS},
        "improve_share": None if share is None else round(share, 4),
        "judged_rounds": judged_rounds,
        "example_evaluation_ids": [str(row.get("evaluation_id")) for row in chosen],
        "evaluation_ids": [str(row.get("evaluation_id")) for row in sorted(rows, key=_order)],
        "policy": policy.to_dict(),
    }


def _scenes(
    rows: list[Mapping[str, Any]],
) -> list[tuple[int, str, list[Mapping[str, Any]]]]:
    """(Round, label, rows) per fight: overlapping rows of one Round are one scene.

    Rows of one fight that disagree about it leave the scene ``unscored``.
    """
    groups: list[tuple[int, float, list[Mapping[str, Any]]]] = []
    for row in sorted(rows, key=_order):
        round_no = int(row.get("round_no") or 0)
        interval = _interval(row)
        if (
            interval is not None and groups and groups[-1][0] == round_no
            and interval[0] <= groups[-1][1] + _SAME_SCENE_GAP_SEC
        ):
            _, end, members = groups[-1]
            groups[-1] = (round_no, max(end, interval[1]), [*members, row])
        else:
            groups.append((round_no, float("-inf") if interval is None else interval[1], [row]))
    result = []
    for round_no, _, members in groups:
        scored = {str(row.get("label")) for row in members} - {"unscored"}
        label = scored.pop() if len(scored) == 1 else "unscored"
        # The row that carries the label comes first: it is the one shown as an example.
        members.sort(key=lambda row: row.get("label") != label)
        result.append((round_no, label, members))
    return result


def _interval(row: Mapping[str, Any]) -> tuple[float, float] | None:
    value = row.get("evidence_range")
    if not isinstance(value, Mapping):
        return None
    return float(value["start_sec"]), float(value["end_sec"])


def _order(row: Mapping[str, Any]) -> tuple[int, float, str]:
    interval = _interval(row)
    return (
        int(row.get("round_no") or 0),
        float("-inf") if interval is None else interval[0],
        str(row.get("evaluation_id")),
    )
