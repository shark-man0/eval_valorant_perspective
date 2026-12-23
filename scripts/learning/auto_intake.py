"""Read every new development recording, then run the automatic improvement cycle.

    python scripts/learning/auto_intake.py plan --config auto_intake_PRIVATE.json
    python scripts/learning/auto_intake.py run --config auto_intake_PRIVATE.json [--max-hours 20]
    python scripts/learning/auto_intake.py status --config auto_intake_PRIVATE.json
    python scripts/learning/auto_intake.py launchd --config auto_intake_PRIVATE.json > agent.plist

The configuration and the safety rules are described in
``valorant_ai_coach.learning.intake`` and ``docs/auto_improvement.md``. ``launchd`` only
prints a LaunchAgent; installing it is a separate, explicit step.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for entry in (ROOT, ROOT / "src"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from valorant_ai_coach.learning.intake import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
