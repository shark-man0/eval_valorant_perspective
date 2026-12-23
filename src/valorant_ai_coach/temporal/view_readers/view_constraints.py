"""Displays that rule out an own-view claim, and the signature of one combat report."""

from __future__ import annotations

import re
from typing import Any

from ..evidence import digest

BLOCKERS = (
    "spectated_player_panel",
    "self_hud_identity_lost",
    "recent_player_death_candidate",
    "remote_control_candidate",
    "cypher_camera_template",
    "sova_drone_template",
    "skye_trailblazer_template",
    "other_remote_view_template",
    "special_reticle_present",
    "expanded_map_present",
    "expanded_map_stable",
    "map_transition",
    "combat_report_visible",
)


def report_signature(
    own: dict[str, Any] | None, width: int
) -> tuple[str | None, dict[str, Any]]:
    """Identify a displayed report by its katakana label and its one damage number.

    The signature tells two displays apart; it is not the identity of a physical event.
    """
    if not own or not own.get("accepted"):
        return None, {"reason": "owned_relation_unread"}
    results = []
    for match in own.get("matches", []):
        if not match["accepted"]:
            continue
        predicate = match["words"]
        height = max(w["native_box"][3] for w in predicate)
        y = sum(w["native_box"][1] + w["native_box"][3] / 2 for w in predicate) / len(predicate)
        right = max(w["native_box"][0] + w["native_box"][2] for w in predicate)
        top = sum(w["native_box"][1] for w in predicate) / len(predicate)
        name = [
            w
            for w in own["all_words"]
            if re.fullmatch("[ァ-ヿー]+", w["text"])
            and w["native_box"][0] >= right - 1
            and abs(w["native_box"][1] + w["native_box"][3] / 2 - y) <= height
        ]
        if not name or any(w["confidence"] < 0.90 for w in name):
            continue
        name.sort(key=lambda w: w["native_box"][0])
        label = "".join(w["text"] for w in name)
        numbers = [
            w
            for w in own["all_words"]
            if w["text"].isascii()
            and w["text"].isdigit()
            and w["confidence"] >= 0.90
            and 0.05 * width <= w["native_box"][0] + w["native_box"][2] / 2 <= 0.26 * width
            and 0.40 * width <= w["native_box"][1] + w["native_box"][3] / 2 - top <= 0.55 * width
            and w["native_box"][3] >= 0.035 * width
        ]
        if len(numbers) != 1:
            continue
        record = {
            "schema": "owned_report_display_signature_v1",
            "relation": match["phrase"],
            "displayed_katakana_label": label,
            "displayed_given_number": int(numbers[0]["text"]),
        }
        results.append(
            {
                "signature": digest(record),
                "attributes": record,
                "label_words": name,
                "given_word": numbers[0],
                "confidence": min(
                    match["confidence"],
                    *[w["confidence"] for w in name],
                    numbers[0]["confidence"],
                ),
            }
        )
    if len({r["signature"] for r in results}) != 1:
        return None, {
            "reason": "independent_display_attributes_unread_or_conflicting",
            "candidates": results,
        }
    return results[0]["signature"], {
        **results[0],
        "reason": "display_signature_not_physical_event_identity",
    }
