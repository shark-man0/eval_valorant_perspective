"""Evidence-bounded continuity rules for the shared development state owner.

This module revises rows supplied by ``DevelopmentGameTimeline``; it is not a
second state engine. Every revision cites retained native observations and keeps
the previous estimate. A revision is made only where general game invariants and
measured displays together exclude the alternatives:

* The displayed score never decreases within one recording and changes exactly
  when a Round is decided. Between two measured phase anchors whose surrounding
  score readings are equal, no Round boundary can have happened, so a BUY-BUY,
  ACTIVE-ACTIVE or ENDED-ENDED bracket keeps that phase. An ACTIVE anchor extends
  only to the last frame still displaying its score; an ENDED anchor extends back
  only to the first frame displaying its own score.
* The purchase phase precedes the combat phase of its Round and never follows
  it. After a measured BUY anchor and before the next measured BUY anchor, or
  before the combat start projected from two consistent countdown readings, at
  equal score readings, an unmeasured ACTIVE value (a single visual cue, never a
  measured anchor) is a purchase frame, and a Round start candidate lying wholly
  inside that interval is retired. Two start candidates within one second of
  each other are one boundary; the narrower bracket is kept.
* A one-point score increment after a measured ACTIVE phase is a Round decision
  candidate; a same-score BUY or ENDED to ACTIVE bracket is a Round start
  candidate whose bracket keeps the unobserved purchase phase inside it. Two
  consistent ACTIVE countdown readings narrow that bracket to the frame before
  the projected 1:40 display.
* A spectator panel during ACTIVE/ENDED, without any current owner HUD, remote or
  revival cue, is a non-living recorder hypothesis; living players do not spectate.
  Two such dead anchors in one unchanged-score Round bracket intervening frames
  that show no owner HUD, revival or purchase cue.
* A recorder that is not alive cannot hold the first-person view; every player
  is alive during the purchase phase, and a higher score than at the last death
  proves a respawn before a current owner HUD.

Missing frames, decode breaks, conflicting readings and unexplained gaps stop a
revision. Nothing here issues qualified Facts/Events or recorder ownership.
"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from fractions import Fraction
from typing import Any

from .evidence import digest, native_time, source_scope

VERSION = "development_evidence_continuity_v1"
ORIGIN = "evidence_continuity_projection"
# Sanity bounds from the competitive Round format; they only restrict revisions.
PHASE_LIMITS = {"BUY": Fraction(60), "ACTIVE": Fraction(150), "ENDED": Fraction(30)}
SCORE_SEARCH = Fraction(30)
# Displayed combat-phase countdown at a Round start (1:40).
ROUND_SECONDS = 100
CLOCK_WINDOW = Fraction(3)
# The countdown may be read for this long after the first ACTIVE anchor.
CLOCK_SEARCH = Fraction(60)
# The score display can follow the Round decision: on the ten DEVELOPMENT matches
# the result banner preceded the first updated score by at most 3 s. Old-score
# frames this close to the update are not assumed undecided.
DECISION_DISPLAY_LEAD = Fraction(5)
_CARRY = "bounded_missing_observation"
_PHASE_CUES = {"buy", "result", "intermission"}
_SELF_CUES = {"owner_hud", "remote", "revival"}
_NOT_ALIVE_CUES = {"spectator", "death", "downed", "recorder_elimination_display"}
_OWN_REASONS = {
    "same_score_phase_bracket",
    "active_score_unchanged",
    "ended_score_already_updated",
    "spectator_view_within_round",
    "dead_bracket_same_round",
    "purchase_phase_all_players_alive",
    "recorder_not_alive_views_another_actor",
    "new_round_since_death_and_current_owner_hud",
    "death_hypothesis_outlived_its_round",
    "active_countdown_since_projected_start",
    "purchase_resumes_at_same_score",
    "purchase_countdown_before_projected_start",
    "spectator_latch_outlived_its_round",
    "countdown_continues_earlier_phase",
    "countdown_leads_into_later_phase",
    "purchase_countdown_before_combat_countdown",
    "short_same_phase_bracket",
    "carry_into_purchase_countdown",
    "countdown_run_phase",
}
# A Round change between two frames of one phase needs at least a result phase and a
# 30 s purchase phase (or, between purchase phases, a combat phase as well), so a
# shorter unobserved bracket cannot contain one.
SHORT_BRACKET = {"ACTIVE": Fraction(30), "BUY": Fraction(20), "ENDED": Fraction(20)}
# A countdown chain bridges at most this many consecutive frames without a reading.
CHAIN_MISS = 3
# A phase's own reading is looked up this far into its run.
CHAIN_ANCHOR_SEARCH = Fraction(8)
# The displays of the one Round clock as ``m:ss``, in seconds: the purchase phase
# counts from at most 45, the combat phase from 100 to 15 (below that as ``ss.cc``)
# and the time after a decided Round from at most 7.
PURCHASE_CLOCK_MAX, COMBAT_CLOCK_MIN, POST_ROUND_CLOCK_MAX = 45, 14, 7
COUNTDOWN_MIN_READINGS = 3
# The next countdown is first read this soon after the previous one expired.
NEXT_COUNTDOWN = Fraction(4)


def _rows(frame: dict[str, Any], observations: dict[str, Any]) -> list[dict[str, Any]]:
    return [observations[i] for i in frame["observation_ids"]]


def _signals(rows: list[dict[str, Any]], *, strong_only: bool = True) -> set[str]:
    return {
        s for r in rows for s in r["signals"]
        if not strong_only or (
            r["context"].get("unqualified_view_model") is not True
            and r["context"].get("unqualified_round_model") is not True
        )
    }


def _scores(frame: dict[str, Any]) -> set[tuple[int, ...]]:
    return {
        tuple(row["displayed_score"])
        for row in frame.get("round_number", {}).get("score_observations", [])
        if row["eligible"]
    }


def _score_ids(frame: dict[str, Any]) -> list[str]:
    return [
        row["observation_id"]
        for row in frame.get("round_number", {}).get("score_observations", [])
        if row["eligible"]
    ]


def _segments(states: list[dict[str, Any]]) -> list[list[int]]:
    segments: list[list[int]] = []
    for i, frame in enumerate(states):
        if (
            not segments
            or not frame["continuity"].get("carry_allowed", False)
            or source_scope(states[segments[-1][-1]]["sample"]) != source_scope(frame["sample"])
        ):
            segments.append([i])
        else:
            segments[-1].append(i)
    return segments


def _anchor(estimate: dict[str, Any], values: set[str]) -> bool:
    """A measured estimate; short unverified carries never bound a revision."""
    return bool(
        estimate["value"] in values
        and estimate["hypotheses"] == [estimate["value"]]
        and estimate["reason"] not in _OWN_REASONS
        and estimate["uncertainty"] != "continuation_unverified"
    )


class _Reviser:
    def __init__(self, estimate: Callable[..., dict[str, Any]]) -> None:
        self.estimate = estimate
        self.history: list[dict[str, Any]] = []

    def __call__(
        self, frame: dict[str, Any], domain: str, value: str, alternatives: list[str],
        evidence: list[str], reason: str,
    ) -> None:
        before = deepcopy(frame[domain])
        after = self.estimate(
            value, alternatives=alternatives, reason=reason,
            evidence=[*before["evidence_ids"], *evidence], origin=ORIGIN,
        )
        after.update(
            rule_estimate=before,
            uncertainty="unresolved" if value == "UNKNOWN"
            else "unqualified_evidence_continuity_candidate",
        )
        frame[domain] = after
        self.history.append({
            "sample": deepcopy(frame["sample"]), "domain": domain, "before": before,
            "after": deepcopy(after), "evidence_ids": sorted(set(evidence)), "reason": reason,
            "qualified": False,
        })


def _nearest_score(
    states: list[dict[str, Any]], segment: list[int], position: int, step: int
) -> tuple[tuple[int, ...] | None, int | None]:
    """Nearest single score reading from a segment position, within a bounded window."""
    origin = native_time(states[segment[position]]["sample"])
    k = position
    while 0 <= k < len(segment):
        frame = states[segment[k]]
        if abs(native_time(frame["sample"]) - origin) > SCORE_SEARCH:
            return None, None
        scores = _scores(frame)
        if len(scores) > 1:
            return None, None
        if scores:
            return next(iter(scores)), k
        k += step
    return None, None


def _readings(states: list[dict[str, Any]], segment: list[int], lo: int, hi: int) -> set[Any]:
    out: set[Any] = set()
    for k in range(lo, hi + 1):
        out |= _scores(states[segment[k]])
    return out


def _clock(frame: dict[str, Any], observations: dict[str, Any]) -> tuple[int, list[str]] | None:
    rows = [r for r in _rows(frame, observations) if r["context"].get("timer_seconds") is not None]
    values = {r["context"]["timer_seconds"] for r in rows}
    if len(values) != 1:
        return None
    value = next(iter(values))
    return (value, [r["observation_id"] for r in rows]) if type(value) is int else None


def _menu_clock(
    frame: dict[str, Any], observations: dict[str, Any]
) -> tuple[int, list[str]] | None:
    """The Round clock, also where an open purchase menu withholds the calibrated reading.

    With the purchase menu open the top bar is not calibrated, so the context
    carries no timer, but the strict timer glyphs above the menu are still read.
    Such a reading is used only when the menu itself is detected and the value
    passes the same acceptance floor as a calibrated reading.
    """
    reading = _clock(frame, observations)
    if reading is not None:
        return reading
    # adapters imports the timeline engine, which imports this module.
    from .adapters import _accepted
    from .adapters import _clock as _clock_value

    values: set[int] = set()
    ids: list[str] = []
    for row in _rows(frame, observations):
        if row["context"].get("timer_seconds") is not None:
            return None  # A calibrated reading that _clock already found ambiguous.
        raw = row.get("raw") or {}
        ui = raw.get("ui") or {}
        if not (ui.get("buy_menu_grid_present") is True
                or ui.get("buy_menu_close_anchor_present") is True):
            continue
        timer = (raw.get("values") or {}).get("round_timer")
        value = _clock_value(_accepted(timer)) if isinstance(timer, dict) else None
        if value is not None:
            values.add(value)
            ids.append(row["observation_id"])
    if len(values) != 1:
        return None
    return next(iter(values)), ids


def _countdown_start(
    states: list[dict[str, Any]], observations: dict[str, Any], segment: list[int],
    b: int, score: tuple[int, ...],
) -> tuple[Fraction, list[str], int] | None:
    """Project a Round start from the measured ACTIVE countdown after anchor ``b``.

    The first frame (within ``CLOCK_SEARCH``) whose countdown reading is confirmed
    by a second consistent reading a few seconds later fixes the start at
    ``t - (ROUND_SECONDS - shown)``. Frames up to it must keep the same score and
    show no phase cue, so the countdown belongs to the same Round.
    """
    t_b = native_time(states[segment[b]]["sample"])
    for k in range(b, len(segment)):
        frame = states[segment[k]]
        t_k = native_time(frame["sample"])
        if t_k - t_b > CLOCK_SEARCH:
            return None
        if _signals(_rows(frame, observations)) & _PHASE_CUES or _scores(frame) - {score}:
            return None
        first = _clock(frame, observations)
        if first is None or not 30 <= first[0] <= ROUND_SECONDS:
            continue
        for m in range(k + 1, len(segment)):
            later_frame = states[segment[m]]
            dt = native_time(later_frame["sample"]) - t_k
            if dt > CLOCK_WINDOW:
                break
            later = _clock(later_frame, observations)
            if later is not None and dt > 0 and abs((first[0] - later[0]) - dt) <= 1:
                return t_k - (ROUND_SECONDS - first[0]), first[1] + later[1], first[0]
    return None


def _event(kind: str, low: dict[str, Any], high: dict[str, Any], evidence: list[str],
           basis: str, interval: tuple[dict[str, Any], dict[str, Any]]) -> dict[str, Any]:
    """``interval`` is the anchor pair that can contain only this one boundary."""
    result = {
        "kind": kind, "lower_sample": deepcopy(low["sample"]),
        "upper_sample": deepcopy(high["sample"]), "evidence_ids": sorted(set(evidence)),
        "status": "unqualified_evidence_continuity_candidate", "basis": basis,
        "single_boundary_interval": {
            "lower_sample": deepcopy(interval[0]["sample"]),
            "upper_sample": deepcopy(interval[1]["sample"]),
        },
        "internal_game_event_time": None, "qualified": False,
    }
    result["candidate_id"] = digest(result)
    return result


def _purchase_pass(
    states: list[dict[str, Any]], observations: dict[str, Any], segment: list[int],
    revise: _Reviser, brackets: list[tuple[tuple[str, ...], Fraction, Fraction]],
) -> None:
    """Unmeasured ACTIVE values inside a same-score purchase interval.

    The interval runs from a measured BUY anchor to the next measured BUY anchor,
    or to the combat start projected from the countdown after the next measured
    ACTIVE anchor. The purchase phase never follows the combat phase within one
    Round, so such a value is a purchase frame. The interval is recorded so that
    Round start candidates lying wholly inside it can be retired.
    """
    anchors = [
        k for k, i in enumerate(segment) if _anchor(states[i]["round"], {"BUY", "ACTIVE"})
    ]
    for a, b in zip(anchors, anchors[1:], strict=False):
        if b - a < 2:
            continue
        low, high = states[segment[a]], states[segment[b]]
        if low["round"]["value"] != "BUY":
            continue
        inner = [segment[k] for k in range(a + 1, b)]
        span = native_time(high["sample"]) - native_time(low["sample"])
        if span > PHASE_LIMITS["BUY"] or any(
            states[i]["round"]["value"] not in {"BUY", "ACTIVE", "UNKNOWN"}
            or _anchor(states[i]["round"], {"ACTIVE"})
            or _signals(_rows(states[i], observations)) & {"result", "intermission"}
            for i in inner
        ):
            continue
        left, left_at = _nearest_score(states, segment, a, -1)
        right, right_at = _nearest_score(states, segment, b, 1)
        if left is None or right != left or _readings(states, segment, a, b) - {left}:
            continue
        evidence = low["round"]["evidence_ids"] + high["round"]["evidence_ids"] + [
            x for k in (left_at, right_at) if k is not None
            for x in _score_ids(states[segment[k]])
        ]
        until = native_time(high["sample"])
        if high["round"]["value"] == "ACTIVE":
            # The combat countdown fixes when this Round's combat phase began;
            # the purchase phase lasts until then.
            projected = _countdown_start(states, observations, segment, b, left)
            if projected is None or projected[0] < native_time(low["sample"]) - 1:
                continue
            until = projected[0] - 1
            evidence = evidence + projected[1]
        targets = [
            i for i in inner
            if states[i]["round"]["value"] == "ACTIVE" and native_time(states[i]["sample"]) <= until
        ]
        if not targets:
            continue
        for i in targets:
            revise(states[i], "round", "BUY", ["BUY"], evidence,
                   "purchase_resumes_at_same_score")
        brackets.append((source_scope(low["sample"]), native_time(low["sample"]), until))


def _purchase_countdown_pass(
    states: list[dict[str, Any]], observations: dict[str, Any], segment: list[int],
    revise: _Reviser, brackets: list[tuple[tuple[str, ...], Fraction, Fraction]],
) -> None:
    """Rows showing the purchase countdown to a projected combat start are BUY.

    For a measured ACTIVE anchor whose countdown projects the combat start ``S``,
    earlier rows of the same score whose timer reading ``r`` satisfies
    ``t + r = S`` (integer display tolerance) display the purchase countdown of
    that Round. Two such readings are required, any other reading before ``S``
    or a result or intermission cue stops the rule, and only rows from the first
    reading up to ``S`` are revised. The interval (from the earlier anchor when it
    is a measured BUY) is recorded so that Round start candidates inside it are
    retired.
    """
    anchors = [
        k for k, i in enumerate(segment)
        if _anchor(states[i]["round"], {"BUY", "ACTIVE", "ENDED"})
    ]
    for a, b in zip(anchors, anchors[1:], strict=False):
        low, high = states[segment[a]], states[segment[b]]
        if b - a < 2 or high["round"]["value"] != "ACTIVE" or low["round"]["value"] == "ACTIVE":
            continue
        left, left_at = _nearest_score(states, segment, a, -1)
        right, _ = _nearest_score(states, segment, b, 1)
        if (
            left is None or left_at is None or right != left
            or _readings(states, segment, a, b) - {left}
        ):
            continue
        projected = _countdown_start(states, observations, segment, b, left)
        if projected is None:
            continue
        start, clock_ids, _ = projected
        matches: list[int] = []
        ids: list[str] = []
        conflict = False
        for k in range(a + 1, b):
            frame = states[segment[k]]
            t_k = native_time(frame["sample"])
            if t_k > start - 1:
                break
            # A result screen precedes the purchase phase; after a matching
            # reading it would contradict it.
            if _signals(_rows(frame, observations)) & {"result", "intermission"}:
                if matches:
                    conflict = True
                    break
                continue
            reading = _clock(frame, observations)
            if reading is None:
                continue
            if abs(t_k + reading[0] - start) <= 1:
                matches.append(k)
                ids += reading[1]
            elif matches:
                conflict = True
                break
        if conflict or len(matches) < 2:
            continue
        evidence = ids + clock_ids + _score_ids(states[segment[left_at]])
        first = low if low["round"]["value"] == "BUY" else states[segment[matches[0]]]
        brackets.append((source_scope(first["sample"]), native_time(first["sample"]), start - 1))
        for k in range(matches[0], b):
            frame = states[segment[k]]
            if native_time(frame["sample"]) > start - 1:
                break
            if _signals(_rows(frame, observations), strong_only=False) & _NOT_ALIVE_CUES:
                continue  # A current non-living cue contradicts the purchase phase.
            current = frame["round"]
            if current["value"] == "UNKNOWN" or (
                current["value"] == "ACTIVE" and not _anchor(current, {"ACTIVE"})
            ):
                revise(frame, "round", "BUY", ["BUY"], evidence,
                       "purchase_countdown_before_projected_start")


def _retire_starts_in_purchase(
    transitions: list[dict[str, Any]], brackets: list[tuple[tuple[str, ...], Fraction, Fraction]],
    superseded: list[dict[str, Any]],
) -> None:
    """Archive Round start candidates that lie wholly inside a purchase bracket."""
    kept = []
    for event in transitions:
        lo, hi = native_time(event["lower_sample"]), native_time(event["upper_sample"])
        scope = source_scope(event["upper_sample"])
        if event["kind"] == "round_start" and any(
            scope == sc and a <= lo and hi <= b for sc, a, b in brackets
        ):
            superseded.append({
                "rule_transition": deepcopy(event), "status": "superseded",
                "reason": "start_inside_same_score_purchase_bracket", "qualified": False,
            })
            continue
        kept.append(event)
    transitions[:] = kept


def _merge_overlapping_starts(
    transitions: list[dict[str, Any]], superseded: list[dict[str, Any]]
) -> None:
    """Keep one of two Round start candidates whose brackets overlap.

    Two Round starts are separated by at least a decided Round and a purchase
    phase, so candidates within one second of each other are the same boundary.
    The narrower bracket is kept; the other is archived.
    """
    starts = sorted(
        (e for e in transitions if e["kind"] == "round_start"),
        key=lambda e: (source_scope(e["upper_sample"]), native_time(e["lower_sample"])),
    )
    drop: set[int] = set()
    kept: dict[str, Any] | None = None
    for event in starts:
        if (
            kept is not None
            and source_scope(kept["upper_sample"]) == source_scope(event["upper_sample"])
            and native_time(event["lower_sample"]) - 1 <= native_time(kept["upper_sample"])
        ):
            width = native_time(event["upper_sample"]) - native_time(event["lower_sample"])
            kept_width = native_time(kept["upper_sample"]) - native_time(kept["lower_sample"])
            loser, kept = (event, kept) if width >= kept_width else (kept, event)
            drop.add(id(loser))
            superseded.append({
                "rule_transition": deepcopy(loser), "status": "superseded",
                "reason": "overlapping_round_start_candidate", "retained_candidate_id":
                kept.get("candidate_id"), "qualified": False,
            })
            continue
        kept = event
    transitions[:] = [e for e in transitions if id(e) not in drop]


def _round_pass(
    states: list[dict[str, Any]], observations: dict[str, Any], segment: list[int],
    revise: _Reviser, events: list[dict[str, Any]],
) -> None:
    anchors = [
        k for k, i in enumerate(segment)
        if _anchor(states[i]["round"], {"BUY", "ACTIVE", "ENDED"})
    ]
    for a, b in zip(anchors, anchors[1:], strict=False):
        if b - a < 2:
            continue  # Adjacent anchors: the main loop already owns that edge.
        low, high = states[segment[a]], states[segment[b]]
        pa, pb = low["round"]["value"], high["round"]["value"]
        inner = [segment[k] for k in range(a + 1, b)]
        # Unqualified candidates agreeing with the earlier anchor may lie in
        # between; they are neither anchors nor revised. Anything else stops.
        if any(
            not (
                states[i]["round"]["value"] == "UNKNOWN"
                and states[i]["round"]["reason"] == "unobserved"
                or states[i]["round"]["value"] == pa
                or states[i]["round"]["reason"] == "purchase_countdown_before_projected_start"
            )
            or _signals(_rows(states[i], observations)) & _PHASE_CUES
            for i in inner
        ):
            continue
        targets = [i for i in inner if states[i]["round"]["value"] == "UNKNOWN"]
        span = native_time(high["sample"]) - native_time(low["sample"])
        left, left_at = _nearest_score(states, segment, a, -1)
        right, right_at = _nearest_score(states, segment, b, 1)
        if left is None or left_at is None:
            continue
        evidence = low["round"]["evidence_ids"] + high["round"]["evidence_ids"]
        unchanged = bool(
            right is not None and right == left
            and not _readings(states, segment, a, b) - {left}
        )
        bracket_ids = [
            x for k in (left_at, right_at) if k is not None
            for x in _score_ids(states[segment[k]])
        ]
        if pa == pb and span <= PHASE_LIMITS[pa] and unchanged:
            for i in targets:
                revise(states[i], "round", pa, [pa], evidence + bracket_ids,
                       "same_score_phase_bracket")
            continue
        # ENDED already shows the next Round's score; the same score while ACTIVE
        # means exactly that next Round started in between (purchase unobserved).
        if unchanged and pb == "ACTIVE" and (
            pa == "BUY" and span <= PHASE_LIMITS["BUY"]
            or pa == "ENDED" and span <= PHASE_LIMITS["ENDED"] + PHASE_LIMITS["BUY"]
        ):
            basis = ("same_score_purchase_to_active_bracket" if pa == "BUY"
                     else "same_score_result_to_active_bracket")
            lower, upper, ids = low, high, evidence + bracket_ids
            projected = _countdown_start(states, observations, segment, b, left)
            if projected is not None:
                start, clock_ids, shown = projected
                # The earlier anchor is measured before the start; the projection
                # may not place the start before it (integer display tolerance).
                before = [k for k in range(a, b)
                          if native_time(states[segment[k]]["sample"]) <= start - 1] or [a]
                after = [k for k in range(a + 1, b + 1)
                         if native_time(states[segment[k]]["sample"]) >= start + 1]
                if (
                    start >= native_time(low["sample"]) - 1
                    and after and before[-1] < after[0]
                ):
                    lower = states[segment[before[-1]]]
                    upper = states[segment[after[0]]]
                    ids = ids + clock_ids
                    basis += "+active_countdown_projection"
                    # The countdown proves the Round has run since the projected start.
                    for k in range(after[0], b):
                        frame = states[segment[k]]
                        if frame["round"]["value"] == "UNKNOWN":
                            revise(frame, "round", "ACTIVE", ["ACTIVE"],
                                   high["round"]["evidence_ids"] + clock_ids,
                                   "active_countdown_since_projected_start")
                else:
                    projected = None
            event = _event("round_start", lower, upper, ids, basis, (low, high))
            if projected is not None:
                event["countdown_projection"] = {
                    "displayed_seconds": shown, "round_seconds": ROUND_SECONDS,
                    "basis": "two_consistent_countdown_readings",
                }
            events.append(event)
            continue
        if pa != "ACTIVE" or span > PHASE_LIMITS["ACTIVE"]:
            continue
        # ACTIVE persists while its score is still displayed. The last such frame
        # may already show a Round result, so it stays unrevised.
        last_same, changed_at = a, None
        for k in range(a + 1, b + 1):
            scores = _scores(states[segment[k]])
            if len(scores) > 1:
                break
            if scores == {left}:
                last_same = k
            elif scores:
                changed_at = k
                break
        if changed_at is None:
            continue
        # The Round is known undecided only at a measured ACTIVE cue, or at an
        # old-score frame earlier than the score update by the display lead.
        t_change = native_time(states[segment[changed_at]]["sample"])
        undecided = a
        for k in range(a + 1, last_same + 1):
            frame = states[segment[k]]
            cues = _signals(_rows(frame, observations))
            if "result" in cues:
                break
            if "active" in cues or native_time(frame["sample"]) <= t_change - DECISION_DISPLAY_LEAD:
                undecided = k
        for k in range(a + 1, undecided + 1):
            if states[segment[k]]["round"]["value"] == "UNKNOWN":
                revise(states[segment[k]], "round", "ACTIVE", ["ACTIVE"],
                       evidence + _score_ids(states[segment[last_same]]),
                       "active_score_unchanged")
        new = next(iter(_scores(states[segment[changed_at]])))
        if (
            len(new) != len(left) or any(n < o for n, o in zip(new, left, strict=True))
            or sum(new) - sum(left) != 1
            or _readings(states, segment, changed_at, b) - {new}
        ):
            continue
        upper = states[segment[changed_at]]
        for k in range(undecided + 1, changed_at):
            if "result" in _signals(_rows(states[segment[k]], observations)):
                upper = states[segment[k]]
                break
        events.append(_event(
            "round_end", states[segment[undecided]], upper,
            evidence + _score_ids(states[segment[undecided]]) + _score_ids(upper),
            "measured_active_phase_and_one_point_score_increment", (low, high),
        ))
        if pb == "ENDED" and right == new and all(
            states[segment[k]]["round"]["value"] == "UNKNOWN" for k in range(changed_at, b)
        ):
            for k in range(changed_at, b):
                revise(states[segment[k]], "round", "ENDED", ["ENDED"],
                       high["round"]["evidence_ids"] + _score_ids(upper),
                       "ended_score_already_updated")


def _new_round_seen(
    states: list[dict[str, Any]], segment: list[int], since: int, now: int,
    starts: list[tuple[Fraction, Fraction]],
) -> bool:
    """A measured purchase phase or a Round start bracket lies after the death."""
    t0 = native_time(states[segment[since]]["sample"])
    t1 = native_time(states[segment[now]]["sample"])
    if any(t0 <= lo and hi <= t1 for lo, hi in starts):
        return True
    return any(
        _anchor(states[segment[k]]["round"], {"BUY"}) for k in range(since + 1, now + 1)
    )


def _respawned(frame: dict[str, Any], weak: set[str]) -> bool:
    """Current owner HUD inside a measured BUY/ACTIVE phase, with no death cue."""
    return bool(
        "owner_hud" in weak
        and not weak & {
            "spectator", "remote", "death", "downed", "report",
            "recorder_elimination_display",
        }
        and frame["round"]["value"] in {"BUY", "ACTIVE"}
        and "UNKNOWN" not in frame["round"]["hypotheses"]
        and frame["camera"]["value"] in {"SELF", "UNKNOWN"}
    )


def _life_pass(
    states: list[dict[str, Any]], observations: dict[str, Any], segment: list[int],
    revise: _Reviser, starts: list[tuple[Fraction, Fraction]],
) -> None:
    for i in segment:
        frame = states[i]
        rows = _rows(frame, observations)
        strong, weak = _signals(rows), _signals(rows, strong_only=False)
        # A measured spectator panel, or three separately measured cues together:
        # the learned spectator view, the combat report and the recorder's alias
        # in the elimination display. None of them alone is a death.
        combined = bool(
            "report" in strong
            and "spectator" in weak
            and "recorder_elimination_display" in weak
        )
        if (
            frame["life"]["value"] == "UNKNOWN"
            and frame["camera"]["value"] == "SPECTATOR"
            and ("spectator" in strong or combined)
            and not weak & (_SELF_CUES | {"buy", "death", "downed"})
            and frame["round"]["value"] in {"ACTIVE", "ENDED"}
        ):
            revise(frame, "life", "DEAD", ["DEAD", "DOWNED"],
                   [r["observation_id"] for r in rows
                    if set(r["signals"]) & {"spectator", "report", "recorder_elimination_display"}]
                   + frame["camera"]["evidence_ids"] + frame["round"]["evidence_ids"],
                   "spectator_view_within_round")
    anchors = [k for k, i in enumerate(segment) if states[i]["life"]["value"] == "DEAD"
               and "UNKNOWN" not in states[i]["life"]["hypotheses"]]
    for a, b in zip(anchors, anchors[1:], strict=False):
        if b - a < 2:
            continue
        low, high = states[segment[a]], states[segment[b]]
        if native_time(high["sample"]) - native_time(low["sample"]) > PHASE_LIMITS["ACTIVE"]:
            continue
        inner = [segment[k] for k in range(a + 1, b)]
        if any(
            states[i]["life"]["value"] != "UNKNOWN"
            or _signals(_rows(states[i], observations), strong_only=False)
            & (_SELF_CUES | {"buy"})
            or states[i]["round"]["value"] in {"BUY", "INTERMISSION"}
            or states[i]["camera"]["value"] in {"SELF", "REMOTE"}
            for i in inner
        ):
            continue
        left, _ = _nearest_score(states, segment, a, -1)
        right, _ = _nearest_score(states, segment, b, 1)
        if left is None or left != right or _readings(states, segment, a, b) - {left}:
            continue
        for i in inner:
            revise(states[i], "life", "DEAD", ["DEAD", "DOWNED"],
                   low["life"]["evidence_ids"] + high["life"]["evidence_ids"],
                   "dead_bracket_same_round")
    # A displayed score above the one shown at the last dead anchor proves that
    # a new Round, and therefore a respawn, happened in between.
    dead_score: tuple[int, ...] | None = None
    dead_at = 0
    for k, i in enumerate(segment):
        frame = states[i]
        weak = _signals(_rows(frame, observations), strong_only=False)
        life = frame["life"]
        if life["value"] == "DEAD" and "UNKNOWN" not in life["hypotheses"]:
            # Only a measured death fixes the Round; latched copies carry it on.
            if (
                life["reason"] != "observed_death_latch"
                and life["uncertainty"] != "continuation_unverified"
            ):
                dead_score, _ = _nearest_score(states, segment, k, -1)
                dead_at = k
            continue
        current, _ = _nearest_score(states, segment, k, -1)
        if (
            dead_score is not None and current is not None
            and frame["life"]["value"] == "UNKNOWN"
            and frame["life"]["reason"] in {
                "return_edge_unobserved", "candidate_return_edge_unobserved"
            }
            and _respawned(frame, weak)
            and len(current) == len(dead_score)
            and all(c >= d for c, d in zip(current, dead_score, strict=True))
            and sum(current) > sum(dead_score)
            and _new_round_seen(states, segment, dead_at, k, starts)
        ):
            revise(frame, "life", "ALIVE", ["ALIVE"],
                   _score_ids(frame) + frame["camera"]["evidence_ids"],
                   "new_round_since_death_and_current_owner_hud")
    # An open death hypothesis cannot outlive the Round it was raised in. The score
    # rises when the Round result is shown, while the dead recorder keeps spectating
    # until the next purchase phase, so a higher score alone does not end the
    # Round: a purchase phase or a Round start bracket must also lie after the run
    # began. Then, without a fresh death cue, the stale value is withdrawn; with a
    # current owner HUD the recorder is alive.
    run_score: tuple[int, ...] | None = None
    run_at = 0
    for k, i in enumerate(segment):
        frame = states[i]
        life = frame["life"]
        if not (life["value"] == "DEAD" and "UNKNOWN" in life["hypotheses"]):
            if life["value"] != "UNKNOWN":
                run_score = None
            continue
        current, _ = _nearest_score(states, segment, k, -1)
        if run_score is None:
            run_score, run_at = current, k
            continue
        weak = _signals(_rows(frame, observations), strong_only=False)
        if (
            current is None or len(current) != len(run_score)
            or any(c < d for c, d in zip(current, run_score, strict=True))
            or sum(current) <= sum(run_score)
            or weak & {"death", "downed", "recorder_elimination_display", "spectator"}
            or not _new_round_seen(states, segment, run_at, k, starts)
        ):
            continue
        if _respawned(frame, weak):
            revise(frame, "life", "ALIVE", ["ALIVE"],
                   _score_ids(frame) + frame["camera"]["evidence_ids"],
                   "new_round_since_death_and_current_owner_hud")
        else:
            revise(frame, "life", "UNKNOWN", ["UNKNOWN", "ALIVE", "DEAD"],
                   _score_ids(frame), "death_hypothesis_outlived_its_round")
    for i in segment:
        frame = states[i]
        weak = _signals(_rows(frame, observations), strong_only=False)
        # A recorder that is not alive cannot hold the first-person view.
        if (
            frame["camera"]["value"] == "UNKNOWN"
            and frame["life"]["value"] == "DEAD"
            and "UNKNOWN" not in frame["life"]["hypotheses"]
            and not weak & _SELF_CUES
        ):
            revise(frame, "camera", "SPECTATOR", ["SPECTATOR"], frame["life"]["evidence_ids"],
                   "recorder_not_alive_views_another_actor")
        # A latched death hypothesis (not a current death cue) inside a purchase
        # phase is stale: every player is alive in the purchase phase.
        stale_death = (
            frame["life"]["value"] == "DEAD"
            and frame["life"]["reason"] == "victim_display_and_owned_spectator_hypothesis"
            and frame["round"]["reason"] == "purchase_countdown_before_projected_start"
            and not weak & _NOT_ALIVE_CUES
        )
        carried_view = frame["camera"]["reason"] in {
            "bounded_missing_observation", "recorder_not_alive_views_another_actor"
        }
        if stale_death and frame["camera"]["value"] == "SPECTATOR" and carried_view:
            # The carried spectator view belongs to the stale death, not to a display;
            # a living recorder in the purchase phase holds its own view.
            revise(frame, "camera", "SELF", ["SELF"],
                   frame["round"]["evidence_ids"], "spectator_latch_outlived_its_round")
        if (
            (frame["life"]["value"] == "UNKNOWN" or stale_death)
            and frame["round"]["value"] == "BUY"
            and "UNKNOWN" not in frame["round"]["hypotheses"]
            and frame["camera"]["value"] != "SPECTATOR"
            and not weak & {"spectator", "remote", "death", "downed"}
        ):
            revise(frame, "life", "ALIVE", ["ALIVE"], frame["round"]["evidence_ids"],
                   "purchase_phase_all_players_alive")
    # The same latched hypothesis carried just past such a purchase phase, while
    # the first-person view is still held, has no current support: withdrawn.
    for previous, i in zip(segment, segment[1:], strict=False):
        frame, before = states[i], states[previous]
        if (
            frame["life"]["value"] == "DEAD"
            and frame["life"]["reason"] == "victim_display_and_owned_spectator_hypothesis"
            and frame["camera"]["value"] in {"SELF", "REMOTE"}
            and before["life"]["value"] == "ALIVE"
            and before["life"]["reason"] in {
                "purchase_phase_all_players_alive", "new_round_since_death_and_current_owner_hud"
            }
            and before["round"]["reason"] == "purchase_countdown_before_projected_start"
            and not _scores(frame) - _scores(before)
            and not _signals(_rows(frame, observations), strong_only=False) & _NOT_ALIVE_CUES
        ):
            revise(frame, "life", "UNKNOWN", ["UNKNOWN", "ALIVE", "DEAD"],
                   before["life"]["evidence_ids"], "death_hypothesis_outlived_its_round")


def apply_evidence_continuity(
    states: list[dict[str, Any]], observations: dict[str, Any],
    estimate: Callable[..., dict[str, Any]],
    transitions: list[dict[str, Any]] | None = None,
    superseded: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return revision history and added unqualified event candidates.

    Retired Round start candidates are removed from ``transitions`` and archived
    in ``superseded``.
    """
    revise = _Reviser(estimate)
    events: list[dict[str, Any]] = []
    archive = superseded if superseded is not None else []
    for segment in _segments(states):
        brackets: list[tuple[tuple[str, ...], Fraction, Fraction]] = []
        _purchase_countdown_pass(states, observations, segment, revise, brackets)
        _purchase_pass(states, observations, segment, revise, brackets)
        if transitions is not None and brackets:
            _retire_starts_in_purchase(transitions, brackets, archive)
        _round_pass(states, observations, segment, revise, events)
        if transitions is not None:
            _merge_overlapping_starts(transitions, archive)
        starts = [
            (native_time(e["lower_sample"]), native_time(e["upper_sample"]))
            for e in [*(transitions or []), *events] if e["kind"] == "round_start"
        ]
        _life_pass(states, observations, segment, revise, starts)
    _demote_current_view_maps(states, revise.history)
    _post_round_countdown(states, observations, transitions or [], revise)
    for segment in _segments(states):
        _clock_chain_pass(states, observations, segment, revise)
        _countdown_run_pass(states, observations, segment, revise)
    _widen_score_display_ends(states, observations, transitions or [])
    _open_zero_width_ends(states, observations, transitions or [])
    _relocate_revised_edges(states, transitions or [])
    _relocate_end_edges_into_ended_runs(states, transitions or [])
    return revise.history, events


# Cues that a frame is not in the given phase.
_OTHER_PHASE_CUES = {
    "ACTIVE": {"buy", "result", "intermission"},
    "BUY": {"active", "result", "intermission"},
    "ENDED": {"active", "buy", "intermission"},
}


def _clock_chain_pass(
    states: list[dict[str, Any]], observations: dict[str, Any], segment: list[int],
    revise: _Reviser,
) -> None:
    """Fill unobserved Round values from the one Round clock around them.

    The clock counts down one second per second within a phase, and each phase
    restarts it. For a run of UNKNOWN frames between two known phases:

    * frames whose readings continue the countdown read in the phase before the
      run (``countdown_continues_earlier_phase``) or in the phase after it
      (``countdown_leads_into_later_phase``) belong to that phase;
    * before a combat countdown first read at ``v >= 80`` at ``t``, frames whose
      reading ``r`` satisfies ``t_k + r = t + v - ROUND_SECONDS`` show the
      purchase countdown that ends at that combat start
      (``purchase_countdown_before_combat_countdown``);
    * a run between two frames of the same phase that is shorter than a Round
      change can be (``SHORT_BRACKET``), shows no other score and no other phase
      cue, lies in that phase (``short_same_phase_bracket``).

    A countdown chain follows matching readings, bridges at most ``CHAIN_MISS``
    frames without one, keeps only frames up to its last matching reading, and
    stops at any other reading or a cue of another phase. A frame that two rules
    assign to different phases stays UNKNOWN. A purchase frame is not assigned
    where a measured value shows the recorder not alive; a carried death and the
    spectator view carried with it are withdrawn to UNKNOWN there, and an unknown
    life without a spectator view becomes ALIVE, as every player is alive in the
    purchase phase.
    """
    def cue_against(i: int, phase: str) -> bool:
        return bool(_signals(_rows(states[i], observations)) & _OTHER_PHASE_CUES[phase])

    def anchor_reading(k: int, step: int, phase: str) -> tuple[Fraction, int, list[str]] | None:
        """The nearest reading of a frame not carried, in the run of ``phase`` from ``k``."""
        origin = native_time(states[segment[k]]["sample"])
        while 0 <= k < len(segment) and states[segment[k]]["round"]["value"] == phase:
            frame = states[segment[k]]
            if abs(native_time(frame["sample"]) - origin) > CHAIN_ANCHOR_SEARCH:
                return None
            # A carried value is no observation of the phase its reading shows.
            reading = (None if frame["round"]["reason"] == _CARRY
                       else _menu_clock(frame, observations))
            if reading is not None:
                return native_time(frame["sample"]), reading[0], reading[1]
            k += step
        return None

    def chain(
        positions: list[int], phase: str, t0: Fraction, v0: int, minimum: int,
    ) -> tuple[list[int], list[str]]:
        """Positions, ordered away from the anchor, that read ``v0 - (t - t0)``."""
        got: list[int] = []
        ids: list[str] = []
        kept = 0
        miss = 0
        for k in positions:
            frame = states[segment[k]]
            if cue_against(segment[k], phase):
                break
            reading = _menu_clock(frame, observations)
            if reading is None:
                miss += 1
                if miss > CHAIN_MISS:
                    break
                got.append(k)
                continue
            want = v0 - (native_time(frame["sample"]) - t0)
            if abs(reading[0] - want) > 1 or reading[0] < minimum:
                break
            miss = 0
            got.append(k)
            ids += reading[1]
            kept = len(got)
        return got[:kept], ids

    k = 0
    while k < len(segment):
        if states[segment[k]]["round"]["value"] != "UNKNOWN":
            k += 1
            continue
        j = k
        while j < len(segment) and states[segment[j]]["round"]["value"] == "UNKNOWN":
            j += 1
        gap = list(range(k, j))
        left = states[segment[k - 1]]["round"]["value"] if k > 0 else None
        right = states[segment[j]]["round"]["value"] if j < len(segment) else None
        proposed: dict[int, tuple[str, list[str], str]] = {}
        conflicts: set[int] = set()

        if left in _OTHER_PHASE_CUES:
            a = anchor_reading(k - 1, -1, left)
            if a is not None:
                found, ids = chain(gap, left, a[0], a[1], 1)
                _propose(proposed, conflicts, found, a[2] + ids, left,
                         "countdown_continues_earlier_phase")
        if right in _OTHER_PHASE_CUES:
            b = anchor_reading(j, 1, right)
            if b is not None:
                found, ids = chain(gap[::-1], right, b[0], b[1], 0)
                _propose(proposed, conflicts, found, b[2] + ids, right,
                         "countdown_leads_into_later_phase")
        if right == "ACTIVE":
            b = anchor_reading(j, 1, "ACTIVE")
            if b is not None and 80 <= b[1] <= ROUND_SECONDS:
                start = b[0] + b[1] - ROUND_SECONDS
                before = [p for p in gap[::-1]
                          if native_time(states[segment[p]]["sample"]) <= start - 1]
                found, ids = chain(before, "BUY", start, 0, 1)
                _propose(proposed, conflicts, found, b[2] + ids, "BUY",
                         "purchase_countdown_before_combat_countdown")
        if left is not None and left == right and left in SHORT_BRACKET:
            span = (native_time(states[segment[j]]["sample"])
                    - native_time(states[segment[k - 1]]["sample"]))
            if (
                span <= SHORT_BRACKET[left]
                and len(_readings(states, segment, k - 1, j)) <= 1
                and not any(cue_against(segment[p], left) for p in gap)
            ):
                ids = (states[segment[k - 1]]["round"]["evidence_ids"]
                       + states[segment[j]]["round"]["evidence_ids"])
                for p in gap:
                    if p not in proposed:
                        proposed[p] = (left, ids, "short_same_phase_bracket")
        _assign(states, observations, segment, proposed, conflicts, revise)
        k = j


def _assign(
    states: list[dict[str, Any]], observations: dict[str, Any], segment: list[int],
    proposed: dict[int, tuple[str, list[str], str]], conflicts: set[int], revise: _Reviser,
) -> None:
    """Apply proposed Round phases, with the purchase phase's effect on life and view."""
    for p, (phase, ids, reason) in sorted(proposed.items()):
        frame = states[segment[p]]
        if p in conflicts:
            continue
        if phase == "BUY":
            carried_dead = (frame["life"]["value"] == "DEAD"
                            and frame["life"]["reason"] == _CARRY)
            if (
                frame["life"]["value"] == "DEAD" and not carried_dead
                or _signals(_rows(frame, observations), strong_only=False) & _NOT_ALIVE_CUES
            ):
                continue  # A measured non-living value contradicts the purchase phase.
            # Every player is alive in the purchase phase, so a carried death
            # (and the spectator view carried with it) did not reach this frame.
            if carried_dead:
                revise(frame, "life", "UNKNOWN", ["UNKNOWN", "ALIVE", "DEAD"], ids,
                       "carry_into_purchase_countdown")
            if frame["camera"]["value"] == "SPECTATOR" and frame["camera"]["reason"] == _CARRY:
                revise(frame, "camera", "UNKNOWN", ["UNKNOWN", "SELF", "SPECTATOR"], ids,
                       "carry_into_purchase_countdown")
        revise(frame, "round", phase, [phase], ids, reason)
        if (
            phase == "BUY" and frame["life"]["value"] == "UNKNOWN"
            and frame["camera"]["value"] != "SPECTATOR"
            and not _signals(_rows(frame, observations), strong_only=False)
            & {"spectator", "remote", "death", "downed"}
        ):
            revise(frame, "life", "ALIVE", ["ALIVE"], ids, "purchase_phase_all_players_alive")


def _run_clock(
    frame: dict[str, Any], observations: dict[str, Any]
) -> tuple[int, list[str]] | None:
    """The one accepted clock reading, also where the top bar was not calibrated.

    An uncalibrated reading is only used inside a countdown that further readings
    confirm (``_countdown_run_pass``).
    """
    from .adapters import _accepted
    from .adapters import _clock as _clock_value

    values: set[int] = set()
    ids: list[str] = []
    for row in _rows(frame, observations):
        value = row["context"].get("timer_seconds")
        if type(value) is not int:
            timer = ((row.get("raw") or {}).get("values") or {}).get("round_timer")
            value = _clock_value(_accepted(timer)) if isinstance(timer, dict) else None
        if value is not None:
            values.add(value)
            ids.append(row["observation_id"])
    return (next(iter(values)), ids) if len(values) == 1 else None


def _countdown_runs(
    states: list[dict[str, Any]], observations: dict[str, Any], segment: list[int],
) -> list[list[tuple[int, Fraction, int, list[str]]]]:
    """Consecutive readings (position, time, value, ids) that expire at one time."""
    runs: list[list[tuple[int, Fraction, int, list[str]]]] = []
    for k, i in enumerate(segment):
        reading = _run_clock(states[i], observations)
        if reading is None:
            continue
        t = native_time(states[i]["sample"])
        if runs:
            _, t0, v0, _ = runs[-1][0]
            _, _, last, _ = runs[-1][-1]
            if reading[0] <= last and abs((t + reading[0]) - (t0 + v0)) <= 1:
                runs[-1].append((k, t, *reading))
                continue
        runs.append([(k, t, *reading)])
    return runs


def _countdown_phase(
    run: list[tuple[int, Fraction, int, list[str]]],
    following: list[tuple[int, Fraction, int, list[str]]] | None,
) -> str | None:
    """The phase whose clock a whole countdown shows, or None where two could."""
    if len(run) < COUNTDOWN_MIN_READINGS:
        return None
    high, low = run[0][2], run[-1][2]
    if high > PURCHASE_CLOCK_MAX:
        return "ACTIVE" if low >= COMBAT_CLOCK_MIN else None
    if low >= COMBAT_CLOCK_MIN:
        return None
    if high > POST_ROUND_CLOCK_MAX:
        return "BUY"
    if following is None or len(following) < COUNTDOWN_MIN_READINGS:
        return None
    _, t, value, _ = following[0]
    if t - (run[0][1] + high) > NEXT_COUNTDOWN:
        return None
    if value >= ROUND_SECONDS - 10:
        return "BUY"
    return "ENDED" if 20 <= value <= PURCHASE_CLOCK_MAX else None


def _countdown_run_pass(
    states: list[dict[str, Any]], observations: dict[str, Any], segment: list[int],
    revise: _Reviser,
) -> None:
    """Give every frame of one countdown the phase that countdown belongs to.

    Readings that expire at one time are one countdown and so one phase. Which one
    follows from the values it shows and, for the last seconds alone, from the
    countdown that comes next: the combat clock follows the purchase phase, a
    purchase clock follows a decided Round. No neighbouring phase is needed.

    Frames between two readings of the countdown count as well. UNKNOWN frames and
    inferred values that differ are revised (``countdown_run_phase``); a value
    observed on the frame itself and conflicting observations are kept. A countdown
    during which two frames cue another phase is left alone. A frame reading
    ``0:00`` is left alone too: the phase changes within that second.
    """
    runs = _countdown_runs(states, observations, segment)
    for n, run in enumerate(runs):
        phase = _countdown_phase(run, runs[n + 1] if n + 1 < len(runs) else None)
        if phase is None:
            continue
        expiry = run[0][1] + run[0][2]
        zero = {k for k, _, value, _ in run if value == 0}
        inner = [k for k in range(run[0][0], run[-1][0] + 1)
                 if k not in zero and native_time(states[segment[k]]["sample"]) < expiry]
        against = {k for k in inner if _signals(_rows(states[segment[k]], observations))
                   & _OTHER_PHASE_CUES[phase]}
        if len(against) > 1:
            continue
        ids = sorted({i for reading in run for i in reading[3]})
        proposed = {
            k: (phase, ids, "countdown_run_phase") for k in inner
            if k not in against
            and (current := states[segment[k]]["round"])["value"] != phase
            and current["origin"] != "observation_projection"
            and current["reason"] != "conflicting_observations"
        }
        _assign(states, observations, segment, proposed, set(), revise)


def _propose(
    proposed: dict[int, tuple[str, list[str], str]], conflicts: set[int],
    found: list[int], ids: list[str], phase: str, reason: str,
) -> None:
    for p in found:
        if p in proposed and proposed[p][0] != phase:
            conflicts.add(p)
        else:
            proposed.setdefault(p, (phase, ids, reason))


def _relocate_revised_edges(
    states: list[dict[str, Any]], transitions: list[dict[str, Any]]
) -> None:
    """Move a named edge whose lower frame already holds the edge's after-state.

    A revision or an earlier carry can show that the change happened before the
    rule edge. The edge moves to the first frame of that run, with the rule edge
    kept under ``rule_transition``.
    """
    index = {f["sample"]["sample_sha256"]: i for i, f in enumerate(states)}
    for event in transitions:
        domain = event.get("domain")
        if event["kind"] in {"state_change", "round_start", "round_end"} or domain not in {
            "round", "life", "camera"
        }:
            continue
        lo = index.get(event["lower_sample"]["sample_sha256"])
        if lo is None:
            continue
        after = event.get("after")
        if states[lo][domain]["value"] != after:
            continue
        m = lo
        while (
            m > 0 and states[m - 1][domain]["value"] == after
            and states[m]["continuity"].get("carry_allowed", False)
            and source_scope(states[m - 1]["sample"]) == source_scope(states[m]["sample"])
        ):
            m -= 1
        if m == 0 or not states[m]["continuity"].get("carry_allowed", False):
            continue
        event["rule_transition"] = deepcopy(event)
        event["lower_sample"] = deepcopy(states[m - 1]["sample"])
        event["upper_sample"] = deepcopy(states[m]["sample"])
        event["before"] = states[m - 1][domain]["value"]
        event["evidence_ids"] = sorted(set(event["evidence_ids"])
                                       | set(states[m][domain]["evidence_ids"]))
        event["edge_basis"] = "earliest_frame_of_revised_run"


def _relocate_end_edges_into_ended_runs(
    states: list[dict[str, Any]], transitions: list[dict[str, Any]]
) -> None:
    """Move a Round end edge whose lower frame is already ENDED to the start of that run.

    A revision (a measured result display, or the post-round countdown) can show
    the Round decided before the rule edge. Both endpoints would then hold ENDED
    and the edge would bracket no change, so it moves to the first frame of the
    ENDED run, with the frame before it as the lower bound. The rule's own
    samples are kept.
    """
    index = {f["sample"]["sample_sha256"]: i for i, f in enumerate(states)}
    for event in transitions:
        if event["kind"] != "round_end":
            continue
        lo = index.get(event["lower_sample"]["sample_sha256"])
        hi = index.get(event["upper_sample"]["sample_sha256"])
        if lo is None or hi is None or states[lo]["round"]["value"] != "ENDED":
            continue
        if states[hi]["round"]["value"] != "ENDED":
            continue
        m = lo
        while (
            m > 0 and states[m - 1]["round"]["value"] == "ENDED"
            and states[m]["continuity"].get("carry_allowed", False)
            and source_scope(states[m - 1]["sample"]) == source_scope(states[m]["sample"])
        ):
            m -= 1
        if m == 0 or not states[m]["continuity"].get("carry_allowed", False):
            continue
        event.setdefault("rule_lower_sample", deepcopy(event["lower_sample"]))
        event.setdefault("rule_upper_sample", deepcopy(event["upper_sample"]))
        event["lower_sample"] = deepcopy(states[m - 1]["sample"])
        event["upper_sample"] = deepcopy(states[m]["sample"])
        event["evidence_ids"] = sorted(set(event["evidence_ids"])
                                       | set(states[m]["round"]["evidence_ids"]))
        event["edge_basis"] = "earliest_frame_of_ended_run"


def _decided_at(states: list[dict[str, Any]], u: int) -> bool:
    """The frame shows a score one point above the latest earlier single reading."""
    now = _scores(states[u])
    if len(now) != 1:
        return False
    t_u = native_time(states[u]["sample"])
    k = u - 1
    while k >= 0 and t_u - native_time(states[k]["sample"]) <= SCORE_SEARCH:
        if not states[k + 1]["continuity"].get("carry_allowed", False):
            return False
        earlier = _scores(states[k])
        if len(earlier) > 1:
            return False
        if earlier and earlier != now:
            (old,), (new,) = earlier, now
            return len(old) == len(new) and all(
                b >= a for a, b in zip(old, new, strict=True)
            ) and sum(new) - sum(old) == 1
        k -= 1
    return False


def _post_round_countdown(
    states: list[dict[str, Any]], observations: dict[str, Any],
    transitions: list[dict[str, Any]], revise: _Reviser,
) -> None:
    """Rows showing the countdown that follows a decided Round are ENDED.

    The single Round clock counts down one second per second within a phase.
    For an existing end edge whose upper frame is ENDED, measured or showing a
    one-point score increment, with one clock reading ``r`` at ``t``, rows of
    the same segment whose reading is ``t + r - t_k`` show the same countdown
    and so the same phase. The chain is followed while readings match, before
    the edge at most the display lead and after it until the countdown expires,
    and stops at a purchase or intermission cue or any other reading; rows
    without a reading count only between two matching readings. Two matching
    readings are required. Matching rows without a measured ACTIVE or purchase
    cue become ENDED. When the chain starts before
    the edge, the edge moves to its first row; the frame before it is the lower
    bound if it shows another reading (the previous phase's clock), otherwise
    the display-lead walk applies. The rule's own samples are kept.
    """
    index = {f["sample"]["sample_sha256"]: i for i, f in enumerate(states)}

    def joined(i: int, j: int) -> bool:
        """Adjacent frames i < j of one carry segment, without a phase cue."""
        return bool(
            states[j]["continuity"].get("carry_allowed", False)
            and source_scope(states[i]["sample"]) == source_scope(states[j]["sample"])
            and not _signals(_rows(states[i], observations)) & {"buy", "intermission"}
            and not _signals(_rows(states[j], observations)) & {"buy", "intermission"}
        )

    def same_phase(i: int, expiry: Fraction) -> bool | None:
        """True on a matching reading, False on another reading, None without one."""
        reading = _clock(states[i], observations)
        if reading is None:
            return None
        return reading[0] == expiry - native_time(states[i]["sample"])

    def walk(u: int, step: int, expiry: Fraction, low: Fraction, high: Fraction) -> list[int]:
        """Frames from ``u`` in one direction showing the countdown to ``expiry``.

        Frames without a reading between two matching readings lie inside the
        same phase; an open gap at the end of the walk is dropped.
        """
        found: list[int] = []
        gap: list[int] = []
        k = u
        while 0 <= k + step < len(states):
            i, j = (k + step, k) if step < 0 else (k, k + step)
            if not joined(i, j) or not low <= native_time(states[k + step]["sample"]) <= high:
                break
            match = same_phase(k + step, expiry)
            if match is False:
                break
            k += step
            if match is None:
                gap.append(k)
            else:
                found += [*gap, k]
                gap = []
        return found

    for event in transitions:
        if event["kind"] != "round_end" or "basis" in event:
            continue
        u = index.get(event["upper_sample"]["sample_sha256"])
        if u is None or states[u]["round"]["value"] != "ENDED" or not (
            _anchor(states[u]["round"], {"ENDED"}) or _decided_at(states, u)
        ):
            continue
        reading = _clock(states[u], observations)
        if reading is None:
            continue
        t_u = native_time(states[u]["sample"])
        expiry = t_u + reading[0]
        _withdraw_carries_past(states, u, expiry, list(reading[1]), revise)

        before = walk(u, -1, expiry, t_u - DECISION_DISPLAY_LEAD, t_u)
        after = walk(u, 1, expiry, t_u, expiry)
        chain = [*before, *after]
        if not chain:
            continue  # Two matching readings, the anchor and one more, are required.
        evidence = list(reading[1])
        for i in chain:
            clock = _clock(states[i], observations)
            if clock is not None:
                evidence += clock[1]
        for i in chain:
            frame = states[i]
            if _signals(_rows(frame, observations)) & {"active", "buy"}:
                continue
            if frame["round"]["value"] in {"UNKNOWN", "ACTIVE"}:
                revise(frame, "round", "ENDED", ["ENDED"], evidence,
                       "post_round_countdown_after_measured_end")
        if not before:
            continue
        m = min(before)
        if states[m]["round"]["value"] != "ENDED":
            continue  # A measured ACTIVE cue on the chain keeps the rule edge.
        event["rule_upper_sample"] = deepcopy(event["upper_sample"])
        event["rule_lower_sample"] = deepcopy(event["lower_sample"])
        event["upper_sample"] = deepcopy(states[m]["sample"])
        event["evidence_ids"] = sorted(set(event["evidence_ids"]) | set(evidence))
        lower: int | None = None
        if m > 0 and joined(m - 1, m) and same_phase(m - 1, expiry) is False:
            lower = m - 1
        else:
            lower = _result_display_lead(states, observations, m)
        event["lower_sample"] = deepcopy(states[lower if lower is not None else m]["sample"])
        event["lower_sample_basis"] = "post_round_countdown"


def _withdraw_carries_past(
    states: list[dict[str, Any]], u: int, expiry: Fraction, evidence: list[str],
    revise: _Reviser,
) -> None:
    """Carried non-living values do not outlast the countdown after a decided Round.

    When the post-round countdown read on the end frame expires, the next phase
    begins (a purchase phase, where every player is alive, or an intermission).
    A DEAD or SPECTATOR value carried over the missing frames past that time (one
    second after the reading's expiry, as the clock shows whole seconds) is no
    observation of the new phase: it is withdrawn to UNKNOWN. Measured values
    are kept, and the walk stops at the first frame after the expiry that holds no
    such carry.
    """
    k = u
    scope = source_scope(states[u]["sample"])
    while (
        k + 1 < len(states)
        and states[k + 1]["continuity"].get("carry_allowed", False)
        and source_scope(states[k + 1]["sample"]) == scope
    ):
        k += 1
        frame = states[k]
        t_k = native_time(frame["sample"])
        if t_k <= expiry:
            continue
        dead = frame["life"]["value"] == "DEAD" and frame["life"]["reason"] == _CARRY
        spectating = frame["camera"]["value"] == "SPECTATOR" and (
            frame["camera"]["reason"] == _CARRY
            # derived here from the carried DEAD value
            or dead and frame["camera"]["reason"] == "recorder_not_alive_views_another_actor"
        )
        if not (dead or spectating):
            break
        if t_k < expiry + 1:
            continue  # The clock shows whole seconds: it may run until expiry + 1.
        if dead:
            revise(frame, "life", "UNKNOWN", ["UNKNOWN", "ALIVE", "DEAD"], evidence,
                   "carry_outlasted_the_post_round_countdown")
        if spectating:
            revise(frame, "camera", "UNKNOWN", ["UNKNOWN", "SELF", "SPECTATOR"], evidence,
                   "carry_outlasted_the_post_round_countdown")


def _open_zero_width_ends(
    states: list[dict[str, Any]], observations: dict[str, Any],
    transitions: list[dict[str, Any]],
) -> None:
    """Give a remaining zero-width end edge the last frame not yet known decided.

    An edge whose lower and upper sample are the same frame brackets nothing.
    Its lower bound moves back through frames of the same segment without a
    result, purchase or intermission cue to the latest frame whose Round value
    is ACTIVE, or to the display lead before the edge. Frame values and the
    upper sample are unchanged; the rule's lower sample is kept.
    """
    index = {f["sample"]["sample_sha256"]: i for i, f in enumerate(states)}
    for event in transitions:
        if event["kind"] != "round_end":
            continue
        hi = index.get(event["upper_sample"]["sample_sha256"])
        lo = index.get(event["lower_sample"]["sample_sha256"])
        if hi is None or lo != hi:
            continue
        t_hi = native_time(states[hi]["sample"])
        scope = source_scope(states[hi]["sample"])
        k = hi
        while (
            k > 0
            and states[k]["continuity"].get("carry_allowed", False)
            and source_scope(states[k - 1]["sample"]) == scope
            and not _signals(_rows(states[k - 1], observations))
            & {"result", "buy", "intermission"}
        ):
            k -= 1
            if (
                states[k]["round"]["value"] == "ACTIVE"
                or native_time(states[k]["sample"]) <= t_hi - DECISION_DISPLAY_LEAD
            ):
                break
        if k == hi:
            continue
        event["rule_lower_sample"] = deepcopy(event["lower_sample"])
        event["lower_sample"] = deepcopy(states[k]["sample"])
        event["lower_sample_basis"] = "last_frame_not_known_decided"


def _widen_score_display_ends(
    states: list[dict[str, Any]], observations: dict[str, Any],
    transitions: list[dict[str, Any]],
) -> None:
    """Move score-update end brackets back to the last frame known undecided.

    An existing end edge whose lower frame is only the last old-score display may
    already follow the decision. Its lower bound moves to the latest measured
    ACTIVE cue, or old-score frame earlier than the update by the display lead.
    A zero-width edge at the first result display is widened the same way
    (see ``_result_display_lead``). The rule's own lower sample is kept.
    """
    index = {f["sample"]["sample_sha256"]: i for i, f in enumerate(states)}
    for event in transitions:
        if event["kind"] != "round_end" or "basis" in event:
            continue
        lo = index.get(event["lower_sample"]["sample_sha256"])
        hi = index.get(event["upper_sample"]["sample_sha256"])
        if lo is None or hi is None:
            continue
        if lo == hi and "result" in _signals(_rows(states[hi], observations)):
            k = _result_display_lead(states, observations, hi)
            if k is not None:
                event["rule_lower_sample"] = deepcopy(event["lower_sample"])
                event["lower_sample"] = deepcopy(states[k]["sample"])
                event["lower_sample_basis"] = "result_display_lead"
            continue
        if _signals(_rows(states[lo], observations)) & {"active", "result"}:
            continue  # Already a measured ACTIVE (or result) frame.
        if states[hi]["round"]["reason"] != "score_change_and_later_result":
            continue
        t_hi = native_time(states[hi]["sample"])
        score = _scores(states[lo])
        k = lo
        while k > 0:
            prev = states[k - 1]
            if (
                not prev["continuity"].get("carry_allowed", False) and k - 1 != lo
                or not states[k]["continuity"].get("carry_allowed", False)
                or source_scope(prev["sample"]) != source_scope(states[lo]["sample"])
                or _scores(prev) - score
                or _signals(_rows(prev, observations)) & {"result", "buy", "intermission"}
            ):
                k = -1
                break
            k -= 1
            cues = _signals(_rows(states[k], observations))
            if "active" in cues or native_time(states[k]["sample"]) <= t_hi - DECISION_DISPLAY_LEAD:
                break
        if k < 0 or k == lo:
            continue
        event["rule_lower_sample"] = deepcopy(event["lower_sample"])
        event["lower_sample"] = deepcopy(states[k]["sample"])
        event["lower_sample_basis"] = "score_display_lead"


def _result_display_lead(
    states: list[dict[str, Any]], observations: dict[str, Any], hi: int
) -> int | None:
    """Return the earlier lower frame of a zero-width end at a first result display.

    The result is displayed after the Round is decided, so a bracket that opens
    and closes on that frame is empty. The lower bound moves back through frames
    of the same scope that show one old score at most, no result, BUY or
    intermission, and stops at the latest measured ACTIVE cue or at the display
    lead. A different old score stops the walk at the frame after it.
    """
    t_hi = native_time(states[hi]["sample"])
    scope = source_scope(states[hi]["sample"])
    old: set[tuple[int, ...]] = set()
    k = hi
    while k > 0 and states[k]["continuity"].get("carry_allowed", False):
        prev = states[k - 1]
        cues = _signals(_rows(prev, observations))
        if (
            not prev["continuity"].get("carry_allowed", False)
            or source_scope(prev["sample"]) != scope
            or cues & {"result", "buy", "intermission"}
            or old and _scores(prev) and _scores(prev) != old
        ):
            break
        old = old or _scores(prev)
        k -= 1
        if "active" in cues or native_time(prev["sample"]) <= t_hi - DECISION_DISPLAY_LEAD:
            break
    return k if k != hi else None


def _demote_current_view_maps(
    states: list[dict[str, Any]], history: list[dict[str, Any]]
) -> None:
    """Current recorder-view Map candidates require a living first-person view."""
    revised = {h["sample"]["sample_sha256"] for h in history}
    for frame in states:
        current = frame.get("map", {})
        if frame["sample"]["sample_sha256"] not in revised or not (
            current.get("current_self_position_candidates")
            or current.get("current_recorder_view_evidence_ids")
        ):
            continue
        if (
            frame["life"]["value"] == "ALIVE" and frame["camera"]["value"] == "SELF"
            and not set(frame["round"]["hypotheses"]) & {"ENDED", "INTERMISSION"}
        ):
            continue
        current["continuity_superseded_current_view"] = {
            "current_self_position_candidates": current.get(
                "current_self_position_candidates", []),
            "current_recorder_view_evidence_ids": current.get(
                "current_recorder_view_evidence_ids", []),
            "reason": current.get("reason"),
        }
        current["current_self_position_candidates"] = []
        current["current_recorder_view_evidence_ids"] = []
        current["reason"] = "current_view_gate_failed_after_continuity_revision"


def summarize(history: list[dict[str, Any]]) -> dict[str, Any]:
    """Counts of revised frames; withdrawn values are abstentions, not verified errors."""
    by_reason: dict[str, int] = {}
    withdrawn = 0
    for h in history:
        key = f'{h["domain"]}:{h["reason"]}'
        by_reason[key] = by_reason.get(key, 0) + 1
        if h["after"]["value"] == "UNKNOWN" and h["before"]["value"] != "UNKNOWN":
            withdrawn += 1
    return {
        "revised_frames_by_rule": dict(sorted(by_reason.items())),
        "withdrawn_to_unknown_frames": withdrawn,
        "withdrawn_meaning": "abstention_not_a_verified_error_count",
        "qualified": False,
    }


CONSISTENCY_RULES = (
    "dead_recorder_holds_first_person_view",
    "living_recorder_spectates",
    "dead_recorder_in_purchase_phase",
    "current_view_map_without_living_first_person_view",
    "edge_endpoint_disagrees_with_frame_state",
)


def consistency_violations(timeline: dict[str, Any]) -> dict[str, int]:
    """Count shared-state contradictions across frames, Map and edges."""
    counts = dict.fromkeys(CONSISTENCY_RULES, 0)
    points = {}
    for f in timeline["frames"]:
        points[f["sample"]["sample_sha256"]] = f
        life, camera, rnd = f["life"]["value"], f["camera"]["value"], f["round"]["value"]
        if life == "DEAD" and camera in {"SELF", "REMOTE"}:
            counts["dead_recorder_holds_first_person_view"] += 1
        if life == "ALIVE" and camera == "SPECTATOR":
            counts["living_recorder_spectates"] += 1
        if life == "DEAD" and rnd == "BUY":
            counts["dead_recorder_in_purchase_phase"] += 1
        current = f.get("map", {})
        if current.get("current_self_position_candidates") and not (
            life == "ALIVE" and camera == "SELF"
        ):
            counts["current_view_map_without_living_first_person_view"] += 1
    for e in timeline["transitions"]:
        domain = e.get("domain")
        if e["kind"] not in {"state_change", "spectator"} or domain not in {
            "round", "life", "camera"
        }:
            continue
        lower = points.get(e["lower_sample"]["sample_sha256"])
        upper = points.get(e["upper_sample"]["sample_sha256"])
        if lower is None or upper is None:
            continue
        if (e.get("before") != lower[domain]["value"]
                or e.get("after") != upper[domain]["value"]):
            counts["edge_endpoint_disagrees_with_frame_state"] += 1
    return counts


def merge_continuity_events(
    existing: list[dict[str, Any]], added: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Add only boundaries that no existing same-kind candidate already brackets.

    The anchor interval of an added event contains exactly one Round boundary of
    its kind, so any existing candidate overlapping it is the same boundary.
    """
    kept = []
    for event in added:
        span = event["single_boundary_interval"]
        lo, hi = native_time(span["lower_sample"]), native_time(span["upper_sample"])
        if any(
            e["kind"] == event["kind"]
            and source_scope(e["upper_sample"]) == source_scope(event["upper_sample"])
            and native_time(e["lower_sample"]) - 1 <= hi
            and lo <= native_time(e["upper_sample"]) + 1
            for e in existing
        ):
            continue
        existing.append(event)
        kept.append(event)
    existing.sort(key=lambda e: (source_scope(e["upper_sample"]), native_time(e["upper_sample"])))
    return kept
