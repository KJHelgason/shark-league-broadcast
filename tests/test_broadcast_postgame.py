"""Comprehensive Extension Wave unit & E2E tests covering:
- ShowFlowController (full series lifecycle, adjustable timers, 4 breakdown slides, Hard-Fearless carryover)
- CommsExcitementDetector, DiscordCommsRecorder, MontageBuilder (WAV synthesis, non-fight funny detection,
  64-bar waveforms, guaranteed funny_comms inclusion, path-traversal protection)
- DraftWaterfall source switching (auto / drafter_lol / in_game_lcu / manual), next-game reset,
  and build_vdo_ninja_urls (0 / 1 / 2 cams)
- Live BroadcastServerApp Extension Wave HTTP + Command + 206 Byte-Range WAV E2E
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import List

import httpx
import numpy as np
import pytest

from broadcast.comms.excitement import (
    CommsExcitementDetector,
    compute_waveform_peaks,
    read_wav_mono_float,
    write_wav_mono_16bit,
)
from broadcast.comms.montage import MontageBuilder
from broadcast.comms.recorder import DiscordCommsRecorder, synthesize_sim_comms_wav
from broadcast.config.match_config import build_vdo_ninja_urls, load_match_config, save_match_config
from broadcast.director.show_flow import BREAKDOWN_SLIDES, ShowFlowController
from broadcast.ingest.draft_connectors import DraftWaterfall
from broadcast.models.adapters import BroadcastModels
from broadcast.obs.mock_obs import MockOBSClient
from broadcast.schema import (
    BroadcastState,
    FightPlayerRow,
    FightSummary,
    GameEvent,
    MatchConfig,
    OBSConfig,
    PlayerFrame,
    PostGameTimingConfig,
    TeamFrame,
    TelemetryFrame,
)
from broadcast.server.app import BroadcastServerApp

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
SIM_MATCH_PATH = WORKTREE_ROOT / "broadcast" / "sim" / "whisky_danish_match.jsonl"


def _build_sample_broadcast_state(config: MatchConfig) -> BroadcastState:
    roles = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")
    b_champs = ("Jax", "Vi", "Orianna", "Jinx", "Rell")
    r_champs = ("KSante", "Viego", "Azir", "Kai'Sa", "Nautilus")
    players: List[PlayerFrame] = []
    for i in range(10):
        side = "blue" if i < 5 else "red"
        idx = i if i < 5 else i - 5
        roster = config.blue_team.roster if side == "blue" else config.red_team.roster
        champ = b_champs[idx] if side == "blue" else r_champs[idx]
        ckey = champ.replace("'", "").replace(" ", "")
        players.append(
            PlayerFrame(
                slot=i,
                team=side,  # type: ignore[arg-type]
                role=roles[idx],  # type: ignore[arg-type]
                riot_id=f"{roster[idx]}#DK",
                display_name=roster[idx],
                champion=champ,
                champion_key=ckey,
                level=15 if side == "blue" else 13,
                kills=5 if i == 2 else (3 if side == "blue" else 1),
                deaths=0 if i == 2 else (2 if side == "blue" else 4),
                assists=8 if side == "blue" else 3,
                cs=245 if idx in (0, 2, 3) else (165 if idx == 1 else 36),
                ward_score=48.0 if idx == 4 else 22.0,
                items=[3078, 3071] if idx in (0, 1) else [6655, 3089],
                role_quest_done=(side == "blue"),
                gold_est=13800 if side == "blue" else 10400,
                max_hp_est=2200.0,
            )
        )

    frame = TelemetryFrame(
        t_game_s=1740.0,
        game_phase="LATE",
        blue=TeamFrame(
            side="blue",
            tag=config.blue_team.tag,
            name=config.blue_team.name,
            series_score=config.blue_team.series_score,
            gold=64500,
            kills=19,
            towers=9,
            inhibs=2,
            drakes=["Infernal", "Ocean", "Mountain", "Infernal"],
            barons=1,
        ),
        red=TeamFrame(
            side="red",
            tag=config.red_team.tag,
            name=config.red_team.name,
            series_score=config.red_team.series_score,
            gold=52200,
            kills=7,
            towers=3,
            inhibs=0,
            drakes=["Ocean"],
            barons=0,
        ),
        players=players,
        win_prob_blue=0.96,
        win_prob_driver="Blue Elder + Baron Push",
    )
    return BroadcastState(
        config=config,
        frame=frame,
        gold_history=[
            {"t": 300.0, "diff": 400, "event": None},
            {"t": 900.0, "diff": 2600, "event": "DRAKE"},
            {"t": 1500.0, "diff": 8200, "event": "BARON"},
            {"t": 1740.0, "diff": 12300, "event": "ACE"},
        ],
        wp_history=[
            {"t": 300.0, "wp_blue": 0.56},
            {"t": 900.0, "wp_blue": 0.72},
            {"t": 1500.0, "wp_blue": 0.91},
            {"t": 1740.0, "wp_blue": 0.96},
        ],
    )


# ---------------------------------------------------------------------------
# 1. ShowFlowController Full Series Lifecycle + Timers + 4 Slides + Fearless
# ---------------------------------------------------------------------------


def test_show_flow_full_series_lifecycle_timers_slides_and_fearless():
    cfg = load_match_config()
    cfg.features.discord_comms = True
    cfg.features.funny_moments = True
    cfg.game_number = 2
    cfg.blue_team.series_score = 1
    cfg.red_team.series_score = 0
    cfg.hard_fearless = True
    cfg.fearless_burned = ["Gnar", "Azir", "Rumble"]
    cfg.postgame_timing = PostGameTimingConfig(
        debrief_duration_s=60,
        breakdown_duration_s=40,
        breakdown_slide_duration_s=10,
        montage_clip_duration_s=8.0,
        auto_advance=True,
    )

    stingers: List[str] = []
    sf = ShowFlowController(config=cfg, initial_phase="pregame", on_stinger=stingers.append)
    assert sf.state.phase == "pregame"

    # pregame -> draft -> live
    sf.set_phase("draft")
    assert sf.state.phase == "draft"
    sf.set_phase("live")
    assert sf.state.phase == "live"
    assert sf.state.comms_recording_active is True

    # Accumulate fights + FunnyComms + manual F8 funny mark
    fight1 = FightSummary(
        fight_id="fight_drake",
        t_start_s=950.0,
        t_end_s=966.0,
        duration_s=16.0,
        kills_blue=4,
        kills_red=1,
        gold_swing_blue=3200,
        wp_delta_blue=0.14,
        highlight_score=0.91,
        objective_tag="INFERNAL DRAKE SECURED",
        players=[
            FightPlayerRow(
                slot=2, team="blue", role="MIDDLE", display_name="Sigginn",
                champion="Orianna", champion_key="Orianna", kills=2, assists=2, damage_value=5200, mvp=True,
            )
        ],
    )
    sf.record_fight_summary(fight1)
    sf.attach_video_clip("fight_drake", "C:/Clips/fight_drake.mkv")
    sf.record_game_event(
        GameEvent(
            t_game_s=165.0,
            event_id=77,
            event_name="FunnyComms",
            payload={"title": "Blast Cone Betrayal", "speakers": ["Icelandic", "Sigginn"], "peak_db": 13.5},
        )
    )
    sf.mark_funny_moment(1280.0, "Flash for the Cannon")

    candidates = sf.get_candidate_highlights(5)
    assert any(h.kind == "funny_comms" for h in candidates)
    assert any(h.moment_id == "fight_drake" and h.video_clip_path == "C:/Clips/fight_drake.mkv" for h in candidates)

    # GameEnd -> postgame_debrief with adjustable timers (+30 / -30 / pause / resume / skip)
    models = BroadcastModels(worktree_root=WORKTREE_ROOT)
    bstate = _build_sample_broadcast_state(cfg)
    summary = sf.on_game_end(bstate, models=models, winner_side="blue")
    assert sf.state.phase == "postgame_debrief"
    assert sf.state.phase_remaining_s == 60.0
    assert summary.winner_side == "blue"
    assert summary.mvp is not None and summary.mvp.is_mvp is True
    assert len(summary.players) == 10

    # +30s / -30s / pause / resume
    sf.adjust_timer(delta_s=30)
    assert sf.state.phase_remaining_s == 90.0
    sf.adjust_timer(delta_s=-30)
    assert sf.state.phase_remaining_s == 60.0
    sf.adjust_timer(pause=True)
    sf.tick(10.0)
    assert sf.state.phase_remaining_s == 60.0  # paused -> unchanged
    sf.adjust_timer(resume=True)
    sf.tick(5.0)
    assert sf.state.phase_remaining_s == 55.0

    # Skip debrief -> postgame_montage
    nxt = sf.adjust_timer(skip=True)
    assert nxt == "postgame_montage"
    assert sf.state.phase == "postgame_montage"
    assert sf.state.montage_status == "playing"

    # Tick through all montage clips -> auto-advances to postgame_breakdown
    transitions: List[str] = []
    for _ in range(120):
        tr = sf.tick(0.5)
        if tr:
            transitions.append(tr)
            if tr == "postgame_breakdown":
                break
    assert "postgame_breakdown" in transitions
    assert sf.state.phase == "postgame_breakdown"

    # Auto-cycle through all 4 breakdown slides -> auto-advances to awaiting_next_draft
    slides_seen = {sf.state.breakdown_slide_kind}
    for _ in range(120):
        tr = sf.tick(0.5)
        slides_seen.add(sf.state.breakdown_slide_kind)
        if tr == "awaiting_next_draft":
            break
    assert slides_seen == set(BREAKDOWN_SLIDES)
    assert sf.state.phase == "awaiting_next_draft"

    # start_next_draft -> Game 3 + score updated + Hard-Fearless burned pool carryover (deduplicated)
    res = sf.start_next_draft()
    assert sf.state.phase == "draft"
    assert res["game_number"] == 3
    assert res["blue_wins"] == 2
    burned_lower = {c.lower() for c in res["fearless_burned"]}
    assert {"gnar", "azir", "rumble", "jax", "vi", "orianna", "jinx", "rell", "ksante", "viego", "kai'sa", "nautilus"}.issubset(
        burned_lower
    )

    # OBS multi-scene mapping check
    obs = MockOBSClient(OBSConfig())
    assert obs.scene_for_phase("pregame") == "Scene_PreGame"
    assert obs.scene_for_phase("postgame_montage") == "Scene_Montage"
    asyncio.run(obs.switch_to_phase("postgame_debrief"))
    assert obs.current_scene == "Scene_PostGame"


# ---------------------------------------------------------------------------
# 2. CommsExcitementDetector, DiscordCommsRecorder & MontageBuilder
# ---------------------------------------------------------------------------


def test_comms_excitement_detector_non_fight_funny_and_waveforms(tmp_path: Path):
    sr = 24000
    dur_s = 32.0
    t = np.arange(int(sr * dur_s), dtype=np.float64) / sr
    rng = np.random.default_rng(7)

    # Quiet steady chatter baseline (-38 dBFS) across 3 speakers
    spk1 = rng.normal(0.0, 0.010, size=t.size)
    spk2 = rng.normal(0.0, 0.008, size=t.size)
    spk3 = rng.normal(0.0, 0.008, size=t.size)

    # Inject a loud non-fight funny burst (multi-speaker 5.5 Hz laughter) at t=10..13s
    m_funny = (t >= 10.0) & (t <= 13.0)
    lt = t[m_funny] - 10.0
    burst = (0.5 + 0.5 * np.sin(2.0 * np.pi * 5.5 * lt)) ** 1.5 * np.sin(2.0 * np.pi * 220.0 * lt)
    spk1[m_funny] += 0.35 * burst
    spk2[m_funny] += 0.32 * burst
    spk3[m_funny] += 0.28 * burst

    # Inject a loud combat shout at t=24..27s (combat_intensity = 0.85 -> NOT funny_candidate)
    m_fight = (t >= 24.0) & (t <= 27.0)
    ft = t[m_fight] - 24.0
    shout = 0.42 * np.sin(2.0 * np.pi * 310.0 * ft)
    spk1[m_fight] += shout
    spk2[m_fight] += shout

    folder = tmp_path / "wavs"
    write_wav_mono_16bit(folder / "Icelandic.wav", spk1.astype(np.float32), sr)
    write_wav_mono_16bit(folder / "Sigginn.wav", spk2.astype(np.float32), sr)
    write_wav_mono_16bit(folder / "Meoki.wav", spk3.astype(np.float32), sr)

    det = CommsExcitementDetector(funny_threshold_db=9.0, min_gap_s=8.0)
    peaks = det.analyze_wav_folder(
        folder,
        audio_start_game_s=100.0,
        combat_intensity_fn=lambda tg: 0.85 if 122.0 <= tg <= 129.0 else 0.05,
    )
    funny_peaks = [pk for pk in peaks if pk.is_funny_candidate]
    fight_peaks = [pk for pk in peaks if not pk.is_funny_candidate]
    assert len(funny_peaks) >= 1
    assert 108.0 <= funny_peaks[0].t_peak_s <= 115.0
    assert funny_peaks[0].overlap_speakers >= 2
    assert len(fight_peaks) >= 1

    # Synthetic WAV & 64-bar waveform verification
    sim_wav, wf_peaks = synthesize_sim_comms_wav(tmp_path / "sim_funny.wav", duration_s=8.0, style="funny_comms")
    assert sim_wav.is_file()
    assert sim_wav.read_bytes()[:4] == b"RIFF"
    assert len(wf_peaks) == 64
    assert all(0.0 <= v <= 1.0 for v in wf_peaks)
    samples, out_sr = read_wav_mono_float(sim_wav)
    assert out_sr == 24000 and len(samples) > 100000
    assert len(compute_waveform_peaks(samples, n_bars=64)) == 64


def test_discord_recorder_and_montage_builder_guaranteed_funny_and_traversal(tmp_path: Path):
    rec = DiscordCommsRecorder(mode="sim", recordings_dir=tmp_path / "comms", worktree_root=tmp_path)
    sync = rec.start_match_recording("test_match_g2")
    assert sync["stream_track_isolated"] is True
    assert (rec.match_dir() / "comms_sync.json").is_file()

    lvl = rec.update_live_meter(600.0, combat_intensity=0.8)
    assert -60.0 < lvl < 0.0
    rec.mark_funny_moment(180.0, "Cannon Flash Fail")
    assert rec.funny_peaks_count() == 1

    # Supply 5 high-scoring combat fights + 1 funny mark -> montage MUST still include funny_comms!
    fights = [
        FightSummary(
            fight_id=f"f{i}",
            t_start_s=400.0 + i * 200.0,
            t_end_s=414.0 + i * 200.0,
            duration_s=14.0,
            kills_blue=4,
            kills_red=1,
            gold_swing_blue=2500,
            highlight_score=0.95,
        )
        for i in range(5)
    ]

    builder = MontageBuilder(rec, runtime_root=tmp_path / "montage", max_clips=4)
    res = builder.build(match_id="test_match_g2", game_number=2, fights=fights)
    assert len(res.highlights) == 4
    assert any(h.kind == "funny_comms" for h in res.highlights)
    assert res.manifest_path.is_file()

    for h in res.highlights:
        assert h.comms_audio_url == f"/api/comms/clip/{h.moment_id}.wav"
        assert len(h.waveform_peaks) == 64
        resolved = builder.resolve_clip_wav(h.moment_id, match_id="test_match_g2")
        assert resolved is not None and resolved.is_file()

    # Path traversal protection
    assert builder.resolve_clip_wav("../../secret") is None
    assert builder.resolve_montage_video("../../evil.mp4") is None
    assert builder.resolve_montage_video("not_a_video.txt") is None


# ---------------------------------------------------------------------------
# 3. DraftWaterfall Source Switching, Next-Game Reset & VDO.Ninja URLs
# ---------------------------------------------------------------------------


def test_draft_waterfall_source_switching_reset_and_vdo_ninja_urls():
    cfg = load_match_config()
    models = BroadcastModels(worktree_root=WORKTREE_ROOT)
    wf = DraftWaterfall(config=cfg, models=models)

    for mode, url in (
        ("drafter_lol", "https://drafter.lol/draft/whisky-g3"),
        ("in_game_lcu", ""),
        ("manual", ""),
        ("auto", "https://drafter.lol/draft/whisky-auto"),
    ):
        info = wf.set_source_mode(mode, drafter_lol_url=url)  # type: ignore[arg-type]
        assert info["mode"] == mode
        assert info["drafter_lol_url"] == url

    # Manual next-draft detection triggers once caster enters a ban/pick
    wf.set_source_mode("manual")
    assert wf.poll_next_draft_started() is False
    wf.apply_companion_action({"op": "lock", "champion": "Rumble"})
    assert wf.poll_next_draft_started() is True

    # reset_for_next_game clears picks/bans and merges Fearless burned champions
    st_next = wf.reset_for_next_game(game_number=3, burned_champions=["Kai'Sa", "Wukong", "Orianna"])
    assert cfg.game_number == 3
    assert st_next.bans_blue == []
    assert {"Kaisa", "MonkeyKing", "Orianna"}.issubset(set(st_next.fearless_burned))

    # VDO.Ninja URLs for 0, 1, 2 cameras
    for cam_n in (0, 1, 2):
        vdo = build_vdo_ninja_urls("whisky-dk-cast", cfg.caster_setup.casters, camera_count=cam_n)
        assert vdo["room"] == "whisky-dk-cast"
        assert vdo["camera_count"] == cam_n
        assert "vdo.ninja/?director=whisky-dk-cast" in vdo["director_url"]
        assert len(vdo["casters"]) == 2
        for c in vdo["casters"]:
            assert "push=" in c["invite_push_url"]
            assert "view=" in c["obs_view_url"] and "cleanoutput" in c["obs_view_url"]
        expected_boxes = 2 if cam_n == 2 else 1
        assert len(vdo["cutout_boxes_1080p"]["pregame"]) == expected_boxes
        assert len(vdo["cutout_boxes_1080p"]["postgame_debrief"]) == expected_boxes


# ---------------------------------------------------------------------------
# 4. Live BroadcastServerApp Extension Wave E2E (Routes, Commands, 206 WAV)
# ---------------------------------------------------------------------------


def test_broadcast_server_extension_wave_e2e(tmp_path: Path):
    async def _run():
        tmp_cfg = tmp_path / "ext_match_config.json"
        ext_cfg = load_match_config()
        ext_cfg.features.discord_comms = True
        ext_cfg.features.funny_moments = True
        save_match_config(ext_cfg, tmp_cfg)

        app = BroadcastServerApp(
            mode="sim",
            host="127.0.0.1",
            port=0,
            config_path=tmp_cfg,
            sim_file=SIM_MATCH_PATH,
            speed=2.0,
            enable_cv=False,
            tick_hz=10.0,
        )
        # Redirect runtime montage & comms writes into tmp_path so repo stays clean
        if app.comms_recorder is not None:
            app.comms_recorder.configure(recordings_dir=tmp_path / "comms")
        if app.montage_builder is not None:
            app.montage_builder.runtime_root = tmp_path / "montage"

        await app.start()
        base = f"http://127.0.0.1:{app.bound_port}"

        try:
            async with httpx.AsyncClient(base_url=base, timeout=10.0) as client:
                # 1. New HTML routes & /api/vdo-links
                for route in ("/pregame", "/postgame"):
                    r = await client.get(route)
                    assert r.status_code == 200
                    assert "text/html" in r.headers["content-type"]

                r_vdo = await client.get("/api/vdo-links")
                assert r_vdo.status_code == 200
                vdo_json = r_vdo.json()
                assert vdo_json["room"] and len(vdo_json["casters"]) >= 1

                # 2. Seek into live gameplay so frame has 10 players, then F8 funny mark + trigger_game_end
                r_seek = await client.post(
                    "/api/command",
                    json={"action": "sim_control", "payload": {"op": "seek_chapter", "chapter": "baron_powerplay"}},
                )
                assert r_seek.status_code == 200 and r_seek.json()["ok"] is True

                r_f8 = await client.post(
                    "/api/command",
                    json={"action": "mark_funny_moment", "payload": {"label": "Baron Blast Cone Laugh"}},
                )
                assert r_f8.status_code == 200 and r_f8.json()["ok"] is True

                r_end = await client.post(
                    "/api/command",
                    json={"action": "trigger_game_end", "payload": {"winner_side": "blue"}},
                )
                assert r_end.status_code == 200 and r_end.json()["ok"] is True

                # Wait for async MontageBuilder to compile WAV clips
                clip_url = None
                for _ in range(40):
                    st = (await client.get("/api/state")).json()
                    pg = st.get("postgame") or {}
                    hls = pg.get("highlights") or []
                    if hls and hls[0].get("comms_audio_url"):
                        clip_url = hls[0]["comms_audio_url"]
                        break
                    await asyncio.sleep(0.15)
                assert clip_url is not None and clip_url.startswith("/api/comms/clip/")

                # 3. Verify real WAV serving: 200 OK + 206 Partial Content + traversal rejection
                r_wav = await client.get(clip_url)
                assert r_wav.status_code == 200
                assert "audio/wav" in r_wav.headers["content-type"]
                assert r_wav.headers.get("accept-ranges") == "bytes"
                assert r_wav.content[:4] == b"RIFF"

                r_partial = await client.get(clip_url, headers={"Range": "bytes=0-1023"})
                assert r_partial.status_code == 206
                assert len(r_partial.content) == 1024
                assert r_partial.headers.get("content-range", "").startswith("bytes 0-1023/")

                r_trav = await client.get("/api/comms/clip/%2e%2e/%2e%2e/schema.py")
                assert r_trav.status_code in (403, 404)

                # 4. adjust_timer, set_caster_cams, set_draft_source, set_breakdown_slide, start_next_draft
                r_adj = await client.post(
                    "/api/command",
                    json={"action": "adjust_timer", "payload": {"delta_s": 30}},
                )
                assert r_adj.status_code == 200 and r_adj.json()["ok"] is True

                r_cams = await client.post(
                    "/api/command",
                    json={"action": "set_caster_cams", "payload": {"camera_count": 2, "show_cams_in_draft": True}},
                )
                assert r_cams.status_code == 200 and r_cams.json()["ok"] is True

                r_ds = await client.post(
                    "/api/command",
                    json={
                        "action": "set_draft_source",
                        "payload": {"mode": "drafter_lol", "drafter_lol_url": "https://drafter.lol/draft/test-g3"},
                    },
                )
                assert r_ds.status_code == 200 and r_ds.json()["ok"] is True

                r_phase = await client.post(
                    "/api/command",
                    json={"action": "set_show_phase", "payload": {"phase": "postgame_breakdown"}},
                )
                assert r_phase.status_code == 200 and r_phase.json()["ok"] is True

                r_slide = await client.post(
                    "/api/command",
                    json={"action": "set_breakdown_slide", "payload": {"slide": "series_fearless"}},
                )
                assert r_slide.status_code == 200 and r_slide.json()["ok"] is True
                st_bd = (await client.get("/api/state")).json()
                assert st_bd["show_flow"]["breakdown_slide_kind"] == "series_fearless"

                r_next = await client.post("/api/command", json={"action": "start_next_draft", "payload": {}})
                assert r_next.status_code == 200 and r_next.json()["ok"] is True
                st_next = (await client.get("/api/state")).json()
                assert st_next["show_flow"]["phase"] == "draft"
                assert st_next["config"]["game_number"] == ext_cfg.game_number + 1
                assert len(st_next["config"]["fearless_burned"]) >= 10
        finally:
            await app.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. Toggle Wave Tests (All 21 FeatureToggles, No-Comms Mode, Live Commands)
# ---------------------------------------------------------------------------


def test_feature_toggles_23_defaults_in_schema_and_config():
    from broadcast.schema import FeatureToggles

    expected_off = {"discord_comms", "funny_moments", "objective_setup_card"}
    ft = FeatureToggles()
    dumped = ft.model_dump()
    assert len(dumped) == 30
    assert dumped["loading_screen"] is True
    for k, val in dumped.items():
        expected = k not in expected_off
        assert val is expected, f"Unexpected default for {k}: {val} (expected {expected})"

    cfg = load_match_config()
    cfg_feats = cfg.features.model_dump()
    assert len(cfg_feats) == 30
    assert cfg_feats["loading_screen"] is True
    for k, val in cfg_feats.items():
        expected = k not in expected_off
        assert val is expected, f"Unexpected config default for {k}: {val} (expected {expected})"


def test_no_comms_and_no_funny_toggles_recorder_and_montage(tmp_path: Path):
    rec = DiscordCommsRecorder(mode="sim", recordings_dir=tmp_path / "comms", worktree_root=tmp_path)
    rec.set_enabled(False, funny_enabled=False)

    res_start = rec.start_match_recording("no_comms_g2")
    assert res_start.get("active") is False
    assert res_start.get("disabled") is True
    assert rec.active is False
    assert rec.update_live_meter(500.0, combat_intensity=0.9) == -60.0
    assert rec.current_level_db() == -60.0
    assert rec.mark_funny_moment(180.0, "Ignored Laugh") is None
    assert rec.funny_peaks_count() == 0
    assert rec.scan_for_excitement_peaks() == []

    fights = [
        FightSummary(
            fight_id="f_dragon",
            t_start_s=920.0,
            t_end_s=936.0,
            duration_s=16.0,
            kills_blue=4,
            kills_red=1,
            gold_swing_blue=3100,
            highlight_score=0.92,
            objective_tag="INFERNAL DRAKE SECURED",
        ),
        FightSummary(
            fight_id="f_baron",
            t_start_s=1420.0,
            t_end_s=1435.0,
            duration_s=15.0,
            kills_blue=3,
            kills_red=0,
            gold_swing_blue=2900,
            highlight_score=0.89,
            objective_tag="BARON NASHOR SECURED",
        ),
    ]
    from broadcast.schema import HighlightMoment

    funny_extra = [
        HighlightMoment(
            moment_id="funny_1",
            t_start_s=160.0,
            t_end_s=172.0,
            kind="funny_comms",
            title="BLAST CONE BETRAYAL",
            score=0.95,
            duration_s=10.0,
        )
    ]

    builder = MontageBuilder(rec, runtime_root=tmp_path / "montage", max_clips=4)
    out = builder.build(
        match_id="no_comms_g2",
        game_number=2,
        fights=fights,
        extra_highlights=funny_extra,
        include_comms=False,
        include_funny=False,
    )
    assert len(out.highlights) == 2
    assert all(h.kind != "funny_comms" for h in out.highlights)
    assert all(h.comms_audio_url is None for h in out.highlights)
    assert all(h.waveform_peaks == [] for h in out.highlights)
    assert all(h.comms_speakers == [] for h in out.highlights)
    assert all(h.comms_transcript == "" for h in out.highlights)
    wavs_created = list((tmp_path / "montage").rglob("*.wav"))
    assert wavs_created == []


def test_scheduler_and_replay_respect_in_game_toggles():
    from broadcast.director.scheduler import BroadcastScheduler, SchedulerContext
    from broadcast.director.teamfight import FightEvent
    from broadcast.obs.replay_controller import InstantReplayController
    from broadcast.schema import FeatureToggles, ObjectiveState, PowerPlayState

    off = FeatureToggles(
        teamfight_overlay=False,
        post_fight_damage=False,
        gold_graph=False,
        lull_leaderboards=False,
        power_play_bar=False,
        win_prob_card=False,
        objective_setup_card=False,
        player_matchup_card=False,
        item_quest_toasts=False,
        major_event_toasts=False,
        stinger_transitions=False,
        instant_replays=False,
    )
    sched = BroadcastScheduler(features=off)
    cfg = load_match_config()
    bstate = _build_sample_broadcast_state(cfg)
    frame = bstate.frame
    frame.objectives = ObjectiveState(next_drake_eta_s=35.0, top_pit_eta_s=120.0, contested_precursor=True)

    # Queue post-fight & events
    sched.queue_post_fight(
        FightSummary(
            fight_id="f_tf",
            t_start_s=1700.0,
            t_end_s=1715.0,
            duration_s=15.0,
            kills_blue=4,
            kills_red=0,
            gold_swing_blue=3500,
        )
    )
    evs = [
        GameEvent(t_game_s=1740.0, event_id=1, event_name="FirstBlood", payload={"KillerName": "Sigginn#DK"}),
        GameEvent(t_game_s=1740.0, event_id=2, event_name="ItemCompleted", payload={"item_id": 3078, "item_name": "Trinity Force", "price": 3333}),
        GameEvent(t_game_s=1740.0, event_id=3, event_name="RoleQuestCompleted", payload={"role": "TOP", "player_name": "Baunadós"}),
    ]
    pp = PowerPlayState(active=True, type="BARON", team="blue", remaining_s=150.0, total_s=180.0)

    # Teamfight active tick -> teamfight_overlay=False keeps scoreboard, suppresses power_play & toasts
    ctx_tf = SchedulerContext(
        combat_intensity=0.90,
        fight_state="TEAMFIGHT_ACTIVE",
        fight_duration_s=5.0,
        last_fight_end_s=1000.0,
        delta_gold_120s=3200,
        gold_lead_flipped=False,
        delta_wp_90s=0.18,
        featured_player="Sigginn",
        featured_team="Whisky",
    )
    slots_tf, _, _, _, _ = sched.update(frame, evs, ctx_tf, power_play=pp)
    assert slots_tf.bottom_dock.kind == "scoreboard"
    assert slots_tf.power_play is None
    assert slots_tf.micro_toast is None
    assert slots_tf.top_right_card is None

    # Lull tick -> gold_graph, post_fight, win_prob, objective_setup all stay suppressed
    ctx_lull = SchedulerContext(
        combat_intensity=0.02,
        fight_state="IDLE",
        fight_duration_s=0.0,
        last_fight_end_s=1000.0,
        delta_gold_120s=3200,
        gold_lead_flipped=True,
        delta_wp_90s=0.22,
        featured_player="Sigginn",
        featured_team="Whisky",
    )
    slots_lull, _, _, _, _ = sched.update(frame, evs, ctx_lull, power_play=pp)
    assert slots_lull.bottom_dock.kind == "scoreboard"
    assert slots_lull.top_right_card is None
    assert slots_lull.power_play is None
    assert slots_lull.micro_toast is None

    # stinger_transitions=False keeps stinger_seq unchanged
    seq_before = sched.slots.stinger_seq
    assert sched.trigger_stinger("TEST") == seq_before

    # InstantReplayController respects enabled=False
    obs = MockOBSClient(OBSConfig())
    rc = InstantReplayController(obs=obs, config=obs.config, enabled=False)
    fev = FightEvent(
        kind="FIGHT_ENDED",
        fight_id="f_no_rep",
        t_start_s=1000.0,
        t_end_s=1014.0,
        peak_intensity=0.92,
        highlight_score=0.90,
        kills_blue=4,
        kills_red=1,
    )
    rc.on_fight_event(fev)
    assert rc.state.status == "idle"

    # Toggling off mid-buffer cancels pending clip
    rc.set_enabled(True)
    rc.on_fight_event(fev)
    assert rc.state.status == "buffering"
    rc.set_enabled(False)
    assert rc.state.status == "idle"


def test_show_flow_skips_disabled_postgame_phases_and_fearless():
    from broadcast.schema import FeatureToggles

    cfg = load_match_config()
    cfg.features.discord_comms = True
    cfg.features.funny_moments = True
    cfg.game_number = 2
    cfg.fearless_burned = ["Gnar", "Rumble"]
    cfg.features = FeatureToggles(
        postgame_debrief=False,
        postgame_montage=False,
        postgame_breakdown=True,
        funny_moments=False,
        fearless_draft=False,
        auto_next_draft=False,
    )
    sf = ShowFlowController(config=cfg, initial_phase="live")
    assert sf.should_auto_next_draft() is False

    # funny_moments=False ignores FunnyComms and mark_funny_moment
    assert sf.mark_funny_moment(150.0, "Ignored") is None
    assert sf.record_game_event(
        GameEvent(t_game_s=165.0, event_id=9, event_name="FunnyComms", payload={"title": "Laugh"})
    ) is None

    # on_game_end skips debrief & montage -> lands directly in postgame_breakdown
    bstate = _build_sample_broadcast_state(cfg)
    summary = sf.on_game_end(bstate, winner_side="blue")
    assert sf.state.phase == "postgame_breakdown"
    # fearless_draft=False -> next_fearless_burned is empty (no champions locked out)
    assert summary.series_update["next_fearless_burned"] == []
    assert summary.series_update["hard_fearless"] is False

    # Skip breakdown -> awaiting_next_draft
    nxt = sf.skip_current_phase()
    assert nxt == "awaiting_next_draft"

    # start_next_draft also respects fearless_draft=False
    res = sf.start_next_draft()
    assert res["fearless_burned"] == ["Gnar", "Rumble"]

    # All 3 postgame phases False -> jumps directly to awaiting_next_draft on GameEnd
    sf.apply_features(
        FeatureToggles(postgame_debrief=False, postgame_montage=False, postgame_breakdown=False)
    )
    sf.on_game_end(bstate, winner_side="blue")
    assert sf.state.phase == "awaiting_next_draft"


def test_broadcast_server_set_features_and_reset_features_e2e(tmp_path: Path):
    async def _run():
        tmp_cfg = tmp_path / "toggle_match_config.json"
        save_match_config(load_match_config(), tmp_cfg)

        app = BroadcastServerApp(
            mode="sim",
            host="127.0.0.1",
            port=0,
            config_path=tmp_cfg,
            sim_file=SIM_MATCH_PATH,
            speed=2.0,
            enable_cv=False,
            tick_hz=10.0,
        )
        if app.comms_recorder is not None:
            app.comms_recorder.configure(recordings_dir=tmp_path / "comms")
        if app.montage_builder is not None:
            app.montage_builder.runtime_root = tmp_path / "montage"

        await app.start()
        base = f"http://127.0.0.1:{app.bound_port}"

        try:
            async with httpx.AsyncClient(base_url=base, timeout=10.0) as client:
                # 1. Partial set_features (No Comms Mode) + persist
                r_set = await client.post(
                    "/api/command",
                    json={
                        "action": "set_features",
                        "payload": {"features": {"discord_comms": False, "funny_moments": False}, "persist": True},
                    },
                )
                assert r_set.status_code == 200
                body_set = r_set.json()
                assert body_set["ok"] is True
                assert body_set["features"]["discord_comms"] is False
                assert body_set["features"]["funny_moments"] is False
                assert body_set["features"]["teamfight_overlay"] is True
                assert body_set.get("persisted") is True

                reloaded = load_match_config(tmp_cfg)
                assert reloaded.features.discord_comms is False
                assert reloaded.features.funny_moments is False
                assert reloaded.features.teamfight_overlay is True

                # 2. mark_funny_moment is gracefully ignored
                r_f8 = await client.post(
                    "/api/command",
                    json={"action": "mark_funny_moment", "payload": {"label": "Should Ignore"}},
                )
                assert r_f8.status_code == 200
                assert r_f8.json().get("ignored") is True

                # 3. trigger_game_end compiles gameplay highlights with ZERO .wav files
                await client.post(
                    "/api/command",
                    json={"action": "sim_control", "payload": {"op": "seek_chapter", "chapter": "baron_powerplay"}},
                )
                r_end = await client.post(
                    "/api/command",
                    json={"action": "trigger_game_end", "payload": {"winner_side": "blue"}},
                )
                assert r_end.status_code == 200 and r_end.json()["ok"] is True

                # Wait for async montage build to finish
                for _ in range(30):
                    st = (await client.get("/api/state")).json()
                    if st["show_flow"]["montage_status"] in ("ready", "playing", "done"):
                        break
                    await asyncio.sleep(0.1)

                st_after = (await client.get("/api/state")).json()
                hls = (st_after.get("postgame") or {}).get("highlights") or []
                assert len(hls) >= 1
                assert all(h.get("kind") != "funny_comms" for h in hls)
                assert all(h.get("comms_audio_url") is None for h in hls)
                assert all(h.get("waveform_peaks") == [] for h in hls)
                assert list((tmp_path / "montage").rglob("*.wav")) == []

                # 4. reset_features restores & persists defaults (20 core ON; discord_comms, funny_moments, objective_setup_card OFF)
                r_rst = await client.post(
                    "/api/command",
                    json={"action": "reset_features", "payload": {"persist": True}},
                )
                assert r_rst.status_code == 200
                rst_body = r_rst.json()
                assert rst_body["ok"] is True
                assert len(rst_body["features"]) == 30
                expected_off = {"discord_comms", "funny_moments", "objective_setup_card"}
                for k, v in rst_body["features"].items():
                    assert v is (k not in expected_off), f"Reset mismatch for {k}: {v}"
                reloaded_rst = load_match_config(tmp_cfg)
                for k, v in reloaded_rst.features.model_dump().items():
                    assert v is (k not in expected_off), f"Persisted reset mismatch for {k}: {v}"
        finally:
            await app.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. Polish & Loading Wave Tests (Loading Phase, drafter.lol Role Swap, Verdict, Stats)
# ---------------------------------------------------------------------------


def test_show_flow_loading_phase_delay_live_cut_and_skip():
    from broadcast.schema import FeatureToggles

    cfg = load_match_config()
    cfg.postgame_timing.spectator_delay_s = 180
    cfg.features = FeatureToggles(loading_screen=True)

    stingers: List[str] = []
    sf = ShowFlowController(config=cfg, initial_phase="draft", on_stinger=stingers.append)

    # Draft complete -> automatically enters loading with 180s spectator delay
    entered = sf.on_draft_complete()
    assert entered == "loading"
    assert sf.state.phase == "loading"
    assert sf.state.phase_duration_s == 180.0
    assert sf.state.phase_remaining_s == 180.0

    # Adjustable spectator delay (-30s / pause / resume / tick / set spectator_delay_s)
    sf.adjust_timer(delta_s=-30)
    assert sf.state.phase_remaining_s == 150.0
    sf.adjust_timer(pause=True)
    sf.tick(15.0)
    assert sf.state.phase_remaining_s == 150.0
    sf.adjust_timer(resume=True)
    sf.tick(10.0)
    assert sf.state.phase_remaining_s == 140.0
    sf.adjust_timer(spectator_delay_s=120)
    assert cfg.postgame_timing.spectator_delay_s == 120

    # LiveClient detected -> immediately cuts loading -> live with stinger
    cut = sf.on_live_game_detected()
    assert cut == "live"
    assert sf.state.phase == "live"

    # OBS Scene_Loading mapping
    obs = MockOBSClient(OBSConfig())
    assert obs.scene_for_phase("loading") == "Scene_Loading"
    asyncio.run(obs.switch_to_phase("loading"))
    assert obs.current_scene == "Scene_Loading"

    # loading_screen=False skips loading cleanly (draft -> live)
    sf.set_phase("draft")
    sf.apply_features(FeatureToggles(loading_screen=False))
    skipped = sf.on_draft_complete()
    assert skipped == "live"
    assert sf.state.phase == "live"


def test_drafter_lol_pick_order_role_confirmation_and_lcu_gameflow():
    from broadcast.ingest.draft_connectors import DrafterLolConnector, LCUDraftConnector

    cfg = load_match_config()
    models = BroadcastModels(worktree_root=WORKTREE_ROOT)
    conn = DrafterLolConnector()

    # 1. Active draft Socket.IO payload: picks in top-to-bottom pick order (1..5), roles_confirmed=False
    active_payload = {
        "step": "draft.pick.blue.3",
        "currentTime": 22,
        "done": False,
        "drafter": {"blue": {"pickOrder": "first"}, "red": {"pickOrder": "second"}},
        "draft": {
            "ban": {
                "blue": {"1": "Rumble", "2": "Skarner", "3": "Corki"},
                "red": {"1": "Aurora", "2": "Yone", "3": "Ashe"},
            },
            "pick": {
                "blue": {"1": "Orianna", "2": "Rell", "3": "Jax"},
                "red": {"1": "Azir", "2": "Vi"},
            },
        },
        "fearlessPickHistory": ["Gnar", "Nautilus"],
    }
    st_active = conn.parse_payload(active_payload, cfg, models)
    assert st_active.roles_confirmed is False
    assert st_active.picks_blue[0].pick_order == 1 and st_active.picks_blue[0].champion_key == "Orianna"
    assert st_active.picks_blue[1].pick_order == 2 and st_active.picks_blue[1].champion_key == "Rell"
    assert st_active.picks_blue[2].pick_order == 3 and st_active.picks_blue[2].hovering is True

    # 2. Role confirmation reveal -> reorders champions into TOP/JUNGLE/MIDDLE/BOTTOM/UTILITY
    confirmed_payload = {
        "step": "roleConfirm",
        "currentTime": 0,
        "done": False,
        "drafter": {"blue": {"pickOrder": "first"}, "red": {"pickOrder": "second"}},
        "draft": {
            "ban": {
                "blue": {"1": "Rumble", "2": "Skarner", "3": "Corki", "4": "Poppy", "5": "Braum"},
                "red": {"1": "Aurora", "2": "Yone", "3": "Ashe", "4": "Kalista", "5": "Renata"},
            },
            "pick": {
                "blue": {"1": "Orianna", "2": "Rell", "3": "Jax", "4": "Jinx", "5": "Vi"},
                "red": {"1": "Azir", "2": "Sejuani", "3": "KSante", "4": "Xayah", "5": "Rakan"},
            },
        },
        "roleConfirmation": {
            "phase": "revealed",
            "assignments": {
                "blue": {"top": "Jax", "jungle": "Vi", "mid": "Orianna", "bot": "Jinx", "support": "Rell"},
                "red": {"top": "KSante", "jungle": "Sejuani", "mid": "Azir", "bot": "Xayah", "support": "Rakan"},
            },
        },
    }
    st_conf = conn.parse_payload(confirmed_payload, cfg, models)
    assert st_conf.roles_confirmed is True
    assert st_conf.phase == "COMPLETE"
    assert [p.champion_key for p in st_conf.picks_blue] == ["Jax", "Vi", "Orianna", "Jinx", "Rell"]
    assert [p.role for p in st_conf.picks_blue] == ["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"]
    # Original pick order preserved on each swapped card
    assert [p.pick_order for p in st_conf.picks_blue] == [3, 5, 1, 4, 2]

    # 3. LCUDraftConnector.get_gameflow_phase()
    lcu = LCUDraftConnector()
    lcu._get = lambda path: {"phase": "InProgress"} if "session" in path else None  # type: ignore[method-assign]
    assert lcu.get_gameflow_phase() == "InProgress"
    lcu._get = lambda path: "ChampSelect" if "gameflow-phase" in path else None  # type: ignore[method-assign]
    assert lcu.get_gameflow_phase() == "ChampSelect"


def test_draft_verdict_and_loading_stats_zero_internal_branding():
    from broadcast.config.match_config import load_league_teams
    from broadcast.schema import DraftPick, DraftState

    cfg = load_match_config()
    models = BroadcastModels(worktree_root=WORKTREE_ROOT)

    bp = {"top": "Jax", "jungle": "Vi", "mid": "Orianna", "bot": "Jinx", "support": "Rell"}
    rp = {"top": "KSante", "jungle": "Sejuani", "mid": "Azir", "bot": "Kaisa", "support": "Nautilus"}

    verdict = models.build_draft_verdict(bp, rp, blue_tag=cfg.blue_team.tag, red_tag=cfg.red_team.tag)
    assert verdict["winner_side"] in ("blue", "red", "even")
    assert verdict["headline"]
    assert verdict["blue_identity"] and verdict["red_identity"]
    assert "blue" in verdict["damage_mix"] and "red" in verdict["damage_mix"]

    roles = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")
    b_keys = ("Jax", "Vi", "Orianna", "Jinx", "Rell")
    r_keys = ("KSante", "Sejuani", "Azir", "Kaisa", "Nautilus")
    draft_st = DraftState(
        phase="COMPLETE",
        roles_confirmed=True,
        picks_blue=[
            DraftPick(slot_idx=i, role=roles[i], player_name=cfg.blue_team.roster[i], champion=b_keys[i], champion_key=b_keys[i], locked=True)  # type: ignore[arg-type]
            for i in range(5)
        ],
        picks_red=[
            DraftPick(slot_idx=i, role=roles[i], player_name=cfg.red_team.roster[i], champion=r_keys[i], champion_key=r_keys[i], locked=True)  # type: ignore[arg-type]
            for i in range(5)
        ],
        draft_verdict=verdict,
    )
    loading = models.build_loading_stats(draft_st, cfg, load_league_teams())
    assert len(loading.blue_players) == 5
    assert len(loading.red_players) == 5
    assert len(loading.headline_notes) >= 1

    # Strict zero-branding assertion (no Demon / Coachless / XElo / WPA anywhere!)
    blob = (str(verdict) + " " + loading.model_dump_json()).lower()
    for banned in ("demon", "coachless", "xelo", "wpa"):
        assert banned not in blob, f"Banned internal term '{banned}' leaked into viewer payload: {blob}"


def test_broadcast_server_loading_wave_e2e(tmp_path: Path):
    async def _run():
        tmp_cfg = tmp_path / "loading_match_config.json"
        save_match_config(load_match_config(), tmp_cfg)

        app = BroadcastServerApp(
            mode="sim",
            host="127.0.0.1",
            port=0,
            config_path=tmp_cfg,
            sim_file=SIM_MATCH_PATH,
            speed=2.0,
            enable_cv=False,
            tick_hz=10.0,
        )
        if app.comms_recorder is not None:
            app.comms_recorder.configure(recordings_dir=tmp_path / "comms")
        if app.montage_builder is not None:
            app.montage_builder.runtime_root = tmp_path / "montage"

        await app.start()
        base = f"http://127.0.0.1:{app.bound_port}"

        try:
            async with httpx.AsyncClient(base_url=base, timeout=10.0) as client:
                # 1. GET /loading -> 200 OK text/html
                r_load = await client.get("/loading")
                assert r_load.status_code == 200
                assert "text/html" in r_load.headers["content-type"]

                # 2. set_show_phase("loading") populates state.loading with 5v5 players
                r_ph = await client.post(
                    "/api/command",
                    json={"action": "set_show_phase", "payload": {"phase": "loading"}},
                )
                assert r_ph.status_code == 200 and r_ph.json()["ok"] is True

                st = (await client.get("/api/state")).json()
                assert st["show_flow"]["phase"] == "loading"
                assert st["slots"]["scene"] == "loading"
                assert st["loading"]["active"] is True
                assert len(st["loading"]["blue_players"]) == 5
                assert len(st["loading"]["red_players"]) == 5
                loading_blob = str(st["loading"]).lower()
                for banned in ("demon", "coachless", "xelo", "wpa"):
                    assert banned not in loading_blob

                # 3. adjust_timer(spectator_delay_s=...) updates delay cleanly
                r_adj = await client.post(
                    "/api/command",
                    json={"action": "adjust_timer", "payload": {"spectator_delay_s": 150, "delta_s": -30}},
                )
                assert r_adj.status_code == 200 and r_adj.json()["ok"] is True
                st_adj = (await client.get("/api/state")).json()
                assert st_adj["config"]["postgame_timing"]["spectator_delay_s"] == 150
                assert st_adj["loading"]["delay_remaining_s"] <= 155.0

                # 4. set_features(loading_screen=False) disables loading screen cleanly
                r_off = await client.post(
                    "/api/command",
                    json={"action": "set_features", "payload": {"features": {"loading_screen": False}}},
                )
                assert r_off.status_code == 200 and r_off.json()["features"]["loading_screen"] is False
                st_off = (await client.get("/api/state")).json()
                assert st_off["show_flow"]["phase"] == "live"
        finally:
            await app.stop()

    asyncio.run(_run())


def test_montage_empty_clip_clean_skip_and_valid_clip_playback_to_breakdown(tmp_path: Path):
    """Empty montage skips cleanly straight to postgame_breakdown (Scene_PostGame); valid montage advances cleanly."""
    from broadcast.ingest.hybrid import SimFileIngestor
    from broadcast.schema import HighlightMoment

    cfg = load_match_config()
    cfg.postgame_timing.debrief_duration_s = 10
    cfg.postgame_timing.breakdown_duration_s = 30
    cfg.postgame_timing.auto_advance = True

    ing = SimFileIngestor(SIM_MATCH_PATH, config=cfg, speed=1.0, autoplay=True)
    ing.seek_chapter("baron_powerplay")
    frame, _, _ = ing.step(0.1)
    bstate = BroadcastState(config=cfg, frame=frame)

    # 1. Empty-clip clean skip: zero archived clips / no valid MP4 -> NEVER enters Scene_Montage!
    sf_empty = ShowFlowController(config=cfg, initial_phase="live")
    sf_empty.on_game_end(bstate, winner_side="blue")
    assert sf_empty.state.phase == "postgame_debrief"
    sf_empty.set_montage_ready([], montage_video_url=None)
    assert sf_empty.postgame is not None and sf_empty.postgame.highlights == []

    # Debrief ends -> skips straight to postgame_breakdown (never strands OBS on Scene_Montage!)
    nxt = sf_empty.tick(11.0)
    assert nxt == "postgame_breakdown"
    assert sf_empty.state.phase == "postgame_breakdown"

    # Explicit set_phase("postgame_montage") with empty highlights also skips straight to postgame_breakdown
    forced = sf_empty.set_phase("postgame_montage")
    assert forced == "postgame_breakdown"
    assert sf_empty.state.phase == "postgame_breakdown"

    # 2. Valid-clip montage playback -> plays cleanly -> advances to postgame_breakdown
    sf_valid = ShowFlowController(config=cfg, initial_phase="live")
    sf_valid.on_game_end(bstate, winner_side="blue")
    valid_hl = [
        HighlightMoment(
            moment_id="hl_baron_01",
            t_start_s=1200.0,
            t_end_s=1208.0,
            kind="baron",
            title="BARON TEAMFIGHT",
            duration_s=8.0,
            comms_audio_url="/api/comms/clip/hl_baron_01.wav",
        )
    ]
    sf_valid.set_montage_ready(valid_hl, montage_video_url="/api/montage/montage_game1.mp4")
    nxt2 = sf_valid.tick(11.0)
    assert nxt2 == "postgame_montage"
    assert sf_valid.state.phase == "postgame_montage"
    assert sf_valid.state.montage_status == "playing"
    assert sf_valid.state.montage_video_url == "/api/montage/montage_game1.mp4"

    # Advance past clip duration -> cleanly transitions to postgame_breakdown
    end_ph = sf_valid.tick(9.0)
    assert end_ph == "postgame_breakdown"
    assert sf_valid.state.phase == "postgame_breakdown"
    assert sf_valid.state.montage_status == "done"

    # 3. Wall-clock safety cap forces exit to postgame_breakdown even if clips stall
    sf_cap = ShowFlowController(config=cfg, initial_phase="live")
    sf_cap.on_game_end(bstate, winner_side="blue")
    sf_cap.set_montage_ready(valid_hl, montage_video_url="/api/montage/montage_game1.mp4")
    sf_cap.set_phase("postgame_montage")
    assert sf_cap.state.phase == "postgame_montage"
    sf_cap._montage_wall_started -= 200.0
    cap_ph = sf_cap.tick(0.1)
    assert cap_ph == "postgame_breakdown"
    assert sf_cap.state.phase == "postgame_breakdown"


def test_montage_action_tail_trim_and_stale_clip_isolation(tmp_path: Path):
    import shutil
    import subprocess
    import time

    from broadcast.obs.mock_obs import MockOBSClient
    from broadcast.obs.replay_controller import InstantReplayController
    from broadcast.schema import HighlightMoment, OBSConfig

    # 1. Rolling 45s OBS buffer MUST seek to the END (action tail), never t=0s!
    seek_s, win_s = MontageBuilder.compute_action_tail_trim(45.0, 12.0)
    assert seek_s == 33.0 and win_s == 12.0

    seek_short, win_short = MontageBuilder.compute_action_tail_trim(8.0, 12.0)
    assert seek_short == 0.0 and win_short == 8.0

    # 2. Stale clip purging + unique session prefixes prevent prior-session clips leaking in
    arch_dir = tmp_path / "clips"
    arch_dir.mkdir(parents=True, exist_ok=True)
    stale_clip = arch_dir / "pick_001.mp4"
    stale_clip.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"S" * 4096)

    obs = MockOBSClient()
    rc = InstantReplayController(obs=obs, config=OBSConfig(highlight_archive_dir=str(arch_dir)))
    purged = rc.purge_stale_archive_files(min_age_s=0.0)
    assert purged == 1
    assert not stale_clip.exists()

    # Archive a current-session clip -> filename carries session prefix, survives purge, cleared on reset
    live_src = tmp_path / "obs_raw_replay.mp4"
    live_src.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"L" * 4096)
    saved = rc._archive_clip("fight_008", str(live_src), meta={"t_start_s": 994.0, "title": "ACE"})
    assert saved is not None
    saved_p = Path(saved)
    assert saved_p.exists() and saved_p.name.startswith(f"{rc._session_prefix}_")
    assert rc.purge_stale_archive_files(min_age_s=0.0) == 0  # Current-session clip kept!

    old_prefix = rc._session_prefix
    rc.reset(clear_archive=True)
    assert rc.archived_clips == {}
    assert rc.archived_clip_meta == {}
    assert rc._session_prefix != old_prefix
    assert rc.purge_stale_archive_files(min_age_s=0.0) == 1  # Prior-game clip purged!

    # 3. End-to-end ffmpeg trim test (when ffmpeg is installed): verifies segment is trimmed from END!
    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin:
        long_mp4 = tmp_path / "obs_20s_buffer.mp4"
        proc = subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=blue:s=320x180:d=20:r=15",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=44100:cl=stereo:d=20",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-c:a",
                "aac",
                "-shortest",
                str(long_mp4),
            ],
            capture_output=True,
            timeout=30,
            check=False,
        )
        if proc.returncode == 0 and long_mp4.is_file():
            rec = DiscordCommsRecorder(enabled=False, funny_enabled=False, recordings_dir=tmp_path / "comms")
            builder = MontageBuilder(rec, runtime_root=tmp_path / "montage", default_clip_duration_s=8.0)
            hl = HighlightMoment(
                moment_id="fight_ace",
                t_start_s=1000.0,
                t_end_s=1008.0,
                kind="ace",
                title="CLEAN ACE",
                subtitle="16:40 · 5-0",
                score=0.95,
                duration_s=8.0,
                video_clip_path=str(long_mp4),
            )
            res = builder.build(
                match_id="test_tail_trim",
                game_number=1,
                extra_highlights=[hl],
                include_comms=False,
                include_funny=False,
            )
            assert res.ffmpeg_used is True
            assert len(res.montage_clips) == 1
            mc = res.montage_clips[0]
            assert mc["is_trimmed_segment"] is True
            assert mc["url"].startswith("/api/montage/clip_0_fight_ace_")
            seg_file = res.output_dir / Path(mc["url"]).name
            seg_dur = builder._probe_video_duration_s(seg_file)
            assert seg_dur is not None and 7.0 <= seg_dur <= 9.2, f"Expected ~8s trimmed clip, got {seg_dur}s"

