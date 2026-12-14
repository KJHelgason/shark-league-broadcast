# Demon Broadcast — Worlds-Level LoL Spectator Overlay & Auto-Director

Zero-operator, 100% Vanguard-safe broadcast graphics, live statistical enrichment, and automated OBS instant replay suite built for casting **Whisky (`WHK`)** in the **Danish League (`LOL DK Ligaen`)** as a single caster.

- **Single-port local server:** `http://127.0.0.1:8787` + `ws://127.0.0.1:8787/ws/broadcast` (10 Hz state stream)
- **100% offline assets:** Champion, item, summoner spell, and ultimate icons served directly from local `data/vision_assets/16.22.1/` (zero CDN lag in OBS)
- **100% Vanguard-safe:** Uses official local loopback APIs (`127.0.0.1:2999`, LCU lockfile) + out-of-process screen capture only — zero memory reading, zero DLL injection
- **2026 Patch 26.22 accurate:** Void Grubs (`8:00–14:45`) → Rift Herald (`15:00–19:45`) → Baron Nashor (`20:00+`), Dragons + Elder, 2026 Role Quests, independent Side / 1st Pick badges, Hard-Fearless burned pools (no Atakhan)

---

## 1. Quick Start

All commands run from the `Demon_Broadcast` workspace using the project's Python virtual environment:

```powershell
# PowerShell alias for convenience
$PY = "..\Demon_Drafter\.venv\Scripts\python.exe"
```

### A. Simulation / Demo Mode (No LoL Client or OBS Required)
Replays the full **Whisky (`WHK`) vs Majestics (`MAJ`)** Danish League Bo3 Game 2 Hard-Fearless match with instant chapter bookmarks (Draft, Early Lull, First Blood, Grubs Fight, Dragon Teamfight, Instant Replay + Re-Engage Auto-Abort, Baron Powerplay, Elder Finale):

```powershell
& $PY -m broadcast --mode sim --port 8787 --speed 1.0
```

Then open in Chrome/Edge:
- **Caster Companion Deck:** `http://127.0.0.1:8787/companion`
- **In-Game Overlay (with simulated Rift preview backdrop):** `http://127.0.0.1:8787/overlay?preview=1`
- **Draft Overlay (Frame skin):** `http://127.0.0.1:8787/draft?skin=frame`
- **Draft Overlay (Bottom-bar skin):** `http://127.0.0.1:8787/draft?skin=bottom`
- **Instant Replay HUD:** `http://127.0.0.1:8787/replay-hud`

### B. Live Match Day Mode (Danish League Custom Lobby + OBS)
```powershell
& $PY -m broadcast `
  --mode live `
  --port 8787 `
  --config broadcast/config/whisky_danish_league.json `
  --obs-host 127.0.0.1 `
  --obs-port 4455 `
  --obs-password "YOUR_OBS_WS_PASSWORD"
```

> **Dry-run without OBS automation:** Omit `--obs-host` (or leave `obs.enabled: false` in config) to run with `MockOBSClient` while keeping all OBS Browser Sources live.

### CLI Options
| Flag | Default | Description |
|---|---|---|
| `--mode` | `sim` | `sim` (deterministic replay stream) or `live` (local Spectator + Screen CV + Draft) |
| `--host` | `127.0.0.1` | Bind interface |
| `--port` | `8787` | Single port for HTTP UI, offline assets, REST API, and WebSocket (`/ws/broadcast`) |
| `--config` | `broadcast/config/whisky_danish_league.json` | Match configuration JSON |
| `--sim-file` | `broadcast/sim/whisky_danish_match.jsonl` | Simulation JSONL stream (`--mode sim`) |
| `--speed` | `1.0` | Initial simulation playback speed multiplier (`--mode sim`) |
| `--obs-host` | *(disabled)* | Enable real OBS WebSocket v5 client on this host (e.g. `127.0.0.1`) |
| `--obs-port` | `4455` | OBS WebSocket v5 port |
| `--obs-password` | `""` | OBS WebSocket v5 password |
| `--no-cv` | `false` | Disable screen-capture CV in `--mode live` (Live Client Data API only) |

---

## 2. OBS Studio Setup (1920×1080, Single Caster)

Configure OBS Studio at **1920×1080 @ 60 fps**.

### Step 1 — Enable OBS WebSocket v5 & 45s Replay Buffer
1. **Tools → WebSocket Server Settings**:
   - Check **Enable WebSocket server**, Port `4455`, set a password (pass via `--obs-password` or `whisky_danish_league.json`).
2. **Settings → Output → Replay Buffer**:
   - Check **Enable Replay Buffer**.
   - **Maximum Replay Time:** `45` seconds (~200 MB RAM with NVENC MKV/MP4).
   - Start the Replay Buffer before match start (the server also verifies/starts it automatically when connected).

### Step 2 — Create the 3 Exact Scenes & Stinger Transition
Create these exact scene and source names (or customize them under `obs.*` in `whisky_danish_league.json`):

1. **`Scene_Draft`**
   - Add **Browser Source** `Draft_Overlay`:
     - URL: `http://127.0.0.1:8787/draft` (or `?skin=bottom` if placing caster camera in the upper stage)
     - Width: `1920`, Height: `1080`
     - Custom CSS: *(empty — transparent background built in)*
     - Check **Shutdown source when not visible**: **OFF** (keeps WebSocket warm)
   - Add your Caster Mic (and optional caster webcam behind `Draft_Overlay`).

2. **`Scene_Live`**
   - Bottom layer: **Game Capture** `LoL_Spectator_Capture` capturing the 1920×1080 League Spectator Client window.
   - Top layer: **Browser Source** `HUD_Overlay`:
     - URL: `http://127.0.0.1:8787/overlay`
     - Width: `1920`, Height: `1080`, FPS: `60`
     - Transparent safe zones keep the center combat viewport and bottom-right minimap (`X ≥ 1520, Y ≥ 750`) 100% unobstructed.

3. **`Scene_Replay`**
   - Layer 1 (bottom): **Media Source** `Replay_Media`:
     - Local File: *(leave blank; auto-populated by `InstantReplayController` on each highlight)*
     - Check **Use hardware decoding when available**: **ON**
     - Audio Mixer: Mute or duck to `-16 dB` so replay game audio never clashes with live commentary.
   - Layer 2 (middle): **Scene / Source** `Live_PIP_Corner` (nested `LoL_Spectator_Capture`):
     - Position & Size: `X = 1460`, `Y = 16`, Width `436`, Height `245` (fits cleanly inside the `Replay_HUD_Overlay` top-right LIVE PIP bezel).
   - Layer 3 (top): **Browser Source** `Replay_HUD_Overlay`:
     - URL: `http://127.0.0.1:8787/replay-hud`
     - Width: `1920`, Height: `1080`

4. **`Transition_Stinger`**
   - Under **Scene Transitions → + → Stinger**, name it `Transition_Stinger`.
   - Point it to a `700ms` VP9+Alpha `.webm` stinger with Transition Point `350 ms` (or use `Fade` / `Cut` if you haven't dropped in a custom `.webm` yet — update `obs.stinger_transition` in config).

---

## 3. Riot Spectator Client (`EnableReplayApi=1`) & Draft Sync

### Enable the Official Local Replay & Live Client APIs
1. Open your League of Legends config file (typically `C:\Riot Games\League of Legends\Config\game.cfg`).
2. Under `[General]`, add or verify:
   ```ini
   [General]
   EnableReplayApi=1
   ```
3. Launch Spectator Mode at **1920×1080 borderless/windowed** on your primary capture monitor:
   - Keep the native Spectator sidebars (`interfaceFrames`) and minimap (`interfaceMinimap`) visible so Screen CV can read 10 Hz HP/Mana/Ult/Summoner cooldowns cleanly.
   - Press `O` if desired to hide the native bottom scoreboard (our overlay renders the Worlds bottom dock cleanly in `X:280–1500, Y:860–1080`).
   - **Never** scrub `/replay/playback` backward during a live cast — instant replays run strictly through the OBS Replay Buffer so your live game feed stays synced.

### Draft Ingestion Waterfall (Danish League Ready)
1. **Tier 1 — External Web Draft (`drafter.lol` / `draftlol.dawe.gg`) [Recommended for Danish League]:**
   - Paste the spectator room URL into `draft_url` in `whisky_danish_league.json` (or in the Companion Deck) and set `draft_source: "drafter_lol"`. Live hovers, picks, bans, timers, and Hard-Fearless pools sync automatically.
2. **Tier 2 — Local LCU Lockfile:**
   - Auto-connects if you are spectating a Tournament Code lobby that exposes `lol-champ-select`.
3. **Tier 3 — Companion Quick-Draft + Auto-Reconcile:**
   - Use the **Quick-Draft** panel in `http://127.0.0.1:8787/companion` to enter bans/picks live on your 2nd monitor. As soon as the game loads, `liveclientdata/playerlist` reconciles all 10 champions and player names automatically.

---

## 4. Single-Caster Controls (2nd Monitor Companion Deck)

Open `http://127.0.0.1:8787/companion` on your second monitor. By default the **Broadcast Director** runs 100% hands-free (Teamfight Strip on combat, Post-Fight Breakdown after fights, Gold Diff Graph & Win Prob cards during lulls, Power-Play bar on Baron/Elder, and lull-gated Instant Replays with hard auto-abort on re-engage).

### Instant Replay Hotkeys (Zero-Mistake Casting)
When a highlight fight ends, the Director waits for the first safe lull and shows a **3-second countdown banner** on your Companion monitor:
- **`F9` — Veto Replay:** Immediately cancels a pending replay countdown **or** aborts an active replay and snaps back to `Scene_Live`.
- **`F10` — Force Replay Now:** Launches the queued replay immediately without waiting for the lull gate.
- **Automatic Safety Abort:** Even without pressing `F9`, if combat intensity spikes (`I(t) ≥ 0.50`), a kill/Baron/Dragon fires, or ≥ 2 champions drop >20% HP while a replay is playing, the Director **immediately** cuts back to `Scene_Live` and locks the Teamfight Strip on.

### One-Click Manual Overrides (Companion Deck)
- **Auto Mode (`Clear Override`):** Hands control back to the statistical Director.
- **Bottom Dock overrides:** `Scoreboard`, `Teamfight`, `Post-Fight`, `Gold Graph`
- **Top-Right Card overrides:** `Win Prob / Draft Edge`, `Objective Setup`, `Whisky Matchup / WPA`
- **Draft & Transitions:** Toggle `Frame ↔ Bottom` draft skin, `Trigger Stinger` wipe, or switch scenes (`Draft` / `Live` / `Replay`).

---

## 5. Updating `whisky_danish_league.json` for Each Opponent

Edit `broadcast/config/whisky_danish_league.json` (or update live from the Companion Deck's Match Config editor) before each match day:

```json
{
  "league_name": "DANISH LEAGUE · LIGAEN",
  "match_label": "WEEK 4 · BO3",
  "patch": "26.22",
  "series_format": "BO3",
  "game_number": 1,
  "hard_fearless": true,
  "featured_team": "Whisky",
  "featured_player": "Sigginn",
  "first_pick_side": "blue",
  "blue_team": {
    "tag": "WHK",
    "name": "Whisky",
    "series_score": 0,
    "roster": ["Baunadós", "Icelandic", "Sigginn", "Meoki", "CatManiac"],
    "color": "#2B7FFF"
  },
  "red_team": {
    "tag": "OPP",
    "name": "Opponent Team Name",
    "series_score": 0,
    "roster": ["TopPlayer", "JglPlayer", "MidPlayer", "BotPlayer", "SupPlayer"],
    "color": "#EE3E54"
  },
  "fearless_burned": [],
  "draft_source": "drafter_lol",
  "draft_url": "https://drafter.lol/draft/YOUR_ROOM_ID"
}
```

- **Side Swap (Game 2 / Game 3):** Swap `blue_team` and `red_team` (keep Whisky's `roster` accurate — XElo uses both the team name and exact 5-man lineup to compute pre-game odds and series probabilities!).
- **Hard-Fearless:** Add the 10 champions picked in prior games of the series to `fearless_burned` (or let `drafter.lol` sync them automatically).
- **Danish League teams already indexed in XElo:** `Whisky`, `Majestics`, `Unsealed Spellbook`, `Garden Gaming`, `Sørby eSport`, `Synergize Red Carpet`, `Abyssal Denmark`, `Rich Gang Denmark`, `Emerge Gaming`, `DMG Esports Denmark`, `AaB Esport`, `Kolding Esport` (plus custom lineups for any new roster).

---

## 6. Remote Co-Caster Cameras (1 or 2 Casters via VDO.Ninja)

All desk scenes (`/pregame`, `/draft`, `/postgame`) support **0, 1, or 2 caster cameras** using transparent camera cutout frames so your webcam(s) sit cleanly **underneath** the Worlds broadcast graphics in OBS.

### Step 1 — Generate Links in One Click
Open the **Companion Deck** (`http://127.0.0.1:8787/companion`), set **Cameras** to `1` or `2`, enter your Caster 1 & Co-Caster names/handles and room name (default: `whisky-dk-cast`), and click:
- **Copy Co-Caster Invite URL** → send to your co-caster (they open it in Chrome/Edge, grant camera/mic — free, zero-account, low-latency WebRTC via `vdo.ninja`).
- **Copy OBS View URL** → paste into an OBS **Browser Source** (also inspectable as JSON at `GET http://127.0.0.1:8787/api/vdo-links`).

### Step 2 — OBS Layering (Camera Underneath Graphics)
In OBS Studio (`1920×1080`), place camera sources **below** the overlay Browser Source:

| OBS Scene | Bottom Layer (Cameras) | Top Layer (Broadcast Browser Source) |
|---|---|---|
| `Scene_PreGame` | `Caster_Cam_1` (+ `Caster_Cam_2` if 2-cam) | `PreGame_Overlay` (`http://127.0.0.1:8787/pregame`, `1920×1080`) |
| `Scene_Draft` | `Caster_Cam_1` (+ `Caster_Cam_2`, optional) | `Draft_Overlay` (`http://127.0.0.1:8787/draft`, `1920×1080`) |
| `Scene_PostGame` | `Caster_Cam_1` (+ `Caster_Cam_2`) | `PostGame_Overlay` (`http://127.0.0.1:8787/postgame`, `1920×1080`) |
| `Scene_Montage` *(optional)* | `Montage_Media` (if stitching MP4 via `ffmpeg`) | `PostGame_Overlay` (`http://127.0.0.1:8787/postgame`, `1920×1080`) |

- **Tip:** Open `/pregame?preview=1` or `/postgame?preview=1` in Chrome or check `GET /api/vdo-links` to see the exact `1920×1080` `x, y, width, height` cutout box coordinates for `1-cam` and `2-cam` layouts so you can snap your OBS camera sources pixel-perfectly behind the cutouts.
- **Audio tip:** Check **Control audio via OBS** on your VDO.Ninja Browser Source so your co-caster's voice goes straight to Stream Track 1 with zero echo.
- **Fallback (Discord Pop-Out):** If a co-caster prefers Discord video, pop out the Discord call window, crop to their video tile with `Alt+Drag` in OBS, and position it behind the exact same cutout box.

---

## 7. Recording Discord Team Voice Comms Safely (Zero Live Leak to Stream)

Whisky's in-game voice comms are recorded **off-air** during the match so opponents/viewers NEVER hear live tactics, then automatically sliced, EQ'd, and synced into the **Post-Game Highlights & Funny Comms Montage**!

### Option A — OBS Separate Audio Track (Recommended, Zero Extra Software)
1. In OBS **Settings → Output → Recording**, enable **Audio Tracks 1 and 2** (keep **Stream Audio Track = 1 ONLY**!).
2. Add an **Application Audio Capture (BETA)** source targeting `Discord.exe` (your Whisky team voice call).
3. Open **Advanced Audio Properties** (gear icon in Audio Mixer):
   - **Discord Team Comms:** **UNCHECK Track 1** (so it NEVER goes live to Twitch/YouTube!), **CHECK Track 2 ONLY**.
   - **Caster Mic & Game Audio:** CHECK Track 1 (and Track 2 if desired, or keep Track 2 pure Discord).
4. Set `comms.mode: "obs_track"` and `comms.recordings_dir: "recordings/comms"` in `whisky_danish_league.json` (or use `obs-source-record` on the Discord audio source to drop WAV/MKV directly into `recordings/comms/`).

### Option B — VB-Cable / Craig Bot WAV Import Folder
1. Record the team call via **Craig Bot** (multi-track WAV download) or **Audacity / VB-Cable** into `recordings/comms/`.
2. Set `comms.mode: "wav_folder"` in `whisky_danish_league.json`.
3. When the game ends, `MontageBuilder` aligns the WAV against `comms_sync.json` (`t_game_s = 0.0`), runs `CommsExcitementDetector` to spot fight pop-offs and non-fight laughter spikes, and publishes playable highlight WAVs to `/api/comms/clip/<moment_id>.wav`.

### Option C — Standalone Discord Voice Recorder Bot (Per-Speaker Tracks)
1. Install `py-cord[voice]` in a separate bot environment and configure a Discord Bot Token.
2. Run `python broadcast/comms/discord_bot_template.py --channel-id <WHISKY_VC_ID> --out-dir recordings/comms` (joins muted, writes per-speaker WAV files + `speakers.jsonl` + `comms_sync.json`).
3. Set `comms.mode: "discord_bot"` — gives automatic speaker tags and multi-speaker laughter overlap detection!

---

## 8. Post-Game Automation & Inter-Game Series Flow

Once the Nexus explodes (`GameEnd` event from LiveClient / Sim, or clicking **End Game → Post-Game** in Companion):

```text
pregame → draft → live → postgame_debrief → postgame_montage → postgame_breakdown → awaiting_next_draft → draft
```

1. **`postgame_debrief`** *(default `120s`, live-adjustable)*: Full Worlds stat board + caster camera(s). In the background, `MontageBuilder` slices and normalizes the top 3–5 highlights + funny Discord comms WAVs (and stitches `montage_gameN.mp4` if `ffmpeg` + OBS clips are present) so the reel is ready **before** the timer hits `0:00`.
2. **`postgame_montage`** *(auto-plays all highlights with 64-bar voice waveform visualizer + synced `/api/comms/clip/<id>.wav` audio)*: Fires the Worlds stinger wipe in and out automatically.
3. **`postgame_breakdown`** *(default `120s`, 4 auto-cycling Worlds slides every `20s`)*:
   - `combat_share` (Damage / DPM / Damage Taken / KP%)
   - `gold_wp_story` (Dual Gold + Win Prob timeline with turning points)
   - `player_wpa` (Whisky Roster Coachless WPA grades + Game MVP)
   - `series_fearless` (Updated Bo3/Bo5 `Shape` series odds + updated Hard-Fearless burned pool)
4. **`awaiting_next_draft`**: Automatically polls the next game's draft according to `config.draft_source.mode` (`auto`, `drafter_lol`, `in_game_lcu`, or `manual`) and jumps straight into `draft` the instant Game N+1 starts!

### Live Caster Hotkeys & Timer Controls (Companion Deck)
- **`F8` — Mark Funny Comms Moment:** Bookmarks the current game timestamp so it is guaranteed a slot in the post-game comms montage.
- **`F9` — Veto / Abort Instant Replay** | **`F10` — Force Instant Replay Now**
- **Post-Game Timer Bar:** `-30s`, `+30s`, `Pause / Resume`, `Skip Phase`, plus manual Breakdown slide buttons (`1–4`) and live **Next-Game Draft Source** switcher (`Auto` / `drafter.lol URL` / `In-Game LCU` / `Manual`).

---

## 9. Loading Screen (`/loading`), Spectator Delay & `drafter.lol` Live Sync

### Worlds Loading / Spectator Delay Screen (`Scene_Loading`)
Between Champion Select and live Summoner's Rift gameplay (standard **3-minute / 180s Riot Spectator Delay**), the broadcast automatically transitions `draft → loading → live`:
1. In OBS Studio, add **`Scene_Loading`** with a `1920×1080` Browser Source pointing to `http://127.0.0.1:8789/loading` (layer `Caster_Cam_1` / `Caster_Cam_2` underneath if using caster cameras).
2. As soon as all 10 picks lock in Draft, the server automatically populates the **5v5 Lane Matchup Showcase** (player-on-champion stats + matchup notes) and starts the configurable **`spectator_delay_s`** countdown (default `180s`, live-adjustable via `-30s / +30s / Pause / Skip` in `/companion`).
3. **Automatic Delay Detection & Live Cutover:**
   - When the League Client (`LCU`) reports `gameflowPhase == "InProgress"`, `delay_source` upgrades to `"lcu_auto"`.
   - The instant Riot's Spectator Client loads (`liveclientdata/gamestats` `gameTime > 0`), the server immediately triggers the stinger wipe and cuts `loading → live` automatically!

### Live `drafter.lol` Sync & Automatic Role-Swap Detection
1. Paste any **`https://drafter.lol/draft/<id>`** room URL into the **Draft Source** box in `/companion` (set mode to `Auto` or `drafter.lol`) and click **Save**.
2. During active drafting, picks appear **strictly top-to-bottom in pick order** (`Pick 1` at the top → `Pick 5` at the bottom).
3. As soon as players drag/swap champions into final lanes in `drafter.lol` (or once all 10 picks lock), the overlay smoothly reorders all 5 cards into `TOP / JG / MID / BOT / SUP` (`roles_confirmed: true`) and computes **Win Probability | Comp Identity | Draft Edge**.

### CPU Usage Guide (API-Only vs. Screen CV)
| Mode | Flag / Companion Setting | Typical CPU | What It Reads |
|---|---|---|---|
| **API-Only (Ultra-Light)** | `--no-cv` or uncheck **Screen CV** in `/companion` | **`< 1% CPU`** | Riot Live Client Data API (`:2999`) — kills, CS, items, levels, respawn timers, objectives, reconciled gold, live Win Probability, Replay API Auto-Camera |
| **Hybrid Screen CV (Full)** | Default (`enable_screen_cv: true`) | **`~3–8% CPU`** | Everything above **plus** 10 Hz real-time sidebar HP/Mana/Ult/Summoner cooldown bars & exact top-bar team gold OCR for the Teamfight Strip |

---

## 10. Modular Feature Toggles (Normal Montage Default, Optional Comms)

Every major broadcast component can be toggled ON or OFF live from the **Broadcast Feature Toggles** panel in `/companion` (or configured under `"features"` in `broadcast/config/whisky_danish_league.json`). By default, **20 core Worlds broadcast features are ON** (including `loading_screen` and `auto_camera`) while **`discord_comms`, `funny_moments`, and `objective_setup_card` default to `false`** so post-game montages run as clean gameplay highlight reels out of the box (and any live change persists automatically to disk).

### 1-Click Presets (Companion Deck)
- **`Worlds Default`** (`reset_features`) — All 20 core Worlds overlays, loading screen, instant replays, auto-camera, normal gameplay highlight montage, breakdown slides, and caster cameras ON; Discord comms, funny moments, and objective setup card OFF.
- **`+ Enable Comms`** — Turns on `discord_comms` and `funny_moments` alongside all Worlds features if you want recorded team voice comms later.
- **`Clean Minimal HUD`** — Turns off analytical cards, micro-toasts, and comms while keeping Scoreboard, Teamfight Strip, and Post-Game Stats active.

### Toggle Groups (23 Independent Switches)
| Group | Toggle Keys |
|---|---|
| **Comms & Highlights** | `discord_comms`, `funny_moments` |
| **In-Game Overlays & Camera** | `instant_replays`, `teamfight_overlay`, `post_fight_damage`, `gold_graph`, `win_prob_card`, `objective_setup_card`, `player_matchup_card`, `power_play_bar`, `item_quest_toasts`, `major_event_toasts`, `role_quest_pips`, `stinger_transitions`, `auto_camera` |
| **Draft, Loading & Cameras** | `draft_analytics`, `fearless_draft`, `caster_cameras`, `loading_screen` |
| **Post-Game & Series Flow** | `postgame_debrief`, `postgame_montage`, `postgame_breakdown`, `auto_next_draft` |

> **Example API call** (switch to No-Comms Mode live):
> ```json
> POST /api/command
> {"action": "set_features", "payload": {"features": {"discord_comms": false, "funny_moments": false}, "persist": true}}
> ```

---

## 11. REST & WebSocket API Quick Reference

- `WS  /ws/broadcast` — 10 Hz `BroadcastState` JSON stream; accepts inbound `CasterCommand` JSON messages
- `GET /pregame` — Pre-Game Desk Browser Source (`1920×1080`, supports `?preview=1`)
- `GET /draft` — Worlds Draft Browser Source (`1920×1080`, `?skin=frame|bottom`)
- `GET /loading` — Worlds Loading / Spectator Delay Browser Source (`1920×1080`, supports `?preview=1`)
- `GET /overlay` — Transparent In-Game HUD Browser Source (`1920×1080`, `?preview=1`)
- `GET /replay-hud` — Instant Replay PIP HUD (`1920×1080`)
- `GET /postgame` — Unified Post-Game Sequence Browser Source (`1920×1080`, `?preview=1`)
- `GET /companion` — Single-Caster 2nd-Monitor Control Deck
- `GET /api/state` — Latest `BroadcastState` JSON snapshot (including `show_flow`, `loading` & `postgame`)
- `GET /api/health` — Server, ingestor, OBS, comms, models, and connected WebSocket client health
- `GET /api/teams` — Shark Gaming-Ligaen S10 Div 2 teams, rosters, logos & player champion pools
- `GET /api/chapters` — Simulation chapter bookmarks (`--mode sim`)
- `GET /api/vdo-links` — VDO.Ninja Co-Caster Push Invite URLs, OBS Clean View URLs, and `1920×1080` cutout coordinates
- `GET /api/comms/clip/<moment_id>.wav` — Compiled highlight Discord comms WAV (`audio/wav`, `Accept-Ranges: bytes`)
- `GET /api/montage/<filename>` — Compiled `montage_gameN.mp4` (`video/mp4`, if generated with `ffmpeg`)
- `POST /api/command` — Execute any `CasterCommand` JSON payload:
  ```json
  {"action": "adjust_timer", "payload": {"delta_s": 30}}
  ```
- `GET /assets/16.22.1/<subpath>` — Offline local PNG icon bank (`champion/`, `item/`, `spell/`, `spell_cdragon/`, `ult/`)
