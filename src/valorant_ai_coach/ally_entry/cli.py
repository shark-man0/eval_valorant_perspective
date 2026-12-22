"""Reproduction CLI for the development ally-entry pipeline.

Two modes:

1. From an observations JSON (produced elsewhere by a MarkerDetector
   implementation) plus the site-zone list, run tracking + crossing and
   write the output bundle:

     python -m valorant_ai_coach.ally_entry.cli build-bundle \
       --observations observations.json \
       --site-zones zone_a_main,zone_b_main \
       --source-sha256 ... --timeline-sha256 ... \
       --map-id ... --reference-sha256 ... \
       --decoder-fingerprint ... --zone-version ... --zone-hash ... \
       --out bundle.json

2. Print the JSON Schema of the bundle:

     python -m valorant_ai_coach.ally_entry.cli print-schema

The observations JSON must be a list of objects in the exact shape of
MarkerObservation.to_dict(). Nothing here reads video, touches the
catalogue, or writes into the repository: private inputs stay private
and are referenced by hash only.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from ..resources import resource_path
from .crossing import CrossingConfig, find_entries
from .models import (
    Evidence,
    MarkerObservation,
    ObservedTeam,
    OutputBundle,
    RegistrationMethod,
    TriState,
    ZoneStatus,
)
from .tracking import associate

SCHEMA_RESOURCE = "schemas/ally_entry_observation_v1.json"


def _obs_from_dict(d: dict[str, Any]) -> MarkerObservation:
    def ev(items: list[dict[str, Any]]) -> tuple[Evidence, ...]:
        return tuple(
            Evidence(
                kind=e["kind"],
                detail=e["detail"],
                confidence=e["confidence"],
                ref=e.get("ref"),
            )
            for e in items
        )

    return MarkerObservation(
        observation_id=d["observation_id"],
        acquisition_id=d["acquisition_id"],
        epoch=d["epoch"],
        native_pts_tick=d["native_pts_tick"],
        native_time_base=d["native_time_base"],
        time_sec=d["time_sec"],
        round_no=d["round_no"],
        sample_sha256=d.get("sample_sha256"),
        decoded_full_pixel_sha256=d["decoded_full_pixel_sha256"],
        minimap_roi_pixel_sha256=d["minimap_roi_pixel_sha256"],
        timeline_pixel_match=d.get("timeline_pixel_match"),
        roi_box_1080p=tuple(d["roi_box_1080p"]),
        observed_team=ObservedTeam(d["observed_team"]),
        team_evidence=ev(d.get("team_evidence", [])),
        is_recorder=TriState(d["is_recorder"]),
        recorder_evidence=ev(d.get("recorder_evidence", [])),
        agent_uuid=d.get("agent_uuid"),
        identity_method=d.get("identity_method", "unknown"),
        roi_center_px=tuple(d["roi_center_px"]),
        map_reference_px=tuple(d["map_reference_px"]) if d.get("map_reference_px") else None,
        position_uncertainty_px=d.get("position_uncertainty_px"),
        registration_method=RegistrationMethod(d["registration_method"]),
        registration_fit=d.get("registration_fit"),
        zone_id=d.get("zone_id"),
        zone_status=ZoneStatus(d["zone_status"]),
        occluded=d.get("occluded", False),
        overlap_with=tuple(d.get("overlap_with", [])),
        camera_state=d.get("camera_state", "UNKNOWN"),
        life_state=d.get("life_state", "UNKNOWN"),
        state_observed=d.get("state_observed", False),
        evidence_refs=tuple(d.get("evidence_refs", [])),
    )


def cmd_build_bundle(args: argparse.Namespace) -> int:
    raw = json.loads(Path(args.observations).read_text(encoding="utf-8"))
    observations = [_obs_from_dict(d) for d in raw]
    tracks, track_abstentions = associate(observations)
    candidates, crossing_abstentions = find_entries(
        tracks, CrossingConfig(site_zone_ids=frozenset(args.site_zones.split(",")))
    )
    bundle = OutputBundle(
        source_sha256=args.source_sha256,
        timeline_sha256=args.timeline_sha256,
        map_id=args.map_id,
        reference_sha256=args.reference_sha256,
        decoder_fingerprint=args.decoder_fingerprint,
        zone_version=args.zone_version,
        zone_hash=args.zone_hash,
        model_sha256=args.model_sha256,
        observations=observations,
        candidates=candidates,
        abstentions=track_abstentions + crossing_abstentions,
    )
    Path(args.out).write_text(
        json.dumps(bundle.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return 0


def cmd_print_schema(_: argparse.Namespace) -> int:
    schema_path = resource_path(SCHEMA_RESOURCE)
    sys.stdout.write(schema_path.read_text(encoding="utf-8"))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="valorant_ai_coach.ally_entry.cli")
    sub = parser.add_subparsers(dest="command", required=True)

    build = sub.add_parser("build-bundle")
    build.add_argument("--observations", required=True)
    build.add_argument("--site-zones", required=True, help="comma-separated site zone_ids")
    build.add_argument("--source-sha256", required=True)
    build.add_argument("--timeline-sha256", required=True)
    build.add_argument("--map-id", required=True)
    build.add_argument("--reference-sha256", required=True)
    build.add_argument("--decoder-fingerprint", required=True)
    build.add_argument("--zone-version", required=True)
    build.add_argument("--zone-hash", required=True)
    build.add_argument("--model-sha256")
    build.add_argument("--out", required=True)
    build.set_defaults(func=cmd_build_bundle)

    schema = sub.add_parser("print-schema")
    schema.set_defaults(func=cmd_print_schema)

    args = parser.parse_args(argv)
    result: int = args.func(args)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
