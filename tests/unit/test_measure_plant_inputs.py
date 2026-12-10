from pathlib import Path
from unittest.mock import patch

import pytest

from scripts import measure_formal_promotion as measurement


def test_plant_inputs_are_forwarded_to_the_matching_recording(tmp_path: Path):
    plants, context = tmp_path / "plants.csv", tmp_path / "context.json"
    with patch.object(measurement, "deduplicate", return_value=(
        [("a", "timeline", Path("timeline.json"), "a" * 64)], [])), \
            patch.object(measurement, "run", side_effect=RuntimeError("captured")) as run, \
            pytest.raises(RuntimeError, match="captured"):
        measurement.measure([], tmp_path / "out", spike_plants={"a": (plants, context)})
    assert run.call_args.kwargs["spike_plant_path"] == plants
    assert run.call_args.kwargs["spike_plant_context_path"] == context


def test_unmatched_plant_names_and_unpaired_options_are_rejected(tmp_path: Path):
    with patch.object(measurement, "deduplicate", return_value=([], [])), \
            pytest.raises(ValueError, match="no retained timeline"):
        measurement.measure([], tmp_path / "out", spike_plants={
            "unknown": (tmp_path / "plants.csv", tmp_path / "context.json")})
    with pytest.raises(SystemExit):
        measurement.main(["--timeline", "a=timeline.json", "--spike-plant", "a=plants.csv",
                          "--output", str(tmp_path / "cli")])
    assert not (tmp_path / "cli").exists()


@pytest.mark.parametrize("audio_cues", [False, True])
def test_measurement_stores_objective_rules_from_paired_plant_files(tmp_path: Path, audio_cues):
    import csv
    import json

    from tests.unit.test_timeline_formal_promotion import two_rounds

    timeline = tmp_path / "timeline.json"
    timeline.write_text(json.dumps(two_rounds()), encoding="utf-8")
    context = tmp_path / "context.json"
    context.write_text(json.dumps({
        "source_id": "synthetic", "source_sha256": "a" * 64,
        "timeline_source_sha256": "a" * 64, "formal_outputs": 0,
    }), encoding="utf-8")
    table = tmp_path / "plants.csv"
    record = {
        "source_id": "synthetic", "round_index": "1", "plant_after_sec": "40",
        "plant_by_sec": "41", "plant_site": "B", "plant_site_reason": "gold_icon",
        "audio_spike": "True", "audio_site": "B", "audio_first_beep_sec": "41.5",
        "qualification": "development_only",
    }
    with table.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(record))
        writer.writeheader()
        writer.writerow(record)
    report = measurement.measure(
        [("synthetic", "timeline", timeline)], tmp_path / "evaluation",
        spike_plants={"synthetic": (table, context)}, spike_audio_cues=audio_cues)
    assert report["totals"]["consistency_problems"] == 0
    for rule in ("POS-04", "OBJ-03", "DEC-05"):
        assert report["scorability_per_rule"][rule]["ready_for_api"] == 1
    info_ready = report["scorability_per_rule"].get("INFO-02", {}).get("ready_for_api")
    assert bool(info_ready) is audio_cues
