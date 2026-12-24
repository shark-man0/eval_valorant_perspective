"""Japanese wording for the codes stored with a result (display only).

Stored values, exports and logs keep the codes. A code without wording is shown as it is,
so that a new one is never hidden.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

_FACTS = {
    "ally_entry_active": "味方がエントリー中かどうか",
    "audio_cue_observed": "音の手がかり",
    "buy_phase_observed": "購入フェーズ",
    "clutch_state": "クラッチの状況",
    "cover_available": "近くの遮蔽",
    "disadvantageous_effect_active": "不利な状態（フラッシュなど）",
    "enemy_eco_likely": "敵がエコかどうか",
    "enemy_spotted_count": "見えた敵の人数",
    "escape_route_available": "退路",
    "exposed_directions_count": "敵に見られうる方向の数",
    "first_death_by_player": "ファーストデスかどうか",
    "first_kill_by_player": "ファーストキルかどうか",
    "first_shot_detected": "初弾",
    "first_shot_stationary": "初弾のときに止まっていたかどうか",
    "line_of_sight_state": "射線の状況",
    "lurk_context_observed": "ラークの状況",
    "numbers_imbalance_only_brief": "人数差が短時間だけかどうか",
    "numbers_state": "人数の状況",
    "objective_state_observed": "スパイクの状況",
    "player_buy_class": "自分の購入の種類",
    "player_died": "自分が倒されたかどうか",
    "player_role": "自分のロール",
    "preaim_lead_sec": "プリエイムの早さ",
    "round_time_remaining_sec": "残り時間",
    "save_context_observed": "セーブの状況",
    "shot_while_moving": "移動しながら撃ったかどうか",
    "side": "攻守",
    "site_incoming_damage_risk_observed": "サイト内で攻撃を受ける危険",
    "spatial_context_available": "遮蔽と退路の情報",
    "spike_carried_by_player": "自分がスパイクを持っているかどうか",
    "spike_planted": "スパイク設置",
    "team_buy_class": "チームの購入の種類",
    "tradeable_ally_nearby": "カバーできる味方が近くにいるかどうか",
    "ultimate_used": "アルティメットの使用",
    "uncleared_zone_ahead": "先に未確認の場所があるかどうか",
    "utility_available_count": "残っているアビリティの数",
    "weapon": "武器",
    "zone_id": "Map上の場所",
}

_EVIDENCE_SOURCES = {
    "visual": "画面の映像",
    "hud": "画面の数字や表示",
    "event_log": "出来事の記録",
    "audio": "音",
    "round_timeline": "ラウンドの流れ",
    "cross_round_context": "ほかのラウンド",
    "deterministic_fact": "読み取った事実",
}

_UNSCORED_REASONS = {
    "insufficient_visual_evidence": "画面の映像から十分に読み取れませんでした",
    "insufficient_hud_evidence": "画面の数字や表示から十分に読み取れませんでした",
    "missing_required_fact": "判定に必要な事実がそろいませんでした",
    "ambiguous_exception": "例外に当たるかどうかを決められませんでした",
    "low_confidence": "読み取りの信頼度が足りませんでした",
    "other": "そのほかの理由です（不足情報を見てください）",
    "too_few_scenes": "判断できた場面が足りませんでした",
}

_COMPLETENESS = {
    "verified_complete": "すべてのラウンドがそろっています",
    "incomplete": "一部のラウンドが不完全です",
    "unverifiable": "欠けは見つかっていません（試合の総ラウンド数は確かめていません）",
}

_INCOMPLETE_REASONS = {
    "no_rounds": "ラウンドがない",
    "round_not_evaluated": "評価していないラウンドがある",
    "round_contract_violation": "保存データが不正なラウンドがある",
    "duplicate_evaluation_id": "同じ評価が重なって保存されている",
    "round_number_gap": "ラウンド番号が飛んでいる",
    "expected_round_missing": "あるはずのラウンドがない",
    "unexpected_round": "想定していないラウンドがある",
    "round_window_order_conflict": "ラウンドの順番と時刻が合わない",
    "round_windows_overlap": "ラウンドの時刻が重なっている",
    "round_timeline_partial": "一部しか観測できていないラウンドがある",
    "round_timeline_unavailable": "流れを観測できていないラウンドがある",
    "round_timeline_unknown": "どこまで観測できたか不明なラウンドがある",
    "failed_round_package_missing": "解析に失敗したラウンドがある",
    "completed_round_package_missing": "保存データのないラウンドがある",
}

_CONTEXTS = {"previous_round_context": "前のラウンドの情報"}

_TIMELINE_GATE = re.compile(r"round_timeline_not_complete:[a-z_]+")
# \b does not separate a key from the Japanese text after it.
_FACT_KEY = re.compile(
    r"(?<![A-Za-z0-9_])("
    + "|".join(sorted((key for key in _FACTS if "_" in key), key=len, reverse=True))
    + r")(?![A-Za-z0-9_])"
)
_UNOBSERVED = re.compile(r"([a-z0-9_]+) を観測できません")


def fact_name(key: str) -> str:
    return _FACTS.get(key, key)


def evidence_source_text(code: str) -> str:
    return _EVIDENCE_SOURCES.get(code, code)


def unscored_reason_text(code: str) -> str:
    return _UNSCORED_REASONS.get(code, code)


def completeness_text(code: str) -> str:
    return _COMPLETENESS.get(code, code)


def incomplete_reason_text(code: str) -> str:
    return _INCOMPLETE_REASONS.get(code, code)


def context_text(code: str) -> str:
    return _CONTEXTS.get(code, code)


def readable_text(text: str) -> str:
    """A stored sentence with its fact keys replaced by their names."""
    if (match := _UNOBSERVED.fullmatch(text)) and match[1] in _FACTS:
        return f"{_FACTS[match[1]]}を観測できません"
    if _TIMELINE_GATE.fullmatch(text):
        return "ラウンド全体を観測できていません"
    return _FACT_KEY.sub(lambda match: _FACTS[match[1]], text)


def fact_names(refs: Iterable[str], keys_by_id: Mapping[str, str]) -> tuple[str, ...]:
    """Names of the referenced facts, each once. Ids that are not stored give no name."""
    return tuple(dict.fromkeys(
        fact_name(keys_by_id[ref]) for ref in refs if ref in keys_by_id
    ))


__all__ = [
    "completeness_text",
    "context_text",
    "evidence_source_text",
    "fact_name",
    "fact_names",
    "incomplete_reason_text",
    "readable_text",
    "unscored_reason_text",
]
