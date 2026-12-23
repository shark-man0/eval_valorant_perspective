from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from itertools import zip_longest
from typing import Any

from valorant_ai_coach.facts.second_feature_promotion import SMOKE_FALL_RULE
from valorant_ai_coach.models import RuleCandidate


@dataclass(frozen=True, slots=True)
class PlannedFrame:
    time_sec: float
    purpose: str


# Seconds around a moment whose time is known more finely than its Event's second.
_FIRST_SHOT_OFFSETS = (-0.4, -0.25, -0.12, -0.03, 0.1)  # the stop shows just before it
_DEATH_OFFSETS = (-2.0, -1.2, -0.6, 0.0)
_BUY_END_OFFSETS = (-6.0, -2.0)
_AFTER_SMOKE_OFFSETS = (0.3, 1.5, 3.0, 4.5)  # who moves behind it, and when


class FramePlanner:
    """Plan sparse round context separately from dense candidate evidence.

    An Event carries a whole second, but some rules are decided inside it. Where an
    Event says when its moment lies (the frame of a first shot, the interval of a
    purchase or of a spent smoke charge), images are placed there first, at most
    ``max_key`` of the dense budget; the rest is planned from the Event seconds.
    """

    _DENSE_OFFSETS: dict[str, tuple[float, ...]] = {
        "micro": (-2.0, -1.0, 0.0, 1.0, 2.0),
        "local": (-8.0, -4.0, 0.0, 4.0, 8.0),
        "phase": (-15.0, -7.5, 0.0, 7.5, 15.0),
        "round": (-10.0, 0.0, 10.0),
        "cross_round": (-10.0, 0.0, 10.0),
        "match": (-3.0, 0.0, 3.0),
    }

    def __init__(
        self, *, max_sparse: int = 10, max_dense: int = 22, max_key: int = 16
    ) -> None:
        if max_sparse < 0 or max_dense < 0 or max_key < 0:
            raise ValueError("フレーム上限は0以上である必要があります")
        self.max_sparse = max_sparse
        self.max_dense = max_dense
        self.max_key = min(max_key, max_dense)

    def plan(
        self, round_package: dict[str, Any], candidates: list[RuleCandidate]
    ) -> list[PlannedFrame]:
        start = float(round_package["round_window"]["start_sec"])
        end = float(round_package["round_window"]["end_sec"])
        if end <= start:
            raise ValueError("round_windowの終了時刻は開始時刻より後である必要があります")
        dense_times: set[float] = set()
        dense_centers: set[float] = set()
        events = round_package.get("events", [])
        for candidate in candidates:
            relevant = [
                float(event["time_sec"])
                for event in events
                if event["type"] in candidate.matched_event_types
            ]
            if not relevant:
                continue
            offsets = self._DENSE_OFFSETS.get(
                candidate.temporal_level, self._DENSE_OFFSETS["local"]
            )
            for center in relevant:
                dense_centers.add(self._clamp(round(center, 3), start, end))
                for offset in offsets:
                    dense_times.add(self._clamp(round(center + offset, 3), start, end))
        key = self._key_times(events, candidates, start, end)
        centers = self._evenly_limit(
            sorted(dense_centers - set(key)), self.max_dense - len(key)
        )
        remaining = max(0, self.max_dense - len(key) - len(centers))
        surrounding = sorted(dense_times - set(centers) - set(key))
        dense = sorted(key + centers + self._evenly_limit(surrounding, remaining))
        sparse = self._sparse_times(start, end, self.max_sparse)

        # Keep candidate evidence when a sparse point lands on the same timestamp.
        result = [PlannedFrame(value, "dense_candidate_context") for value in dense]
        dense_keys = {round(value, 3) for value in dense}
        result.extend(
            PlannedFrame(value, "sparse_round_context")
            for value in sparse
            if round(value, 3) not in dense_keys
        )
        return sorted(result, key=lambda frame: frame.time_sec)

    def _key_times(
        self,
        events: Iterable[Mapping[str, Any]],
        candidates: Iterable[RuleCandidate],
        start: float,
        end: float,
    ) -> list[float]:
        """Whole groups of images, taking turns between kinds until the budget is used."""
        wanted = {kind for candidate in candidates for kind in candidate.matched_event_types}
        kinds: dict[str, list[tuple[float, ...]]] = {}
        for event in events:
            group = self._key_group(event) if event["type"] in wanted else None
            if group:
                kinds.setdefault(str(event["type"]), []).append(group)
        chosen: list[float] = []
        for turn in zip_longest(*kinds.values()):
            for group in turn:
                times = [
                    value for value in (round(item, 3) for item in group or ())
                    if start <= value <= end and value not in chosen
                ]
                if len(chosen) + len(times) <= self.max_key:
                    chosen.extend(dict.fromkeys(times))
        return chosen

    @staticmethod
    def _key_group(event: Mapping[str, Any]) -> tuple[float, ...] | None:
        attributes = event.get("attributes") or {}
        time_sec = float(event["time_sec"])
        if event["type"] == "shot" and attributes.get("first_shot_frame_sec") is not None:
            shot = float(attributes["first_shot_frame_sec"])
            return tuple(shot + offset for offset in _FIRST_SHOT_OFFSETS)
        if event["type"] == "player_death":
            return tuple(time_sec + offset for offset in _DEATH_OFFSETS)
        if event["type"] == "buy_phase":
            purchases = attributes.get("purchase_intervals") or []
            if purchases:
                # The shop is open during the last purchase; it lists the team's weapons
                # and credits.
                low, high = float(purchases[-1]["from_sec"]), float(purchases[-1]["to_sec"])
                return (low + (high - low) * 0.5, low + (high - low) * 0.75)
            if attributes.get("last_buy_sec") is not None:
                last = float(attributes["last_buy_sec"])
                return tuple(last + offset for offset in _BUY_END_OFFSETS)
        if event["type"] == "utility_used" and (
            attributes.get("promotion_rule") == SMOKE_FALL_RULE
        ):
            low, high = (float(value) for value in attributes["reading_interval_sec"])
            return (low, (low + high) / 2, *(high + offset for offset in _AFTER_SMOKE_OFFSETS))
        return None

    @staticmethod
    def _sparse_times(start: float, end: float, limit: int) -> list[float]:
        if limit <= 0:
            return []
        if limit == 1:
            return [round((start + end) / 2, 3)]
        return [round(start + (end - start) * index / (limit - 1), 3) for index in range(limit)]

    @staticmethod
    def _evenly_limit(values: list[float], limit: int) -> list[float]:
        if limit <= 0:
            return []
        if len(values) <= limit:
            return values
        if limit == 1:
            return [values[len(values) // 2]]
        indexes = [round(index * (len(values) - 1) / (limit - 1)) for index in range(limit)]
        return [values[index] for index in indexes]

    @staticmethod
    def _clamp(value: float, start: float, end: float) -> float:
        return max(start, min(end, value))
