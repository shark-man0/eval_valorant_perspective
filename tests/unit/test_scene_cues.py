from valorant_ai_coach.temporal.evidence import digest, freeze_native_sample
from valorant_ai_coach.temporal.game import DevelopmentGameTimeline, _estimate, observation
from valorant_ai_coach.temporal.scene_cues import apply_scene_cues


def row(tick, signals=(), raw=None, **ui):
    sample = freeze_native_sample({
        "source_id": "a", "source_sha256": "a" * 64, "acquisition_id": "e",
        "native_epoch": "e", "native_pts_tick": tick, "native_time_base": "1/10",
        "acquired_frame_sha256": digest(["a", "e", tick]),
        "native_pixel_sha256": digest(["a", tick]), "frame_size_px": [1920, 1080],
    })
    return observation(sample=sample, producer="b" * 64, signals=list(signals),
                       raw=raw if raw is not None else ({"ui": ui} if ui else {}))


def frame(observation_row, round_="UNKNOWN", life="UNKNOWN", camera="UNKNOWN"):
    return {"sample": observation_row["sample"],
            "observation_ids": [observation_row["observation_id"]],
            "round": _estimate(round_), "life": _estimate(life), "camera": _estimate(camera)}


def apply(*pairs):
    observations = {o["observation_id"]: o for o, _ in pairs}
    states = [f for _, f in pairs]
    return states, apply_scene_cues(states, observations, _estimate)


def values(state):
    return state["round"]["value"], state["life"]["value"], state["camera"]["value"]


def test_buy_menu_sets_purchase_phase_living_self_and_keeps_the_rule_estimate():
    menu = row(0, buy_menu_close_anchor_present=True)
    states, history = apply((menu, frame(menu, "ENDED", "DEAD", "SPECTATOR")))
    assert values(states[0]) == ("BUY", "ALIVE", "SELF")
    assert states[0]["round"]["rule_estimate"]["value"] == "ENDED"
    assert states[0]["round"]["origin"] == "scene_cue_projection"
    assert {h["domain"] for h in history} == {"round", "life", "camera"}
    assert all(h["qualified"] is False for h in history)
    grid = row(1, buy_menu_grid_present=True)
    assert values(apply((grid, frame(grid)))[0][0]) == ("BUY", "ALIVE", "SELF")


def test_purchase_banner_outranks_the_previous_rounds_report_but_leaves_round_alone():
    banner = row(0, buy_phase_template=True, combat_report_visible=True)
    states, _ = apply((banner, frame(banner, "ACTIVE", "DEAD", "UNKNOWN")))
    assert values(states[0]) == ("ACTIVE", "ALIVE", "SELF")


def test_spectator_claims_veto_purchase_cues():
    menu = row(0, ["spectator"], buy_menu_close_anchor_present=True)
    states, history = apply((menu, frame(menu, "ACTIVE", "DEAD", "SPECTATOR")))
    assert values(states[0]) == ("ACTIVE", "DEAD", "SPECTATOR") and history == []


def test_combat_report_in_the_combat_phase_means_the_recorder_was_eliminated():
    report = row(0, ["report"], combat_report_visible=True)
    states, history = apply((report, frame(report, "ACTIVE", "UNKNOWN", "SELF")))
    assert values(states[0]) == ("ACTIVE", "DEAD", "SELF")
    assert history[0]["reason"] == "combat_report_during_combat_phase"
    alive = row(1, ["report"], combat_report_visible=True)
    assert apply((alive, frame(alive, "ACTIVE", "ALIVE")))[0][0]["life"]["value"] == "DEAD"


def test_combat_report_is_not_death_outside_combat_or_with_the_recorders_hud():
    report = row(0, ["report"], combat_report_visible=True)
    for round_ in ("BUY", "ENDED", "UNKNOWN"):
        assert apply((report, frame(report, round_)))[0][0]["life"]["value"] == "UNKNOWN"
    own = row(1, ["report", "owner_hud"], combat_report_visible=True)
    assert apply((own, frame(own, "ACTIVE", "ALIVE")))[0][0]["life"]["value"] == "ALIVE"
    buy = row(2, ["report", "buy"], combat_report_visible=True)
    assert apply((buy, frame(buy, "ACTIVE")))[0][0]["life"]["value"] == "UNKNOWN"
    plain = row(3, ["active"])
    assert apply((plain, frame(plain, "ACTIVE")))[1] == []


def test_the_timeline_applies_scene_cues_only_with_evidence_continuity():
    rows = [row(0, ["active", "owner_hud"]), row(10, ["report"], combat_report_visible=True)]

    def rebuild(enabled):
        engine = DevelopmentGameTimeline(evidence_continuity=enabled)
        for r in rows:
            engine.add(r)
        return engine.rebuild()

    on = rebuild(True)
    assert on["frames"][1]["round"]["value"] == "ACTIVE"
    assert on["frames"][1]["life"]["value"] == "DEAD"
    assert on["scene_cue_projection_history"]
    assert on["configuration"]["scene_cues_rule_sha256"]
    assert "scene_cue_projection_history" not in rebuild(False)


def words(*texts):
    return {"hud_visibility": {"accepted_words": [{"text": t} for t in texts]}}


def test_other_purchase_banners_set_the_purchase_phase():
    for raw in (words("MATCH", "POINT"), words("OVERTIME"), words("交代", "前", "最終"),
                {"round_component_measurement": {"result": {"raw_text": "MATCH POl"}}},
                {"screen_cues": {"accepted_words": [{"text": "OVERTI"}]}}):
        banner = row(0, raw=raw)
        states, history = apply((banner, frame(banner, "ENDED", "DEAD", "SPECTATOR")))
        assert values(states[0]) == ("BUY", "ALIVE", "SELF")
        assert history[0]["reason"] == "current_other_purchase_banner"


def test_other_banner_words_need_the_banner_and_no_spectator_view():
    for raw in (words("POINT"), words("WON"), words("Live", "Match"),
                {"round_component_measurement": {"result": {"raw_text": "CLUTCH"}}}):
        plain = row(0, raw=raw)
        assert apply((plain, frame(plain, "ENDED")))[1] == []
    watched = row(1, ["spectator"], raw=words("MATCH", "POINT"))
    assert apply((watched, frame(watched, "ACTIVE", "DEAD", "SPECTATOR")))[1] == []


def test_carried_death_without_any_current_hud_is_withdrawn():
    end_screen = row(0)
    states, history = apply((end_screen, frame(end_screen, "UNKNOWN", "DEAD", "SPECTATOR")))
    assert values(states[0]) == ("UNKNOWN", "UNKNOWN", "UNKNOWN")
    assert {h["reason"] for h in history} == {"carried_death_without_current_hud"}
    assert states[0]["life"]["rule_estimate"]["value"] == "DEAD"


def test_carried_death_stays_with_a_round_phase_or_a_current_hud():
    in_round = row(0)
    hud = row(1, hp_hud_structure=True)
    report = row(2, signals=["report"])
    states, history = apply((in_round, frame(in_round, "ACTIVE", "DEAD", "SPECTATOR")),
                            (hud, frame(hud, "UNKNOWN", "DEAD", "SPECTATOR")),
                            (report, frame(report, "UNKNOWN", "DOWNED", "SELF")))
    assert [values(s) for s in states] == [("ACTIVE", "DEAD", "SPECTATOR"),
                                           ("UNKNOWN", "DEAD", "SPECTATOR"),
                                           ("UNKNOWN", "DOWNED", "SELF")]
    assert history == []
