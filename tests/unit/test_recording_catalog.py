"""Private recording catalog (#62): intake, write-once splits, exposure, lineage, guard."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from valorant_ai_coach.recordings import (
    CatalogError,
    CatalogIntegrityError,
    LeakageError,
    RecordingCatalog,
    SplitImmutableError,
)
from valorant_ai_coach.recordings import catalog as catalog_module
from valorant_ai_coach.recordings.__main__ import main as cli


def video(directory: Path, name: str, payload: bytes) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes(payload)
    return path


@pytest.fixture()
def catalog(tmp_path: Path) -> RecordingCatalog:
    return RecordingCatalog.create(tmp_path / "private" / "catalog", seed="fixed-seed")


def test_catalog_must_live_outside_git(tmp_path: Path):
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    with pytest.raises(CatalogError):
        RecordingCatalog.create(tmp_path / "repo" / "catalog")


def test_registration_is_idempotent_and_split_is_write_once(catalog, tmp_path):
    first = video(tmp_path / "in", "a.mp4", b"match-a" * 100)
    result = catalog.register(first, physical_match_id="match_a")
    again = catalog.register(first, physical_match_id="match_a")
    assert result.added and not again.added and again.split == result.split
    other = next(s for s in ("DEVELOPMENT", "QUALIFICATION", "FINAL_HOLDOUT") if s != result.split)
    with pytest.raises(SplitImmutableError):
        catalog.register(first, split=other)
    with pytest.raises(CatalogError):
        catalog.register(first, physical_match_id="another_match")
    copy = video(tmp_path / "managed", "a_copy.mp4", b"match-a" * 100)
    catalog.register(copy, role="managed")
    recording = catalog.state.recordings[result.recording_id]
    assert set(recording.locations) == {"original", "managed"}
    assert RecordingCatalog(catalog.root).state.to_dict() == catalog.state.to_dict()


def test_one_physical_match_cannot_span_two_splits(catalog, tmp_path):
    a = video(tmp_path, "half1.mp4", b"first half" * 50)
    b = video(tmp_path, "half2.mp4", b"second half!" * 50)
    first = catalog.register(a, physical_match_id="match_x", split="DEVELOPMENT")
    assert first.split == "DEVELOPMENT"
    with pytest.raises(SplitImmutableError):
        catalog.register(b, physical_match_id="match_x", split="FINAL_HOLDOUT")
    second = catalog.register(b, physical_match_id="match_x")
    assert second.split == "DEVELOPMENT"
    assert catalog.state.recordings[second.recording_id].allocation == "physical_match_bound"


def test_content_blind_allocation_is_deterministic_and_matches_ratios(tmp_path):
    splits = [
        catalog_module.allocate_split("seed", catalog_module.DEFAULT_RATIOS, f"m{i}")
        for i in range(3000)
    ]
    share = {s: splits.count(s) / len(splits) for s in catalog_module.SPLITS}
    assert abs(share["DEVELOPMENT"] - 0.6) < 0.05
    assert splits == [
        catalog_module.allocate_split("seed", catalog_module.DEFAULT_RATIOS, f"m{i}")
        for i in range(3000)
    ]


def test_same_size_recordings_need_explicit_confirmation(catalog, tmp_path):
    catalog.register(video(tmp_path, "x.mp4", b"A" * 64), physical_match_id="m1")
    twin = video(tmp_path, "y.mp4", b"B" * 64)
    with pytest.raises(CatalogError):
        catalog.register(twin, physical_match_id="m2")
    result = catalog.register(twin, physical_match_id="m2", confirm_distinct=True)
    assert result.warnings == ("same_size_confirmed_distinct",)


def test_directory_intake_is_incremental(catalog, tmp_path, monkeypatch):
    folder = tmp_path / "drop"
    for index in range(5):
        video(folder, f"rec{index}.mp4", f"recording {index}".encode("ascii") * (index + 3))
    (folder / "notes.txt").write_text("not a video", encoding="utf-8")
    first = catalog.register_directory(folder, workers=2)
    assert sum(r.added for r in first) == 5
    calls: list[Path] = []
    original = catalog_module.sha256_file
    monkeypatch.setattr(catalog_module, "sha256_file",
                        lambda path: calls.append(path) or original(path))
    video(folder, "rec_new.mp4", b"brand new" * 9)
    second = catalog.register_directory(folder, workers=2)
    assert sum(r.added for r in second) == 1 and len(second) == 6
    assert calls == [folder / "rec_new.mp4"]  # only the new file was hashed


def test_journal_tampering_is_detected(catalog, tmp_path):
    catalog.register(
        video(tmp_path, "a.mp4", b"a" * 99), physical_match_id="m", split="DEVELOPMENT"
    )
    journal = catalog.root / "journal.jsonl"
    lines = journal.read_text(encoding="utf-8").splitlines()
    lines[1] = lines[1].replace("DEVELOPMENT", "QUALIFICATION")
    journal.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(CatalogIntegrityError):
        RecordingCatalog(catalog.root)
    journal.write_text("\n".join(lines[:1] + lines[2:]) + "\n", encoding="utf-8")
    with pytest.raises(CatalogIntegrityError):
        RecordingCatalog(catalog.root)


def test_concurrent_writer_is_refused_and_no_stale_lock_remains(catalog, tmp_path):
    import os

    descriptor = os.open(catalog.root / ".catalog.lock", os.O_RDWR | os.O_CREAT, 0o600)
    catalog_module._lock_exclusive(descriptor)  # another writer holds the lock
    try:
        with pytest.raises(CatalogError):
            catalog.register(video(tmp_path, "a.mp4", b"a" * 10), physical_match_id="m")
    finally:
        catalog_module._unlock(descriptor)
        os.close(descriptor)
    # Released by the OS; the lock file itself never has to be deleted.
    assert catalog.register(video(tmp_path, "b.mp4", b"b" * 10), physical_match_id="m").added


def _three(catalog, tmp_path):
    ids = {}
    for index, split in enumerate(("DEVELOPMENT", "QUALIFICATION", "FINAL_HOLDOUT")):
        path = video(tmp_path, f"{split}.mp4", split.encode("ascii") * 20 + b"x" * index)
        result = catalog.register(path, physical_match_id=f"m_{split}", split=split)
        ids[split] = result.recording_id
    return ids


def test_guard_blocks_holdout_ancestry_from_training_and_models(catalog, tmp_path):
    ids = _three(catalog, tmp_path)
    labels = catalog.register_artifact(
        kind="labels", parents=[ids["DEVELOPMENT"], ids["FINAL_HOLDOUT"]],
        producer={"name": "weak_labeler", "version": "1"}, sha256="1" * 64,
    )
    with pytest.raises(LeakageError):
        catalog.guard([labels], "training")
    with pytest.raises(LeakageError):
        catalog.register_artifact(kind="model", parents=[labels],
                                  producer={"name": "trainer"}, sha256="2" * 64)
    clean = catalog.register_artifact(kind="labels", parents=[ids["DEVELOPMENT"]],
                                      producer={"name": "weak_labeler"}, sha256="3" * 64)
    model = catalog.register_artifact(kind="model", parents=[clean],
                                      producer={"name": "trainer"}, sha256="4" * 64)
    assert catalog.lineage(model)["recordings"] == [
        {"recording_id": ids["DEVELOPMENT"], "split": "DEVELOPMENT", "blind": False}
    ]
    assert catalog.lineage(ids["DEVELOPMENT"])["descendants"] == sorted(
        [clean, labels, model]
    )


def test_holdout_evaluation_requires_explicit_opening_and_then_is_not_blind(catalog, tmp_path):
    ids = _three(catalog, tmp_path)
    assert catalog.state.recordings[ids["FINAL_HOLDOUT"]].blind
    with pytest.raises(LeakageError):
        catalog.guard([ids["FINAL_HOLDOUT"]], "final_evaluation")
    with pytest.raises(LeakageError):  # wrong split for this purpose
        catalog.open_for_evaluation([ids["QUALIFICATION"]], "final_evaluation", "approved")
    with pytest.raises(CatalogError):  # an opening needs a recorded reason
        catalog.open_for_evaluation([ids["FINAL_HOLDOUT"]], "final_evaluation", " ")
    catalog.open_for_evaluation([ids["FINAL_HOLDOUT"]], "final_evaluation", "coordinator ok")
    catalog.guard([ids["FINAL_HOLDOUT"]], "final_evaluation")
    assert not catalog.state.recordings[ids["FINAL_HOLDOUT"]].blind
    with pytest.raises(LeakageError):  # opened for evaluation is not opened for training
        catalog.guard([ids["FINAL_HOLDOUT"]], "training")


def test_user_authorised_development_use_keeps_the_split_label(catalog, tmp_path):
    ids = _three(catalog, tmp_path)
    catalog.record_exposure(ids["QUALIFICATION"], "user_authorized_development_use",
                            "2026-11-15 decision")
    recording = catalog.state.recordings[ids["QUALIFICATION"]]
    assert recording.split == "QUALIFICATION" and not recording.blind
    catalog.guard([ids["QUALIFICATION"]], "training")
    view = catalog.learning_view()
    assert {row["source_id"] for row in view} == {ids["DEVELOPMENT"]}
    exposed = catalog.learning_view(include_authorised_exposed=True)
    assert {row["catalog_split"] for row in exposed} == {"DEVELOPMENT", "QUALIFICATION"}
    assert [r["exposed_holdout"] for r in exposed if r["catalog_split"] == "QUALIFICATION"] == [
        True
    ]


def test_verify_quarantines_changed_sources_and_plans_skip_them(catalog, tmp_path):
    path = video(tmp_path, "a.mp4", b"original bytes" * 20)
    rid = catalog.register(path, physical_match_id="m", split="DEVELOPMENT").recording_id
    assert catalog.verify()["changed_sources"] == []
    producer = {"name": "timeline", "version": "2", "config_sha256": "c"}
    assert catalog.plan(producer) == [rid]
    catalog.register_artifact(kind="timeline", parents=[rid], producer=producer,
                              sha256="5" * 64)
    assert catalog.plan(producer) == []
    assert catalog.plan({**producer, "version": "3"}) == [rid]
    evaluator = {"name": "bridge", "version": "1", "config_sha256": ""}
    timeline = catalog.register_artifact(kind="timeline", parents=[rid],
                                         producer={"name": "t"}, sha256="a" * 64)
    catalog.register_artifact(kind="analysis_result", parents=[timeline],
                              producer=evaluator, sha256="b" * 64)
    assert catalog.plan(evaluator) == []  # processed through an intermediate artifact
    path.write_bytes(b"edited bytes!!" * 20)
    report = catalog.verify()
    assert report["changed_sources"] == [f"{rid}:original"]
    assert catalog.state.recordings[rid].status == "quarantined"
    assert catalog.plan({**producer, "version": "3"}) == []
    assert catalog.learning_view() == []


def _legacy_manifest(tmp_path: Path) -> Path:
    rows = []
    for index, (split, exposure, status) in enumerate([
        ("DEVELOPMENT", "DEVELOPMENT", "accepted"),
        ("QUALIFICATION_CANDIDATE", "PROSPECTIVE_HELD_OUT", "accepted"),
        ("FINAL_HOLDOUT_CANDIDATE", "PROSPECTIVE_HELD_OUT", "accepted"),
        ("FINAL_HOLDOUT_CANDIDATE", "UNKNOWN_EXPOSURE", "accepted"),
        ("DEVELOPMENT", "DEVELOPMENT", "rejected"),
    ]):
        source = video(tmp_path / "legacy", f"v{index}.mp4", f"legacy {index}".encode("ascii") * 40)
        rows.append({
            "original_path": str(source), "managed_path": str(source),
            "source_sha256": catalog_module.sha256_file(source),
            "video_id": f"batch_{index + 1:03d}", "physical_match_id": f"batch_{index + 1:03d}",
            "split": split, "exposure": exposure, "status": status, "failure_rule": None,
        })
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"allocation_rule": "source_sha256_lexical_5_2_2_before_content",
                                "records": rows}), encoding="utf-8")
    return path


def test_legacy_allocations_are_adopted_without_reclassification(catalog, tmp_path):
    manifest = _legacy_manifest(tmp_path)
    report = catalog.import_legacy(manifest)
    assert report == {"adopted": 4, "already_present": 0, "skipped_rejected": 1,
                      "conflicts": []}
    by_id = catalog.state.recordings
    assert by_id["batch_002"].split == "QUALIFICATION" and by_id["batch_002"].blind
    assert by_id["batch_003"].split == "FINAL_HOLDOUT" and by_id["batch_003"].blind
    assert not by_id["batch_004"].blind  # unknown prior exposure is never blind
    assert by_id["batch_001"].legacy["split_label"] == "DEVELOPMENT"
    assert catalog.import_legacy(manifest)["already_present"] == 4
    changed = json.loads(manifest.read_text(encoding="utf-8"))
    changed["records"][1]["split"] = "DEVELOPMENT"
    manifest.write_text(json.dumps(changed), encoding="utf-8")
    assert catalog.import_legacy(manifest)["conflicts"] == [
        {"recording_id": "batch_002", "reason": "split_or_match_differs"}
    ]
    assert by_id["batch_002"].split == "QUALIFICATION"
    assert catalog.verify()["changed_sources"] == []


def test_public_outputs_carry_no_private_tokens_and_leak_check_finds_them(catalog, tmp_path):
    ids = _three(catalog, tmp_path)
    summary = json.dumps(catalog.public_summary())
    for token in catalog.private_tokens():
        assert token not in summary
    leaky = tmp_path / "public.md"
    leaky.write_text(
        "hash: " + catalog.state.recordings[ids["DEVELOPMENT"]].source_sha256, encoding="utf-8"
    )
    clean = tmp_path / "clean.md"
    clean.write_text("no secrets here", encoding="utf-8")
    findings = catalog.leak_check([leaky, clean])
    assert findings == [{"file": str(leaky), "token_kind": "sha256"}]


def test_cli_round_trip(tmp_path, capsys):
    root = tmp_path / "private" / "cli"
    assert cli(["--catalog", str(root), "init", "--seed", "s"]) == 0
    folder = tmp_path / "drop"
    video(folder, "one.mp4", b"one" * 30)
    video(folder, "two.mp4", b"two!" * 30)
    capsys.readouterr()
    assert cli(["--catalog", str(root), "register", str(folder)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["added"] == 2 and out["summary"]["recordings"] == 2
    assert cli(["--catalog", str(root), "verify"]) == 0
    capsys.readouterr()
    assert cli(["--catalog", str(root), "guard", "nope", "--purpose", "training"]) == 2
    assert cli(["--catalog", str(root), "init"]) == 2  # never re-initialise


# ------------------------------------------------------------- 2026-11-17 review


def test_tail_deletion_is_detected_by_head_and_trusted_anchor(catalog, tmp_path):
    for index in range(3):
        catalog.register(video(tmp_path, f"t{index}.mp4", b"t" * (40 + index)),
                         physical_match_id=f"m{index}", split="DEVELOPMENT")
    anchor = catalog.head_anchor()
    journal = catalog.root / "journal.jsonl"
    lines = journal.read_text(encoding="utf-8").splitlines()
    journal.write_text("\n".join(lines[:-2]) + "\n", encoding="utf-8")
    with pytest.raises(CatalogIntegrityError):
        RecordingCatalog(catalog.root)
    # Even with HEAD.json removed too, an anchor kept outside the catalog catches it.
    journal.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert RecordingCatalog(catalog.root).verify(trusted_head=anchor)["journal_head"] == anchor
    (catalog.root / "HEAD.json").unlink()
    with pytest.raises(CatalogIntegrityError):
        RecordingCatalog(catalog.root)


def test_artifact_reregistration_must_repeat_its_lineage(catalog, tmp_path):
    ids = _three(catalog, tmp_path)
    producer = {"name": "crop", "version": "1"}
    crop = catalog.register_artifact(kind="frames", parents=[ids["DEVELOPMENT"]],
                                     producer=producer, sha256="6" * 64, artifact_id="crops_a")
    assert catalog.register_artifact(kind="frames", parents=[ids["DEVELOPMENT"]],
                                     producer=producer, sha256="6" * 64,
                                     artifact_id="crops_a") == crop
    with pytest.raises(LeakageError):  # same id, different parent
        catalog.register_artifact(kind="frames", parents=[ids["QUALIFICATION"]],
                                  producer=producer, sha256="6" * 64, artifact_id="crops_a")
    with pytest.raises(LeakageError):  # same content claimed from another recording
        catalog.register_artifact(kind="frames", parents=[ids["QUALIFICATION"]],
                                  producer=producer, sha256="6" * 64, artifact_id="crops_b")


def test_physical_match_id_is_inherited_by_derived_videos_and_crops(catalog, tmp_path):
    source = catalog.register(video(tmp_path, "full.mp4", b"full match" * 30),
                              physical_match_id="match_q", split="QUALIFICATION")
    clip = video(tmp_path, "clip.mp4", b"clip of it" * 7)
    with pytest.raises(SplitImmutableError):
        catalog.register(clip, derived_from=source.recording_id, split="DEVELOPMENT")
    derived = catalog.register(clip, derived_from=source.recording_id)
    record = catalog.state.recordings[derived.recording_id]
    assert (record.physical_match_id, record.split, record.allocation) == (
        "match_q", "QUALIFICATION", "derived_from_parent"
    )
    crops = catalog.register_artifact(kind="frames", parents=[derived.recording_id],
                                      producer={"name": "crop"}, sha256="7" * 64)
    assert catalog.state.artifacts[crops].physical_match_ids == ("match_q",)
    other = catalog.register(video(tmp_path, "other.mp4", b"other one" * 31),
                             physical_match_id="match_d", split="DEVELOPMENT")
    with pytest.raises(CatalogError):  # a crop archive cannot mix two matches
        catalog.register_artifact(kind="frames", parents=[crops, other.recording_id],
                                  producer={"name": "crop"}, sha256="8" * 64)
    features = catalog.register_artifact(kind="features", parents=[crops, other.recording_id],
                                         producer={"name": "f"}, sha256="9" * 64)
    assert catalog.state.artifacts[features].physical_match_ids == ("match_d", "match_q")


def test_exposed_recordings_never_serve_independent_evaluation(catalog, tmp_path):
    ids = _three(catalog, tmp_path)
    catalog.record_exposure(ids["FINAL_HOLDOUT"], "user_authorized_development_use", "dev")
    with pytest.raises(LeakageError):
        catalog.open_for_evaluation([ids["FINAL_HOLDOUT"]], "final_evaluation", "approved")
    with pytest.raises(LeakageError):
        catalog.guard([ids["FINAL_HOLDOUT"]], "final_evaluation")
    catalog.guard([ids["FINAL_HOLDOUT"]], "training")  # development use stays allowed


def test_bounded_batches_resume_and_location_prefix_selects(catalog, tmp_path):
    folder = tmp_path / "full_match_x"
    for index in range(5):
        video(folder, f"m{index}.mp4", f"match {index}".encode("ascii") * (index + 5))
    first = catalog.register_directory(folder, max_new_files=2, split="DEVELOPMENT")
    assert sum(r.added for r in first) == 2
    second = catalog.register_directory(folder, max_new_files=2, split="DEVELOPMENT")
    assert sum(r.added for r in second) == 2 and len(second) == 4
    third = catalog.register_directory(folder, split="DEVELOPMENT")
    assert sum(r.added for r in third) == 1 and len(third) == 5
    assert len(catalog.recordings_under(folder)) == 5
    assert catalog.recordings_under(tmp_path / "full_match") == []  # no prefix confusion
    batch = catalog.recordings_under(folder)[:2]
    assert catalog.verify(recording_ids=batch)["locations_checked"] == 2


class _FakeContinualRegistry:
    """The intake contract of #154 ``DatasetRegistry`` (same signature and records)."""

    def __init__(self) -> None:
        self.records: dict[str, SimpleNamespace] = {}

    def intake(self, source_id, physical_match_id, archive, *, source_video_sha256,
               split=None, unexposed=False, note=""):
        assert len(source_video_sha256) == 64 and not unexposed
        if source_id in self.records:
            return self.records[source_id], False
        for other in self.records.values():
            if other.physical_match_id == physical_match_id and other.split != split:
                raise ValueError("leakage")
        self.records[source_id] = SimpleNamespace(
            source_id=source_id, physical_match_id=physical_match_id, split=split,
            source_video_sha256=source_video_sha256,
            archive_sha256=hashlib.sha256(Path(archive).read_bytes()).hexdigest(),
        )
        return self.records[source_id], True


def test_continual_learning_receives_only_development_archives(catalog, tmp_path):
    ids = _three(catalog, tmp_path)
    archives = {}
    for split, rid in ids.items():
        path = video(tmp_path / "crops", f"{split}.zip", split.encode("ascii") * 9)
        archives[split] = catalog.register_artifact(
            kind="frames", parents=[rid], producer={"name": "crop"}, path=path
        )
    rows = catalog.learning_archives()
    assert [row["source_id"] for row in rows] == [archives["DEVELOPMENT"]]
    assert rows[0]["physical_match_id"] == "m_DEVELOPMENT"
    registry = _FakeContinualRegistry()
    first = catalog.sync_learning_registry(registry, rows)
    assert (first["added"], first["already_present"]) == (1, 0)
    again = catalog.sync_learning_registry(registry, rows)
    assert (again["added"], again["already_present"]) == (0, 1)
    catalog.record_exposure(ids["QUALIFICATION"], "user_authorized_development_use", "ok")
    exposed = catalog.learning_archives(include_authorised_exposed=True)
    assert {row["source_id"] for row in exposed} == {archives["DEVELOPMENT"],
                                                      archives["QUALIFICATION"]}


def test_source_policy_reads_the_catalog_and_keeps_legacy_receipts(catalog, tmp_path):
    from valorant_ai_coach.temporal.replay import SourcePolicy

    manifest = _legacy_manifest(tmp_path)
    catalog.import_legacy(manifest)
    anchor = catalog_module.sha256_file(manifest)
    policy = SourcePolicy({"catalog": str(catalog.root),
                           "allowed_recording_ids": ["batch_001"]})
    record = catalog.state.recordings["batch_001"]
    sample = {"source_sha256": record.source_sha256, "source_id": "batch_001"}
    frame = {"leakage_group_id": "batch_001", "source_sha256": record.source_sha256,
             "split": "DEVELOPMENT_TRAIN",
             "source_acceptance": {"accepted": True, "manifest_sha256": anchor,
                                   "allocation_sha256": anchor}}
    policy.admit(sample, frame)  # a receipt written under the legacy manifest
    new_receipt = {**frame, "source_acceptance": {
        "accepted": True, "manifest_sha256": policy.manifest_sha,
        "allocation_sha256": policy.allocation_sha}}
    policy.admit(sample, new_receipt)
    with pytest.raises(ValueError):
        policy.admit(sample, {**frame, "source_acceptance": {
            "accepted": True, "manifest_sha256": "0" * 64, "allocation_sha256": anchor}})
    with pytest.raises(LeakageError):  # a blind hold-out is not development material
        SourcePolicy({"catalog": str(catalog.root), "allowed_recording_ids": ["batch_002"]})


def test_path_map_keeps_canonical_paths_while_reading_a_mount(tmp_path):
    mount = tmp_path / "mnt" / "full_match"
    clip = video(mount, "a.mp4", b"mounted bytes" * 9)
    canonical = "/Users/someone/Desktop/full_match"
    root = tmp_path / "private" / "cat"
    RecordingCatalog.create(root, seed="s")
    catalog = RecordingCatalog(root, path_map={canonical: str(mount)})
    rid = catalog.register(clip, physical_match_id="m", split="DEVELOPMENT").recording_id
    stored = catalog.state.recordings[rid].locations["original"]["path"]
    assert stored == f"{canonical}/a.mp4"
    assert catalog.recordings_under(mount) == [rid]
    assert catalog.verify()["missing_locations"] == []
    assert RecordingCatalog(root).verify(quarantine=False)["missing_locations"] == [
        f"{rid}:original"
    ]  # without the map the canonical path is simply not mounted here


# ----------------------------------------------------- symbolic links (2026-11-17)

symlinks = pytest.mark.skipif(
    not hasattr(__import__("os"), "symlink") or __import__("os").name == "nt",
    reason="symbolic links need extra privileges on Windows",
)


@symlinks
def test_symlinked_copies_are_supported_but_never_count_as_backups(catalog, tmp_path):
    import os

    original = video(tmp_path / "desktop", "match.mp4", b"original match" * 40)
    rid = catalog.register(original, physical_match_id="m", split="DEVELOPMENT").recording_id
    managed = tmp_path / "registry" / "sources" / "m.mp4"
    managed.parent.mkdir(parents=True)
    managed.write_bytes(original.read_bytes())
    catalog.register(managed, role="managed")
    assert catalog.public_summary()["recordings_with_two_regular_copies"] == 1
    # The user replaces the managed copy by a link to the original.
    managed.unlink()
    os.symlink(original, managed)
    report = catalog.verify()
    assert report["became_links"] == [f"{rid}:managed"] and report["changed_sources"] == []
    catalog.register(managed, role="managed")  # adopt: content re-hashed, link recorded
    assert catalog.state.recordings[rid].locations["managed"]["link_target"] == str(original)
    assert catalog.public_summary()["recordings_with_two_regular_copies"] == 0
    assert catalog.public_summary()["symlink_locations"] == 1
    clean = catalog.verify()
    assert (clean["became_links"], clean["retargeted_links"], clean["broken_links"]) == (
        [], [], []
    )


@symlinks
def test_broken_retargeted_and_changed_links_are_detected(catalog, tmp_path):
    import os

    original = video(tmp_path / "a", "match.mp4", b"first match" * 40)
    other = video(tmp_path / "b", "other.mp4", b"some other!" * 40)
    rid = catalog.register(original, physical_match_id="m", split="DEVELOPMENT").recording_id
    link = tmp_path / "links" / "m.mp4"
    link.parent.mkdir()
    os.symlink(original, link)
    catalog.register(link, role="managed")
    link.unlink()
    os.symlink(other, link)  # points somewhere else, with other content
    report = catalog.verify(quarantine=False)
    assert report["retargeted_links"] == [f"{rid}:managed"]
    assert report["changed_sources"] == [f"{rid}:managed"]
    link.unlink()
    os.symlink(tmp_path / "missing.mp4", link)
    report = catalog.verify(quarantine=False)
    assert report["broken_links"] == [f"{rid}:managed"]
    with pytest.raises(CatalogError):
        catalog.register(link, role="managed")  # a broken link is never registered


@symlinks
def test_directory_intake_follows_links_through_a_path_map(tmp_path):
    import os

    mount = tmp_path / "mnt" / "desktop"
    original = video(mount, "match.mp4", b"mounted match" * 30)
    links = tmp_path / "mnt" / "registry"
    links.mkdir(parents=True)
    canonical_desktop = "/Users/someone/Desktop"
    os.symlink(f"{canonical_desktop}/match.mp4", links / "m.mp4")  # link text is the Mac path
    root = tmp_path / "private" / "cat"
    RecordingCatalog.create(root, seed="s")
    catalog = RecordingCatalog(root, path_map={canonical_desktop: str(mount)})
    rid = catalog.register(original, physical_match_id="m", split="DEVELOPMENT").recording_id
    results = catalog.register_directory(links, role="managed")
    assert [r.recording_id for r in results] == [rid] and not results[0].added
    assert catalog.verify()["broken_links"] == []


# ------------------------------------------ continual-learning split adoption (#154)


def test_existing_learning_registry_split_is_adopted_and_kept(catalog, tmp_path):
    rows = []
    for index, split in enumerate(["TRAIN", "VALIDATION", "FROZEN_TEST", "INDEPENDENT_TEST"]):
        path = video(tmp_path / "v", f"{index}.mp4",
                     f"match {index}".encode("ascii") * (30 + index))
        result = catalog.register(path, physical_match_id=f"m{index}", split="DEVELOPMENT")
        rows.append({"source_id": f"fm1_{index}", "physical_match_id": f"physical:fm1_{index}",
                     "split": split,
                     "source_video_sha256": catalog.state.recordings[
                         result.recording_id].source_sha256})
        catalog.register_artifact(kind="frames", parents=[result.recording_id],
                                  producer={"name": "crop"},
                                  path=video(tmp_path / "crops", f"fm1_{index}.zip",
                                             f"crop {index}".encode("ascii") * 9))
    registry = tmp_path / "dataset_registry.json"
    registry.write_text(json.dumps({"seed": "continual-v1", "sources": rows}), encoding="utf-8")
    report = catalog.import_learning_assignment(registry)
    assert report["adopted"] == 3
    assert report["conflicts"] == [{"source_id": "fm1_3",
                                    "reason": "split_not_adoptable:INDEPENDENT_TEST"}]
    view = {row["source_id"]: row for row in catalog.learning_archives()}
    assert {k: view[k]["split"] for k in ("fm1_0", "fm1_1", "fm1_2")} == {
        "fm1_0": "TRAIN", "fm1_1": "VALIDATION", "fm1_2": "DEV_COMPARISON"}
    assert view["fm1_0"]["physical_match_id"] == "physical:fm1_0"
    assert catalog.import_learning_assignment(registry)["already_present"] == 3
    rows[0]["split"] = "VALIDATION"
    registry.write_text(json.dumps({"seed": "continual-v1", "sources": rows}), encoding="utf-8")
    assert {"source_id": "fm1_0", "reason": "learning_split_differs"} in (
        catalog.import_learning_assignment(registry)["conflicts"]
    )
    assert catalog.public_summary()["learning_splits"] == {
        "DEV_COMPARISON": 1, "TRAIN": 1, "VALIDATION": 1
    }


def test_a_note_with_unicode_line_separators_stays_one_event(catalog, tmp_path):
    first = catalog.register(video(tmp_path, "a.mp4", b"match-a" * 100))
    note = "一行目\u2028二行目\u2029三行目\u0085四行目"
    catalog.record_exposure(first.recording_id, "source_viewed", note)
    reopened = RecordingCatalog(catalog.root)
    assert reopened.state.to_dict() == catalog.state.to_dict()
    assert note in json.dumps(reopened.state.to_dict(), ensure_ascii=False)


def test_a_failed_append_leaves_the_journal_as_it_was(catalog, tmp_path, monkeypatch):
    first = catalog.register(video(tmp_path, "a.mp4", b"match-a" * 100))
    journal = catalog.root / catalog.JOURNAL
    before = journal.read_bytes()
    write = catalog_module.os.write
    calls = []

    def full_disk(descriptor, data):
        calls.append(len(data))
        if len(calls) > 1:
            raise OSError(28, "No space left on device")
        return write(descriptor, bytes(data[:40]))

    with monkeypatch.context() as patch:
        patch.setattr(catalog_module.os, "write", full_disk)
        with pytest.raises(OSError, match="No space"):
            catalog.record_exposure(first.recording_id, "source_viewed", "x")
    assert len(calls) == 2 and journal.read_bytes() == before
    catalog.record_exposure(first.recording_id, "source_viewed", "after")
    assert RecordingCatalog(catalog.root).state.to_dict() == catalog.state.to_dict()


def test_a_short_write_is_completed(catalog, tmp_path, monkeypatch):
    write = catalog_module.os.write
    with monkeypatch.context() as patch:
        patch.setattr(catalog_module.os, "write",
                      lambda descriptor, data: write(descriptor, bytes(data[:40])))
        catalog.register(video(tmp_path, "a.mp4", b"match-a" * 100))
    assert RecordingCatalog(catalog.root).state.to_dict() == catalog.state.to_dict()


def test_an_unreadable_journal_line_is_an_integrity_error(catalog):
    with (catalog.root / catalog.JOURNAL).open("a", encoding="utf-8") as stream:
        stream.write('{"seq": 2, "pre')
    with pytest.raises(CatalogIntegrityError, match="行目を読めません"):
        RecordingCatalog(catalog.root)


def test_an_allocation_with_a_bad_row_adopts_nothing(catalog, tmp_path):
    manifest = tmp_path / "allocation.json"
    good = {"video_id": "v1", "source_sha256": "1" * 64, "split": "DEVELOPMENT", "size_bytes": 1}
    bad = {"video_id": "v2", "source_sha256": None, "split": "DEVELOPMENT"}
    manifest.write_text(json.dumps({"records": [good, bad]}), encoding="utf-8")
    events = catalog.state.events
    with pytest.raises(CatalogError):
        catalog.import_legacy(manifest)
    reopened = RecordingCatalog(catalog.root)
    assert reopened.state.events == events and not reopened.state.recordings
