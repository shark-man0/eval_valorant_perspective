from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from itertools import zip_longest
from typing import Any

from valorant_ai_coach.ai.payload import MINIMAP_PURPOSE
from valorant_ai_coach.facts.second_feature_promotion import SMOKE_FALL_RULE
from valorant_ai_coach.models import RuleCandidate


@dataclass(frozen=True, slots=True)
class PlannedFrame:
    time_sec: float
    purpose: str


# Seconds around a moment whose time is known more finely than its Event's second, the
# most telling first: a crowded Round keeps only the first ones of every moment.
_FIRST_SHOT_OFFSETS = (-0.03, -0.25, 0.6, -0.12, -0.4, 1.2, 0.1)  # the stop, then the fight
_FIRST_SHOT_TELLING = 3  # how many of these no other image may replace
_FIRST_SHOT_SECOND_OFFSETS = (0.0, -1.0)  # its frame is unknown
_DEATH_OFFSETS = (-0.6, -0.2, -2.0, 0.0)  # the killer may show only just before it
_BUY_END_OFFSETS = (-6.0, -2.0)
_AFTER_SMOKE_OFFSETS = (1.5, 0.3, 4.5, 3.0)  # the smoke, and who moves behind it
_AFTER_OWN_KILL_OFFSETS = (3.0, 1.5, 5.0)  # whether the player falls back
_MAX_FEED_DELAY_SEC = 1.0
_SAME_MOMENT_SEC = 0.2
# An image this close to a second of a fight shows it (Events carry whole seconds).
_FIGHT_SHOWN_SEC = 0.6
# Where the crosshair waits before the enemy shows is seen about this long before the
# first shot of a fight; an image this close to that moment shows it.
_BEFORE_CONTACT_SEC = 1.0
_CONTACT_SHOWN_SEC = 0.5
# The enemy comes into view 0.4 s (median) to 0.9 s before that shot: where the crosshair
# is then shows whether it waited in the right place. Only a known frame is that exact.
_ENEMY_APPEARS_SEC = 0.6
_APPEARS_SHOWN_SEC = 0.2
# The timeline may know since when the enemy of the first shot was in view. That moment
# is exact, and the crosshair is judged by where it waits about this long before it.
_READ_APPEARS_SHOWN_SEC = 0.1
_WAITS_BEFORE_ENEMY_SEC = 0.5
_WAIT_SHOWN_SEC = 0.2
# An enemy that came into view is well visible this soon after, unless gone sooner.
_ENEMY_SHOWN_SEC = 0.3
# A shot this long after the last one opens another fight.
_FIGHT_PAUSE_SEC = 3.0
# The defenders' places and views as the barriers fall, for the rule about them. They are
# read from the minimap alone and do not take the place of any other image.
_OPENING_RULE = "POS-05"
_OPENING_OFFSETS = (0.1, 1.0)


def _shot_time(event: Mapping[str, Any]) -> float:
    frame = (event.get("attributes") or {}).get("first_shot_frame_sec")
    return float(event["time_sec"] if frame is None else frame)


class FramePlanner:
    """Plan sparse round context separately from dense candidate evidence.

    An Event carries a whole second, but some rules are decided inside it. Where an
    Event says when its moment lies (the frame of a first shot, the interval of a
    purchase or of a spent smoke charge), images are placed there first, at most
    ``max_key`` of the dense budget and shared by all such moments. Next come the
    seconds of the player's fights that no image shows yet (a fight goes on after its
    first shot), then the moment before each fight, however many shots it has, and the
    moment its enemy comes into view, then enemies seen without a fight; all may replace
    the least telling images of a first shot. The other Event seconds follow.
    Sparse images cover the time the player could act in.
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
        fight_centers: set[float] = set()
        sightings: set[float] = set()
        events = round_package.get("events", [])
        played_from, played_to = self._played_span(events, start, end)
        for candidate in candidates:
            matched = [
                event for event in events
                if event["type"] in candidate.matched_event_types
                and float(event["time_sec"]) <= played_to
            ]
            relevant = [self._shown_at(event) for event in matched]
            fight_centers.update(
                self._clamp(round(float(event["time_sec"]), 3), start, end)
                for event in matched if self._is_own_fight(event)
            )
            sightings.update(
                self._clamp(round(self._shown_at(event), 3), start, played_to)
                for event in matched if event["type"] == "enemy_spotted"
            )
            if not relevant:
                continue
            offsets = self._DENSE_OFFSETS.get(
                candidate.temporal_level, self._DENSE_OFFSETS["local"]
            )
            for center in relevant:
                dense_centers.add(self._clamp(round(center, 3), start, end))
                for offset in offsets:
                    dense_times.add(
                        self._clamp(round(center + offset, 3), played_from, played_to)
                    )
        key = self._key_times(events, candidates, start, played_to)
        contacts, waits = self._before_contacts(events, candidates, played_from, played_to)
        appearing = self._enemy_appears(events, candidates, played_from, played_to)
        read = set(self._enemies_in_view(events).values()) & set(appearing)

        def fight_images(limit: int) -> list[float]:
            seen = self._unseen(fight_centers, key, limit, _FIGHT_SHOWN_SEC)
            seen += self._unseen(waits, key + seen, limit - len(seen), _WAIT_SHOWN_SEC)
            seen += self._unseen(
                contacts, key + seen, limit - len(seen), _CONTACT_SHOWN_SEC)
            seen += self._unseen(read, key + seen, limit - len(seen), _READ_APPEARS_SHOWN_SEC)
            seen += self._unseen(
                set(appearing) - read, key + seen, limit - len(seen), _APPEARS_SHOWN_SEC)
            return seen + self._unseen(
                sightings, key + seen, limit - len(seen), _ENEMY_SHOWN_SEC)

        # Later images of a first shot make room for a fight nothing else shows.
        details = self._first_shot_details(events)
        for value in [value for value in reversed(key) if value in details]:
            if len(key) + len(fight_images(self.max_dense)) <= self.max_dense:
                break
            key.remove(value)
        fights = fight_images(self.max_dense - len(key))
        unseen = [
            value for value in sorted(dense_centers)
            if all(abs(value - moment) > _SAME_MOMENT_SEC for moment in key + fights)
        ]
        centers = fights + self._evenly_limit(
            unseen, self.max_dense - len(key) - len(fights))
        remaining = max(0, self.max_dense - len(key) - len(centers))
        surrounding = sorted(dense_times - set(centers) - set(key))
        dense = sorted(key + centers + self._evenly_limit(surrounding, remaining))
        sparse = self._sparse_times(played_from, played_to, self.max_sparse)

        # Keep candidate evidence when a sparse point lands on the same timestamp.
        result = [PlannedFrame(value, "dense_candidate_context") for value in dense]
        dense_keys = {round(value, 3) for value in dense}
        result.extend(
            PlannedFrame(value, "sparse_round_context")
            for value in sparse
            if round(value, 3) not in dense_keys
        )
        return sorted(result, key=lambda frame: frame.time_sec)

    @staticmethod
    def minimaps(
        round_package: Mapping[str, Any], candidates: Iterable[RuleCandidate]
    ) -> list[PlannedFrame]:
        """The images that show only the minimap; they come after those of ``plan``."""
        if all(candidate.rule_id != _OPENING_RULE for candidate in candidates):
            return []
        end = float(round_package["round_window"]["end_sec"])
        down = next((
            float(event["attributes"]["barriers_down_sec"])
            for event in round_package.get("events", []) if event["type"] == "round_start"
            and "barriers_down_sec" in (event.get("attributes") or {})
        ), None)
        if down is None:
            return []
        return [
            PlannedFrame(round(down + offset, 3), MINIMAP_PURPOSE)
            for offset in _OPENING_OFFSETS if down + offset <= end
        ]

    @staticmethod
    def _shown_at(event: Mapping[str, Any]) -> float:
        """When an image shows the Event: its second, or, of an enemy coming into view,
        a frame that has the enemy on it."""
        attributes = event.get("attributes") or {}
        if event["type"] != "enemy_spotted" or "last_seen_sec" not in attributes:
            return float(event["time_sec"])
        start, last = float(attributes["start_sec"]), float(attributes["last_seen_sec"])
        return min(start + _ENEMY_SHOWN_SEC, (start + last) / 2)

    @staticmethod
    def _is_own_fight(event: Mapping[str, Any]) -> bool:
        return event["type"] in {"shot", "player_death"} or (
            event["type"] == "kill" and event.get("actor") == "player"
        )

    @staticmethod
    def _first_shot_details(events: Iterable[Mapping[str, Any]]) -> set[float]:
        """The images of a first shot after its most telling ones."""
        frames = [
            float(frame) for event in events if event["type"] == "shot"
            and (frame := (event.get("attributes") or {}).get("first_shot_frame_sec"))
        ]
        return {
            round(frame + offset, 3) for frame in frames
            for offset in _FIRST_SHOT_OFFSETS[_FIRST_SHOT_TELLING:]
        }

    @staticmethod
    def _opening_shots(events: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        """The first shot of every fight."""
        opening = []
        last: float | None = None
        for event in sorted(events, key=lambda item: float(item["time_sec"])):
            if event["type"] == "shot":
                shot = _shot_time(event)
                if last is None or shot - last > _FIGHT_PAUSE_SEC:
                    opening.append(event)
                last = shot
        return opening

    @staticmethod
    def _enemies_in_view(events: Iterable[Mapping[str, Any]]) -> dict[str, float]:
        """Since when the enemy in view at a first shot was on the screen, by shot Event."""
        found = {}
        for event in events:
            attributes = event.get("attributes") or {}
            if event["type"] == "engagement_start" and "enemy_in_view_from_sec" in attributes:
                found[str(attributes["first_shot_event_id"])] = round(
                    float(attributes["enemy_in_view_from_sec"]), 3)
        return found

    @classmethod
    def _before_contacts(
        cls, events: Iterable[Mapping[str, Any]], candidates: Iterable[RuleCandidate],
        start: float, end: float,
    ) -> tuple[list[float], list[float]]:
        """The moment before every fight whose time is known: about when the crosshair waits
        for the enemy, or, where it was read when the enemy came into view, just when."""
        if not any("shot" in candidate.matched_event_types for candidate in candidates):
            return [], []
        enemies = cls._enemies_in_view(events)
        contacts, waits = [], []
        for event in cls._opening_shots(events):
            if (event.get("attributes") or {}).get("time_uncertain_sec"):
                continue
            appears = enemies.get(str(event.get("event_id")))
            if appears is None:
                contacts.append(round(_shot_time(event) - _BEFORE_CONTACT_SEC, 3))
            else:
                waits.append(round(appears - _WAITS_BEFORE_ENEMY_SEC, 3))
        return (
            [moment for moment in contacts if start <= moment <= end],
            [moment for moment in waits if start <= moment <= end],
        )

    @classmethod
    def _enemy_appears(
        cls, events: Iterable[Mapping[str, Any]], candidates: Iterable[RuleCandidate],
        start: float, end: float,
    ) -> list[float]:
        """When the enemy of every fight whose first shot's frame is known comes into view:
        as read from the frames, or about when enemies do."""
        if not any("shot" in candidate.matched_event_types for candidate in candidates):
            return []
        enemies = cls._enemies_in_view(events)
        moments = [
            enemies.get(str(event.get("event_id")),
                        round(_shot_time(event) - _ENEMY_APPEARS_SEC, 3))
            for event in cls._opening_shots(events)
            if (event.get("attributes") or {}).get("first_shot_frame_sec") is not None
        ]
        return [moment for moment in moments if start <= moment <= end]

    @staticmethod
    def _unseen(
        seconds: Iterable[float], shown: list[float], limit: int, near: float
    ) -> list[float]:
        """The seconds without an image within ``near``, the farthest from any first."""
        chosen: list[float] = []
        left = sorted(seconds)
        while left and len(chosen) < limit:
            images = shown + chosen
            away = [min((abs(value - image) for image in images), default=float("inf"))
                    for value in left]
            farthest = max(away)
            if farthest <= near:
                break
            chosen.append(left.pop(away.index(farthest)))
        return chosen

    def _key_times(
        self,
        events: Iterable[Mapping[str, Any]],
        candidates: Iterable[RuleCandidate],
        start: float,
        end: float,
    ) -> list[float]:
        """One image of every moment, then the second of every moment, up to the budget."""
        wanted = {kind for candidate in candidates for kind in candidate.matched_event_types}
        kinds: dict[str, list[tuple[float | None, ...]]] = {}
        opening = {id(event) for event in self._opening_shots(events)}
        for event in events:
            group: tuple[float | None, ...] | None = self._key_group(event)
            if event["type"] in wanted and group:
                if event["type"] == "shot" and id(event) not in opening and (
                    _shot_time(event) == float(event["time_sec"])
                ):
                    # Another burst of a fight waits until every moment has two images.
                    group = (None, None, *group)
                kinds.setdefault(str(event["type"]), []).append(group)
        # What happened once goes before one of many fights.
        groups = [group for same in sorted(kinds.values(), key=len) for group in same]
        chosen: dict[float, None] = {}
        for turn in zip_longest(*groups):
            for item in turn:
                if item is None or not start <= (value := round(item, 3)) <= end:
                    continue
                if len(chosen) < self.max_key:
                    chosen.setdefault(value)
        return list(chosen)

    @classmethod
    def _played_span(
        cls, events: Iterable[Mapping[str, Any]], start: float, end: float
    ) -> tuple[float, float]:
        """From the first buy second to the player's death or the Round's end.

        The window also holds the last Round's banner, what teammates do once the player
        is dead, and the next Round's shop: nothing the player is judged by.
        """
        times: dict[str, list[float]] = {}
        for event in events:
            times.setdefault(str(event["type"]), []).append(cls._moment(event))
        low = max(start, min(times.get("buy_phase", [start])))
        high = min(end, max(times.get("round_end", [end])))
        deaths = times.get("player_death", [])
        # Shots after a death mean that the player was revived.
        if deaths and max(deaths) >= max(times.get("shot", [low])):
            high = min(high, max(deaths))
        return (low, high) if high > low else (start, end)

    @staticmethod
    def _moment(event: Mapping[str, Any]) -> float:
        """The Event's time; of a death, a moment at which it has surely happened.

        That is the kill feed's frame unless it came much later. A death dated by the
        top bar carries the whole second in which the lower count was read, and the
        player may still live at its start: its end is taken.
        """
        time_sec = float(event["time_sec"])
        if event["type"] != "player_death":
            return time_sec
        evidence = (event.get("attributes") or {}).get("evidence_provenance") or {}
        feed = evidence.get("feed_sec")
        if feed is not None and 0 <= float(feed) - time_sec <= _MAX_FEED_DELAY_SEC:
            return float(feed)
        if evidence.get("elimination_sec") == time_sec:
            return time_sec + 1.0
        return time_sec

    @classmethod
    def _key_group(cls, event: Mapping[str, Any]) -> tuple[float, ...] | None:
        attributes = event.get("attributes") or {}
        time_sec = float(event["time_sec"])
        if event["type"] == "shot" and attributes.get("first_shot_frame_sec") is not None:
            shot = float(attributes["first_shot_frame_sec"])
            return tuple(shot + offset for offset in _FIRST_SHOT_OFFSETS)
        if event["type"] == "shot" and attributes.get("time_uncertain_sec"):
            # Fired just after the magazine was last read, or just before it is read again.
            low, high = (float(value) for value in attributes["time_uncertain_sec"])
            return (low + 0.5, high)
        if event["type"] == "shot" and attributes.get("first_shot") is True:
            return tuple(time_sec + offset for offset in _FIRST_SHOT_SECOND_OFFSETS)
        if event["type"] == "player_death":
            moment = cls._moment(event)
            return tuple(moment + offset for offset in _DEATH_OFFSETS)
        if event["type"] == "kill" and event.get("actor") == "player":
            return tuple(time_sec + offset for offset in _AFTER_OWN_KILL_OFFSETS)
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
            shown, *later = (high + offset for offset in _AFTER_SMOKE_OFFSETS)
            return (shown, low, *later, (low + high) / 2)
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
