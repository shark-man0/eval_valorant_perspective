from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import replace
from typing import Any, Literal

from valorant_ai_coach.models import DeterministicFact

type FactSource = Literal["hud", "visual", "event_normalization", "derived_code", "config", "audio"]

# A numbers difference that is over sooner than this leaves no time to change how the
# player acts, so it is not a scene for judging awareness of it (INFO-03).
BRIEF_NUMBERS_SEC = 8.0


class FactBuilder:
    """Build only normalized, provenance-backed observations; never evaluation conclusions."""

    def build(self, round_package: dict[str, Any]) -> list[DeterministicFact]:
        used_ids = {
            str(fact["fact_id"])
            for fact in round_package.get("deterministic_facts", [])
            if fact.get("fact_id") is not None
        }
        existing = {
            (fact["key"], self._freeze(fact.get("value")), fact.get("time_sec"))
            for fact in round_package.get("deterministic_facts", [])
        }
        generated: list[DeterministicFact] = []
        generated_at: dict[tuple[Any, ...], int] = {}
        counter = 1

        def add(
            key: str,
            value: Any,
            confidence: float,
            source: FactSource,
            time_sec: float | None = None,
            provenance: Iterable[str] = (),
        ) -> None:
            nonlocal counter
            if value is None:
                return
            bounded = max(0.0, min(1.0, float(confidence)))
            identity = (key, self._freeze(value), time_sec)
            if identity in existing:
                # A Fact supplied with the package keeps its own confidence bound.
                return
            if identity in generated_at:
                # One statement read twice is one Fact. It keeps the confidence, source
                # and provenance of its strongest single reading, whatever the order;
                # readings are never added up, and an equal one changes nothing.
                index = generated_at[identity]
                if bounded > generated[index].confidence:
                    generated[index] = replace(
                        generated[index],
                        confidence=bounded,
                        source=source,
                        provenance_event_ids=tuple(provenance),
                    )
                return
            generated_at[identity] = len(generated)
            while f"FB{counter:04d}" in used_ids:
                counter += 1
            fact_id = f"FB{counter:04d}"
            used_ids.add(fact_id)
            generated.append(
                DeterministicFact(
                    fact_id=fact_id,
                    key=key,
                    value=value,
                    confidence=bounded,
                    source=source,
                    provenance_event_ids=tuple(provenance),
                    time_sec=time_sec,
                )
            )
            counter += 1

        meta = round_package.get("round_meta", {})
        add("side", meta.get("side"), 1.0, "config")
        add("player_role", meta.get("player_role"), 1.0, "config")
        economy = meta.get("economy_context") or {}
        add("team_buy_class", economy.get("team_buy_class"), 1.0, "config")
        add("player_buy_class", economy.get("player_buy_class"), 1.0, "config")
        # Snapshot-derived facts take the confidence of the observation each field was read
        # from (snapshot.source_confidence), never the package-level aggregate, and never
        # more than that source. A field without a source confidence counts as 0.0, so it
        # cannot pass any deterministic gate.
        for snapshot in round_package.get("state_snapshots", []):
            timestamp = float(snapshot["time_sec"])
            ally, enemy = snapshot.get("ally_alive"), snapshot.get("enemy_alive")
            if ally is not None and enemy is not None:
                numbers = min(
                    self._source_confidence(snapshot, "ally_alive"),
                    self._source_confidence(snapshot, "enemy_alive"),
                )
                state = "advantage" if ally > enemy else "disadvantage" if ally < enemy else "even"
                add("numbers_state", state, numbers, "derived_code", timestamp)
                add("clutch_state", ally == 1 and enemy > 1, numbers, "derived_code", timestamp)
            add(
                "weapon",
                snapshot.get("weapon"),
                self._source_confidence(snapshot, "weapon"),
                "hud",
                timestamp,
            )
            spike = snapshot.get("spike_state")
            if spike and spike != "unknown":
                spike_confidence = self._source_confidence(snapshot, "spike_state")
                add(
                    "spike_carried_by_player",
                    spike == "carried_by_player",
                    spike_confidence,
                    "derived_code",
                    timestamp,
                )
                add(
                    "spike_planted",
                    spike in {"planted", "defusing"},
                    spike_confidence,
                    "derived_code",
                    timestamp,
                )
            add(
                "round_time_remaining_sec",
                snapshot.get("round_time_remaining_sec"),
                self._source_confidence(snapshot, "round_time_remaining_sec"),
                "hud",
                timestamp,
            )
            add(
                "utility_available_count",
                snapshot.get("utility_available_count"),
                self._source_confidence(snapshot, "utility_available_count"),
                "hud",
                timestamp,
            )
            location = snapshot.get("player_location") or {}
            add(
                "zone_id",
                location.get("zone_id"),
                self._source_confidence(snapshot, "player_location"),
                "visual",
                timestamp,
            )
            spatial = snapshot.get("spatial_context") or {}
            spatial_confidence = self._source_confidence(snapshot, "spatial_context")
            spatial_values = [
                spatial.get("cover_available"),
                spatial.get("escape_route_available"),
                spatial.get("exposed_directions_count"),
                spatial.get("view_target_zone_id"),
            ]
            los = spatial.get("line_of_sight_state")
            available = any(value is not None for value in spatial_values) or los not in {
                None,
                "unknown",
            }
            if available:
                add(
                    "spatial_context_available",
                    True,
                    spatial_confidence,
                    "derived_code",
                    timestamp,
                )
            add(
                "cover_available",
                spatial.get("cover_available"),
                spatial_confidence,
                "visual",
                timestamp,
            )
            add(
                "escape_route_available",
                spatial.get("escape_route_available"),
                spatial_confidence,
                "visual",
                timestamp,
            )
            if los not in {None, "unknown"}:
                add("line_of_sight_state", los, spatial_confidence, "visual", timestamp)
            add(
                "exposed_directions_count",
                spatial.get("exposed_directions_count"),
                spatial_confidence,
                "visual",
                timestamp,
            )

        events = sorted(round_package.get("events", []), key=lambda event: event["time_sec"])
        for index, event in enumerate(events):
            event_id = str(event["event_id"])
            event_type = event["type"]
            attributes = event.get("attributes", {})
            timestamp = float(event["time_sec"])
            confidence = float(event.get("confidence", 0.0))
            provenance = (event_id,)
            economy_estimate = attributes.get("enemy_economy")
            if isinstance(economy_estimate, dict) and isinstance(
                economy_estimate.get("enemy_eco_likely"), bool
            ):
                # A likelihood from the score chain and the game's credit rules
                # (the credit upper bound, or the half's Round history).
                add(
                    "enemy_eco_likely",
                    economy_estimate["enemy_eco_likely"],
                    min(confidence, float(economy_estimate.get("confidence", 0.0))),
                    "derived_code",
                    timestamp,
                    provenance,
                )
            if event_type == "shot":
                add(
                    "shot_while_moving",
                    attributes.get("moving"),
                    confidence,
                    "event_normalization",
                    timestamp,
                    provenance,
                )
                add(
                    "first_shot_detected",
                    attributes.get("first_shot"),
                    confidence,
                    "event_normalization",
                    timestamp,
                    provenance,
                )
                if attributes.get("first_shot") is True and attributes.get("moving") is not None:
                    add(
                        "first_shot_stationary",
                        not attributes["moving"],
                        confidence,
                        "derived_code",
                        timestamp,
                        provenance,
                    )
                add(
                    "weapon",
                    attributes.get("weapon"),
                    confidence,
                    "event_normalization",
                    timestamp,
                    provenance,
                )
            elif event_type == "preaim_started":
                next_action = next(
                    (
                        candidate
                        for candidate in events[index + 1 :]
                        if candidate["type"] in {"peek", "engagement_start"}
                    ),
                    None,
                )
                if next_action:
                    add(
                        "preaim_lead_sec",
                        round(float(next_action["time_sec"]) - timestamp, 4),
                        min(confidence, float(next_action.get("confidence", 0.0))),
                        "derived_code",
                        timestamp,
                        (event_id, str(next_action["event_id"])),
                    )
            elif event_type == "peek":
                add(
                    "exposed_directions_count",
                    attributes.get("exposed_directions"),
                    confidence,
                    "event_normalization",
                    timestamp,
                    provenance,
                )
                tradeable = attributes.get("tradeable_ally_nearby")
                if tradeable is None and attributes.get("allies_in_trade_range") is not None:
                    tradeable = attributes["allies_in_trade_range"] > 0
                add(
                    "tradeable_ally_nearby",
                    tradeable,
                    confidence,
                    "event_normalization",
                    timestamp,
                    provenance,
                )
            elif event_type == "engagement_start":
                if attributes.get("allies_in_trade_range") is not None:
                    add(
                        "tradeable_ally_nearby",
                        attributes["allies_in_trade_range"] > 0,
                        confidence,
                        "event_normalization",
                        timestamp,
                        provenance,
                    )
            elif event_type == "player_death":
                add("player_died", True, confidence, "event_normalization", timestamp, provenance)
                death_proof = attributes.get("evidence_provenance")
                if (
                    isinstance(death_proof, dict)
                    and death_proof.get("elimination_coverage") == "self_death_only"
                ):
                    # This producer proves self Death, not elimination order: the
                    # recorder may still be shown not to have died first, by another
                    # elimination read while the recorder was observed alive.
                    before = self._eliminations_seen_alive(events, attributes)
                    if before:
                        add(
                            "first_death_by_player",
                            False,
                            min([confidence, 0.9, *(float(e["confidence"]) for e in before)]),
                            "derived_code",
                            timestamp,
                            [*provenance, *(str(e["event_id"]) for e in before)],
                        )
                    continue
                earlier_eliminations = self._earlier_eliminations(events, index)
                if earlier_eliminations is None:
                    continue  # the elimination order around this death is not known
                add(
                    "first_death_by_player",
                    not earlier_eliminations,
                    min(confidence, 0.9),
                    "derived_code",
                    timestamp,
                    provenance,
                )
                if (
                    not earlier_eliminations
                    and isinstance(death_proof, dict)
                    and death_proof.get("elimination_coverage")
                    in {"kill_feed", "top_bar_alive_counts"}
                    and not attributes.get("order_ambiguous")
                    and "revived_at_sec" not in attributes
                ):
                    # The Round's whole elimination list is known and the recorder's
                    # own death is its first entry, with no revive: the first kill
                    # of the Round was the enemy's, so it was not the recorder's.
                    add(
                        "first_kill_by_player",
                        False,
                        min(confidence, 0.9),
                        "derived_code",
                        timestamp,
                        provenance,
                    )
            elif event_type == "kill":
                order = self._earlier_eliminations(events, index)
                order_known = order is not None
                earlier_eliminations = order or []
                by_player = str(event.get("actor", "")) == "player"
                proof = attributes.get("evidence_provenance")
                # Every elimination of the Round is an Event (kill feed or top-bar
                # alive counts read throughout the combat phase).
                complete_feed = (
                    isinstance(proof, dict)
                    and proof.get("elimination_coverage") in {"kill_feed", "top_bar_alive_counts"}
                    # Two eliminations read in the same interval without an order.
                    and not attributes.get("order_ambiguous")
                    and order_known
                )
                if by_player and not attributes.get("order_ambiguous") and order_known:
                    add(
                        "first_kill_by_player",
                        not earlier_eliminations,
                        min(confidence, 0.9),
                        "derived_code",
                        timestamp,
                        provenance,
                    )
                if complete_feed and not earlier_eliminations:
                    # The Round's whole kill feed was read and this kill is its first
                    # elimination; the recorder's own death is a player_death Event, so
                    # the first death was not the recorder's.
                    add(
                        "first_death_by_player",
                        False,
                        min(confidence, 0.9),
                        "derived_code",
                        timestamp,
                        provenance,
                    )
                    if str(event.get("actor", "")) in {"ally", "enemy"}:
                        add(
                            "first_kill_by_player",
                            False,
                            min(confidence, 0.9),
                            "derived_code",
                            timestamp,
                            provenance,
                        )
            elif event_type == "ability_state":
                add(
                    "utility_available_count",
                    attributes.get("charges_remaining"),
                    confidence,
                    "event_normalization",
                    timestamp,
                    provenance,
                )
                if self._is_ultimate(attributes) and isinstance(attributes.get("available"), bool):
                    add(
                        "ultimate_available",
                        attributes["available"],
                        confidence,
                        "event_normalization",
                        timestamp,
                        provenance,
                    )
            elif event_type == "spike_planted":
                add("spike_planted", True, confidence, "event_normalization", timestamp, provenance)
            elif event_type == "enemy_spotted":
                add(
                    "enemy_spotted_count",
                    attributes.get("count", 1),
                    confidence,
                    "event_normalization",
                    timestamp,
                    provenance,
                )
            elif event_type == "rotation_started":
                add(
                    "rotation_delay_sec",
                    attributes.get("delay_since_enemy_info_sec"),
                    confidence,
                    "event_normalization",
                    timestamp,
                    provenance,
                )
            elif event_type == "site_state":
                add(
                    "site_incoming_damage_risk_observed",
                    attributes.get("incoming_damage_risk_observed"),
                    confidence,
                    "event_normalization",
                    timestamp,
                    provenance,
                )
            elif event_type == "objective_state":
                add(
                    "objective_state_observed",
                    True,
                    confidence,
                    "event_normalization",
                    timestamp,
                    provenance,
                )
                add(
                    "round_time_remaining_sec",
                    attributes.get("round_time_remaining_sec"),
                    confidence,
                    "event_normalization",
                    timestamp,
                    provenance,
                )
                if attributes.get("spike_available") is not None:
                    add(
                        "spike_carried_by_player",
                        attributes["spike_available"],
                        confidence,
                        "event_normalization",
                        timestamp,
                        provenance,
                    )
            elif event_type == "buy_phase":
                budget = attributes.get("team_budget_context")
                if isinstance(budget, dict) and (
                    budget.get("kind") == "post_lost_pistol_team_budget"
                    and budget.get("observed") is True
                ):
                    budget_confidence = budget.get("confidence")
                    if (isinstance(budget_confidence, int | float)
                            and not isinstance(budget_confidence, bool)
                            and math.isfinite(budget_confidence)
                            and 0.0 <= budget_confidence <= 1.0):
                        add("save_context_observed", True, min(confidence, budget_confidence),
                            "derived_code", timestamp, provenance)
                add(
                    "buy_phase_observed",
                    True,
                    confidence,
                    "event_normalization",
                    timestamp,
                    provenance,
                )
                add(
                    "team_buy_class",
                    attributes.get("team_plan"),
                    confidence,
                    "event_normalization",
                    timestamp,
                    provenance,
                )
            elif event_type == "purchase":
                add(
                    "player_buy_class",
                    attributes.get("buy_class"),
                    confidence,
                    "event_normalization",
                    timestamp,
                    provenance,
                )
            elif event_type == "save_decision":
                add(
                    "save_context_observed",
                    True,
                    confidence,
                    "event_normalization",
                    timestamp,
                    provenance,
                )
            elif event_type == "ally_entry_start":
                add(
                    "ally_entry_active",
                    True,
                    confidence,
                    "event_normalization",
                    timestamp,
                    provenance,
                )
            elif event_type == "audio_cue":
                add("audio_cue_observed", True, confidence, "audio", timestamp, provenance)
            elif event_type == "status_effect":
                if attributes.get("affected_side") in {"player", "ally"}:
                    add(
                        "disadvantageous_effect_active",
                        True,
                        confidence,
                        "event_normalization",
                        timestamp,
                        provenance,
                    )
            elif event_type == "utility_used":
                if str(event.get("actor", "")) == "player" and self._is_ultimate(attributes):
                    add(
                        "ultimate_used",
                        True,
                        confidence,
                        "event_normalization",
                        timestamp,
                        provenance,
                    )
                effect = str(attributes.get("ability_effect", "")).lower()
                if attributes.get("affects_player_area") is True and any(
                    token in effect for token in ("flash", "slow", "delay", "suppress")
                ):
                    add(
                        "disadvantageous_effect_active",
                        True,
                        confidence,
                        "event_normalization",
                        timestamp,
                        provenance,
                    )
            elif event_type == "hold_angle":
                add(
                    "weapon",
                    attributes.get("weapon"),
                    confidence,
                    "event_normalization",
                    timestamp,
                    provenance,
                )

        # Appended after the facts above so their IDs stay as they were.
        brief = self._numbers_imbalance_only_brief(round_package)
        if brief is not None:
            add("numbers_imbalance_only_brief", *brief)

        # Append global score facts after existing facts to preserve legacy IDs.
        # Team scores never imply player identity, alive status or a transition.
        for snapshot in round_package.get("state_snapshots", []):
            timestamp = float(snapshot["time_sec"])
            for field in ("score_ally", "score_enemy"):
                add(field, snapshot.get(field), self._source_confidence(snapshot, field),
                    "hud", timestamp)
        first = self._first_eliminations(events)
        if first and not any(
            fact.key == "first_kill_by_player" and fact.value is True for fact in generated
        ) and all(str(event.get("actor", "")) in {"ally", "enemy"} for event in first):
            # Every elimination that may be the Round's first is a kill the recorder
            # did not make (an ally's kill or an ally's death), whatever their order.
            add(
                "first_kill_by_player",
                False,
                min(min(float(e.get("confidence", 0.0)) for e in first), 0.9),
                "derived_code",
                min(float(e["time_sec"]) for e in first),
                tuple(str(e["event_id"]) for e in first),
            )
        return generated

    def enrich(self, round_package: dict[str, Any]) -> dict[str, Any]:
        result = deepcopy(round_package)
        result.setdefault("deterministic_facts", []).extend(
            fact.to_dict() for fact in self.build(round_package)
        )
        return result

    @staticmethod
    def _is_ultimate(attributes: Mapping[str, Any]) -> bool:
        # The HUD readers number the slots; the visual engine names them by their key.
        return bool(
            attributes.get("semantic_role") == "ultimate"
            or attributes.get("keybind_role") == "X"
            or attributes.get("slot") in (3, "X")
        )

    @classmethod
    def _numbers_imbalance_only_brief(
        cls, round_package: Mapping[str, Any]
    ) -> tuple[bool, float, FactSource] | None:
        """Whether every numbers difference of the Round was over within a few seconds.

        A difference lasts at most from its first reading to the next different reading,
        or to the player's own death. One that is never seen to end is not brief. None
        when no snapshot showed a difference.
        """
        readings: list[tuple[float, str, float]] = []
        for snapshot in round_package.get("state_snapshots", []):
            ally, enemy = snapshot.get("ally_alive"), snapshot.get("enemy_alive")
            if ally is None or enemy is None:
                continue
            state = "advantage" if ally > enemy else "disadvantage" if ally < enemy else "even"
            readings.append((
                float(snapshot["time_sec"]), state,
                min(cls._source_confidence(snapshot, "ally_alive"),
                    cls._source_confidence(snapshot, "enemy_alive")),
            ))
        readings.sort(key=lambda item: item[0])
        deaths = [
            float(event["time_sec"]) for event in round_package.get("events", [])
            if event.get("type") == "player_death"
        ]
        lengths: list[float] = []
        previous = "even"
        for index, (time_sec, state, _) in enumerate(readings):
            if state != "even" and state != previous:
                ends = [t for t, other, _ in readings[index + 1:] if other != state][:1]
                ends += [t for t in deaths if t >= time_sec]
                lengths.append(min(ends) - time_sec if ends else math.inf)
            previous = state
        if not lengths:
            return None
        return (
            max(lengths) < BRIEF_NUMBERS_SEC,
            min(confidence for _, _, confidence in readings),
            "derived_code",
        )

    @staticmethod
    def _source_confidence(snapshot: dict[str, Any], field: str) -> float:
        """Confidence of the observation a snapshot field came from; absent means 0.0."""
        source = snapshot.get("source_confidence")
        value = source.get(field) if isinstance(source, dict) else None
        if isinstance(value, bool) or not isinstance(value, int | float):
            return 0.0
        if not math.isfinite(value) or not 0.0 <= value <= 1.0:
            return 0.0
        return float(value)

    @staticmethod
    def _feed_before(a: dict[str, Any], b: dict[str, Any]) -> bool | None:
        """Whether ``a``'s kill-feed entry appeared before ``b``'s (None: not known).
        Entries first read in different reads are ordered by the read; in one read,
        entries with different killer teams by their row (new entries are added at
        the bottom). Two entries of one killer team in one read are interchangeable."""
        a_attr, b_attr = a.get("attributes", {}), b.get("attributes", {})
        a_sec, b_sec = a_attr.get("feed_sec"), b_attr.get("feed_sec")
        if a_sec is None or b_sec is None:
            return None
        if float(a_sec) != float(b_sec):
            return float(a_sec) < float(b_sec)
        a_row, b_row = a_attr.get("feed_row"), b_attr.get("feed_row")
        if (
            a_row is None or b_row is None or a_row == b_row
            or a_attr.get("kill_feed_killer_team") == b_attr.get("kill_feed_killer_team")
        ):
            return None
        return int(a_row) < int(b_row)

    @staticmethod
    def _first_eliminations(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The kills that may be the Round's first elimination, when the Round's
        kills are its whole top-bar drop list: each kill whose drop interval no
        other kill's interval (or, for overlapping intervals, kill-feed entry)
        precedes. Empty when the list is not known to be whole. The recorder's own
        death is one of the ally drops, so it never adds a kill by the recorder."""
        kills = [e for e in events if e["type"] == "kill"]
        if not kills:
            return []
        for kill in kills:
            attributes = kill.get("attributes", {})
            proof = attributes.get("evidence_provenance")
            if not (
                isinstance(proof, dict)
                and proof.get("elimination_coverage")
                in {"top_bar_alive_counts", "top_bar_partial"}
                and isinstance(attributes.get("drop_bracket_sec"), list)
            ):
                return []

        def before(a: dict[str, Any], b: dict[str, Any]) -> bool:
            a_low, a_high = a["attributes"]["drop_bracket_sec"]
            b_low, b_high = b["attributes"]["drop_bracket_sec"]
            if a_high <= b_low:
                return True
            overlap = a_low < b_high and b_low < a_high
            return bool(overlap and FactBuilder._feed_before(a, b))

        return [k for k in kills if not any(before(o, k) for o in kills if o is not k)]

    @staticmethod
    def _earlier_eliminations(
        events: list[dict[str, Any]], index: int,
    ) -> list[dict[str, Any]] | None:
        """Eliminations before ``events[index]``, or None when their order is not
        known. The top-bar time orders them; two at the same time are ordered by
        their kill-feed entries (or as the producer listed them when one has no
        entry); a kill-feed order against the top-bar order, or two entries from the
        same kill-feed read at the same time, leave the order unknown."""
        event = events[index]
        time = float(event["time_sec"])
        has_feed = event.get("attributes", {}).get("feed_sec") is not None
        earlier = []
        for other_index, other in enumerate(events):
            if other_index == index or other["type"] not in {"kill", "player_death"}:
                continue
            other_time = float(other["time_sec"])
            by_feed = FactBuilder._feed_before(other, event)
            both_feed = has_feed and other.get("attributes", {}).get("feed_sec") is not None
            if other_time == time:
                if by_feed is not None:
                    before = by_feed
                elif both_feed:
                    return None  # read in the same kill-feed read: no order
                else:
                    before = other_index < index  # as the producer ordered them
            else:
                before = other_time < time
                if by_feed is not None and by_feed != before:
                    return None
            if before:
                earlier.append(other)
        return earlier

    @staticmethod
    def _eliminations_seen_alive(
        events: Sequence[Mapping[str, Any]], death: Mapping[str, Any]
    ) -> list[Mapping[str, Any]]:
        """Eliminations of others shown before the recorder's death.

        A top-bar drop first read at second ``h`` happened by ``h``. When the recorder
        was still observed alive at ``last_self_alive_sec >= h``, that elimination came
        before the recorder's death, whatever the rest of the Round's order is.
        """
        alive = death.get("last_self_alive_sec")
        if not isinstance(alive, int | float) or isinstance(alive, bool):
            return []
        if death.get("kill_feed_attribution") in {"conflict", "ambiguous"}:
            # The kill feed puts the recorder's death elsewhere: the timeline's
            # last alive reading is not trusted for ordering.
            return []
        if any(
            event.get("type") == "player_death"
            and "revived_at_sec" in event.get("attributes", {})
            for event in events
        ):
            # An earlier drop may be the recorder's own death before a revive.
            return []
        out = []
        for event in events:
            bracket = event.get("attributes", {}).get("drop_bracket_sec")
            if (
                event.get("type") == "kill"
                and isinstance(bracket, list | tuple)
                and len(bracket) == 2
                and float(bracket[1]) <= float(alive)
            ):
                out.append(event)
        return out

    @staticmethod
    def _freeze(value: Any) -> Any:
        if isinstance(value, dict):
            return tuple(sorted((key, FactBuilder._freeze(item)) for key, item in value.items()))
        if isinstance(value, list):
            return tuple(FactBuilder._freeze(item) for item in value)
        return value
