"""Comprehensive tests for Drafter.lol timeout/swap/role-solver, Riot Bo5 Music Importer,
Automatic OBS Audio Sources, and Studio Broadcast /sfx Event Bus.
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
import types
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

from broadcast.ingest.draft_connectors import (
    POST_DONE_LISTEN_GRACE_S,
    ROLE_AUTO_CONFIRM_THRESHOLD,
    DrafterLolConnector,
    DraftWaterfall,
    assign_roles_with_confidence,
)
from broadcast.models.adapters import BroadcastModels
from broadcast.music.riot_importer import RIOT_BO5_STARTER_PACK, import_riot_bo5_pack
from broadcast.obs.client import OBSWebSocketClient, is_break_mutable_input
from broadcast.obs.mock_obs import MockOBSClient
from broadcast.schema import DraftPick, DraftState, MatchConfig, OBSConfig
from broadcast.server.app import BroadcastServerApp


# ---------------------------------------------------------------------------
# 1. Drafter.lol Missed-Pick / Timeout, Late Fill, Accidental Swap & 45s Grace
# ---------------------------------------------------------------------------


def test_drafter_lol_timeout_late_fill_accidental_swap_and_post_done_grace() -> None:
    cfg = MatchConfig()
    models = BroadcastModels()
    conn = DrafterLolConnector("https://drafter.lol/draft/TestRoom1")

    # Step 1: Blue Pick 2 timed out (empty string) while step advanced to Blue Pick 3
    payload_timeout = {
        "firstPick": "blue",
        "step": "draft.pick.blue.3",
        "currentTime": 24,
        "done": False,
        "fearlessPickHistory": {"game1": ["Renekton", "Sejuani"]},
        "draft": {
            "ban": {
                "blue": {"1": "Azir", "2": "Rumble", "3": "Poppy"},
                "red": {"1": "Maokai", "2": "Kalista", "3": "Skarner"},
            },
            "pick": {
                "blue": {"1": "KSante", "2": "", "3": "Orianna"},
                "red": {"1": "Vi", "2": "Ahri"},
            },
        },
    }
    st1 = conn.parse_payload(payload_timeout, cfg, models)
    assert st1.picks_blue[0].locked is True
    assert st1.picks_blue[0].champion_key == "KSante"
    assert st1.picks_blue[1].timed_out is True
    assert st1.picks_blue[1].locked is False
    assert st1.picks_blue[1].champion == ""
    assert st1.picks_blue[2].hovering is True
    assert st1.active_slot is not None
    assert st1.active_slot.side == "blue"
    assert st1.active_slot.index == 2
    seq_after_t1 = conn._lock_seq

    # Step 2: Late fill of timed-out Blue Pick 2 ("JarvanIV") while draft moved to Red Pick 3
    payload_late_fill = {
        **payload_timeout,
        "step": "draft.pick.red.3",
        "draft": {
            "ban": payload_timeout["draft"]["ban"],
            "pick": {
                "blue": {"1": "KSante", "2": "JarvanIV", "3": "Orianna"},
                "red": {"1": "Vi", "2": "Ahri", "3": "Jinx"},
            },
        },
    }
    st2 = conn.parse_payload(payload_late_fill, cfg, models)
    assert st2.picks_blue[1].timed_out is False
    assert st2.picks_blue[1].locked is True
    assert st2.picks_blue[1].champion_key == "JarvanIV"
    assert conn._lock_seq > seq_after_t1
    assert st2.swap_notice is not None
    assert "BLUE Pick 2 updated" in st2.swap_notice
    assert "Jarvan" in st2.swap_notice
    seq_after_t2 = conn._lock_seq

    # Step 3: Accidental-pick swap on Blue Pick 1 (KSante -> Gnar) + updated fearless history
    payload_swap = {
        **payload_late_fill,
        "fearlessPickHistory": {"game1": ["Renekton", "Sejuani", "Gnar"]},
        "draft": {
            "ban": payload_timeout["draft"]["ban"],
            "pick": {
                "blue": {"1": "Gnar", "2": "JarvanIV", "3": "Orianna"},
                "red": {"1": "Vi", "2": "Ahri", "3": "Jinx"},
            },
        },
    }
    st3 = conn.parse_payload(payload_swap, cfg, models)
    assert st3.picks_blue[0].champion_key == "Gnar"
    assert conn._lock_seq > seq_after_t2
    assert st3.swap_notice is not None
    assert "BLUE Pick 1 updated" in st3.swap_notice
    assert "Gnar" in st3.swap_notice
    assert "Gnar" in st3.fearless_burned

    # Step 4: 45s post-done listen grace + waiting roleConfirmation keepalive
    done_waiting = {
        "done": True,
        "roleConfirmation": {"phase": "waiting"},
        "draft": {
            "pick": {
                "blue": {"1": "Gnar", "2": "JarvanIV", "3": "Orianna", "4": "Jinx", "5": "Nautilus"},
                "red": {"1": "KSante", "2": "Vi", "3": "Ahri", "4": "Kaisa", "5": "Rell"},
            }
        },
    }
    now_m = time.monotonic()
    assert conn._should_stay_listening(done_waiting, now_m) is True

    done_revealed = {
        **done_waiting,
        "roleConfirmation": {"phase": "revealed"},
    }
    # Immediately after done: true -> stays listening during 45s grace window
    conn._done_since_ts = now_m
    assert conn._should_stay_listening(done_revealed, now_m) is True

    # After 45s grace expires with all 10 picks filled and revealed -> stops listening cleanly
    conn._done_since_ts = now_m - (POST_DONE_LISTEN_GRACE_S + 2.0)
    assert conn._should_stay_listening(done_revealed, now_m) is False


# ---------------------------------------------------------------------------
# 2. High-Confidence Team-Pool + Global-Prior Hungarian Role Solver & Swap
# ---------------------------------------------------------------------------


def _mk_picks(champs: List[str], roster: List[str]) -> List[DraftPick]:
    roles = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")
    return [
        DraftPick(
            slot_idx=i,
            pick_order=i + 1,
            player_name=roster[i],
            role=roles[i],  # type: ignore[arg-type]
            champion=c,
            champion_key=c,
            locked=True,
        )
        for i, c in enumerate(champs)
    ]


def test_team_pool_hungarian_role_solver_and_persistent_manual_swap() -> None:
    cfg = MatchConfig()
    models = BroadcastModels()
    roster = ["TopPro", "JglPro", "MidPro", "BotPro", "SupPro"]

    # 1. Unambiguous standard comp (even scrambled pick order) auto-confirms with high confidence
    picks_clear = _mk_picks(["Nautilus", "Orianna", "Jinx", "Vi", "Gnar"], roster)
    reordered, conf_clear, amb_clear = assign_roles_with_confidence(picks_clear, roster, None, models)
    assert conf_clear >= 0.80
    assert conf_clear >= ROLE_AUTO_CONFIRM_THRESHOLD
    assert amb_clear == []
    assert [p.champion_key for p in reordered] == ["Gnar", "Vi", "Orianna", "Jinx", "Nautilus"]
    assert [p.role for p in reordered] == ["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"]
    assert [p.player_name for p in reordered] == roster

    # 2. Ambiguous TOP/MID flex (Jayce + Aurora) with NO team pool flags role_needs_review
    picks_flex = _mk_picks(["Aurora", "Vi", "Jayce", "Jinx", "Nautilus"], roster)
    _, conf_flex_no_pool, amb_no_pool = assign_roles_with_confidence(picks_flex, roster, None, models)
    assert conf_flex_no_pool < ROLE_AUTO_CONFIRM_THRESHOLD
    assert set(amb_no_pool) == {"TOP", "MIDDLE"}

    # 3. Same flex comp WITH team player champion_pool breaks the tie cleanly and auto-confirms
    team_record = {
        "name": "FlexTestTeam",
        "players": [
            {"name": "TopPro", "role": "TOP", "champion_pool": [{"champion": "Jayce", "games": 68, "mastery_k": 210}]},
            {"name": "JglPro", "role": "JUNGLE", "champion_pool": [{"champion": "Vi", "games": 40, "mastery_k": 110}]},
            {"name": "MidPro", "role": "MID", "champion_pool": [{"champion": "Aurora", "games": 52, "mastery_k": 140}]},
            {"name": "BotPro", "role": "BOT", "champion_pool": [{"champion": "Jinx", "games": 60, "mastery_k": 180}]},
            {"name": "SupPro", "role": "SUP", "champion_pool": [{"champion": "Nautilus", "games": 45, "mastery_k": 120}]},
        ],
    }
    reordered_pool, conf_pool, amb_pool = assign_roles_with_confidence(
        picks_flex, roster, team_record, models, team_name="FlexTestTeam"
    )
    assert conf_pool >= 0.80
    assert amb_pool == []
    assert reordered_pool[0].champion_key == "Jayce"
    assert reordered_pool[2].champion_key == "Aurora"

    # 4. DraftWaterfall persistent manual swap survives subsequent _enrich() repolls
    cfg.blue_team.roster = list(roster)
    wf = DraftWaterfall(cfg, models)
    base_state = DraftState(
        phase="COMPLETE",
        picks_blue=_mk_picks(["Aurora", "Vi", "Jayce", "Jinx", "Nautilus"], roster),
        picks_red=_mk_picks(["KSante", "JarvanIV", "Ahri", "Kaisa", "Rell"], cfg.red_team.roster),
        roles_confirmed=False,
        role_confidence=0.55,
        role_needs_review=True,
        ambiguous_roles_blue=["TOP", "MIDDLE"],
    )
    wf._last_polled_state = base_state
    swapped = wf.swap_pick_roles("blue", 0, 2)
    assert swapped.picks_blue[0].champion_key == "Jayce"
    assert swapped.picks_blue[2].champion_key == "Aurora"
    assert swapped.picks_blue[0].player_name == "TopPro"
    assert swapped.picks_blue[2].player_name == "MidPro"
    assert swapped.roles_confirmed is True
    assert swapped.role_needs_review is False
    assert swapped.ambiguous_roles_blue == []

    # Simulate a fresh 10Hz drafter.lol poll returning the unswapped flex order -> override persists!
    repolled = wf._enrich(base_state.model_copy(deep=True))
    assert repolled.picks_blue[0].champion_key == "Jayce"
    assert repolled.picks_blue[2].champion_key == "Aurora"
    assert repolled.roles_confirmed is True
    assert repolled.role_needs_review is False


# ---------------------------------------------------------------------------
# 3. 1-Click Riot Bo5 Creator-Safe Music Pack Importer (Mocked yt-dlp)
# ---------------------------------------------------------------------------


def test_riot_bo5_music_importer_mocked_idempotent_and_resilient(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    downloads_requested: List[str] = []

    class FakeYoutubeDL:
        def __init__(self, opts: Dict[str, Any]) -> None:
            self.opts = opts

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def download(self, urls: List[str]) -> None:
            for url in urls:
                downloads_requested.append(url)
                if "FAIL_URL" in url:
                    raise RuntimeError("simulated network error")
                out_path = Path(str(self.opts["outtmpl"]).replace("%(ext)s", "m4a"))
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(b"\x00" * 2048)

    fake_mod = types.ModuleType("yt_dlp")
    fake_mod.YoutubeDL = FakeYoutubeDL  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "yt_dlp", fake_mod)

    music_dir = tmp_path / "music"
    progress_log: List[Dict[str, Any]] = []

    # First run: downloads all 12 official Riot Bo5 tracks across the 4 buckets
    res1 = import_riot_bo5_pack(music_dir, progress_cb=progress_log.append, max_tracks=12)
    assert res1["done"] is True
    assert res1["running"] is False
    assert res1["total"] == len(RIOT_BO5_STARTER_PACK) == 12
    assert res1["imported_count"] == 12
    assert res1["skipped_count"] == 0
    assert res1["errors"] == []
    assert len(list((music_dir / "break").glob("*.m4a"))) == 6
    assert len(list((music_dir / "draft").glob("*.m4a"))) == 3
    assert len(list((music_dir / "postgame").glob("*.m4a"))) == 2
    assert len(list((music_dir / "silver_scrapes").glob("*.m4a"))) == 1
    assert any(p.get("running") is True and p.get("current_idx") == 1 for p in progress_log)
    assert progress_log[-1]["done"] is True

    # Second run: idempotently skips all 12 existing tracks with ZERO network downloads
    downloads_requested.clear()
    res2 = import_riot_bo5_pack(music_dir, max_tracks=12)
    assert res2["imported_count"] == 0
    assert res2["skipped_count"] == 12
    assert res2["errors"] == []
    assert downloads_requested == []

    # Resilience: single failing URL logs error and continues downloading remaining tracks
    res_partial = import_riot_bo5_pack(
        tmp_path / "music_partial",
        tracks_override=[
            {"bucket": "break", "title": "Bad Track", "filename": "Bad_Track", "url": "https://example.com/FAIL_URL"},
            {"bucket": "draft", "title": "Good Track", "filename": "Good_Track", "url": "https://example.com/GOOD_URL"},
        ],
    )
    assert res_partial["done"] is True
    assert res_partial["imported_count"] == 1
    assert len(res_partial["errors"]) == 1
    assert (tmp_path / "music_partial" / "draft" / "Good_Track.m4a").is_file()


# ---------------------------------------------------------------------------
# 4. Automatic OBS Studio Audio Sources + Scene Attachment + Break Mute Guard
# ---------------------------------------------------------------------------


def test_obs_auto_audio_sources_creation_reuse_scene_attachment_and_break_mute() -> None:
    cfg = OBSConfig()
    all_8_scenes = [
        cfg.scene_pregame,
        cfg.scene_draft,
        cfg.scene_loading,
        cfg.scene_live,
        cfg.scene_replay,
        cfg.scene_postgame,
        cfg.scene_montage,
        cfg.scene_break,
    ]

    # A. Test real OBSWebSocketClient.ensure_broadcast_audio_sources() with fake RPC transport
    client = OBSWebSocketClient(cfg)
    client._connected = True
    fake_inputs: Dict[str, str] = {}
    fake_scene_items: Dict[str, List[str]] = {sc: [] for sc in all_8_scenes}
    volume_calls: List[tuple[str, float]] = []
    create_input_calls: List[Dict[str, Any]] = []
    set_settings_calls: List[Dict[str, Any]] = []

    async def fake_request(req_type: str, data: Dict[str, Any] | None = None, timeout: float = 2.0) -> Dict[str, Any]:
        d = data or {}
        if req_type == "GetSceneList":
            return {"scenes": [{"sceneName": sc} for sc in all_8_scenes]}
        if req_type == "GetInputList":
            return {"inputs": [{"inputName": k, "inputKind": v} for k, v in fake_inputs.items()]}
        if req_type == "GetSceneItemList":
            return {"sceneItems": [{"sourceName": s} for s in fake_scene_items.get(d["sceneName"], [])]}
        if req_type == "CreateInput":
            create_input_calls.append(dict(d))
            fake_inputs[d["inputName"]] = d["inputKind"]
            fake_scene_items.setdefault(d["sceneName"], []).append(d["inputName"])
            return {"sceneItemId": 1}
        if req_type == "CreateSceneItem":
            fake_scene_items.setdefault(d["sceneName"], []).append(d["sourceName"])
            return {"sceneItemId": 2}
        if req_type == "SetInputVolume":
            volume_calls.append((d["inputName"], float(d["inputVolumeDb"])))
            return {}
        if req_type == "SetInputSettings":
            set_settings_calls.append(dict(d))
            return {}
        return {}

    client.request = fake_request  # type: ignore[method-assign]

    res_fresh = asyncio.run(client.ensure_broadcast_audio_sources(server_port=8791))
    assert res_fresh["ok"] is True
    assert res_fresh["ready"] is True
    srcs = res_fresh["sources"]
    assert set(srcs.keys()) == {"mic", "league", "discord", "music", "sfx"}

    # Exact studio dB defaults set ONLY on first creation
    assert dict(volume_calls) == {
        "Audio_Caster_Mic": 0.0,
        "Audio_League_Game": -14.0,
        "Audio_Discord_Voice": -3.0,
        "Audio_Music": -16.0,
        "Audio_SFX": -9.0,
    }
    # Verify OBS v5 Windows CreateInput payloads match C++ specs
    by_name = {c["inputName"]: c for c in create_input_calls}
    assert by_name["Audio_Caster_Mic"]["inputKind"] == "wasapi_input_capture"
    assert by_name["Audio_Caster_Mic"]["inputSettings"]["device_id"] == "default"
    assert by_name["Audio_League_Game"]["inputKind"] == "wasapi_process_output_capture"
    assert by_name["Audio_League_Game"]["inputSettings"]["priority"] == 2
    assert "League of Legends.exe" in by_name["Audio_League_Game"]["inputSettings"]["window"]
    assert by_name["Audio_Discord_Voice"]["inputSettings"]["priority"] == 2
    assert "Discord.exe" in by_name["Audio_Discord_Voice"]["inputSettings"]["window"]
    assert by_name["Audio_Music"]["inputSettings"]["reroute_audio"] is True
    assert by_name["Audio_Music"]["inputSettings"]["url"] == "http://127.0.0.1:8791/music"
    assert by_name["Audio_SFX"]["inputSettings"]["reroute_audio"] is True
    assert by_name["Audio_SFX"]["inputSettings"]["url"] == "http://127.0.0.1:8791/sfx"

    # Scene attachment rules: Mic & Discord excluded from Scene_Break; League on Live/Replay/Loading; SFX on all 8
    assert "Audio_Caster_Mic" not in fake_scene_items[cfg.scene_break]
    assert "Audio_Discord_Voice" not in fake_scene_items[cfg.scene_break]
    assert "Audio_Music" in fake_scene_items[cfg.scene_break]
    assert "Audio_SFX" in fake_scene_items[cfg.scene_break]
    for sc in all_8_scenes:
        assert "Audio_SFX" in fake_scene_items[sc]
    for sc in (cfg.scene_live, cfg.scene_replay, cfg.scene_loading):
        assert "Audio_League_Game" in fake_scene_items[sc]
    assert "Audio_League_Game" not in fake_scene_items[cfg.scene_break]
    assert "Audio_League_Game" not in fake_scene_items[cfg.scene_draft]

    # B. Re-run idempotency: NEVER overwrites existing custom caster volume gain!
    volume_calls.clear()
    create_input_calls.clear()
    res_rerun = asyncio.run(client.ensure_broadcast_audio_sources(server_port=8791))
    assert res_rerun["ok"] is True
    assert create_input_calls == []
    assert volume_calls == []  # Custom caster Mic/League/Discord gains untouched!
    assert all(v["reused"] is True and v["created"] is False for v in res_rerun["sources"].values())

    # C. Hardware mic reuse + Break auto-mute safety (mutes Mic & Discord; NEVER Music/SFX/League)
    mock_obs = MockOBSClient(cfg)
    res_mock = asyncio.run(mock_obs.ensure_broadcast_audio_sources(server_port=8791))
    assert res_mock["ok"] is True
    assert res_mock["sources"]["mic"]["name"] == "Mic/Aux"  # reused existing hardware mic!
    assert res_mock["sources"]["mic"]["reused"] is True

    assert is_break_mutable_input("Audio_Caster_Mic", "wasapi_input_capture") is True
    assert is_break_mutable_input("Audio_Discord_Voice", "wasapi_process_output_capture") is True
    assert is_break_mutable_input("Audio_Music", "browser_source") is False
    assert is_break_mutable_input("Audio_SFX", "browser_source") is False
    assert is_break_mutable_input("Audio_League_Game", "wasapi_process_output_capture") is False

    muted = asyncio.run(mock_obs.mute_break_audio())
    assert "Mic/Aux" in muted
    assert "Audio_Discord_Voice" in muted
    assert "Audio_Music" not in muted
    assert "Audio_SFX" not in muted
    assert "Audio_League_Game" not in muted
    restored = asyncio.run(mock_obs.restore_break_audio())
    assert set(restored) == set(muted)

    # D. Verify obs/Shark_Gaming_Ligaen_OBS_Scenes.json ships Audio_SFX on all 8 scenes
    scenes_json_path = Path(__file__).resolve().parents[1] / "obs" / "Shark_Gaming_Ligaen_OBS_Scenes.json"
    scenes_data = json.loads(scenes_json_path.read_text(encoding="utf-8"))
    sources_list = scenes_data.get("sources") or []
    sfx_src = next((s for s in sources_list if s.get("name") == "Audio_SFX"), None)
    assert sfx_src is not None
    assert sfx_src["settings"]["url"].endswith("/sfx")
    assert sfx_src["settings"]["reroute_audio"] is True
    scene_objs = [s for s in sources_list if s.get("id") == "scene"]
    assert len(scene_objs) >= 8
    for sc_obj in scene_objs:
        item_names = [it.get("name") for it in (sc_obj.get("settings", {}).get("items") or [])]
        assert "Audio_SFX" in item_names, f"Audio_SFX missing from {sc_obj.get('name')}"


# ---------------------------------------------------------------------------
# 5. Server E2E: GET /sfx, sfx_events, sfx_control, setup_obs_audio,
#    swap_draft_roles, and import_riot_music
# ---------------------------------------------------------------------------


def test_server_sfx_route_events_obs_audio_swap_roles_and_music_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        cfg_path = tmp_path / "match_config.json"
        cfg = MatchConfig()
        cfg.obs.enabled = False
        cfg_path.write_text(cfg.model_dump_json(indent=2), encoding="utf-8")

        app = BroadcastServerApp(
            mode="sim",
            host="127.0.0.1",
            port=0,
            config_path=cfg_path,
            enable_cv=False,
            tick_hz=10.0,
        )
        app.worktree_root = tmp_path
        await app.start()
        base = f"http://127.0.0.1:{app.bound_port}"
        try:
            # Seed a completed flex draft needing review so swap_draft_roles can be tested cleanly
            roster_b = list(app.config.blue_team.roster)
            app._draft_state = DraftState(
                phase="COMPLETE",
                picks_blue=_mk_picks(["Aurora", "Vi", "Jayce", "Jinx", "Nautilus"], roster_b),
                picks_red=_mk_picks(["KSante", "JarvanIV", "Ahri", "Kaisa", "Rell"], list(app.config.red_team.roster)),
                roles_confirmed=False,
                role_confidence=0.56,
                role_needs_review=True,
                ambiguous_roles_blue=["TOP", "MIDDLE"],
            )
            app._state.draft = app._draft_state

            async with httpx.AsyncClient(base_url=base, timeout=10.0) as client:
                # 1. GET /sfx serves dedicated Audio_SFX Browser Source HTML
                r_sfx = await client.get("/sfx")
                assert r_sfx.status_code == 200
                assert "/ui/sfx.js" in r_sfx.text

                # 2. setup_obs_audio attaches all 5 studio audio sources and populates state.obs_audio_status
                r_aud = await client.post("/api/command", json={"action": "setup_obs_audio", "payload": {}})
                assert r_aud.status_code == 200
                aud_json = r_aud.json()
                assert aud_json["ok"] is True
                assert aud_json["obs_audio_status"]["ready"] is True
                assert set(aud_json["obs_audio_status"]["sources"].keys()) == {"mic", "league", "discord", "music", "sfx"}

                # 3. sfx_control updates volume and mute state cleanly
                r_vol = await client.post("/api/command", json={"action": "sfx_control", "payload": {"volume": 0.6, "muted": True}})
                assert r_vol.status_code == 200
                assert r_vol.json()["sfx_volume"] == pytest.approx(0.6)
                assert r_vol.json()["sfx_muted"] is True
                r_unmute = await client.post("/api/command", json={"action": "sfx_control", "payload": {"muted": False}})
                assert r_unmute.status_code == 200
                assert r_unmute.json()["sfx_muted"] is False

                # 4. test_sfx emits monotonic seq-tagged sfx_events for draft/stinger/multikill cues
                seqs: List[int] = []
                for payload in (
                    {"kind": "draft_pick", "team": "blue", "champ_key": "Ahri"},
                    {"kind": "draft_ban", "team": "red", "champ_key": "Rumble"},
                    {"kind": "stinger_in", "label": "INSTANT REPLAY"},
                    {"kind": "multikill", "team": "blue", "streak": 5},
                ):
                    r_t = await client.post("/api/command", json={"action": "test_sfx", "payload": payload})
                    assert r_t.status_code == 200
                    seqs.append(int(r_t.json()["sfx_event"]["seq"]))
                assert seqs == sorted(seqs) and len(set(seqs)) == 4

                st_now = (await client.get("/api/state")).json()
                assert st_now["sfx_volume"] == pytest.approx(0.6)
                assert st_now["sfx_muted"] is False
                kinds_in_ring = [e["kind"] for e in st_now["sfx_events"]]
                assert {"draft_pick", "draft_ban", "stinger_in", "multikill"}.issubset(set(kinds_in_ring))
                mk_evt = next(e for e in st_now["sfx_events"] if e["kind"] == "multikill")
                assert mk_evt["streak"] == 5

                # 5. swap_draft_roles swaps Blue TOP <-> MID, preserves lane starters, emits draft_swap SFX
                r_sw = await client.post(
                    "/api/command",
                    json={"action": "swap_draft_roles", "payload": {"side": "blue", "slot_a": 0, "slot_b": 2}},
                )
                assert r_sw.status_code == 200
                st_sw = (await client.get("/api/state")).json()
                assert st_sw["draft"]["picks_blue"][0]["champion_key"] == "Jayce"
                assert st_sw["draft"]["picks_blue"][2]["champion_key"] == "Aurora"
                assert st_sw["draft"]["picks_blue"][0]["player_name"] == roster_b[0]
                assert st_sw["draft"]["picks_blue"][2]["player_name"] == roster_b[2]
                assert st_sw["draft"]["role_needs_review"] is False
                assert st_sw["draft"]["roles_confirmed"] is True
                assert any(e["kind"] == "draft_swap" for e in st_sw["sfx_events"])

                # Dismiss review payload cleanly clears role_needs_review (and persists in DraftWaterfall)
                app._draft_state.role_needs_review = True
                r_dis = await client.post(
                    "/api/command",
                    json={"action": "swap_draft_roles", "payload": {"dismiss_review": True}},
                )
                assert r_dis.status_code == 200
                assert r_dis.json()["dismissed"] is True
                assert (await client.get("/api/state")).json()["draft"]["role_needs_review"] is False

                # 6. import_riot_music launches background importer, updates import_progress, rescans music/
                def fake_importer(
                    music_dir: Path | str,
                    *,
                    progress_cb: Any = None,
                    custom_playlist_url: Any = None,
                    bucket: str = "break",
                    max_tracks: int = 12,
                ) -> Dict[str, Any]:
                    bdir = Path(music_dir) / "break"
                    bdir.mkdir(parents=True, exist_ok=True)
                    (bdir / "Sessions_Vi_-_Sage.m4a").write_bytes(b"\x00" * 2048)
                    final = {
                        "running": False,
                        "current_idx": 1,
                        "total": 1,
                        "current_title": "Sessions: Vi — Sage",
                        "imported_count": 1,
                        "skipped_count": 0,
                        "errors": [],
                        "done": True,
                        "message": "✓ Ready for full Bo5!",
                    }
                    if progress_cb:
                        progress_cb(final)
                    return final

                import broadcast.music.riot_importer as importer_mod

                monkeypatch.setattr(importer_mod, "import_riot_bo5_pack", fake_importer)

                r_imp = await client.post("/api/command", json={"action": "import_riot_music", "payload": {"max_tracks": 1}})
                assert r_imp.status_code == 200
                assert r_imp.json()["started"] is True
                if app._music_import_thread is not None:
                    app._music_import_thread.join(timeout=5.0)
                await asyncio.sleep(0.15)

                st_imp = (await client.get("/api/state")).json()
                prog = st_imp["music"]["import_progress"]
                assert prog is not None
                assert prog["done"] is True
                assert prog["running"] is False
                assert prog["imported_count"] == 1
                assert any(
                    "Sessions_Vi_-_Sage.m4a" in str(t)
                    for t in (st_imp["music"].get("tracks") or {}).get("break") or []
                )
        finally:
            await app.stop()

    asyncio.run(_run())


def test_obs_sync_never_modifies_personal_collection_and_creates_dedicated():
    """Verify OBS scene/audio sync creates a dedicated collection and NEVER touches a personal collection like Untitled."""
    from broadcast.obs.client import OBSWebSocketClient
    from broadcast.schema import OBSConfig

    tpl_path = Path(__file__).resolve().parents[1] / "obs" / "Shark_Gaming_Ligaen_OBS_Scenes.json"

    async def _run():
        # Case A: OBS is on personal "Untitled" and CreateSceneCollection fails -> MUST REFUSE with 0 scenes created!
        cli_refuse = OBSWebSocketClient(OBSConfig())
        cli_refuse._connected = True
        created_in_untitled: List[str] = []

        async def _req_refuse(req_type: str, req_data=None, *, timeout: float = 4.0):
            if req_type == "GetSceneCollectionList":
                return {"currentSceneCollectionName": "Untitled", "sceneCollections": ["Untitled"]}
            if req_type == "CreateSceneCollection":
                raise RuntimeError("OBS busy (code=207)")
            if req_type == "CreateScene":
                created_in_untitled.append(str((req_data or {}).get("sceneName")))
            return {}

        cli_refuse.request = _req_refuse  # type: ignore[method-assign]
        res_ref = await cli_refuse.sync_scenes_from_template(tpl_path, server_port=8787)
        assert res_ref["ok"] is False
        assert created_in_untitled == []
        res_aud_ref = await cli_refuse.ensure_broadcast_audio_sources(server_port=8787)
        assert res_aud_ref["ok"] is False

        # Case B: OBS is on "Untitled" and CreateSceneCollection succeeds -> switches to new collection & removes default "Scene"
        cli_ok = OBSWebSocketClient(OBSConfig())
        cli_ok._connected = True
        state = {"col": "Untitled", "cols": ["Untitled"], "scenes": {"Untitled": ["MyPersonalScene"]}}
        created_inputs: List[str] = []

        async def _req_ok(req_type: str, req_data=None, *, timeout: float = 4.0):
            d = req_data or {}
            if req_type == "GetSceneCollectionList":
                return {"currentSceneCollectionName": state["col"], "sceneCollections": list(state["cols"])}
            if req_type == "CreateSceneCollection":
                nm = d["sceneCollectionName"]
                state["cols"].append(nm)
                state["col"] = nm
                state["scenes"][nm] = ["Scene"]
                return {}
            if req_type == "GetSceneList":
                return {"scenes": [{"sceneName": s} for s in state["scenes"].get(state["col"], [])]}
            if req_type == "CreateScene":
                state["scenes"].setdefault(state["col"], []).append(d["sceneName"])
                return {}
            if req_type == "RemoveScene":
                state["scenes"][state["col"]] = [s for s in state["scenes"][state["col"]] if s != d["sceneName"]]
                return {}
            if req_type == "GetInputList":
                return {"inputs": []}
            if req_type == "GetSceneItemList":
                return {"sceneItems": []}
            if req_type == "CreateInput":
                created_inputs.append(d["inputName"])
                return {"sceneItemId": len(created_inputs)}
            return {}

        cli_ok.request = _req_ok  # type: ignore[method-assign]
        res_ok = await cli_ok.sync_scenes_from_template(tpl_path, server_port=8787)
        assert res_ok["ok"] is True
        assert res_ok["created_collection"] is True
        assert state["col"] == "Shark Gaming-Ligaen Broadcast"
        # Untitled untouched!
        assert state["scenes"]["Untitled"] == ["MyPersonalScene"]
        # Default empty "Scene" removed cleanly from the brand-new collection
        assert "Scene" not in state["scenes"]["Shark Gaming-Ligaen Broadcast"]
        assert "Scene_Live" in state["scenes"]["Shark Gaming-Ligaen Broadcast"]

    asyncio.run(_run())


def test_drafter_lol_partial_update_state_patches_never_blank_draft() -> None:
    """Regression test: drafter.lol emits sparse incremental update-state patches
    (e.g. ``{"currentTime": 27}``, ``{"drafter": {...}}``) every second during active
    drafts. Merging them must preserve all bans, picks, step, and team names!
    """
    cfg = MatchConfig()
    models = BroadcastModels()
    conn = DrafterLolConnector(room_url="https://drafter.lol/draft/TestSlug")

    # 1. Initial full snapshot on join-room
    full_snap = {
        "done": False,
        "currentTime": 27,
        "step": "draft.pick.red.2",
        "blueName": "AaB CDEFG",
        "redName": "Whisky",
        "drafter": {
            "blue": {"id": "b1", "team": "AaB CDEFG", "pickOrder": "first"},
            "red": {"id": "r1", "team": "Whisky", "pickOrder": "second"},
        },
        "draft": {
            "ban": {
                "blue": {"1": "Rumble", "2": "Lillia", "3": "LeeSin", "4": "", "5": ""},
                "red": {"1": "Jayce", "2": "Vi", "3": "Corki", "4": "", "5": ""},
            },
            "pick": {
                "blue": {"1": "Syndra", "2": "", "3": "", "4": "", "5": ""},
                "red": {"1": "Ahri", "2": "", "3": "", "4": "", "5": ""},
            },
        },
    }
    merged = conn._merge_socketio_patch(None, full_snap)
    st0 = conn.parse_payload(merged, cfg, models)
    assert st0.phase == "PICK_PHASE_1"
    assert st0.bans_blue == ["Rumble", "Lillia", "LeeSin"]
    assert st0.bans_red == ["Jayce", "Vi", "Corki"]
    assert st0.picks_blue[0].champion == "Syndra"
    assert st0.picks_red[0].champion == "Ahri"

    # 2. Sparse 1-second timer tick patch (NO "draft" key!)
    merged = conn._merge_socketio_patch(merged, {"currentTime": 19})
    assert conn._is_complete_drafter_snapshot(merged) is True
    st1 = conn.parse_payload(merged, cfg, models)
    assert st1.timer_s == 19.0
    assert st1.phase == "PICK_PHASE_1"
    assert st1.bans_blue == ["Rumble", "Lillia", "LeeSin"]
    assert st1.picks_blue[0].champion == "Syndra"
    assert st1.picks_red[0].champion == "Ahri"

    # 3. Sparse drafter presence patch (NO "draft", NO "currentTime", NO "step"!)
    merged = conn._merge_socketio_patch(
        merged,
        {"drafter": {"blue": {"id": "abc", "team": "AaB CDEFG", "pickOrder": "first"}}},
    )
    st2 = conn.parse_payload(merged, cfg, models)
    assert st2.timer_s == 19.0
    assert st2.bans_red == ["Jayce", "Vi", "Corki"]
    assert st2.picks_blue[0].champion == "Syndra"

    # 4. Sparse draft-only hover/lock patch (preserves step & currentTime)
    merged = conn._merge_socketio_patch(
        merged,
        {"draft": {"pick": {"red": {"2": "MonkeyKing"}}}},
    )
    st3 = conn.parse_payload(merged, cfg, models)
    assert st3.timer_s == 19.0
    assert st3.picks_red[0].champion == "Ahri"
    assert st3.picks_red[1].champion_key == "MonkeyKing"

    # 5. DraftWaterfall stale-hold: transient tier1.poll() -> None never wipes back to blank Companion
    wf = DraftWaterfall(config=cfg, models=models)
    wf.tier1.room_url = "https://drafter.lol/draft/TestSlug"
    wf.tier1.poll = lambda _c, _m: st3  # type: ignore[method-assign]
    first = wf.poll()
    assert wf.active_tier == "drafter_lol"
    assert first.picks_blue[0].champion == "Syndra"

    wf.tier1.poll = lambda _c, _m: None  # type: ignore[method-assign]
    held = wf.poll()
    assert wf.active_tier == "drafter_lol"
    assert held.picks_blue[0].champion == "Syndra"
    assert held.bans_blue == ["Rumble", "Lillia", "LeeSin"]


def test_obs_audio_avoids_bluetooth_handsfree_mic_takeover() -> None:
    """When OBS Audio_Caster_Mic is on 'default' and a Bluetooth Hands-Free AG Audio mic
    is present alongside a dedicated USB mic, auto-select the dedicated mic so Windows
    never drops Bluetooth stereo headphones into silent HFP telephony mode.
    """
    async def _run() -> None:
        cli = OBSWebSocketClient(OBSConfig())
        cli._connected = True
        cur_mic = {"device_id": "default"}

        async def _req(req_type: str, req_data=None, *, timeout: float = 2.0):
            d = req_data or {}
            if req_type == "GetInputSettings" and d.get("inputName") == "Audio_Caster_Mic":
                return {"inputSettings": dict(cur_mic)}
            if req_type == "GetInputPropertiesListPropertyItems":
                return {
                    "propertyItems": [
                        {"itemEnabled": True, "itemName": "Default", "itemValue": "default"},
                        {"itemEnabled": True, "itemName": "Microphone (NOS X500)", "itemValue": "{usb-mic-1}"},
                        {
                            "itemEnabled": True,
                            "itemName": "Headset (soundcore Space One Hands-Free AG Audio)",
                            "itemValue": "{bt-hfp-1}",
                        },
                    ]
                }
            if req_type == "SetInputSettings" and d.get("inputName") == "Audio_Caster_Mic":
                cur_mic.update(d.get("inputSettings") or {})
                return {}
            return {}

        cli.request = _req  # type: ignore[method-assign]
        picked = await cli._avoid_bluetooth_handsfree_mic("Audio_Caster_Mic")
        assert picked == "Microphone (NOS X500)"
        assert cur_mic["device_id"] == "{usb-mic-1}"

        # If caster explicitly picked a Bluetooth HFP device, also rescue back to dedicated mic
        cur_mic["device_id"] = "{bt-hfp-1}"
        picked2 = await cli._avoid_bluetooth_handsfree_mic("Audio_Caster_Mic")
        assert picked2 == "Microphone (NOS X500)"
        assert cur_mic["device_id"] == "{usb-mic-1}"

    asyncio.run(_run())
