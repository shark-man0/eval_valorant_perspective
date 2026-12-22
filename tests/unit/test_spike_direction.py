from __future__ import annotations

import math

import numpy as np

from valorant_ai_coach.audio.spike_direction import (
    DirectionModel,
    ViewSample,
    direction_observations,
    fit_rotation,
    fit_similarity,
    pointer_direction,
)
from valorant_ai_coach.audio.spike_site import SiteAudioModel, SiteObservation


def test_fit_similarity_recovers_flip_scale_and_shift() -> None:
    rng = np.random.default_rng(0)
    roi = rng.uniform(0, 400, size=(40, 2))
    a = 2.0 * np.array([[0.0, 1.0], [1.0, 0.0]])  # a flip (det < 0) with scale 2
    ref = roi @ a.T + np.array([10.0, -5.0])
    rot = fit_rotation(roi, ref)
    assert rot is not None and np.allclose(rot, a / 2)
    fit = fit_similarity(roi, ref)
    assert fit is not None
    assert np.allclose(fit[0], a) and np.allclose(fit[1], [10.0, -5.0])
    assert fit_rotation(roi[:3], ref[:3]) is None


def test_direction_observation_sides() -> None:
    # Looking right (+x, image coordinates with y down): a site below is to the right.
    views = [ViewSample(10.0, 0.0, 0.9)]
    positions = [(10.0, 100.0, 100.0)]
    obs = direction_observations([(10.0, -20.0)], views, positions, np.eye(2),
                                 {"A": (100.0, 200.0), "B": (100.0, 0.0)},
                                 plant_s=9.0, end_s=40.0)
    assert len(obs) == 1
    assert math.isclose(obs[0].side_by_site["A"], 1.0, abs_tol=1e-9)
    assert math.isclose(obs[0].side_by_site["B"], -1.0, abs_tol=1e-9)
    weak = [ViewSample(10.0, 0.0, 0.1)]
    assert direction_observations([(10.0, -20.0)], weak, positions, np.eye(2),
                                  {"A": (100.0, 200.0)}, plant_s=9.0, end_s=40.0) == []


def test_direction_model_prefers_the_louder_ear_side() -> None:
    # Spike to the right is heard louder in the right ear (left minus right < 0).
    model = DirectionModel.fit([(1.0, -20.0)] * 30 + [(-1.0, 20.0)] * 30)
    views = [ViewSample(float(t), 0.0, 0.9) for t in range(10, 15)]
    positions = [(float(t), 100.0, 100.0) for t in range(10, 15)]
    obs = direction_observations([(float(t), -15.0) for t in range(10, 15)], views, positions,
                                 np.eye(2), {"A": (100.0, 200.0), "B": (100.0, 0.0)},
                                 plant_s=9.0, end_s=40.0)
    score = model.score(obs)
    assert score["A"] > score["B"]
    assert DirectionModel.from_json(model.to_json()).score(obs) == score


def test_classify_adds_direction_scores() -> None:
    model = SiteAudioModel.fit([(5.0, 0.0)] * 20 + [(70.0, -100.0)] * 20, min_margin=1.0)
    obs = [SiteObservation(float(t), True, -2.0, {"A": 30.0, "B": 30.0}) for t in range(5)]
    assert model.classify(obs).site == "UNKNOWN"
    assert model.classify(obs, {"A": 0.0, "B": -3.0}).site == "A"


def test_pointer_direction_finds_the_gold_wedge() -> None:
    img = np.full((60, 60, 3), 120, np.uint8)
    for r in np.arange(10.5, 15.6, 0.5):  # a wedge pointing down (90 degrees)
        for a in np.deg2rad(np.arange(80, 101, 2)):
            img[int(round(30 + r * math.sin(a))), int(round(30 + r * math.cos(a)))] = (
                230, 220, 150)
    yaw, share = pointer_direction(img, 30.0, 30.0)
    assert abs(yaw - 90) <= 8 and share > 0.5
