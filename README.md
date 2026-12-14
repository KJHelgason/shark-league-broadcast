# Shark Gaming-Ligaen — Worlds-Style Broadcast Overlay & Auto-Director

Zero-stress, 100% Vanguard-safe Worlds-level League of Legends spectator overlay, draft screen, loading countdown, instant replay controller, Auto-Camera, and post-game desk built for **2. Division | Shark Gaming-Ligaen**.

---

## 5-Minute Caster Setup (One Time)

### Step 1 — Download & Run `1_SETUP.bat`
1. Download or clone this repository to your PC (e.g. `Desktop\Shark_Broadcast`).
2. Double-click **`1_SETUP.bat`**.
   - Installs lightweight Python packages automatically (~5 seconds). Ships with a prebuilt native **Rust CV accelerator** (`_cv_native.pyd`, Python 3.10–3.14 Windows x64, `<1%` total CPU) for live sidebar HP bars, ultimate/summoner cooldowns, minimap champion tracking, and instant deadly-fight Auto-Camera snaps — zero Rust compiler needed.
   - Enables `EnableReplayApi=1` in your League of Legends `game.cfg` automatically (with a `.bak` backup) so **Auto-Camera** and live telemetry work.
   - Syncs Riot Data Dragon metadata (~1 second); all champion icons, items, and HD splash art load live on-demand and auto-cache locally for zero-lag broadcasts.

### Step 2 — Import the OBS Scene Collection (10 Seconds!)
1. Open **OBS Studio** (set Base & Output Resolution to **`1920×1080`**, 60 fps).
2. Click **`Scene Collection → Import`** → browse to **`obs\Shark_Gaming_Ligaen_OBS_Scenes.json`** → click **Import**, then select **`Shark Gaming-Ligaen Broadcast`** in the Scene Collection menu.
3. All **7 scenes** are already created and sized to `1920×1080`:
   - `Scene_PreGame` · `Scene_Draft` · `Scene_Loading` · `Scene_Live` · `Scene_Replay` · `Scene_PostGame` · `Scene_Montage`
4. Add your webcam source **under** the `Overlay_*` Browser Source in `Scene_PreGame`, `Scene_Draft`, and `Scene_PostGame` (drag it below the overlay layer in the Sources list so it shines through the gold cutout frame).
   - For a **co-caster webcam**, `VDO_CoCaster_Cam` is already placed in those scenes — just toggle its eye icon on and send your co-caster the **VDO.Ninja Push Link** shown in the Companion Deck!

### Step 3 — Enable OBS WebSocket & Replay Buffer
1. In OBS: **`Tools → WebSocket Server Settings`** → check **Enable WebSocket Server** (Port **`4455`**) → click **Show Connect Info** and copy the **Server Password**.
2. *(For Instant Replays)* In OBS: **`Settings → Output → Replay Buffer`** → check **Enable Replay Buffer** → set **Maximum Replay Time** to **`45` seconds**. Click **Start Replay Buffer** in OBS before going live.

---

## Practice Before Match Day
Double-click **`3_TEST_SIMULATION.bat`**.
- Opens the **Caster Companion Deck** (`http://127.0.0.1:8787/companion`) and a live preview overlay so you can test every view (Pre-Game Team Spotlights, 20-step Fearless Draft, Loading countdown, Teamfight strip, Post-Fight damage, Gold Graph, Instant Replays, and Post-Game Desk) before going live!

---

## Match-Day Workflow

1. **Start OBS Studio** (click **Start Replay Buffer** if using instant replays).
2. Double-click **`2_START_LIVE.bat`**.
   - On the very first run, paste your **OBS WebSocket Password** (saved locally in `obs_local.json` so future launches are 1 click; press Enter to skip OBS auto-switching).
   - Your **Caster Companion Deck** (`http://127.0.0.1:8787/companion`) opens automatically — put it on your 2nd monitor!
3. **Pre-Game (`Scene_PreGame`):**
   - Pick **`0 / 1 / 2 Cams`** and set **Players to Watch** (Blue & Red).
   - Click **`Blue Roster`** / **`Red Roster`** / **`Desk Cameras`** to showcase each team's full 5-player roster & stats while talking before draft.
4. **Draft (`Scene_Draft`):**
   - Paste the **`drafter.lol`** room link into **drafter.lol Room URL → Apply** — all picks, bans, hovers, Fearless pool, and post-draft role swaps update automatically in real time.
5. **Loading (`Scene_Loading`) → Live (`Scene_Live`):**
   - Enter League Spectator at **`1920×1080` Borderless**.
   - **Zero hotkeys required:** `1_SETUP.bat` + Riot's official `/replay/render` API automatically hides Riot's duplicate top scorebar, bottom scoreboard, timeline, chat, and minimap frame, disables Riot's Directed Camera, unlocks the camera, and sets Worlds wide zoom automatically! *(Sidebars and minimap stay visible for our Rust CV engine.)*
   - The Loading Screen runs the centered 3-minute countdown and cuts to `Scene_Live` automatically when the game feed starts.
6. **During the Game:**
   - Everything runs hands-free (Worlds Top Scorebar, 10-player scoreboard, Teamfight strip, Post-Fight damage breakdown, Gold Graph, Win Probability, Instant Replays, and Auto-Camera).
   - **Helpful Hotkeys (in Companion Deck):**
     - **`F7`** — Toggle Auto-Camera ON/OFF *(moving your mouse manually in League also pauses Auto-Camera automatically for 10 seconds!)*.
     - **`F9`** — Veto / Abort Instant Replay immediately.
     - **`F10`** — Force Instant Replay now.
7. **Between Games:**
   - Post-Game Debrief and Breakdown run automatically (`+30s` / `-30s` / `Skip Phase` anytime).
   - Click **Swap Sides**, update the series score if needed, and paste Game 2's `drafter.lol` link!

---

## 2-Caster Setup (1 Host Livestreaming + 1 Remote Co-Caster)

Only **Caster 1 (Host)** needs to run this app, League Spectator, and OBS. **Caster 2 (Co-Caster)** installs **nothing**.

### Caster 1 (Host)
1. **Monitor 1 (`1920×1080`):** Leave **League of Legends Spectator (Borderless)** clean and unobstructed so OBS Game Capture and the Rust CV engine read sidebars & minimap cleanly.
2. **Monitor 2:** Right-click the OBS Preview → **`Fullscreen Projector (Preview)`** → **Monitor 2** (or **Windowed Projector (Preview)** beside the Companion Deck) so you watch the exact Worlds broadcast — overlays, post-fight damage graphs, instant replays, and scene cuts — at 60 fps with ~1 frame latency.
3. **Share the feed with Caster 2:** In your Discord voice channel, click **Share Screen** → select the **OBS Projector** window at **1080p 60 fps**.
   - *No-echo tip:* In OBS, capture League sound with **Application Audio Capture** (instead of full Desktop Audio) or share **OBS Virtual Camera** so Caster 2 never hears their own Discord voice echoed back.
4. **Add Caster 2's webcam:** Copy the **VDO.Ninja Push Link** from the Companion Deck, send it to Caster 2, switch the Companion Deck to **`2 Cams`**, and make sure `VDO_CoCaster_Cam` is visible (eye icon ON) in `Scene_PreGame`, `Scene_Draft`, and `Scene_PostGame`.

### Caster 2 (Co-Caster — Zero Install!)
1. Join the Discord call and watch Caster 1's **OBS Projector** screenshare (~150 ms latency — you see the exact Worlds HUD, draft, damage charts, and instant replays in sync).
2. Open the **VDO.Ninja link** from Caster 1 in Chrome/Edge and allow camera access (keep microphone muted in VDO.Ninja since voice goes through Discord).

---

## Troubleshooting
- **Need to change your OBS WebSocket password?** Delete `obs_local.json` (or run `2_START_LIVE.bat --reset-obs`).
- **Want to run without Screen CV (API-only mode)?** Launch `2_START_LIVE.bat --no-cv`.
- **Want to verify Auto-Camera?** Look for `REPLAY API CONNECTED` in the Companion Deck once inside League Spectator. If it shows standby, confirm `EnableReplayApi=1` is in `League of Legends\Config\game.cfg` and restart the League client.
- **No game capture showing in OBS?** Open `League_Spectator_Capture` in OBS → switch Mode to `Capture specific window` and select `League of Legends (TM) Client` while spectating.
