"""Purchase-screen and death-report cues the shared state rows did not yet use.

Revises the supplied state rows in place, like ``visual_state``; it is not another
state engine. Original estimates stay attached as ``rule_estimate``.

* Purchase screens. The buy menu's close anchor or item grid, or the purchase
  phase banner, is drawn only for a living recorder in the purchase phase, so it
  sets Round BUY, Life ALIVE and Camera SELF (Round only from the menu: the banner
  is already read as BUY by the timeline, and it is the one cue that outranks the
  previous Round's report). No sample also claiming a spectator view is revised.
* Other purchase-phase banners. "MATCH POINT", "OVERTIME" and the last Round before
  the side switch ("交代前最終ラウンド") take the purchase banner's place above the
  "[B] 購入" line, and the purchase template does not match them. Their words, as
  the HUD text reader or the round banner reader saw them, set Round BUY, Life
  ALIVE and Camera SELF.
* Death report during combat. The combat report ("battle report") is shown in the
  combat phase only after the recorder has been eliminated. A sample whose Round is
  ACTIVE, that shows it, and that has neither the recorder's own HUD signal nor a
  purchase cue, sets Life DEAD. Camera is left alone: the spectated name is not read
  here.
* A death carried past the match. Life DEAD or DOWNED that no current sample shows
  (the recorder's death is carried until the recorder is seen alive in a later Round)
  is withdrawn to UNKNOWN on a sample with no Round phase and no current HUD at all:
  the VICTORY / DEFEAT overlay, the final scoreboard, the next map's introduction.
  A carried spectator camera is withdrawn with it.

DEVELOPMENT check (TRAIN split only, 2026-12-18, 25 recordings, 750 frames with
provisional labels): the menu close anchor appeared on 40 labelled frames, 39 BUY,
ALIVE and SELF and 1 unsure; the death-report condition held on 128 frames, 123
labelled DEAD, 4 ALIVE and 1 with an unsure life label. The other banners'
words (2026-12-19, same frames) were read on 18 labelled frames: 17 BUY, ALIVE
and SELF and 1 unsure, none in another phase.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from copy import deepcopy
from typing import Any

VERSION = "development_scene_cues_v1"
# Words of the purchase-phase banners other than "購入フェーズ" (OCR keeps
# fragments such as "MATCH POl" or "OVERTI", hence the prefixes).
OTHER_BANNER = re.compile(r"MATCH\s*PO|OVERTI|交代")


def _menu(rows: list[dict[str, Any]]) -> bool:
    return any(
        r["raw"].get("ui", {}).get("buy_menu_close_anchor_present") is True
        or r["raw"].get("ui", {}).get("buy_menu_grid_present") is True
        for r in rows
    )


def _banner(rows: list[dict[str, Any]]) -> bool:
    return any(r["raw"].get("ui", {}).get("buy_phase_template") is True for r in rows)


def _banner_words(rows: list[dict[str, Any]]) -> bool:
    for r in rows:
        raw = r["raw"]
        words = [str(w.get("text", "")) for key in ("hud_visibility", "screen_cues")
                 for w in (raw.get(key) or {}).get("accepted_words") or []
                 if isinstance(w, dict)]
        result = (raw.get("round_component_measurement") or {}).get("result") or {}
        if isinstance(result.get("raw_text"), str):
            words.append(result["raw_text"])
        if OTHER_BANNER.search(" ".join(words)):
            return True
    return False


# Signals and HUD structure that show the current round, life or view.
CURRENT = {"owner_hud", "spectator", "remote", "death", "downed", "revival", "report",
           "recorder_elimination_display", "buy", "active", "result", "ability_return"}
CARRIED = {"DEAD", "DOWNED"}


def _no_current_hud(rows: list[dict[str, Any]]) -> bool:
    return not any(set(r["signals"]) & CURRENT
                   or (r["raw"].get("ui") or {}).get("hp_hud_structure") is True
                   for r in rows)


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
        menu, banner, other = _menu(rows), _banner(rows), _banner_words(rows)
        if menu or banner or other:
            reason = ("current_buy_menu" if menu else "current_purchase_phase_banner"
                      if banner else "current_other_purchase_banner")
            if menu or other:
                revise(frame, "round", "BUY", evidence, reason)
            revise(frame, "life", "ALIVE", evidence, reason)
            revise(frame, "camera", "SELF", evidence, reason)
            continue
        if (frame["round"]["value"] == "ACTIVE" and _report(rows)
                and not signals & {"owner_hud", "buy"}
                and frame["life"]["value"] in ("UNKNOWN", "ALIVE")):
            revise(frame, "life", "DEAD", evidence, "combat_report_during_combat_phase")
            continue
        if (frame["round"]["value"] == "UNKNOWN" and frame["life"]["value"] in CARRIED
                and _no_current_hud(rows)):
            reason = "carried_death_without_current_hud"
            revise(frame, "life", "UNKNOWN", evidence, reason)
            if frame["camera"]["value"] == "SPECTATOR":
                revise(frame, "camera", "UNKNOWN", evidence, reason)
    return history
