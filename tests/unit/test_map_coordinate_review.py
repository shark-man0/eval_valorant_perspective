from __future__ import annotations

import math

import pytest

from valorant_ai_coach.temporal.map_coordinate_review import (
    CentreBounds,
    coordinate_agreement,
    wilson_lower,
)

IDENTITY = [[1., 0., 0.], [0., 1., 0.], [0., 0., 1.]]


def annotation():
    return {"label_source": "ai_visual", "identity": "SELF",
            "centre_definition": "circular_rim_excluding_direction_wedge",
            "left": [90, 92], "right": [108, 110],
            "top": [190, 192], "bottom": [208, 210]}


def test_visible_rim_bounds_exclude_direction_wedge_and_preserve_uncertainty():
    centre = CentreBounds.from_rim(annotation(), width=455, height=427)
    assert centre == CentreBounds((99, 101), (199, 201))
    correct = coordinate_agreement(centre, [100, 200], IDENTITY, reference_px_per_m=1)
    assert correct.verdict == "CORRECT"
    assert correct.error_lower_m == 0
    assert correct.error_upper_m == pytest.approx(math.sqrt(2))
    unclear = coordinate_agreement(centre, [102, 200], IDENTITY, reference_px_per_m=1)
    assert unclear.verdict == "UNCLEAR"
    assert coordinate_agreement(centre, [105, 200], IDENTITY,
                                reference_px_per_m=1).verdict == "REFUTED"


def test_unknown_identity_is_not_a_coordinate_negative_or_a_guessed_centre():
    centre = CentreBounds.from_rim({"label_source": "ai_visual", "identity": "UNKNOWN"},
                                  width=455, height=427)
    assert centre is None
    result = coordinate_agreement(centre, [], [], reference_px_per_m=1)
    assert result.verdict == "IDENTITY_UNKNOWN" and result.error_lower_m is None
    assert wilson_lower(0, 1) == pytest.approx(0)
    assert wilson_lower(0, 0) is None


def test_projective_scale_changes_metres_without_shrinking_annotation_bounds():
    centre = CentreBounds((99, 101), (199, 201))
    matrix = [[2., 0., 0.], [0., 2., 0.], [0., 0., 1.]]
    result = coordinate_agreement(centre, [50, 100], matrix, reference_px_per_m=2)
    assert result.error_upper_m == pytest.approx(math.sqrt(2) / 4)


@pytest.mark.parametrize("value", [True, float("nan"), float("inf"), "90", -1])
def test_invalid_annotation_bounds_fail_instead_of_producing_success(value):
    row = annotation()
    row["left"] = [value, 92]
    with pytest.raises(ValueError):
        CentreBounds.from_rim(row, width=455, height=427)


def test_reversed_rim_and_unknown_centre_definition_are_rejected():
    row = annotation()
    row["left"] = [110, 112]
    with pytest.raises(ValueError):
        CentreBounds.from_rim(row, width=455, height=427)
    row = annotation()
    row["centre_definition"] = "direction_arrow_tip"
    with pytest.raises(ValueError):
        CentreBounds.from_rim(row, width=455, height=427)


@pytest.mark.parametrize("matrix", [
    [[0., 0., 0.], [0., 0., 0.], [0., 0., 0.]],
    [[1., 0., 0.], [0., 1., 0.], [.01, 0., -.01]],
    [[True, 0., 0.], [0., 1., 0.], [0., 0., 1.]],
])
def test_invalid_or_crossing_registration_is_not_scored(matrix):
    with pytest.raises(ValueError):
        coordinate_agreement(CentreBounds((99, 101), (199, 201)), [100, 200], matrix,
                             reference_px_per_m=1)


def test_wilson_target_does_not_treat_unknown_or_empty_cases_as_success():
    assert wilson_lower(48, 48) > .90
    assert wilson_lower(47, 48) < .90
    assert wilson_lower(39, 48) == pytest.approx(.6806, abs=.0001)
