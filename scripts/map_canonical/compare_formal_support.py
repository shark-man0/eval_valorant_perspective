"""Count what the formal Map option could admit from two sets of Map candidates.

Compare the candidates in formal use with newer ones (for example those rebuilt from the
learned 5 Hz marker track) before any review or video decode. Only current DEVELOPMENT
recordings are read. The counts are upper bounds: the formal option also needs an accepted
review of these exact files, the original native pixels and the recorder's own live view.

    PYTHONPATH=src python scripts/map_canonical/compare_formal_support.py \\
      --catalog PRIVATE/catalog --recordings REC_A REC_B \\
      --before "OLD/{recording}_candidates.json" --after "NEW/{recording}_candidates.json"
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from valorant_ai_coach.facts.map_position_promotion import fully_corroborated_events
from valorant_ai_coach.recordings.catalog import RecordingCatalog


def support(candidates: Mapping[str, Any]) -> Counter[str]:
    """Positions, events and Rounds that pass the formal option's agreement rule."""
    events = fully_corroborated_events(candidates)
    return Counter({
        "eligible_positions": sum(p.get("eligible") is True for p in candidates["positions"]),
        "corroborated_positions": sum(
            p.get("eligible") is True and p.get("support_detail") == "corroborated"
            for p in candidates["positions"]),
        "holds": sum(e["type"] == "position_hold" for e in events),
        "changes": sum(e["type"] == "position_change" for e in events),
        "rounds_with_event": len({e["round_no"] for e in events}),
    })


def compare(catalog: Any, recordings: Sequence[str], before: str, after: str,
            ) -> dict[str, Any]:
    if len(set(recordings)) != len(recordings):
        raise ValueError("Each recording may be compared once")
    if any("{recording}" not in pattern for pattern in (before, after)):
        raise ValueError("Path patterns must contain {recording}")
    catalog.guard(recordings, "development_analysis")
    if any(catalog.state.recordings[r].split != "DEVELOPMENT" for r in recordings):
        raise ValueError("Only current DEVELOPMENT recordings may be compared")
    totals: dict[str, Counter[str]] = {"before": Counter(), "after": Counter()}
    compared, missing = 0, []
    for recording in recordings:
        paths = [Path(p.replace("{recording}", recording)) for p in (before, after)]
        if not all(path.is_file() for path in paths):
            missing.append(recording)
            continue
        old, new = (json.loads(path.read_text(encoding="utf-8")) for path in paths)
        if old["timeline_sha256"] != new["timeline_sha256"]:
            raise ValueError(f"{recording}: the candidates belong to different timelines")
        # update, not +=: Counter addition would drop a count of zero.
        totals["before"].update(support(old))
        totals["after"].update(support(new))
        compared += 1
    return {"recordings_compared": compared, "missing": missing,
            **{name: dict(count) for name, count in totals.items()}, "formal_outputs": 0}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--recordings", nargs="+", required=True)
    parser.add_argument("--before", required=True, help="Path pattern with {recording}")
    parser.add_argument("--after", required=True, help="Path pattern with {recording}")
    args = parser.parse_args(argv)
    print(json.dumps(compare(RecordingCatalog(args.catalog), args.recordings, args.before,
                             args.after), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
