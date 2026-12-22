"""Join the static map fixtures that first-pass ally entry bundles found, per map reference.

Development only. Reads the ``development_run.fixtures_found`` of each bundle (all from
DEVELOPMENT recordings, all found with the same fixture parameters) and writes one
catalog for the second pass of ``detect_recording.py --fixtures``. No labels are read.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("bundles", nargs="+", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    maps: dict[str, list[dict[str, Any]]] = {}
    parameters: set[str] = set()
    for path in args.bundles:
        bundle = json.loads(path.read_text(encoding="utf-8"))
        run = bundle["development_run"]
        if run["split"] != "DEVELOPMENT" or bundle["qualified"] or bundle["formal_outputs"]:
            raise SystemExit(f"{path.name} is not a development bundle")
        parameters.add(run["fixture_parameters_sha256"])
        for fixture in run["fixtures_found"]:
            maps.setdefault(bundle["reference_sha256"], []).append(
                {**fixture, "found_in": run["recording_id"]})
    if len(parameters) != 1:
        raise SystemExit("bundles were run with different fixture parameters")
    catalog = {"schema": "ally_entry_static_fixtures_v1", "qualified": False,
               "formal_outputs": 0, "parameters_sha256": parameters.pop(),
               "maps": {k: maps[k] for k in sorted(maps)}}
    args.out.write_text(json.dumps(catalog, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({k[:12]: len(v) for k, v in catalog["maps"].items()}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
