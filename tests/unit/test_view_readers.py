"""View readers on synthetic images with small made-up models and a stand-in base reader."""

import json
import subprocess
from copy import deepcopy
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from valorant_ai_coach.temporal.view_readers import camera_view, round_shape_view, shared_view
from valorant_ai_coach.temporal.view_readers.camera_features import (
    FEATURE_SIZE as CAMERA_FEATURE_SIZE,
)
from valorant_ai_coach.temporal.view_readers.camera_features import camera_features
from valorant_ai_coach.temporal.view_readers.purchase_view import PurchaseViewObserver
from valorant_ai_coach.temporal.view_readers.round_shape_view import (
    FITTED_CLASSIFIER_SHA256,
    FITTED_FEATURE_SHA256,
    load_shape_model,
)
from valorant_ai_coach.temporal.view_readers.timer_replacement_classifier import classify_shape
from valorant_ai_coach.temporal.view_readers.timer_replacement_shape import (
    FEATURE_SIZE as SHAPE_FEATURE_SIZE,
)
from valorant_ai_coach.temporal.view_readers.timer_replacement_shape import shape_feature
from valorant_ai_coach.temporal.view_readers.view_constraints import report_signature

FRAME = (1920, 1080)
SHAPE_X, SHAPE_WIDTH, SHAPE_HEIGHT = 806, 307, 140
REPORT_WIDTH = 300


def self_image():
    image = np.zeros((1080, 1920, 3), np.uint8)
    image[:, :, 0] = np.arange(1920) % 256
    image[:, :, 1] = (np.arange(1080)[:, None] * 2) % 256
    image[800:850, 40:90] = 255
    image[830:860, 150:250] = (0, 0, 255)
    return image


def spectator_image():
    image = np.zeros((1080, 1920, 3), np.uint8)
    image[794:835, 32:107] = 255
    image[821:888, 200:300] = 255
    return image


def between_image():
    """Neither prototype: equal distance is arranged by the test's model."""
    return np.full((1080, 1920, 3), 90, np.uint8)


def with_red_diamond(image):
    result = image.copy()
    points = np.array([[153, 30], [190, 70], [153, 110], [116, 70]]) + [SHAPE_X, 0]
    cv2.fillConvexPoly(result, points, (0, 0, 255))
    return result


def read_shape(image):
    return shape_feature(
        image[:SHAPE_HEIGHT, SHAPE_X : SHAPE_X + SHAPE_WIDTH],
        FRAME,
        (SHAPE_X, 0, SHAPE_WIDTH, SHAPE_HEIGHT),
    )


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return str(path)


def camera_model():
    return {
        "mean": [0.0] * CAMERA_FEATURE_SIZE,
        "scale": [1.0] * CAMERA_FEATURE_SIZE,
        "prototypes": {
            "SELF": [camera_features(self_image()).tolist()],
            "SPECTATOR": [camera_features(spectator_image()).tolist()],
        },
    }


def shape_model():
    vector, _ = read_shape(with_red_diamond(self_image()))
    other = np.roll(vector, SHAPE_FEATURE_SIZE // 2)
    return {
        "feature_code_sha256": FITTED_FEATURE_SHA256,
        "classifier_code_sha256": FITTED_CLASSIFIER_SHA256,
        "K": 3,
        "threshold": 0.90,
        "margin": 0.04,
        "status": "AVAILABLE",
        "positive": [vector.tolist()] * 3,
        "negative": [other.tolist()] * 3,
        "training_groups": ["made-up"],
        "excluded_physical_match": None,
        "fit_class_counts": {"positive": 3, "negative": 3},
        "human_labels_fit": 0,
    }


class StandInBase:
    """The parts of ``ProfileHudObserver`` that the view readers use."""

    measurement = {
        "signals": ["buy"],
        "context": {"stream_kind": "hud", "timer_seconds": None},
        "map_candidates": [],
        "raw": {
            "ui": {
                "hp_hud_structure": True,
                "hp_hud_structure_confidence": 0.95,
                "buy_phase_template": True,
            },
            "calibration": {"calibrated": True},
            "round_component_measurement": {"top_structure_supported": True},
        },
    }
    health = ("100", 0.97)

    def __init__(self, config_path):
        self.config_path = config_path
        self.bindings = {"layout": "l" * 64, "profile": "p" * 64}
        self.fingerprint = "b" * 64
        bounds = {
            "combat_report": (1500, 300, 1500 + REPORT_WIDTH, 700),
            "player_hp_armor": (600, 1000, 700, 1050),
        }
        self.layout = SimpleNamespace(
            normalized_roi=lambda name: SimpleNamespace(pixel_bounds=lambda w, h: bounds[name])
        )
        reader = SimpleNamespace(
            read=lambda image, crop: SimpleNamespace(
                value=self.health[0], confidence=self.health[1], sources=("stand-in",)
            )
        )
        self.analyzer = SimpleNamespace(
            readers={
                "player_hp_armor": SimpleNamespace(fields={"hp": (0, 0, 1, 1)}, reader=reader)
            }
        )

    def inspect(self, image):
        return deepcopy(self.measurement)


TSV_COLUMNS = [
    "level", "page_num", "block_num", "par_num", "line_num", "word_num",
    "left", "top", "width", "height", "conf", "text",
]


def tsv(*words):
    """Tesseract output; ``words`` are (line, left, top, width, height, confidence, text)."""
    rows = [TSV_COLUMNS, ["4", "1", "1", "1", "1", "0", "0", "0", "9", "9", "-1", ""]]
    for index, (line, left, top, width, height, confidence, text) in enumerate(words):
        rows.append(["5", "1", "1", "1", line, index, left, top, width, height, confidence, text])
    return "\n".join("\t".join(str(v) for v in row) for row in rows).encode("utf-8")


PHRASE_WORDS = (
    (1, 30, 60, 60, 30, 97, "自分"),
    (1, 90, 60, 90, 30, 95, "を倒した"),
    (1, 200, 60, 90, 30, 96, "テスト"),
    (2, 90, 480, 90, 45, 94, "150"),
)


@pytest.fixture
def reader(tmp_path, monkeypatch):
    """A complete made-up configuration, and the number of report OCR calls."""
    executable = tmp_path / "tesseract"
    executable.write_bytes(b"stand-in")
    (tmp_path / "jpn.traineddata").write_bytes(b"stand-in")
    state = SimpleNamespace(calls=0, returncode=0, output=tsv(*PHRASE_WORDS))

    def run(command, image):
        assert command[0] == str(executable) and image.startswith(b"\x89PNG")
        state.calls += 1
        return subprocess.CompletedProcess(command, state.returncode, state.output, b"")

    monkeypatch.setattr(camera_view, "run_ocr", run)
    monkeypatch.setattr(
        camera_view,
        "TesseractTextReader",
        lambda **_: SimpleNamespace(diagnostics=[], executable=str(executable)),
    )
    monkeypatch.setattr(shared_view, "ProfileHudObserver", StandInBase)
    state.camera_model = tmp_path / "camera.json"
    write(state.camera_model, camera_model())
    state.shape_model = tmp_path / "shape.json"
    write(state.shape_model, shape_model())
    state.view_config = {
        "base_reader_config": str(tmp_path / "base.json"),
        "primary_model": str(state.camera_model),
        "tessdata_dir": str(tmp_path),
    }
    state.view_path = tmp_path / "view.json"
    write(state.view_path, state.view_config)
    state.config = {"base_config": str(state.view_path), "top_icon_model": str(state.shape_model)}
    state.path = tmp_path / "round_shape.json"
    write(state.path, state.config)
    return state


def test_camera_features_keep_the_values_of_the_original_code():
    vector = camera_features(self_image())
    assert vector.shape == (CAMERA_FEATURE_SIZE,)
    # OpenCV rounds differently on x86 and ARM: single values move by about 1e-5.
    assert float(vector.sum()) == pytest.approx(40.564131, abs=0.05)
    expected = {0: -0.069536, 100: 0.054365, 511: -0.013269, 520: 0.001412, 700: -0.055918,
                1000: 0.040969}
    assert {i: float(vector[i]) for i in expected} == pytest.approx(expected, abs=1e-4)


def test_shape_feature_keeps_the_values_of_the_original_code():
    vector, geometry = read_shape(with_red_diamond(np.zeros((1080, 1920, 3), np.uint8)))
    assert geometry == {
        "eligible_geometry": True,
        "boxes": [[116, 30, 75, 81]],
        "reason": "one_current_centered_external_shape",
    }
    expected = {0: -0.015926, 32: 0.001406, 2080: 0.015869, 4095: -0.015926}
    assert {i: float(vector[i]) for i in expected} == pytest.approx(expected, abs=1e-5)


def test_no_centered_red_shape_gives_a_zero_vector():
    vector, geometry = read_shape(self_image())
    assert not vector.any()
    assert geometry["eligible_geometry"] is False


@pytest.mark.parametrize(
    ("component", "timer", "signals"),
    [
        (None, None, []),
        ({"top_structure_supported": False}, None, []),
        ({"top_structure_supported": True}, 30, []),
        ({"top_structure_supported": True}, None, ["buy"]),
        ({"top_structure_supported": True}, None, ["active"]),
    ],
)
def test_shape_is_not_a_live_round_when_the_top_bar_says_otherwise(component, timer, signals):
    vector, geometry = read_shape(with_red_diamond(self_image()))
    base = {
        "raw": {"round_component_measurement": component},
        "context": {"timer_seconds": timer},
        "signals": signals,
    }
    prediction = classify_shape(vector, geometry, base, shape_model())
    assert prediction["positive_similarity"] == pytest.approx(1)
    assert prediction["value"] == "UNKNOWN"


def test_shape_uses_the_three_nearest_prototypes_and_the_noise_margin():
    vector, geometry = read_shape(with_red_diamond(self_image()))
    base = {
        "raw": {"round_component_measurement": {"top_structure_supported": True}},
        "context": {"timer_seconds": None},
        "signals": [],
    }
    model = shape_model()
    model["positive"].append((-vector).tolist())
    assert classify_shape(vector, geometry, base, model)["value"] == "ACTIVE_CANDIDATE"
    model["negative"] = model["positive"]
    assert classify_shape(vector, geometry, base, model)["value"] == "UNKNOWN"
    model["status"] = "UNAVAILABLE"
    assert classify_shape(vector, geometry, base, model)["reason"] == "model_unavailable"


@pytest.mark.parametrize(
    "change",
    [
        {"feature_code_sha256": "0" * 64},
        {"classifier_code_sha256": "0" * 64},
        {"K": 5},
        {"threshold": 0.8},
        {"margin": 0.0},
    ],
)
def test_shape_model_fitted_with_other_code_or_gates_is_refused(tmp_path, change):
    path = tmp_path / "shape.json"
    write(path, {**shape_model(), **change})
    with pytest.raises(ValueError, match="Frozen top-shape code"):
        load_shape_model(path)


@pytest.mark.parametrize("rows", [[[0.0] * SHAPE_FEATURE_SIZE] * 2, [[0.0] * 10] * 3])
def test_shape_model_with_wrong_prototypes_is_refused(tmp_path, rows):
    path = tmp_path / "shape.json"
    write(path, {**shape_model(), "negative": rows})
    with pytest.raises(ValueError, match="pixel prototypes"):
        load_shape_model(path)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"mean": [0.0]}, "dimension"),
        ({"scale": [0.0] * CAMERA_FEATURE_SIZE}, "positive scale"),
        ({"prototypes": {"SELF": [[0.0] * CAMERA_FEATURE_SIZE]}}, "SPECTATOR"),
        ({"prototypes": {"SELF": [[0.0]], "SPECTATOR": [[0.0]]}}, "per-class prototypes"),
    ],
)
def test_unusable_camera_model_is_refused(reader, change, message):
    write(reader.camera_model, {**camera_model(), **change})
    with pytest.raises(ValueError, match=message):
        PurchaseViewObserver(reader.path)


def test_view_configuration_keys_are_checked(reader):
    write(reader.view_path, {**reader.view_config, "feature_module": "features.py"})
    with pytest.raises(ValueError, match="feature_module is no longer supported"):
        PurchaseViewObserver(reader.path)
    write(reader.view_path, {**reader.view_config, "heldout_model": "other.json"})
    with pytest.raises(ValueError, match="requires exactly"):
        PurchaseViewObserver(reader.path)
    del reader.view_config["tessdata_dir"]
    write(reader.view_path, reader.view_config)
    with pytest.raises(ValueError, match="requires exactly .*tessdata_dir"):
        PurchaseViewObserver(reader.path)


@pytest.mark.parametrize("change", [{"heldout_top_icon_model": "x"}, {"top_icon_model": None}])
def test_round_shape_configuration_keys_are_checked(reader, change):
    config = {k: v for k, v in {**reader.config, **change}.items() if v is not None}
    write(reader.path, config)
    with pytest.raises(ValueError, match="Round shape configuration requires exactly"):
        PurchaseViewObserver(reader.path)


def views(measurement):
    base, view, shape = measurement["supplier_observations"]
    return base, view, shape


def test_own_view_is_claimed_without_report_ocr(reader):
    measurement = PurchaseViewObserver(reader.path).inspect(self_image())
    _, view, _ = views(measurement)
    assert view["raw"]["camera_hypothesis"] == "SELF"
    assert view["signals"] == ["owner_hud"]
    assert view["raw"]["view_hp"]["display"] == "100"
    assert view["raw"]["owned_verb_phrase"] is None
    assert reader.calls == 0
    assert measurement["purchase_view_candidates_added"] == 0


def test_visible_report_blocks_own_view_except_in_the_buy_phase(reader, monkeypatch):
    base = deepcopy(StandInBase.measurement)
    base["raw"]["ui"]["combat_report_visible"] = True
    monkeypatch.setattr(StandInBase, "measurement", base)
    observer = PurchaseViewObserver(reader.path)
    measurement = observer.inspect(self_image())
    assert views(measurement)[1]["raw"]["owner_hypothesis_exclusions"] == ["combat_report_visible"]
    assert measurement["purchase_view_candidates_added"] == 1
    assert "owner_hud" in measurement["signals"]
    assert measurement["parent_supplier_observations"][1]["signals"] == []
    base["signals"] = []
    measurement = observer.inspect(self_image())
    assert measurement["purchase_view_candidates_added"] == 0
    assert "owner_hud" not in measurement["signals"]


def test_spectated_view_reads_the_report_once_and_signs_the_display(reader):
    measurement = PurchaseViewObserver(reader.path).inspect(spectator_image())
    _, view, _ = views(measurement)
    assert reader.calls == 1
    assert view["raw"]["camera_hypothesis"] == "SPECTATOR"
    assert view["signals"] == ["spectator", "recorder_elimination_display"]
    identity = view["raw"]["elimination_display_identity"]
    assert identity["attributes"]["displayed_katakana_label"] == "テスト"
    assert identity["attributes"]["displayed_given_number"] == 150
    assert view["context"]["elimination_display_signature"] == identity["signature"]


def test_failed_report_ocr_stops_instead_of_reading_as_no_text(reader):
    observer = PurchaseViewObserver(reader.path)
    reader.returncode = 1
    with pytest.raises(subprocess.CalledProcessError):
        observer.inspect(spectator_image())


@pytest.mark.parametrize(
    "words",
    [
        [(1, 30, 60, 150, 30, 97, "敵を倒した")],
        [(1, 30, 60, 60, 30, 97, "自分"), (1, 90, 60, 90, 30, 89, "を倒した")],
        [(1, 30, 60, 60, 30, 97, "自分"), (2, 90, 60, 90, 30, 97, "を倒した")],
        [(1, 30, 60, 150, 30, 101, "自分を倒した")],
    ],
)
def test_other_weak_or_split_text_is_not_an_own_elimination(reader, words):
    reader.output = tsv(*words)
    _, view, _ = views(PurchaseViewObserver(reader.path).inspect(spectator_image()))
    assert view["raw"]["owned_verb_phrase"]["accepted"] is False
    assert view["signals"] == ["spectator"]
    assert "elimination_display_signature" not in view["context"]


@pytest.mark.parametrize(("phrase", "role"), [(True, "SPECTATOR"), (False, "UNKNOWN")])
def test_uncertain_view_needs_the_phrase_to_become_spectator(reader, phrase, role):
    vector = camera_features(between_image())
    step = np.zeros(CAMERA_FEATURE_SIZE)
    step[0] = 1
    model = camera_model()
    # The class centres are equally far; the nearest three rows favour SPECTATOR.
    model["prototypes"] = {
        "SELF": [(vector + step).tolist()] * 4,
        "SPECTATOR": [*[(vector + 0.1 * step).tolist()] * 3, (vector + 3.7 * step).tolist()],
    }
    write(reader.camera_model, model)
    if not phrase:
        reader.output = tsv()
    _, view, _ = views(PurchaseViewObserver(reader.path).inspect(between_image()))
    assert view["raw"]["classifiers"]["centroid"]["value"] == "UNKNOWN"
    assert view["raw"]["classifiers"]["three_prototypes"]["value"] == "SPECTATOR"
    assert reader.calls == 1
    assert view["raw"]["camera_hypothesis"] == role


def test_own_view_needs_a_supported_scene_and_readable_health(reader, monkeypatch):
    monkeypatch.setattr(StandInBase, "health", ("100", 0.89))
    observer = PurchaseViewObserver(reader.path)
    assert views(observer.inspect(self_image()))[1]["signals"] == []
    base = deepcopy(StandInBase.measurement)
    base["raw"]["calibration"]["calibrated"] = False
    base["raw"]["round_component_measurement"] = None
    base["raw"]["ui"]["hp_hud_structure"] = False
    monkeypatch.setattr(StandInBase, "measurement", base)
    _, view, _ = views(observer.inspect(spectator_image()))
    assert view["raw"]["current_HUD_component_supported"] is False
    assert view["signals"] == []


def test_round_shape_adds_a_weak_live_round_claim(reader, monkeypatch):
    monkeypatch.setattr(
        StandInBase, "measurement", {**deepcopy(StandInBase.measurement), "signals": []}
    )
    measurement = PurchaseViewObserver(reader.path).inspect(with_red_diamond(self_image()))
    _, _, shape = views(measurement)
    assert shape["raw"]["prediction"]["value"] == "ACTIVE_CANDIDATE"
    assert shape["signals"] == ["active"]
    assert measurement["signals"] == ["active", "owner_hud"]


def test_report_signature_needs_one_number_and_a_readable_name():
    def word(text, left, top, height, confidence=0.95):
        return {"text": text, "confidence": confidence, "native_box": [left, top, 30, height]}

    phrase = [word("自分を倒した", 10, 20, 10)]
    match = {"accepted": True, "phrase": "自分を倒した", "words": phrase, "confidence": 0.95}
    name, number = word("テスト", 66, 20, 10), word("150", 30, 160, 15)
    own = {"accepted": True, "matches": [match], "all_words": [*phrase, name, number]}
    signature, _ = report_signature(own, REPORT_WIDTH)
    assert signature is not None
    for words in ([name], [number], [name, number, word("50", 35, 160, 15)],
                  [word("テスト", 66, 20, 10, 0.8), number]):
        changed = {**own, "all_words": [*phrase, *words]}
        assert report_signature(changed, REPORT_WIDTH)[0] is None
    assert report_signature(None, REPORT_WIDTH) == (None, {"reason": "owned_relation_unread"})


def test_fingerprint_follows_models_configuration_and_code(reader, monkeypatch):
    before = PurchaseViewObserver(reader.path)
    assert PurchaseViewObserver(reader.path).fingerprint == before.fingerprint
    produced = {
        row["producer_fingerprint"]
        for row in before.inspect(self_image())["supplier_observations"]
    }
    assert produced == set(before.bindings["supplier_producer_fingerprints"])
    actual = round_shape_view.file_sha
    changed_files = (
        ("purchase_view", "purchase_view.py"),
        ("round_shape_view", "round_shape_view.py"),
        ("round_shape_view", "timer_replacement_shape.py"),
        ("round_shape_view", "timer_replacement_classifier.py"),
        ("shared_view", "shared_view.py"),
        ("shared_view", "view_constraints.py"),
        ("camera_view", "camera_view.py"),
        ("camera_view", "camera_features.py"),
    )
    for module, name in changed_files:
        with monkeypatch.context() as patch:
            patch.setattr(
                f"valorant_ai_coach.temporal.view_readers.{module}.file_sha",
                lambda path, name=name: "0" * 64 if path.name == name else actual(path),
            )
            assert PurchaseViewObserver(reader.path).fingerprint != before.fingerprint, name
    write(reader.shape_model, {**shape_model(), "human_labels_fit": 1})
    assert PurchaseViewObserver(reader.path).fingerprint != before.fingerprint
