# Shark Gaming-Ligaen — Worlds-Style Broadcast Overlay & Auto-Director

Zero-stress, 100% Vanguard-safe Worlds-level League of Legends broadcast suite for **2. Division | Shark Gaming-Ligaen** — complete with Pre-Game Desk & Team Spotlights, automatic `drafter.lol` Hard-Fearless Draft, 3-minute Loading countdown, Worlds Live HUD + Selected Champion Stats, 60–240 FPS Auto-Camera, Instant Replays, and Post-Game Debrief/Breakdown.

---

## 1. Download (No Git Required — Auto-Updates Automatically!)

1. At the top right of this GitHub page, click the green **`<> Code`** button → **`Download ZIP`**.
2. Right-click the downloaded ZIP → **Extract All…** into a simple folder like `Desktop\Shark_Broadcast`.
3. **Never re-download again:** Every time you double-click `2_START_LIVE.bat` (or `UPDATE.bat`), it automatically checks GitHub for fixes/features and updates in ~2 seconds while preserving your OBS password (`obs_local.json`), `music/` tracks, and settings! *(Pass `--no-update` to skip if needed.)*

---

## 2. One-Time Setup (~5 Minutes — Host Caster Only)

*(If you have a remote Co-Caster, they install **nothing** — skip down to Section 5 for them!)*

### Step A — Run `1_SETUP.bat`
Double-click **`1_SETUP.bat`** inside the extracted folder. It automatically:
- Installs lightweight Python packages (~5 seconds; auto-installs Python 3.12 via `winget` if missing).
- Includes a prebuilt native **Rust CV accelerator** (`_cv_native.pyd`, Windows x64, Python 3.10–3.14, `<1%` CPU — zero Rust compiler needed) for live HP/Mana bars, Ult/Summoner cooldowns, and 10-champion minimap tracking.
- Configures your League of Legends `Config\game.cfg` automatically (creating a `.cfg.bak` backup first — even if your `game.cfg` is set to **Read-only**, setup temporarily unlocks it, applies the settings, and restores your read-only lock afterward!):
  - Enables `EnableReplayApi=1`
  - Sets clean `[Replay]` defaults (`ShowReplayTimeControls=0`, `ShowReplayScoreboard=0`, `EnableDirectedCamera=0`, `EnableHelpTip=0`, borderless opaque minimap)
  - Locks `MinimapScaleSpectator=1.0000` so Riot's minimap fits our overlay frame to the exact pixel.
- Syncs Riot Data Dragon metadata (~1 second); champion icons, items, and HD splashes auto-cache on demand.

### Step B — OBS Scene Collection (100% Automatic!)
1. Open **OBS Studio** → **`Settings → Video`** → confirm Base & Output Resolution are **`1920×1080`**, **`60 fps`**.
2. **`1_SETUP.bat` automatically installs** the **`Shark Gaming-Ligaen Broadcast`** Scene Collection straight into OBS Studio for you — **no manual `Scene Collection → Import` needed!**
   - When `2_START_LIVE.bat` connects to OBS WebSocket, it **automatically selects** `Shark Gaming-Ligaen Broadcast`, creates any newly added scenes/sources (like `Scene_Break` or `Audio_Music`), keeps overlay URLs & `Scene_Replay` PiP aligned, and **never touches** your personal webcam/mic sources!
   - *(Fallback: you can still manually import `obs\Shark_Gaming_Ligaen_OBS_Scenes.json` anytime if desired.)*
3. Add your webcam source in OBS once (or pick it from the Companion Deck's **OBS Camera Auto-Align** dropdown): OBS automatically positions, crops (`SCALE_OUTER`), and sizes both caster cameras into the exact gold cutouts across `Scene_PreGame`, `Scene_Draft`, and `Scene_PostGame` whenever you switch `0 / 1 / 2 Cams` or scenes!

### Step C — Enable OBS WebSocket & Replay Buffer
1. In OBS: **`Tools → WebSocket Server Settings`** → check **Enable WebSocket Server** (Port **`4455`**) → click **Apply → OK** → click **Show Connect Info** and copy the **Server Password**.
2. *(For automatic Instant Replays)* In OBS: **`Settings → Output → Replay Buffer`** → check **Enable Replay Buffer** → set **Maximum Replay Time** to **`45` seconds** → OK.

*(Optional practice before match day: double-click **`3_TEST_SIMULATION.bat`** to preview every overlay and button without opening League!)*

---

## 3. Go Live on Match Day

1. Open **OBS Studio** and click **Start Replay Buffer** *(if using Instant Replays)*, then **Start Streaming** when ready.
2. Double-click **`2_START_LIVE.bat`**.
   - **First run only:** paste your **OBS WebSocket Password** when prompted *(saved locally in `obs_local.json` so every future launch is 1 click; type `nopass` if OBS WebSocket authentication is off)*.
   - The **Caster Companion Deck** (`http://127.0.0.1:8787/companion`) opens automatically — move it to Monitor 2!
   - Confirm the top-right status bar shows green **`WS LIVE`** and **`OBS LIVE`**.

---

## 4. Minimal Caster Cheat Sheet (The Only Clicks You Need!)

Almost the entire Bo3 series runs **hands-free**. Here are the **only** manual clicks the caster ever needs:

| When | What You Click (Companion Deck) | What Happens Automatically |
|---|---|---|
| **Before Game 1 (Pre-Game Desk)** | 1. Pick **`0 / 1 / 2 Cams`**<br>2. Confirm **Blue / Red Teams** & **Players to Watch** dropdowns → **Save Match Info**<br>3. *(Optional)* Click **`Blue Roster`** / **`Red Roster`** / **`Desk Cameras`** while introducing teams | OBS sits on `Scene_PreGame` with live team stats, records, and player pools. |
| **Start of Draft** | 1. Paste the **`drafter.lol`** series link or bare room slug once (e.g. `u-jcPjza` or `https://drafter.lol/draft/u-jcPjza?game=1`) → click **Sync Draft**<br>2. Click **`2. DRAFT`** at the top of Companion when ready to leave the Pre-Game desk | OBS switches to `Scene_Draft`; all picks, bans, hovers, Fearless pool, and post-draft role swaps animate automatically in real time — and the **same series link auto-advances across Games 1–5** in Bo3/Bo5! |
| **Draft Ends → Game Starts** | **Nothing!** Just open League Spectator at **`1920×1080` Borderless** on Monitor 1 | All 10 picks lock → OBS auto-cuts to **`Scene_Loading`** (3:00 countdown) → the second League Spectator connects, OBS auto-cuts to **`Scene_Live`**, hides Riot's duplicate top/bottom HUD automatically, and starts the Worlds Auto-Camera. |
| **During Live Game** | **Nothing!** (100% hands-free) | Top scorebar, bottom scoreboard (HP/Mana/items/gold), Selected Champion Stats, 30s rotating player-cam cards, Teamfight strip, Post-Fight damage chart, Gold Graph, Win Probability, Instant Replays, and 60–240 FPS Auto-Camera all run automatically. |
| **Game Ends (Post-Game)** | **Nothing!** *(Optional: `+30s` / `-30s` / `Skip Phase` to adjust talk time)* | Nexus explodes → OBS auto-cuts to **`Scene_PostGame`** (Debrief → Highlight Montage if clips saved → Stats Breakdown), **automatically updates the series score** and **Hard-Fearless burned pool**. |
| **Caster Break / BRB (Optional)** | Click **`☕ BREAK / BRB`** at the top of Companion *(use `+30s` / `-30s` / `Pause` to adjust timer; click **`1. PRE-GAME`** or **`Start Next Draft`** when back)* | OBS cuts to **`Scene_Break`** (zero webcams, live Series Score, `05:00` countdown → `STARTING SOON`, Hard-Fearless pool) and **automatically mutes caster mics** in OBS; leaving Break automatically unmutes only the mics it muted! |
| **Between Games (Game 2 / Game 3)** | 1. Click **`Swap Sides`** if teams swapped Blue/Red<br>2. Paste Game 2's **`drafter.lol`** URL (if it's a new room) → **Sync Draft** *(or click **`Start Next Draft`**)* | OBS switches to **`Scene_Draft`** with Game 2's updated series score and Hard-Fearless burned champions already loaded! |

### Emergency & Live Hotkeys (Companion Deck)
- **`Shift+H`** — **Panic Hide HUD** (instant clean-feed fade-out of all live overlays; press again to restore).
- **`F7`** — Toggle Auto-Camera ON/OFF *(moving/clicking your mouse in League also pauses Auto-Camera automatically for 10 seconds!)*.
- **`⚠ Riot Directed (Emergency)`** — 1-click emergency button in the Auto-Camera card: immediately stops our camera and hands clean control back to the League Replay client *(press **`D`** once in League if you want Riot's built-in Directed Camera toggled on)*. Click **`Resume Worlds Cam (F7)`** anytime to take back over.
- **`F9`** — Veto / Abort an Instant Replay immediately.
- **`F10`** — Force an Instant Replay right now.

### Pro Broadcast Extras & Integrations
- **Unified Single-URL `/stage`:** Prefer one OBS Browser Source instead of multiple scenes? Point a `1920×1080` OBS Browser Source to `http://127.0.0.1:8789/stage` — it cross-fades automatically across Pre-Game, Draft, Loading, Live, Post-Game, and Break.
- **OBS Custom Browser Dock:** Embed the Companion Deck right inside OBS via **`Docks → Custom Browser Docks`** → `http://127.0.0.1:8789/companion`.
- **Stream Deck / Bitfocus Companion:** Download the ready-to-import preset from `http://127.0.0.1:8789/api/integrations/bitfocus-profile` *(or `obs/bitfocus_companion_profile.json`)* for 1-button Scenes, Panic Hide HUD, Fog of War (`ALL` / `BLUE` / `RED`), Caster Lower-Thirds, Replay Veto/Force, Lull Leaderboards, and Silver Scrapes.
- **Draft Voice Lines, Sidebars, Killfeed & Leaderboards:** Champion pick/ban voice lines (`/api/vo/<pick|ban>/<champ>`), custom Worlds sidebars with Level 6/11/16 & Legendary item popups, per-lane Inhibitor timers, top-right Killfeed + Multikill banners, 60s/30s Objective Spawning banners, rotating Sponsor Carousel, and Multi-Tab Lull Leaderboards (Vision, CS/min, Role Gold Diff) all toggle cleanly in the Companion Deck.
- **Optional Twitch Channel Points Predictions:** Set `TWITCH_CLIENT_ID`, `TWITCH_ACCESS_TOKEN` (`channel:manage:predictions`), and `TWITCH_BROADCASTER_ID` environment variables and enable Twitch Predictions in the Companion Deck to auto-open on Draft Complete and auto-resolve on Game End *(safe no-op when unconfigured)*.

### Broadcast Music, 1-Click Riot Bo5 Importer & Automatic OBS Studio Audio
Zero manual audio setup required! When `2_START_LIVE.bat` connects to OBS WebSocket, it **automatically creates & attaches** all 5 studio-tuned OBS audio sources (`Audio_Caster_Mic` or your existing mic at `0 dB`, `Audio_League_Game` at `-14 dB`, `Audio_Discord_Voice` at `-3 dB`, `Audio_Music` at `-16 dB`, and `Audio_SFX` at `-9 dB` — never overwriting custom volume tweaks after first creation!) and automatically mutes Mic + Discord on `Scene_Break` while keeping Music & SFX live:
- **1-Click Riot Bo5 Creator-Safe Music Pack (`⬇ Import Riot Bo5 Music Pack`):** Open the **Broadcast Music** card in the Companion Deck and click **`⬇ Import Riot Bo5 Music Pack (11 Songs)`** — automatically downloads official DMCA-safe *Riot Games Music — Sessions*, League Champion Select / Worlds orchestral themes, upbeat Post-Game tracks, and *Silver Scrapes* straight into `music/` (zero `ffmpeg` needed, idempotent!).
- **Drop-in `music/` folders (DMCA-safe):** Or drop your own MP3/OGG/WAV/M4A/FLAC/WEBM tracks straight into:
  - `music/break/` — Pre-Game Desk, Loading, and Intermission / Break
  - `music/draft/` — Champion Select background music *(falls back to `break/` if empty)*
  - `music/postgame/` — Post-Game Debrief & Breakdown *(falls back to `break/` if empty)*
  - `music/silver_scrapes/` — Automatic Bo5 Game 5 (`2–2`) hype or 1-click **`🔥 Silver Scrapes`** in the Companion Deck!
- **Studio-Mastered Broadcast SFX (`/sfx`):** Dedicated `Audio_SFX` OBS source (`http://127.0.0.1:8789/sfx`) plays broadcast-limited sound cues & Champion pick/ban voice lines on Draft locks/bans/swaps, Instant Replay stingers, First Blood, Multikills (Double→Penta), Objective Steals/Barons/Elders/Souls, Aces, 60s/30s spawn alerts, and Inhibitor respawns.
- **Drafter.lol Timeout / Swap & Flex-Role Resilience:** If a team times out on `drafter.lol`, misses a pick, or swaps an accidental champion late, the overlay clearly flags `TIMED OUT · PENDING FIX`, catches late swaps live (even after `done: true`), and uses a Team-Pool + Global-Prior Hungarian solver to auto-confirm roles (with a 1-click Companion role-swap card if an ambiguous flex pick needs review!).

---

## 5. 2-Caster Setup (1 Host Livestreaming + 1 Remote Co-Caster)

Only **Caster 1 (Host)** needs to run this app, League Spectator, and OBS. **Caster 2 (Co-Caster)** installs **nothing**.

### Caster 1 (Host)
1. **Monitor 1 (`1920×1080`):** Leave **League of Legends Spectator (Borderless)** clean and unobstructed so OBS Game Capture and the Rust CV engine read sidebars & minimap cleanly. *(Note: if you Alt-Tab out, CV & Auto-Camera automatically pause safely until League is visible again.)*
2. **Monitor 2:** Right-click the OBS Preview → **`Fullscreen Projector (Preview)`** → **Monitor 2** *(or `Windowed Projector` beside the Companion Deck)* — you watch the exact live broadcast (overlays, post-fight damage graphs, instant replays, scene cuts) at 60 fps with ~1 frame latency.
3. **Screenshare to Caster 2:** In Discord Voice → **Share Screen** → pick the **OBS Projector** window at **1080p 60 fps**.
   - *No-echo tip:* Capture League audio in OBS via **Application Audio Capture** (instead of full Desktop Audio) so Caster 2 never hears their own Discord voice echoed back.
4. **Bring Caster 2's webcam into OBS:** Copy the **VDO.Ninja Push Link** from the Companion Deck, send it to Caster 2, click **`2 Cams`**, and toggle `VDO_CoCaster_Cam` visible (eye icon ON) in `Scene_PreGame`, `Scene_Draft`, and `Scene_PostGame`.

### Caster 2 (Co-Caster — Zero Setup!)
1. Join Discord and watch Caster 1's **OBS Projector** screenshare (~150 ms latency, seeing the exact Worlds overlay & replays in sync).
2. Open the **VDO.Ninja link** from Caster 1 in Chrome/Edge and allow webcam *(keep microphone muted in VDO.Ninja since voice goes through Discord)*.

---

## 6. Troubleshooting
- **Companion shows `OBS OFFLINE`?** In OBS go to **`Tools → WebSocket Server Settings`** → confirm **Enable WebSocket Server** is checked on Port **`4455`** → click **Apply → OK**. Companion reconnects automatically within 5 seconds!
- **Need to change your OBS WebSocket password?** Run `2_START_LIVE.bat --reset-obs` (or delete `obs_local.json`).
- **Auto-Camera shows `REPLAY API STANDBY` while in League?** Confirm `EnableReplayApi=1` is in `League of Legends\Config\game.cfg` (run `1_SETUP.bat` again) and restart the League client.
- **No game capture showing in OBS?** Open `League_Spectator_Capture` in `Scene_Live` → Properties → confirm Mode is **Capture specific window** and select **`League of Legends (TM) Client`** while spectating.
- **Want API-only mode without Screen CV?** Launch `2_START_LIVE.bat --no-cv`.
