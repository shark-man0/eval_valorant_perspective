"""Qt-free presentation logic for evaluation results.

Everything here is a pure function of the stored evaluations: the UI never edits a label,
confidence or timestamp, and never invents a clip or an evidence range that is not stored.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, tzinfo
from typing import Any

from valorant_ai_coach.application.timeline_video_processor import ANALYSIS_ORIGIN

from .contracts import EvaluationView

SCORED_LABELS = frozenset({"good", "improve"})
_LABELS = ("good", "improve", "unscored")


def label_counts(evaluations: Iterable[EvaluationView]) -> dict[str, int]:
    """Counts per label. Every evaluation falls in exactly one of the three labels."""
    counts = dict.fromkeys(_LABELS, 0)
    for evaluation in evaluations:
        counts[evaluation.label] += 1
    return counts


def filter_evaluations(
    evaluations: Sequence[EvaluationView],
    *,
    label: str = "scored",
    category: str = "all",
    round_no: int = -1,
) -> list[EvaluationView]:
    """Select evaluations to show.

    label: ``scored`` (good + improve), ``good``, ``improve``, ``unscored``,
    ``review`` (scored but low confidence) or ``all``. Any other value matches nothing.
    """
    selected: list[EvaluationView] = []
    for evaluation in evaluations:
        if label == "scored" and evaluation.label not in SCORED_LABELS:
            continue
        if label == "review" and not evaluation.needs_review:
            continue
        if label not in {"all", "scored", "review"} and evaluation.label != label:
            continue
        if category != "all" and evaluation.category != category:
            continue
        if round_no != -1 and evaluation.round_no != round_no:
            continue
        selected.append(evaluation)
    return selected


def limit_per_round(
    evaluations: Sequence[EvaluationView], limit: int
) -> tuple[list[EvaluationView], dict[int, int]]:
    """The first ``limit`` evaluations of each Round, for display only.

    Scored evaluations (GOOD/IMPROVE) come before UNSCORED ones; otherwise the stored
    order is kept. Match-level evaluations (no Round) are not limited. Returns the
    evaluations to show and, per Round, how many stored ones are not shown.
    """
    by_round: dict[int, list[EvaluationView]] = {}
    shown: list[EvaluationView] = []
    for evaluation in evaluations:
        if evaluation.round_no is None:
            shown.append(evaluation)
        else:
            by_round.setdefault(evaluation.round_no, []).append(evaluation)
    hidden: dict[int, int] = {}
    for round_no, items in by_round.items():
        ordered = sorted(items, key=lambda item: item.label not in SCORED_LABELS)
        kept = ordered[: max(limit, 0)]
        shown.extend(kept)
        if len(items) > len(kept):
            hidden[round_no] = len(items) - len(kept)
    keep = {id(item) for item in shown}
    return [item for item in evaluations if id(item) in keep], hidden


def format_match_summary(
    value: Mapping[str, Any] | None, error: str | None = None
) -> str:
    """Compact read-only Match totals; full refs and context remain in JSON export."""
    if error:
        return "Match集計: 利用できません（保存データが不完全または不正）"
    if not value:
        return ""
    completeness = value.get("completeness") or {}
    rounds = value.get("rounds") or []
    rules = value.get("rules") or []
    refs = value.get("evaluations") or []
    counts = {label: sum(int(r["label_counts"][label]) for r in rounds
                         if r.get("status") == "included") for label in _LABELS}
    verdicts = value.get("match_verdicts") or []
    raw_by_rule = {str(rule.get("rule_id")): rule.get("counts") or {} for rule in rules}
    for verdict in verdicts:
        # The scenes of a Match verdict are not evaluations: the rule counts once.
        for label in _LABELS:
            counts[label] -= int(raw_by_rule.get(str(verdict["rule_id"]), {}).get(label, 0))
        if verdict.get("label") is not None:
            counts[str(verdict["label"])] += 1
    parts = [
        f"Match集計: {len(rounds)} Round / GOOD {counts['good']} / "
        f"IMPROVE {counts['improve']} / UNSCORED {counts['unscored']}",
        f"完全性: {completeness.get('status', 'unknown')} "
        f"(未評価 {len(completeness.get('rounds_not_evaluated', []))} / "
        f"除外 {len(completeness.get('rounds_excluded_invalid', []))})",
    ]
    for verdict in verdicts:
        parts.append(
            f"試合全体の判定: {verdict['rule_id']} {verdict_label_text(verdict)}"
            f"（{scene_count_text(verdict)}）"
        )
    if rules:
        entries = []
        for rule in rules[:8]:
            labels = rule.get("counts", {})
            entries.append(
                f"{rule['rule_id']} {labels.get('good', 0)}/"
                f"{labels.get('improve', 0)}/{labels.get('unscored', 0)}"
            )
        parts.append("Rule別 GOOD/IMPROVE/UNSCORED: " + "、".join(entries))
        if len(rules) > 8:
            parts.append(f"他 {len(rules) - 8} RuleはJSON参照")
    blockers = completeness.get("blocking_reasons") or []
    if blockers:
        parts.append("不完全の理由: " + ", ".join(str(x) for x in blockers[:8]))
    missing = sorted({
        str(item)
        for rule in rules
        for ctx in rule.get("context_by_round", [])
        for item in ctx.get("missing_context", [])
    })
    if missing:
        parts.append("不足文脈: " + ", ".join(missing[:8]))
    summaries = [
        row for row in value.get("occurrence_summaries") or [] if row.get("summary_required")
    ]
    if summaries:
        # #31 §6-6: counts only. The natural-language summary is an approval item.
        parts.append(
            "繰り返し集約の対象: "
            + "、".join(
                f"{row['rule_id']} {row['occurrences']}件（Round {len(row.get('rounds', []))}）"
                for row in summaries[:8]
            )
        )
    if refs:
        parts.append(
            "根拠参照: " + ", ".join(str(x.get("evaluation_id")) for x in refs[:8])
        )
    return "\n".join(parts)


def verdict_label_text(verdict: Mapping[str, Any]) -> str:
    label = verdict.get("label")
    return "判定なし（基準の間）" if label is None else str(label).upper()


def scene_count_text(verdict: Mapping[str, Any]) -> str:
    counts = verdict["scene_counts"]
    judged = int(counts["good"]) + int(counts["improve"])
    text = (
        f"{len(verdict['judged_rounds'])} Round の {judged} 場面のうち、"
        f"良い {counts['good']}・改善したい {counts['improve']}"
    )
    return text + (f"。ほかに判断できない場面 {counts['unscored']}" if counts["unscored"] else "")


def match_verdict_view(
    verdict: Mapping[str, Any],
    evaluations: Mapping[str, Mapping[str, Any]],
    *,
    item: str,
    category: str,
) -> EvaluationView | None:
    """The card of one Match verdict, or None when the share gives no label.

    ``evaluations`` are the stored rows by id; the texts of the example scenes are theirs.
    """
    label = verdict.get("label")
    if label is None:
        return None
    policy = verdict["policy"]
    examples = [
        evaluations[key] for key in verdict["example_evaluation_ids"] if key in evaluations
    ]
    lines: list[str] = []
    improvements: list[str] = []
    clips: list[tuple[str, str]] = []
    for row in examples:
        span = parse_time_range(row.get("evidence_range"))
        place = f"Round {row.get('round_no')}" + (f" {format_clock(span[0])}" if span else "")
        lines.append(f"{place}  {row.get('reason') or row.get('title') or ''}")
        if row.get("improvement"):
            improvements.append(f"{place}  {row['improvement']}")
        path = (row.get("clip") or {}).get("file_path")
        if path:
            clips.append((f"{place} のクリップを再生", str(path)))
    missing: tuple[str, ...] = ()
    if label == "unscored":
        reason = "試合全体で判定するには、判断できた場面が足りません。"
        missing = (
            f"判断できた場面が {policy['min_rounds']} Round 以上で"
            f"{policy['min_scenes']} 場面以上必要です",
        )
    else:
        limit = policy[
            "improve_if_share_at_least" if label == "improve" else "good_if_share_at_most"
        ]
        reason = (
            f"改善したい場面の割合が {verdict['improve_share']:.0%} です"
            f"（基準は {limit:.0%} {'以上' if label == 'improve' else '以下'}）。"
        )
    # The advice of one scene is not advice for the Match: each keeps its place.
    improvement = "代表の場面ごとの直し方\n" + "\n".join(improvements) if improvements else None
    return EvaluationView(
        evaluation_id="",  # nothing is stored for it, so it takes no feedback
        label=str(label),
        title=f"試合全体: {item}",
        rule_id=str(verdict["rule_id"]),
        related_rule_ids=(),
        situation=scene_count_text(verdict),
        evidence=tuple(lines),
        missing_information=missing,
        reason=reason,
        improvement=improvement if label == "improve" else None,
        confidence=None,
        category=category,
        round_no=None,
        requires_round_context=False,
        decision_source="match_scenes",
        clip_path=None,
        needs_review=False,
        unscored_reason_code=str(verdict["status"]) if label == "unscored" else None,
        example_clips=tuple(clips),
    )


def format_clock(seconds: float) -> str:
    minutes, remainder = divmod(max(0, round(seconds)), 60)
    return f"{minutes:02d}:{remainder:02d}"


def parse_time_range(value: object) -> tuple[float, float] | None:
    """The stored evidence range as (start, end), or None if absent or unusable."""
    if not isinstance(value, dict):
        return None
    start, end = value.get("start_sec"), value.get("end_sec")
    for item in (start, end):
        if isinstance(item, bool) or not isinstance(item, int | float) or not math.isfinite(item):
            return None
    assert isinstance(start, int | float) and isinstance(end, int | float)
    return (float(start), float(end)) if end >= start else None


def time_range_text(time_range: tuple[float, float] | None) -> str | None:
    if time_range is None:
        return None
    start, end = time_range
    return f"{format_clock(start)}–{format_clock(end)}（{start:.1f}–{end:.1f}秒）"


def local_time_text(stored: str, zone: tzinfo | None = None) -> str:
    """A stored UTC time in the computer's time zone (or ``zone``), to the second."""
    try:
        value = datetime.fromisoformat(stored)
    except ValueError:
        return stored
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(zone).strftime("%Y-%m-%d %H:%M:%S")


def is_experimental(metadata: Mapping[str, Any] | None) -> bool:
    return (metadata or {}).get("analysis_origin") == ANALYSIS_ORIGIN


def history_label(metadata: Mapping[str, Any] | None) -> str:
    if (metadata or {}).get("qualification") == "development_only":
        return "[開発用] "
    return "[試験中] " if is_experimental(metadata) else ""


def status_text(status: str) -> str:
    return {
        "analyzing": "解析中", "generating_clips": "クリップ作成中", "completed": "完了",
        "partial": "一部失敗", "failed": "失敗", "cancelled": "中断",
    }.get(status, status)


def initial_label_filter(evaluations: Iterable[EvaluationView]) -> str:
    """GOOD and improvements first; the unscored ones when a match has nothing else."""
    counts = label_counts(evaluations)
    scored = counts["good"] + counts["improve"]
    return "unscored" if counts["unscored"] and not scored else "scored"


def clip_status(evaluation: EvaluationView) -> str:
    if evaluation.clip_path or evaluation.example_clips:
        return "クリップあり"
    if evaluation.label == "unscored":
        return "クリップなし（評価対象外のため生成されません）"
    return "クリップなし"


__all__ = [
    "SCORED_LABELS",
    "clip_status",
    "filter_evaluations",
    "limit_per_round",
    "match_verdict_view",
    "scene_count_text",
    "verdict_label_text",
    "format_match_summary",
    "format_clock",
    "history_label",
    "initial_label_filter",
    "is_experimental",
    "label_counts",
    "local_time_text",
    "parse_time_range",
    "time_range_text",
]
