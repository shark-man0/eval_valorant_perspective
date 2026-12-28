"""What the remote coach is sent: the Round without what only this program needs.

The package and the rules kept locally stay complete, and the coach's output is checked
against them. The remote copy leaves out hashes and references, promotion bookkeeping,
unknown values, and repetitions of the same reading; ``PAYLOAD_NOTES`` tells the model how
to read what is left.
"""

from __future__ import annotations

import math
import re
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from valorant_ai_coach.knowledge.catalog import load_game_knowledge

PAYLOAD_NOTES: tuple[str, ...] = (
    "round_package に書いていない項目と値は、不明または未観測である。無い、0、いいえとは読まない。",
    "deterministic_facts の last_time_sec は、time_sec から同じ値が続けて読めた最後の時刻である。"
    "その間の読み取りはすべて同じ値で、confidence はその中の最小値である。",
    "round_package.frames の n 番目が、n 枚目の画像である。",
    "zone_name は、ゲームがミニマップの上に表示する場所の名前である。"
    "場所を書くときはこの名前を使う。",
)

MINIMAP_PURPOSE = "minimap_evidence"  # of a frame: only its minimap is sent, enlarged
_MINIMAP_VIEW = "minimap_enlarged"
_MINIMAP_NOTE = (
    f"frames の view が {_MINIMAP_VIEW} の画像は、守りの開幕でバリアが消えた直後のミニマップだけを"
    "切り出して拡大したものである。緑の縁の顔は味方、黄色の縁の顔は本人で、縁の尖った側が"
    "向いている方向を示す。そこから伸びる明るい灰色の部分は、その時点で本人と味方の視界に"
    "入っている範囲である。黒い丸の印は味方の設置物を示す。"
    "ある通路や入口が見えていると言えるのは、明るい灰色の部分がその通路か入口に実際に"
    "重なっているときだけである。立っている場所や顔の向きだけで、見えているとは判断しない。"
)

# Bookkeeping of the promotion, for audits and tests; no scene is judged by it.
_AUDIT_KEYS = frozenset({
    "evidence_ref", "evidence_refs", "timeline_candidate_ids", "qualification",
    "independently_qualified", "producer", "promotion_rule", "hold_trace",
    "quality_metrics", "quality_label_source", "source_confidence",
})
_PROVENANCE_KEY = "evidence_provenance"
# The only provenance that places a scene: when the kill feed showed the death.
_PROVENANCE_KEPT = ("feed_sec", "elimination_sec")
_HASH = re.compile(r"^(?:[a-z_]+:)?[0-9a-f]{64}$")

_MAX_READING_GAP_SEC = 10.0

_RULE_KEYS = (
    "id", "item", "category", "source_question", "human_policy", "human_exceptions",
    "clip_trigger", "required_visual_signals",
)
_INSTRUCTION_TAIL = (
    "結果論ではなく、その行動を選んだ時点でプレイヤーが得られた情報に基づいて評価する。"
    "映像から根拠を確認できない場合は推測せず unscored とする。"
)


def _template_instruction(rule: Mapping[str, Any]) -> str:
    exceptions = rule.get("human_exceptions")
    limit = (
        f"ただし「{exceptions}」に該当する場合は減点・指摘を抑制または除外する。 "
        if exceptions else ""
    )
    policy = rule.get("human_policy")
    return f"「{policy}」を最優先の評価方針として使用する。 {limit}{_INSTRUCTION_TAIL}"


def remote_rule(rule: Mapping[str, Any]) -> dict[str, Any]:
    """The part of a rule that a judgement needs.

    ``evaluation_instruction`` repeats the policy and the exceptions inside a fixed
    sentence that the system instructions already say; one that says more is sent.
    """
    value = {key: rule[key] for key in _RULE_KEYS if rule.get(key)}
    instruction = rule.get("evaluation_instruction")
    if instruction and instruction != _template_instruction(rule):
        value["evaluation_instruction"] = instruction
    context = rule.get("temporal_context") or {}
    for key in ("analysis_scope", "display_clip_strategy"):
        if context.get(key):
            value[key] = context[key]
    return value


def remote_package(
    round_package: Mapping[str, Any],
    *,
    image_indexes: Sequence[int],
    keep_fact_ids: Collection[str] = (),
) -> dict[str, Any]:
    """The Round as the coach reads it (see the module docstring).

    ``image_indexes`` are the places in ``frames`` of the images sent, in their order;
    Facts named in ``keep_fact_ids`` (a binding decision cites them) stay on their own.
    """
    snapshots = round_package.get("state_snapshots", [])
    snapshot_times = {float(item["time_sec"]) for item in snapshots}
    facts = round_package.get("deterministic_facts", [])
    cited = {str(ref) for fact in facts for ref in fact.get("provenance_event_ids") or ()}
    package = {
        key: _known(value) for key, value in round_package.items()
        if key not in {"source_video", "events", "deterministic_facts", "frames"}
    }
    package["events"] = [
        _known(event) for event in round_package.get("events", [])
        # A state_snapshot Event only says that the snapshot of its second exists.
        if event["type"] != "state_snapshot"
        or float(event["time_sec"]) not in snapshot_times
        or str(event["event_id"]) in cited
    ]
    package["deterministic_facts"] = _merged_facts(facts, keep_fact_ids, snapshot_times)
    _say_places_once(package)
    frames = round_package.get("frames", [])
    package["frames"] = [
        {"time_sec": round(float(frames[index]["time_sec"]), 3)}
        | ({"view": _MINIMAP_VIEW} if is_minimap(frames[index]) else {})
        for index in image_indexes if index < len(frames)
    ]
    return {key: value for key, value in package.items() if value not in (None, {})}


def is_minimap(frame: Mapping[str, Any]) -> bool:
    """Whether only the enlarged minimap of the image is sent."""
    return frame.get("purpose") == MINIMAP_PURPOSE


def payload_notes(sent_package: Mapping[str, Any]) -> tuple[str, ...]:
    """How to read ``sent_package``, the result of ``remote_package``."""
    if all("view" not in frame for frame in sent_package["frames"]):
        return PAYLOAD_NOTES
    name = str((sent_package.get("round_meta") or {}).get("map", ""))
    return (*PAYLOAD_NOTES, _MINIMAP_NOTE, *_place_names(name))


def _place_names(map_name: str) -> tuple[str, ...]:
    """The map's places by the names the game shows, and whether it has a middle."""
    game_map = load_game_knowledge().map(map_name) if map_name else None
    if game_map is None or not game_map.callouts:
        return ()
    areas: dict[str, list[str]] = {}
    for callout in game_map.callouts:
        place, area = callout.names.get("ja-JP", (callout.region, callout.super_region))
        areas.setdefault(area, []).append(place)
    listed = "、".join(f"{area}（{'・'.join(places)}）" for area, places in areas.items())
    note = f"このマップでゲームが使う場所の名前は、{listed}である。"
    if all(callout.super_region != "Mid" for callout in game_map.callouts):
        note += ("ミッド（中央）に当たる名前の場所はないので、"
                 "このマップの評価にミッドの条件は使わない。")
    return (note,)


def _say_places_once(package: dict[str, Any]) -> None:
    """The place stays in the ``zone_id`` Facts, with its name as the game prints it; the
    snapshots would repeat both every few seconds."""
    zones = [fact for fact in package["deterministic_facts"] if fact["key"] == "zone_id"]
    known = {fact["value"] for fact in zones}
    names: dict[str, str] = {}
    snapshots = []
    for snapshot in package.get("state_snapshots", []):
        place = snapshot.get("player_location") or {}
        if place.get("zone_id") in known:
            names[place["zone_id"]] = place.get("zone_name", place["zone_id"])
            snapshot = {k: v for k, v in snapshot.items() if k != "player_location"}
        snapshots.append(snapshot)
    if names:
        package["state_snapshots"] = snapshots
    for fact in zones:
        if (name := names.get(fact["value"], fact["value"])) != fact["value"]:
            fact["zone_name"] = name


def _known(value: Any) -> Any:
    """``value`` without audit keys, hashes and unknown entries, at any depth."""
    if isinstance(value, Mapping):
        kept: dict[str, Any] = {}
        for key, item in value.items():
            if key in _AUDIT_KEYS or key.endswith("_sha256"):
                continue
            if key == _PROVENANCE_KEY:
                item = {name: item[name] for name in _PROVENANCE_KEPT if name in item}
                kept.update(_known(item))
                continue
            item = _floor(item) if key == "confidence" else _known(item)
            if not _is_unknown(item):
                kept[key] = item
        return kept
    if isinstance(value, Sequence) and not isinstance(value, str | bytes):
        # Places in a list have a meaning (before and after), so an unknown one stays.
        return [_known(item) for item in value if not _is_hash(item)]
    if isinstance(value, float):
        return round(value, 3)
    return value


def _is_unknown(value: Any) -> bool:
    if value is None or (isinstance(value, Mapping | list | tuple) and not value):
        return True
    return isinstance(value, str) and (value.lower() == "unknown" or _is_hash(value))


def _is_hash(value: Any) -> bool:
    return isinstance(value, str) and _HASH.fullmatch(value) is not None


def _floor(value: Any) -> Any:
    """Rounded down: the coach may not be more confident than the Fact it cites."""
    return math.floor(value * 1000) / 1000 if isinstance(value, float) else value


def _merged_facts(
    facts: Sequence[Mapping[str, Any]], keep_fact_ids: Collection[str],
    snapshot_times: Collection[float],
) -> list[dict[str, Any]]:
    """The Facts, one entry for a value that was read again and again.

    A Fact read at a single second joins the entry of its key when that entry is the
    key's latest, holds the same value and was read a short while before: over a longer
    gap (a view change, or seconds outside the analysed windows) nothing is known. Neither
    is it when a snapshot in between has no Fact of the key: the value was not read there,
    and no Fact says so. The entry keeps the first ``fact_id``,
    which the output may cite, and the lowest confidence.
    """
    read_at: dict[str, set[float]] = {}
    for fact in facts:
        if fact.get("time_sec") is not None:
            read_at.setdefault(str(fact["key"]), set()).add(float(fact["time_sec"]))
    unread = {
        key: sorted(set(snapshot_times) - times) for key, times in read_at.items()
    }
    merged: list[dict[str, Any]] = []
    latest: dict[str, tuple[dict[str, Any], Any]] = {}
    for fact in facts:
        key, value, time_sec = str(fact["key"]), fact.get("value"), fact.get("time_sec")
        if _is_unknown(value) and not isinstance(value, Mapping | list | tuple):
            # Said once by PAYLOAD_NOTES; a later known value starts a new entry.
            latest.pop(key, None)
            continue
        entry = {
            name: item for name, item in _known(fact).items()
            if name not in {"source", "value"}
        }
        entry["value"] = _known(value)
        single = (
            time_sec is not None and fact.get("time_range") is None
            and not fact.get("provenance_event_ids")
            and str(fact["fact_id"]) not in keep_fact_ids
        )
        if not single:
            latest.pop(key, None)
            merged.append(entry)
            continue
        previous = latest.get(key)
        if (
            previous is not None and time_sec is not None and previous[1] == value
            and type(previous[1]) is type(value)
            and 0 <= float(time_sec) - float(
                previous[0].get("last_time_sec", previous[0]["time_sec"])
            ) <= _MAX_READING_GAP_SEC
            and not any(
                float(previous[0].get("last_time_sec", previous[0]["time_sec"]))
                < second < float(time_sec) for second in unread[key]
            )
        ):
            previous[0]["last_time_sec"] = entry["time_sec"]
            previous[0]["confidence"] = min(previous[0]["confidence"], entry["confidence"])
            continue
        latest[key] = (entry, value)
        merged.append(entry)
    return merged
