"""Purchase-screen and death-report cues the shared state rows did not yet use.

Revises the supplied state rows in place, like ``visual_state``; it is not another
state engine. Original estimates stay attached as ``rule_estimate``.

* Purchase screens. The buy menu's close anchor or item grid, or the purchase
  phase banner, is drawn only for a living recorder in the purchase phase, so it
  sets Round BUY, Life ALIVE and Camera SELF (Round only from the menu: the banner
  is already read as BUY by the timeline, and it is the one cue that outranks the
  previous Round's report). No sample also claiming a spectator view is revised.
* Death report during combat. The combat report ("battle report") is shown in the
  combat phase only after the recorder has been eliminated. A sample whose Round is
  ACTIVE, that shows it, and that has neither the recorder's own HUD signal nor a
  purchase cue, sets Life DEAD. Camera is left alone: the spectated name is not read
  here.

DEVELOPMENT check (TRAIN split only, 2026-12-18, 25 recordings, 750 frames with
provisional labels): the menu close anchor appeared on 40 labelled frames, 39 BUY,
ALIVE and SELF and 1 unsure; the death-report condition held on 128 frames, 123
labelled DEAD, 4 ALIVE and 1 with an unsure life label.
"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from typing import Any

VERSION = "development_scene_cues_v1"


def _menu(rows: list[dict[str, Any]]) -> bool:
    return any(
        r["raw"].get("ui", {}).get("buy_menu_close_anchor_present") is True
        or r["raw"].get("ui", {}).get("buy_menu_grid_present") is True
        for r in rows
    )


def _banner(rows: list[dict[str, Any]]) -> bool:
    return any(r["raw"].get("ui", {}).get("buy_phase_template") is True for r in rows)


def _report(rows: list[dict[str, Any]]) -> bool:
    return any(r["raw"].get("ui", {}).get("combat_report_visible") is True for r in rows)


def apply_scene_cues(
    states: list[dict[str, Any]], observations: dict[str, Any],
    estimate: Callable[..., dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return the revision history; ``states`` are revised in place."""
    history: list[dict[str, Any]] = []

    def revise(frame: dict[str, Any], domain: str, value: str, evidence: list[str],
               reason: str) -> None:
        before = deepcopy(frame[domain])
        if before["value"] == value:
            return
        after = estimate(value, alternatives=[value, *before["hypotheses"]],
                         reason=reason, evidence=[*before["evidence_ids"], *evidence],
                         origin="scene_cue_projection")
        after.update(rule_estimate=before, uncertainty="unqualified_scene_cue_candidate")
        frame[domain] = after
        history.append({"sample": frame["sample"], "domain": domain, "before": before,
                        "after": deepcopy(after), "evidence_ids": sorted(set(evidence)),
                        "reason": reason, "qualified": False})

    for frame in states:
        rows = [observations[i] for i in frame["observation_ids"]]
        signals = {s for r in rows for s in r["signals"]}
        if "spectator" in signals:
            continue
        evidence = [r["observation_id"] for r in rows]
        menu, banner = _menu(rows), _banner(rows)
        if menu or banner:
            reason = "current_buy_menu" if menu else "current_purchase_phase_banner"
            if menu:
                revise(frame, "round", "BUY", evidence, reason)
            revise(frame, "life", "ALIVE", evidence, reason)
            revise(frame, "camera", "SELF", evidence, reason)
            continue
        if (frame["round"]["value"] == "ACTIVE" and _report(rows)
                and not signals & {"owner_hud", "buy"}
                and frame["life"]["value"] in ("UNKNOWN", "ALIVE")):
            revise(frame, "life", "DEAD", evidence, "combat_report_during_combat_phase")
    return history
