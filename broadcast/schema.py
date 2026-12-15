"""Canonical Pydantic v2 data contracts for the Broadcast Director ecosystem (Schema v2).

All modules (ingest, models, director, comms, obs, server, sim, and browser UI)
speak this schema. Top-level wire payload for ``ws://127.0.0.1:8787/ws/broadcast``
is :class:`BroadcastState`.
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# ---------------------------------------------------------------------------
# Type Aliases
# ---------------------------------------------------------------------------

ShowPhase = Literal[
    "pregame",
    "draft",
    "loading",
    "live",
    "postgame_debrief",
    "postgame_montage",
    "postgame_breakdown",
    "awaiting_next_draft",
    "break",
]

BreakdownSlideKind = Literal[
    "combat_share",
    "gold_wp_story",
    "player_wpa",
    "series_fearless",
]


# ---------------------------------------------------------------------------
# Match, Caster Camera, Post-Game Timing, Draft Source & Comms Configuration
# ---------------------------------------------------------------------------


class TeamIdentity(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tag: str = "BLUE"
    name: str = "Blue Team"
    logo_url: Optional[str] = None
    series_score: int = 0
    roster: List[str] = Field(
        default_factory=lambda: ["Top", "Jungle", "Mid", "Bot", "Support"]
    )
    substitutes: List[str] = Field(default_factory=list)
    active_subs: Dict[str, str] = Field(default_factory=dict)
    color: str = "#2B7FFF"


class CasterProfile(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = "Caster 1"
    handle: str = "@caster1"
    role: str = "Play-by-Play"
    vdo_push_id: str = "caster1"


class CasterSetupConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    camera_count: int = Field(default=1, ge=0, le=2)
    vdo_ninja_room: str = "whisky-dk-cast"
    casters: List[CasterProfile] = Field(
        default_factory=lambda: [
            CasterProfile(name="Caster 1", handle="@whiskycast", role="Play-by-Play", vdo_push_id="caster1"),
            CasterProfile(name="Co-Caster", handle="@cocaster", role="Color Analyst", vdo_push_id="caster2"),
        ]
    )
    show_cams_in_draft: bool = True
    show_cams_in_breakdown: bool = True
    caster1_obs_source: str = ""
    caster2_obs_source: str = "VDO_CoCaster_Cam"


class PostGameTimingConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    spectator_delay_s: int = Field(default=180, ge=0, le=600)
    break_duration_s: int = Field(default=300, ge=10, le=3600)
    debrief_duration_s: int = Field(default=120, ge=5, le=1800)
    breakdown_duration_s: int = Field(default=120, ge=5, le=1800)
    breakdown_slide_duration_s: int = Field(default=20, ge=3, le=300)
    montage_clip_duration_s: float = Field(default=12.0, ge=3.0, le=60.0)
    auto_advance: bool = True


class DraftSourceConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    mode: Literal["auto", "drafter_lol", "in_game_lcu", "manual"] = "auto"
    drafter_lol_url: str = ""


class CommsConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    mode: Literal["obs_track", "wav_folder", "discord_bot", "sim"] = "obs_track"
    recordings_dir: str = "recordings/comms"
    duck_game_db: float = -12.0
    funny_threshold_db: float = 9.0


class FeatureToggles(BaseModel):
    """Modular broadcast feature toggles (20 core Worlds features default ON; comms, funny moments, and predictive objective setup default OFF)."""

    model_config = ConfigDict(extra="ignore")

    # Comms & Highlights (opt-in; normal gameplay montage runs by default)
    discord_comms: bool = False
    funny_moments: bool = False

    # In-Game Overlays
    instant_replays: bool = True
    teamfight_overlay: bool = True
    post_fight_damage: bool = True
    gold_graph: bool = True
    win_prob_card: bool = True
    objective_setup_card: bool = False
    player_matchup_card: bool = True
    power_play_bar: bool = True
    item_quest_toasts: bool = True
    major_event_toasts: bool = True
    role_quest_pips: bool = True
    stinger_transitions: bool = True
    auto_camera: bool = True
    custom_sidebars: bool = True
    killfeed: bool = True
    inhibitor_timers: bool = True
    lull_leaderboards: bool = True
    objective_spawn_banners: bool = True

    # Draft, Loading, Sponsors & Cameras
    draft_analytics: bool = True
    draft_voice_lines: bool = True
    fearless_draft: bool = True
    caster_cameras: bool = True
    loading_screen: bool = True
    sponsor_carousel: bool = True

    # Post-Game & Series Flow
    postgame_debrief: bool = True
    postgame_montage: bool = True
    postgame_breakdown: bool = True
    auto_next_draft: bool = True


class SponsorItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str
    logo_url: str = ""
    tagline: str = ""


class OBSConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 4455
    password: str = ""
    scene_pregame: str = "Scene_PreGame"
    scene_draft: str = "Scene_Draft"
    scene_loading: str = "Scene_Loading"
    scene_live: str = "Scene_Live"
    scene_replay: str = "Scene_Replay"
    scene_postgame: str = "Scene_PostGame"
    scene_montage: str = "Scene_Montage"
    scene_break: str = "Scene_Break"
    stinger_transition: str = "Transition_Stinger"
    default_transition: str = "Cut"
    replay_media_input: str = "Replay_Media"
    replay_buffer_s: int = 45
    replay_speed_pct: int = 85
    highlight_archive_dir: str = "broadcast/.runtime/clips"


class SpectatorConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    live_client_url: str = "https://127.0.0.1:2999"
    replay_api_url: str = "https://127.0.0.1:2999"
    enable_screen_cv: bool = True
    damage_mode: Literal["exact", "estimated", "impact"] = "impact"


class MatchConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    league_name: str = "SHARK GAMING-LIGAEN"
    league_logo_url: Optional[str] = "/assets/teams/shark_crest.png"
    league_wordmark_url: Optional[str] = "/assets/teams/shark_ligaen_white.png"
    match_label: str = "2. DIVISION · RUNDE 2 · BO3"
    patch: str = "26.22"
    series_format: Literal["BO1", "BO3", "BO5"] = "BO3"
    game_number: int = 2
    hard_fearless: bool = True
    featured_team: str = ""
    featured_player: str = ""
    featured_player_blue: str = ""
    featured_player_red: str = ""
    blue_team: TeamIdentity = Field(default_factory=TeamIdentity)
    red_team: TeamIdentity = Field(
        default_factory=lambda: TeamIdentity(
            tag="RED",
            name="Red Team",
            series_score=0,
            roster=["Top", "Jungle", "Mid", "Bot", "Support"],
            color="#EE3E54",
        )
    )
    first_pick_side: Literal["blue", "red"] = "blue"
    fearless_burned: List[str] = Field(default_factory=list)
    draft_source: DraftSourceConfig = Field(default_factory=DraftSourceConfig)
    draft_url: Optional[str] = None
    caster_setup: CasterSetupConfig = Field(default_factory=CasterSetupConfig)
    postgame_timing: PostGameTimingConfig = Field(default_factory=PostGameTimingConfig)
    comms: CommsConfig = Field(default_factory=CommsConfig)
    features: FeatureToggles = Field(default_factory=FeatureToggles)
    obs: OBSConfig = Field(default_factory=OBSConfig)
    spectator: SpectatorConfig = Field(default_factory=SpectatorConfig)
    sponsors: List[SponsorItem] = Field(
        default_factory=lambda: [
            SponsorItem(
                name="Shark Gaming-Ligaen",
                logo_url="/assets/teams/shark_crest.png",
                tagline="Official Danish League Broadcast",
            )
        ]
    )
    draft_vo_volume: float = Field(default=0.7, ge=0.0, le=1.0)
    twitch_predictions_enabled: bool = False

    @field_validator("draft_source", mode="before")
    @classmethod
    def _coerce_legacy_draft_source(cls, v: Any) -> Any:
        if isinstance(v, str):
            legacy_map = {
                "auto": "auto",
                "drafter_lol": "drafter_lol",
                "lcu": "in_game_lcu",
                "in_game_lcu": "in_game_lcu",
                "companion": "manual",
                "manual": "manual",
            }
            return {"mode": legacy_map.get(v.lower().strip(), "auto")}
        return v

    @model_validator(mode="after")
    def _sync_draft_urls(self) -> "MatchConfig":
        if self.draft_url and not self.draft_source.drafter_lol_url:
            self.draft_source.drafter_lol_url = self.draft_url
        elif self.draft_source.drafter_lol_url and not self.draft_url:
            self.draft_url = self.draft_source.drafter_lol_url
        return self


# ---------------------------------------------------------------------------
# Draft State (Standard & 2026 Hard-Fearless)
# ---------------------------------------------------------------------------


class DraftPick(BaseModel):
    model_config = ConfigDict(extra="ignore")

    slot_idx: int
    pick_order: int = 0  # 1..5 top-to-bottom pick order during active draft
    player_name: str = ""
    role: Literal["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"] = "TOP"
    champion: Optional[str] = None
    champion_key: Optional[str] = None
    locked: bool = False
    hovering: bool = False
    timed_out: bool = False


class ActiveDraftSlot(BaseModel):
    model_config = ConfigDict(extra="ignore")

    side: Literal["blue", "red"] = "blue"
    action_type: Literal["ban", "pick"] = "pick"
    index: int = 0
    champion: Optional[str] = None
    champion_key: Optional[str] = None
    player_name: str = ""
    lock_seq: int = 0


class DraftState(BaseModel):
    model_config = ConfigDict(extra="ignore")

    phase: Literal[
        "IDLE",
        "BAN_PHASE_1",
        "PICK_PHASE_1",
        "BAN_PHASE_2",
        "PICK_PHASE_2",
        "FINALIZATION",
        "COMPLETE",
    ] = "IDLE"
    skin: Literal["frame", "bottom"] = "frame"
    first_pick_side: Literal["blue", "red"] = "blue"
    timer_s: float = 30.0
    post_draft_countdown_s: Optional[float] = None
    fearless_burned: List[str] = Field(default_factory=list)
    bans_blue: List[str] = Field(default_factory=list)
    bans_red: List[str] = Field(default_factory=list)
    picks_blue: List[DraftPick] = Field(default_factory=list)
    picks_red: List[DraftPick] = Field(default_factory=list)
    active_slot: Optional[ActiveDraftSlot] = None
    last_lock_in: Optional[ActiveDraftSlot] = None
    roles_confirmed: bool = False
    role_confidence: float = 1.0
    role_needs_review: bool = False
    ambiguous_roles_blue: List[str] = Field(default_factory=list)
    ambiguous_roles_red: List[str] = Field(default_factory=list)
    swap_notice: Optional[str] = None
    draft_verdict: Dict[str, Any] = Field(default_factory=dict)
    xelo_preview: Optional[Dict[str, Any]] = None
    game_plan_preview: Optional[Dict[str, Any]] = None


# ---------------------------------------------------------------------------
# Loading / Spectator-Delay Screen State
# ---------------------------------------------------------------------------


class LoadingPlayerStat(BaseModel):
    model_config = ConfigDict(extra="ignore")

    role: Literal["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"] = "TOP"
    team: Literal["blue", "red"] = "blue"
    player_name: str = ""
    champion: str = ""
    champion_key: str = ""
    games_played: int = 0
    win_rate_pct: float = 50.0
    avg_kda: str = "3.0"
    key_stat_label: str = "CS/M"
    key_stat_value: str = "8.2"
    signature_note: str = ""
    keystone: str = ""
    keystone_icon: str = ""
    secondary_rune_tree: str = ""
    secondary_rune_icon: str = ""


class LoadingScreenState(BaseModel):
    model_config = ConfigDict(extra="ignore")

    active: bool = False
    spectator_delay_s: int = 180
    delay_remaining_s: float = 180.0
    delay_source: Literal["configured", "lcu_auto", "live_detected"] = "configured"
    live_client_ready: bool = False
    blue_players: List[LoadingPlayerStat] = Field(default_factory=list)
    red_players: List[LoadingPlayerStat] = Field(default_factory=list)
    headline_notes: List[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Live Telemetry Frames & Game Events
# ---------------------------------------------------------------------------


class SummonerSpellState(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = "Flash"
    icon_key: str = "SummonerFlash"
    ready: bool = True
    cd_s: float = 0.0
    max_cd_s: float = 300.0


class PlayerFrame(BaseModel):
    model_config = ConfigDict(extra="ignore")

    slot: int = Field(ge=0, le=9)
    team: Literal["blue", "red"]
    role: Literal["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"]
    riot_id: str
    display_name: str
    champion: str
    champion_key: str
    level: int = 1
    is_dead: bool = False
    respawn_s: float = 0.0
    kills: int = 0
    deaths: int = 0
    assists: int = 0
    cs: int = 0
    ward_score: float = 0.0
    items: List[int] = Field(default_factory=list)
    trinket: Optional[int] = None
    role_quest_done: bool = False
    role_quest_label: Optional[str] = None
    keystone: Optional[str] = None
    primary_rune_tree: str = ""
    secondary_rune_tree: str = ""
    keystone_icon: str = ""
    secondary_rune_icon: str = ""
    gold_est: int = 500
    bounty_gold: int = 0
    hp_pct: float = Field(default=1.0, ge=0.0, le=1.0)
    max_hp_est: float = 650.0
    mana_pct: float = Field(default=1.0, ge=0.0, le=1.0)
    resource_type: Literal["mana", "energy", "fury", "none"] = "mana"
    ult_ready: bool = False
    ult_cd_s: float = 0.0
    ult_max_cd_s: float = 100.0
    summs: List[SummonerSpellState] = Field(default_factory=list)
    # Normalized [0..1, 0..1] Summoner's Rift coordinates; None == MISSING (never 0)
    pos_norm: Optional[Tuple[float, float]] = None
    # Populated only when an exact damage feed (GRID / Tournament / Sim) provides it
    dmg_fight_exact: Optional[float] = None


class TeamFrame(BaseModel):
    model_config = ConfigDict(extra="ignore")

    side: Literal["blue", "red"]
    tag: str
    name: str
    logo_url: Optional[str] = None
    series_score: int = 0
    gold: int = 2500
    kills: int = 0
    towers: int = 0
    inhibs: int = 0
    drakes: List[str] = Field(default_factory=list)
    soul_type: Optional[str] = None
    grubs: int = 0
    heralds: int = 0
    barons: int = 0
    elders: int = 0
    baron_buff_rem_s: float = 0.0
    elder_buff_rem_s: float = 0.0
    role_quests_done: List[str] = Field(default_factory=list)


class ObjectiveState(BaseModel):
    """2026 Patch 26.22 Summoner's Rift objective timers (Atakhan removed V26.01)."""

    model_config = ConfigDict(extra="ignore")

    next_drake_type: str = "Infernal"
    next_drake_eta_s: float = 300.0
    drake_alive: bool = False
    soul_point_team: Optional[Literal["blue", "red"]] = None
    top_pit_type: Literal["GRUBS", "HERALD", "BARON"] = "GRUBS"
    top_pit_eta_s: float = 480.0
    top_pit_alive: bool = False
    contested_precursor: bool = False
    precursor_label: Optional[str] = None


class InhibitorTimer(BaseModel):
    model_config = ConfigDict(extra="ignore")

    team: Literal["blue", "red"]
    lane: Literal["TOP", "MID", "BOT"]
    remaining_s: float = 0.0
    respawning_soon: bool = False


class KillfeedEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    event_id: int
    t_game_s: float
    killer_name: str
    killer_champ: str
    killer_team: Literal["blue", "red", "neutral"] = "blue"
    victim_name: str
    victim_champ: str
    assister_champs: List[str] = Field(default_factory=list)
    kill_streak: int = 1


class PortraitPopup(BaseModel):
    model_config = ConfigDict(extra="ignore")

    popup_id: str
    slot: int
    team: Literal["blue", "red"]
    kind: Literal["level", "item"]
    title: str
    subtitle: str = ""
    icon_url: str = ""
    level: Optional[int] = None
    item_id: Optional[int] = None
    t_game_s: float = 0.0
    expires_at_s: float = 0.0


class LowerThirdState(BaseModel):
    model_config = ConfigDict(extra="ignore")

    active: bool = False
    title: str = ""
    subtitle: str = ""
    accent: Literal["gold", "blue", "red"] = "gold"
    expires_at_wall: float = 0.0


class TelemetryFrame(BaseModel):
    model_config = ConfigDict(extra="ignore")

    t_game_s: float = 0.0
    t_wall_ms: int = 0
    game_phase: Literal["DRAFT", "EARLY", "MID", "LATE", "POST"] = "EARLY"
    blue: TeamFrame = Field(default_factory=lambda: TeamFrame(side="blue", tag="BLUE", name="Blue Team"))
    red: TeamFrame = Field(default_factory=lambda: TeamFrame(side="red", tag="RED", name="Red Team"))
    players: List[PlayerFrame] = Field(default_factory=list)
    objectives: ObjectiveState = Field(default_factory=ObjectiveState)
    inhibitors: List[InhibitorTimer] = Field(default_factory=list)
    killfeed: List[KillfeedEntry] = Field(default_factory=list)
    portrait_popups: List[PortraitPopup] = Field(default_factory=list)
    win_prob_blue: float = 0.5
    win_prob_driver: str = ""
    selected_champion_stats: Optional[Dict[str, Any]] = None
    source_health: Dict[str, bool] = Field(
        default_factory=lambda: {
            "liveclient": False,
            "cv_sidebar": False,
            "cv_minimap": False,
            "ocr_gold": False,
            "draft": False,
        }
    )


class GameEvent(BaseModel):
    model_config = ConfigDict(extra="ignore")

    t_game_s: float
    event_id: int
    event_name: str
    payload: Dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Fight Impact / Post-Fight Damage Breakdown
# ---------------------------------------------------------------------------


class FightPlayerRow(BaseModel):
    model_config = ConfigDict(extra="ignore")

    slot: int
    team: Literal["blue", "red"]
    role: str
    display_name: str
    champion: str
    champion_key: str
    kills: int = 0
    deaths: int = 0
    assists: int = 0
    survived: bool = True
    hp_lost: int = 0
    damage_value: int = 0
    phys_share: float = 0.5
    magic_share: float = 0.4
    true_share: float = 0.1
    ult_used: bool = False
    summs_used: List[str] = Field(default_factory=list)
    mvp: bool = False


class FightSummary(BaseModel):
    model_config = ConfigDict(extra="ignore")

    fight_id: str
    t_start_s: float
    t_end_s: float
    duration_s: float
    kills_blue: int = 0
    kills_red: int = 0
    gold_swing_blue: int = 0
    wp_delta_blue: float = 0.0
    peak_intensity: float = 0.0
    highlight_score: float = 0.0
    objective_tag: Optional[str] = None
    multikill_tag: Optional[str] = None
    damage_mode: Literal["exact", "estimated", "impact"] = "impact"
    players: List[FightPlayerRow] = Field(default_factory=list)
    ults_burned_blue: List[str] = Field(default_factory=list)
    ults_burned_red: List[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Post-Game Highlights, Voice Comms Montage & Full-Series Show Flow
# ---------------------------------------------------------------------------


class HighlightMoment(BaseModel):
    model_config = ConfigDict(extra="ignore")

    moment_id: str
    t_start_s: float
    t_end_s: float
    kind: Literal["teamfight", "solo_kill", "steal", "funny_comms", "ace", "baron"] = "teamfight"
    title: str
    subtitle: str = ""
    score: float = 0.75
    duration_s: float = 12.0
    video_clip_path: Optional[str] = None
    video_url: Optional[str] = None
    comms_audio_url: Optional[str] = None
    comms_speakers: List[str] = Field(default_factory=list)
    comms_transcript: str = ""
    waveform_peaks: List[float] = Field(default_factory=list)


class PostGamePlayerRow(BaseModel):
    model_config = ConfigDict(extra="ignore")

    slot: int
    team: Literal["blue", "red"]
    role: str
    riot_id: str
    display_name: str = ""
    champ: str
    champion_key: str = ""
    level: int = 1
    kda: str = "0/0/0"
    cs: int = 0
    cs_per_min: float = 0.0
    gold: int = 0
    damage_dealt: int = 0
    dpm: float = 0.0
    damage_share: float = 0.0
    damage_taken: int = 0
    kp_pct: float = 0.0
    vision_score: float = 0.0
    items: List[int] = Field(default_factory=list)
    role_quest_done: bool = False
    build_wpa_pp: float = 0.0
    keystone_wpa_pp: float = 0.0
    damage_estimated: bool = False
    is_mvp: bool = False


class PostGameSummary(BaseModel):
    model_config = ConfigDict(extra="ignore")

    game_number: int = 1
    winner_side: Literal["blue", "red"] = "blue"
    winner_tag: str = "BLUE"
    stats_source: Literal["live", "sim"] = "sim"
    duration_s: float = 0.0
    blue_kills: int = 0
    red_kills: int = 0
    blue_gold: int = 0
    red_gold: int = 0
    blue_towers: int = 0
    red_towers: int = 0
    blue_drakes: List[str] = Field(default_factory=list)
    red_drakes: List[str] = Field(default_factory=list)
    blue_barons: int = 0
    red_barons: int = 0
    mvp: Optional[PostGamePlayerRow] = None
    players: List[PostGamePlayerRow] = Field(default_factory=list)
    gold_history: List[Dict[str, Any]] = Field(default_factory=list)
    wp_history: List[Dict[str, Any]] = Field(default_factory=list)
    turning_points: List[Dict[str, Any]] = Field(default_factory=list)
    series_update: Dict[str, Any] = Field(default_factory=dict)
    highlights: List[HighlightMoment] = Field(default_factory=list)


class ShowFlowState(BaseModel):
    model_config = ConfigDict(extra="ignore")

    phase: ShowPhase = "live"
    phase_elapsed_s: float = 0.0
    phase_duration_s: float = 0.0
    phase_remaining_s: float = 0.0
    timer_paused: bool = False
    montage_status: Literal["idle", "building", "ready", "playing", "done"] = "idle"
    montage_video_url: Optional[str] = None
    montage_clips: List[Dict[str, Any]] = Field(default_factory=list)
    montage_active_index: int = 0
    montage_clip_elapsed_s: float = 0.0
    breakdown_slide_index: int = 0
    breakdown_slide_kind: BreakdownSlideKind = "combat_share"
    next_game_number: int = 3
    awaiting_draft_source: str = "auto"
    comms_recording_active: bool = False
    comms_level_db: float = -60.0
    comms_funny_peaks: int = 0
    pregame_spotlight: Literal["desk", "blue", "red"] = "desk"
    break_mics_muted: bool = False


# ---------------------------------------------------------------------------
# Broadcast Director Slots, Power Play & Replay State
# ---------------------------------------------------------------------------


class PowerPlayState(BaseModel):
    model_config = ConfigDict(extra="ignore")

    active: bool = False
    type: Literal["BARON", "ELDER"] = "BARON"
    team: Literal["blue", "red"] = "blue"
    remaining_s: float = 0.0
    total_s: float = 180.0
    gold_diff_during: int = 0
    kills_during: int = 0
    towers_during: int = 0
    buffed_alive: int = 5


class SlotPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: str = "scoreboard"
    priority: int = 0
    reason: str = ""
    shown_at_s: float = 0.0
    expires_at_s: Optional[float] = None
    manual_override: bool = False
    data: Dict[str, Any] = Field(default_factory=dict)


class DirectorSlots(BaseModel):
    """Mutually exclusive display slots aligned 1:1 with 1920x1080 safe zones."""

    model_config = ConfigDict(extra="ignore")

    scene: Literal["pregame", "draft", "loading", "live", "replay", "postgame", "montage", "break"] = "live"
    bottom_dock: SlotPayload = Field(default_factory=lambda: SlotPayload(kind="scoreboard", priority=10))
    top_right_card: Optional[SlotPayload] = None
    micro_toast: Optional[SlotPayload] = None
    power_play: Optional[PowerPlayState] = None
    stinger_seq: int = 0
    stinger_label: str = ""


class ReplayState(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: Literal["idle", "buffering", "countdown", "playing", "aborted"] = "idle"
    fight_id: Optional[str] = None
    fight_timestamp_s: float = 0.0
    clip_path: Optional[str] = None
    seek_start_ms: int = 0
    play_window_ms: int = 0
    elapsed_ms: int = 0
    progress_pct: float = 0.0
    countdown_s: float = 0.0
    speed_pct: int = 85
    abort_reason: Optional[str] = None
    highlight_score: float = 0.0
    title: str = ""


class DirectorMetrics(BaseModel):
    model_config = ConfigDict(extra="ignore")

    combat_intensity: float = 0.0
    p_lull: float = 1.0
    fight_state: Literal["IDLE", "SKIRMISH_CANDIDATE", "TEAMFIGHT_ACTIVE", "FIGHT_COOLDOWN"] = "IDLE"
    fight_duration_s: float = 0.0
    active_reason: str = "Standard broadcast flow"
    cooldowns: Dict[str, float] = Field(default_factory=dict)
    utility_scores: Dict[str, float] = Field(default_factory=dict)
    manual_override: Optional[str] = None


class OBSStatus(BaseModel):
    model_config = ConfigDict(extra="ignore")

    connected: bool = False
    mock: bool = True
    current_scene: str = "Scene_Live"
    replay_buffer_active: bool = False
    last_saved_path: Optional[str] = None
    recent_calls: List[str] = Field(default_factory=list)


class CameraDirectorState(BaseModel):
    """Live state of the Vanguard-safe Auto-Camera Observer (via Riot /replay/render)."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    mode: Literal["champion_lock", "free_centroid", "manual_yield", "riot_directed"] = "champion_lock"
    target_name: Optional[str] = None
    target_champ: Optional[str] = None
    target_role: Optional[str] = None
    target_team: Optional[Literal["blue", "red"]] = None
    reason: str = "Standby"
    dwell_s: float = 0.0
    yield_remaining_s: float = 0.0
    replay_api_connected: bool = False
    interest_scores: Dict[str, float] = Field(default_factory=dict)


class MusicState(BaseModel):
    """Broadcast Music Engine state (Riot Creator-Safe drop-in folders + Bo5 Game 5 Silver Scrapes)."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    muted: bool = False
    volume: float = Field(default=0.35, ge=0.0, le=1.0)
    active_bucket: Literal["none", "break", "draft", "postgame", "silver_scrapes"] = "none"
    silver_scrapes_active: bool = False
    silver_scrapes_forced: bool = False
    skip_seq: int = 0
    current_track: str = ""
    tracks: Dict[str, List[str]] = Field(
        default_factory=lambda: {"break": [], "draft": [], "postgame": [], "silver_scrapes": []}
    )
    fallback_urls: Dict[str, str] = Field(
        default_factory=lambda: {"break": "", "draft": "", "postgame": "", "silver_scrapes": ""}
    )
    import_progress: Optional[Dict[str, Any]] = None


class SimStatus(BaseModel):
    model_config = ConfigDict(extra="ignore")

    active: bool = False
    playing: bool = False
    speed: float = 1.0
    current_chapter: str = "draft"
    chapters: List[Dict[str, Any]] = Field(default_factory=list)
    t_game_s: float = 0.0
    total_duration_s: float = 0.0


# ---------------------------------------------------------------------------
# Canonical 10 Hz Wire Payload & Inbound Caster Command
# ---------------------------------------------------------------------------


class BroadcastState(BaseModel):
    """Top-level JSON payload pushed on ``/ws/broadcast`` and ``GET /api/state``."""

    model_config = ConfigDict(extra="ignore")

    schema_version: str = "3.0"
    seq: int = 0
    ts_ms: int = 0
    mode: Literal["sim", "live"] = "sim"
    config: MatchConfig = Field(default_factory=MatchConfig)
    draft: DraftState = Field(default_factory=DraftState)
    loading: LoadingScreenState = Field(default_factory=LoadingScreenState)
    frame: TelemetryFrame = Field(default_factory=TelemetryFrame)
    slots: DirectorSlots = Field(default_factory=DirectorSlots)
    replay: ReplayState = Field(default_factory=ReplayState)
    show_flow: ShowFlowState = Field(default_factory=ShowFlowState)
    postgame: Optional[PostGameSummary] = None
    last_fight: Optional[FightSummary] = None
    gold_history: List[Dict[str, Any]] = Field(default_factory=list)
    wp_history: List[Dict[str, Any]] = Field(default_factory=list)
    director_metrics: DirectorMetrics = Field(default_factory=DirectorMetrics)
    camera: CameraDirectorState = Field(default_factory=CameraDirectorState)
    music: MusicState = Field(default_factory=MusicState)
    draft_status: Dict[str, Any] = Field(default_factory=dict)
    inhibitors: List[InhibitorTimer] = Field(default_factory=list)
    killfeed: List[KillfeedEntry] = Field(default_factory=list)
    portrait_popups: List[PortraitPopup] = Field(default_factory=list)
    lower_third: LowerThirdState = Field(default_factory=LowerThirdState)
    panic_hide_hud: bool = False
    fog_of_war: Literal["all", "blue", "red"] = "all"
    objective_spawn_banner: Optional[Dict[str, Any]] = None
    multikill_banner: Optional[Dict[str, Any]] = None
    twitch_prediction: Dict[str, Any] = Field(default_factory=dict)
    sfx_events: List[Dict[str, Any]] = Field(default_factory=list)
    sfx_volume: float = Field(default=0.75, ge=0.0, le=1.0)
    sfx_muted: bool = False
    obs_audio_status: Dict[str, Any] = Field(default_factory=dict)
    health: Dict[str, Any] = Field(default_factory=dict)
    obs_status: OBSStatus = Field(default_factory=OBSStatus)
    sim_status: SimStatus = Field(default_factory=SimStatus)


class CasterCommand(BaseModel):
    """Inbound command sent via ``POST /api/command`` or ``/ws/broadcast``."""

    model_config = ConfigDict(extra="ignore")

    action: Literal[
        "veto_replay",
        "force_replay",
        "force_slot",
        "clear_override",
        "set_draft_skin",
        "trigger_stinger",
        "sim_control",
        "draft_action",
        "update_config",
        "set_show_phase",
        "adjust_timer",
        "set_breakdown_slide",
        "set_caster_cams",
        "set_draft_source",
        "trigger_game_end",
        "start_next_draft",
        "mark_funny_moment",
        "comms_control",
        "set_features",
        "reset_features",
        "camera_control",
        "camera_mode",
        "camera_riot_directed",
        "music_control",
        "auto_align_obs_cameras",
        "start_replay_buffer",
        "load_team_preset",
        "sub_player",
        "reset_roster",
        "swap_sides",
        "set_pregame_spotlight",
        "trigger_lower_third",
        "clear_lower_third",
        "set_panic_hide_hud",
        "set_fog_of_war",
        "update_sponsors",
        "set_draft_audio",
        "twitch_prediction_control",
        "force_leaderboard",
        "import_riot_music",
        "swap_draft_roles",
        "setup_obs_audio",
        "sfx_control",
        "test_sfx",
    ]
    payload: Dict[str, Any] = Field(default_factory=dict)


CommandRequest = CasterCommand
