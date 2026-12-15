/* ==========================================================================
   Single-Caster Companion Control Deck Logic (Worlds v3)
   - Shark Gaming-Ligaen Div 2 Quick Team Selector (/api/teams + load_team_preset)
   - Auto-Camera Observer (F7) telemetry, mode switch, yield & 10-player lock chips
   - 22 Modular Broadcast Feature Toggles (Worlds Default = 19 ON, 3 OFF)
   Hotkeys: F7 = Auto-Camera | F8 = Funny Comms | F9 = Veto Replay | F10 = Force Replay
   ========================================================================== */

import {
  BroadcastClient,
  champIconUrl,
  escapeHtml,
  fmtClock,
  roleShort,
  safeImgHtml,
} from '/ui/shared.js';

const el = (id) => document.getElementById(id);

const DEFAULT_CHAPTERS = [
  { id: 'draft', label: 'Draft', sub: 'Fearless B/P' },
  { id: 'loading', label: 'Loading', sub: '3m Delay Showcase' },
  { id: 'early_lull', label: 'Early Lull', sub: 'Win Prob / Cards' },
  { id: 'first_blood', label: 'First Blood', sub: 'Gank & Toast' },
  { id: 'grubs_fight', label: 'Grubs Fight', sub: 'Teamfight Strip' },
  { id: 'dragon_teamfight', label: 'Dragon Fight', sub: 'Post-Fight Card' },
  { id: 'instant_replay', label: 'Instant Replay', sub: 'PIP + Auto-Abort' },
  { id: 'baron_powerplay', label: 'Baron Play', sub: 'Power-Play Bar' },
  { id: 'elder_finale', label: 'Elder Finale', sub: 'Climax & Game End' },
];

// Fallback Shark Gaming-Ligaen Div 2 roster presets (hydrated live from /api/teams on load)
const FALLBACK_DIV2_TEAMS = [
  { tag: 'AaB', name: 'AaB CDEFG', logo_url: '/assets/teams/aab_square.png', color: '#D91A2A', roster: ['Marc1305', 'De Lasson', 'Magneficents', 'Underhylermanden', 'Enimicus'], subs: ['louguyd', 'ViTiZ', 'Baby Yodo', 'D4nkztr', 'Dims'] },
  { tag: 'WHSK', name: 'Whisky', logo_url: '/assets/teams/whsk.png', color: '#38BDF8', roster: ['Baunadós', 'Icelandic Hero', 'SigginnV2', 'Meoki', 'CatManiac'], subs: [] },
  { tag: 'DMG', name: 'DMG DK', logo_url: '/assets/teams/dmg.png', color: '#F59E0B', roster: ['basuban', 'Gulerod', 'Raze', 'Avisonix', 'Colaxe'], subs: [] },
  { tag: 'NSW', name: 'NovaDK Second Wind', logo_url: '/assets/teams/nsw.svg', color: '#38BDF8', roster: ['tiny', 'Hertz', 'Schmatty', 'Soren iPad', 'Vipz'], subs: ['Far', 'The Devils Bride', 'Thor Alkoholm', 'Smerte', 'Zenzation'] },
  { tag: 'PNCH', name: 'Pincher Nation', logo_url: '/assets/teams/pnch.svg', color: '#FB7185', roster: ['Kværneren', 'Flotfyr23', 'Lobster ψ', 'Jinxed', 'Overtageren'], subs: ['Prison Mike', 'CanIPetThatDawg', 'Adevant', 'Fissen', 'MidlaneKingdom'] },
  { tag: 'INFR', name: 'INF Ragnarok', logo_url: '/assets/teams/infr.png', color: '#EF4444', roster: ['Thesbo', 'Noerring', 'Riesun', 'Prey', 'Risskovdreng'], subs: ['Plæhn', 'AC'] },
  { tag: 'OY', name: 'Odysse Chaos', logo_url: '/assets/teams/oy.png', color: '#8B5CF6', roster: ['Swaggy', 'C1', 'Hyena', 'Lykke', 'IsakGM'], subs: [] },
  { tag: 'SW', name: 'Stealth Walkers', logo_url: '/assets/teams/sw.svg', color: '#A78BFA', roster: ['Gabííí', 'Kqper', 'Peinow', 'Trampedach', 'Gizmo'], subs: ['Ploctor'] },
  { tag: 'OYA', name: 'Odysse Astral', logo_url: '/assets/teams/oya.png', color: '#06B6D4', roster: ['Supa Saiyan Nagi', 'Rasengangi', 'Lope', 'Ralle', 'Kastrup'], subs: ['Hanzi', 'Micky'] },
  { tag: 'VMEZ', name: 'Vandmelonerne', logo_url: '/assets/teams/vmez.png', color: '#22C55E', roster: ['Mikmer', 'Cboi', 'hurtig hjort', 'Lowpa', 'PederseNN'], subs: ['Lynge', 'Katrine'] },
];

// 23 Modular Feature Toggles: 20 core Worlds features default ON; 3 opt-in features default OFF
const DEFAULT_OFF_FEATURES = new Set(['discord_comms', 'funny_moments', 'objective_setup_card']);

const FEATURE_GROUPS = [
  {
    title: 'Comms & Highlights',
    items: [
      { key: 'discord_comms', label: 'Discord Team Comms' },
      { key: 'funny_moments', label: 'Funny Moments (Auto & F8)' },
      { key: 'instant_replays', label: 'Auto Instant Replays' },
      { key: 'stinger_transitions', label: 'Stinger Wipe Transitions' },
    ],
  },
  {
    title: 'In-Game Overlays & Camera',
    items: [
      { key: 'auto_camera', label: 'Auto-Camera Observer (F7)' },
      { key: 'custom_sidebars', label: 'Custom Worlds Sidebars' },
      { key: 'killfeed', label: 'Top-Right Killfeed Rail' },
      { key: 'inhibitor_timers', label: 'Inhibitor Respawn Timers' },
      { key: 'teamfight_overlay', label: 'Teamfight Overlay Strip' },
      { key: 'post_fight_damage', label: 'Post-Fight Damage Card' },
      { key: 'gold_graph', label: 'Live Gold Diff Graph' },
      { key: 'lull_leaderboards', label: 'Lull Leaderboards (VS/CS/Gold)' },
      { key: 'power_play_bar', label: 'Baron / Elder Power Play' },
      { key: 'role_quest_pips', label: '2026 Role Quest Pips' },
    ],
  },
  {
    title: 'Contextual Cards & Toasts',
    items: [
      { key: 'win_prob_card', label: 'Win Prob & Macro Card' },
      { key: 'objective_setup_card', label: 'Objective Setup Card' },
      { key: 'objective_spawn_banners', label: '60s/30s Spawn Banners' },
      { key: 'player_matchup_card', label: 'Featured Matchup Card' },
      { key: 'item_quest_toasts', label: 'Item & Quest Spike Toasts' },
      { key: 'major_event_toasts', label: 'Shutdown / Steal / Ace Toasts' },
      { key: 'sponsor_carousel', label: 'Sponsor Carousel Bug' },
    ],
  },
  {
    title: 'Draft, Loading & Post-Game',
    items: [
      { key: 'draft_analytics', label: 'Draft Win Prob & Edge' },
      { key: 'draft_voice_lines', label: 'Draft Pick/Ban Voice Lines' },
      { key: 'fearless_draft', label: 'Hard-Fearless Burned Pool' },
      { key: 'loading_screen', label: 'Loading / Delay Screen' },
      { key: 'caster_cameras', label: 'Caster Camera Cutouts' },
      { key: 'postgame_debrief', label: 'Post-Game Debrief Stats' },
      { key: 'postgame_montage', label: 'Post-Game Highlights Reel' },
      { key: 'postgame_breakdown', label: 'Post-Game Breakdown Slides' },
      { key: 'auto_next_draft', label: 'Auto Next-Draft Wakeup' },
    ],
  },
];

const ALL_FEATURE_KEYS = FEATURE_GROUPS.flatMap((g) => g.items.map((it) => it.key));

let lastConfigSig = '';
let lastDraftSkin = 'frame';
let lastTimerPaused = false;
let lastGameTimeS = 0;
let lastFeatures = {};
let lastCameraEnabled = true;
let lastCameraMode = 'free_centroid';
let lastMusicMuted = false;
let lastSilverForced = false;
let lastFallbackUrlSig = '';
let volDebounceTimer = null;
let div2Teams = [...FALLBACK_DIV2_TEAMS];
let toastTimer = null;
let lastObsConnected = null;
let lastObsInputsSig = '';
let nextStepPrimaryHandler = null;
let nextStepSecondaryHandler = null;
let lastPanicHidden = false;
let lastDraftVoEnabled = true;
let draftVoDebounce = null;
let lastSfxMuted = false;
let sfxVolDebounce = null;
let lastSponsorsSig = '';
let lastCastersList = [];
let lastFlexRoleSig = '';

const DIRTY_TRACKED_IDS = [
  'dsUrl',
  'dsMode',
  'cfgLeague',
  'cfgFormat',
  'cfgGameNum',
  'cfgBlueName',
  'cfgBlueTag',
  'cfgRedName',
  'cfgRedTag',
  'cfgBlueScore',
  'cfgRedScore',
  'cfgFirstPick',
  'cfgBlueRoster',
  'cfgRedRoster',
  'cfgDelayS',
  'cfgDebriefS',
  'cfgBreakdownS',
  'cfgSlideS',
  'cam1NameIn',
  'cam1HandleIn',
  'cam2NameIn',
  'cam2HandleIn',
  'vdoRoomIn',
  'obsCam1Select',
  'fbUrlBreak',
  'fbUrlDraft',
  'fbUrlPostgame',
  'fbUrlSilver',
  'sponsorsText',
];

function bindDirtyTracking() {
  for (const id of DIRTY_TRACKED_IDS) {
    const node = el(id);
    if (!node || node.dataset.dirtyBound === '1') continue;
    node.dataset.dirtyBound = '1';
    const mark = () => {
      node.dataset.dirty = '1';
    };
    node.addEventListener('input', mark);
    node.addEventListener('change', mark);
  }
}

function clearDirty(ids) {
  for (const id of ids) {
    const node = el(id);
    if (node) delete node.dataset.dirty;
  }
}

function isFeatureEnabled(cfg, key) {
  const f = cfg && cfg.features;
  if (f && typeof f === 'object' && key in f) {
    return Boolean(f[key]);
  }
  return !DEFAULT_OFF_FEATURES.has(key);
}

function showToast(msg) {
  const t = el('deckToast');
  if (!t) return;
  t.textContent = msg;
  t.classList.add('visible');
  if (toastTimer) window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => t.classList.remove('visible'), 2200);
}

const client = new BroadcastClient({
  onState: render,
  onConnectionChange: (ok) => {
    const p = el('pillWs');
    p.className = `st-pill ${ok ? 'ok' : 'err'}`;
    el('pillWsTxt').textContent = ok ? 'WS LIVE' : 'WS RECONNECTING';
  },
});

async function cmd(action, payload = {}, label = null) {
  const res = await client.sendCommand(action, payload);
  showToast(label || `${action}${res?.ok === false ? ' (failed)' : ' ✓'}`);
  return res;
}

async function copyText(text, label) {
  try {
    await navigator.clipboard.writeText(text);
    showToast(`Copied ${label} ✓`);
  } catch {
    showToast(`${label}: ${text}`);
  }
}

/* ==========================================================================
   22 MODULAR FEATURE TOGGLES
   ========================================================================== */
function buildFeatureTogglesDom() {
  const grid = el('featureToggleGrid');
  if (!grid || grid.dataset.built === '1') return;
  grid.dataset.built = '1';
  grid.innerHTML = FEATURE_GROUPS.map(
    (g) => `
      <div class="toggle-group">
        <div class="toggle-group-title">${escapeHtml(g.title)}</div>
        <div class="toggle-list">
          ${g.items
            .map(
              (it) => `
            <div class="toggle-pill is-on" role="switch" aria-checked="true" tabindex="0" data-feature-key="${escapeHtml(it.key)}">
              <span class="toggle-pill-lbl">${escapeHtml(it.label)}</span>
              <span class="switch-track"><span class="switch-thumb"></span></span>
            </div>
          `
            )
            .join('')}
        </div>
      </div>
    `
  ).join('');

  grid.querySelectorAll('[data-feature-key]').forEach((pill) => {
    const toggle = () => {
      const key = pill.dataset.featureKey;
      const defaultVal = !DEFAULT_OFF_FEATURES.has(key);
      const cur = key in lastFeatures ? Boolean(lastFeatures[key]) : defaultVal;
      const next = !cur;
      lastFeatures[key] = next;
      cmd('set_features', { features: { [key]: next }, persist: true }, `${key} → ${next ? 'ON' : 'OFF'}`);
    };
    pill.addEventListener('click', toggle);
    pill.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        toggle();
      }
    });
  });
}

function renderFeatureToggles(cfg) {
  buildFeatureTogglesDom();
  let enabledCount = 0;
  for (const key of ALL_FEATURE_KEYS) {
    const on = isFeatureEnabled(cfg, key);
    lastFeatures[key] = on;
    if (on) enabledCount += 1;
    const pill = document.querySelector(`[data-feature-key="${key}"]`);
    if (pill) {
      pill.classList.toggle('is-on', on);
      pill.classList.toggle('is-off', !on);
      pill.setAttribute('aria-checked', String(on));
    }
  }
  const sumEl = el('togglesSummary');
  if (sumEl) {
    sumEl.textContent = `${enabledCount} / ${ALL_FEATURE_KEYS.length} ENABLED · SAVED LIVE TO MATCH CONFIG`;
  }
}

/* ==========================================================================
   SHARK GAMING-LIGAEN DIV 2 QUICK TEAM SELECTOR (/api/teams + load_team_preset)
   ========================================================================== */
function findTeamByTagOrName(tagOrName) {
  const low = String(tagOrName || '').trim().toLowerCase();
  if (!low) return null;
  return (
    div2Teams.find(
      (t) =>
        String(t.tag || '').toLowerCase() === low ||
        String(t.name || '').toLowerCase() === low ||
        (low === 'whk' && String(t.tag || '').toLowerCase() === 'whsk')
    ) || null
  );
}

function renderPresetLogo(boxEl, team, side) {
  if (!boxEl) return;
  const tag = escapeHtml(team?.tag || (side === 'blue' ? 'BLU' : 'RED'));
  const sig = `${side}|${team?.tag || ''}|${team?.logo_url || ''}`;
  if (boxEl.dataset.sig === sig) return;
  boxEl.dataset.sig = sig;
  if (team?.logo_url) {
    boxEl.innerHTML = `<img src="${escapeHtml(team.logo_url)}" alt="${escapeHtml(team.name || tag)}" onerror="this.outerHTML='<div class=\\'team-crest ${side}\\'>${tag}</div>'">`;
  } else {
    boxEl.innerHTML = `<div class="team-crest ${side}">${tag}</div>`;
  }
}

function populateTeamPresetSelects(cfg = null) {
  const blueSel = el('presetBlueSelect');
  const redSel = el('presetRedSelect');
  if (!blueSel || !redSel) return;

  const optsHtml = [
    '<option value="">— Select Div 2 Team —</option>',
    ...div2Teams.map((t) => `<option value="${escapeHtml(t.tag)}">${escapeHtml(t.name)} (${escapeHtml(t.tag)})</option>`),
  ].join('');

  if (blueSel.dataset.count !== String(div2Teams.length)) {
    blueSel.dataset.count = String(div2Teams.length);
    blueSel.innerHTML = optsHtml;
  }
  if (redSel.dataset.count !== String(div2Teams.length)) {
    redSel.dataset.count = String(div2Teams.length);
    redSel.innerHTML = optsHtml;
  }

  if (cfg) {
    const bMatch = findTeamByTagOrName(cfg.blue_team?.tag) || findTeamByTagOrName(cfg.blue_team?.name);
    const rMatch = findTeamByTagOrName(cfg.red_team?.tag) || findTeamByTagOrName(cfg.red_team?.name);
    if (bMatch && document.activeElement !== blueSel) blueSel.value = bMatch.tag;
    if (rMatch && document.activeElement !== redSel) redSel.value = rMatch.tag;
    renderPresetLogo(el('presetBlueLogo'), bMatch || cfg.blue_team, 'blue');
    renderPresetLogo(el('presetRedLogo'), rMatch || cfg.red_team, 'red');
  }
}

async function fetchDiv2Teams() {
  populateTeamPresetSelects();
  try {
    const res = await fetch('/api/teams', { cache: 'no-store' });
    if (!res.ok) return;
    const data = await res.json();
    const list = Array.isArray(data) ? data : Array.isArray(data.teams) ? data.teams : null;
    if (list && list.length) {
      div2Teams = list;
      el('presetBlueSelect').dataset.count = '';
      el('presetRedSelect').dataset.count = '';
      const curCfg = client.lastGoodState?.config || null;
      populateTeamPresetSelects(curCfg);
      if (curCfg) renderLineupSubPickers(curCfg);
    }
  } catch {
    // Fallback list already hydrated
  }
}

function populateWatchDropdown(selectEl, roster, currentVal) {
  if (!selectEl) return;
  const roles = ['TOP', 'JG', 'MID', 'BOT', 'SUP'];
  const list = Array.isArray(roster) ? roster.filter(Boolean) : [];
  const cur = String(currentVal || '').trim();
  const sig = JSON.stringify([list, cur]);
  if (selectEl.dataset.sig === sig && selectEl.options.length > 0) return;
  selectEl.dataset.sig = sig;

  const opts = list.map((name, idx) => {
    const roleLbl = roles[idx] ? `${roles[idx]} · ` : '';
    return `<option value="${escapeHtml(name)}">${escapeHtml(roleLbl + name)}</option>`;
  });
  if (cur && !list.some((n) => n.toLowerCase() === cur.toLowerCase())) {
    opts.unshift(`<option value="${escapeHtml(cur)}">${escapeHtml(cur)}</option>`);
  }
  if (!opts.length) {
    opts.push('<option value="">— No roster —</option>');
  }
  selectEl.innerHTML = opts.join('');
  const matched = list.find((n) => cur && n.toLowerCase() === cur.toLowerCase());
  selectEl.value = matched || cur || list[2] || list[0] || '';
}

function applyTeamToForm(side, team) {
  if (!team) return;
  if (side === 'blue') {
    el('cfgBlueName').value = team.name || '';
    el('cfgBlueTag').value = team.tag || '';
    el('cfgBlueRoster').value = (team.roster || []).join(', ');
    populateWatchDropdown(el('cfgFeaturedBlue'), team.roster || [], (team.roster || [])[2] || '');
    renderPresetLogo(el('presetBlueLogo'), team, 'blue');
  } else {
    el('cfgRedName').value = team.name || '';
    el('cfgRedTag').value = team.tag || '';
    el('cfgRedRoster').value = (team.roster || []).join(', ');
    populateWatchDropdown(el('cfgFeaturedRed'), team.roster || [], (team.roster || [])[2] || '');
    renderPresetLogo(el('presetRedLogo'), team, 'red');
  }
}

const LINEUP_ROLES = ['TOP', 'JG', 'MID', 'BOT', 'SUP'];
const pendingCustomSub = { blue: null, red: null };

function openCustomSubBar(side, roleIdx) {
  pendingCustomSub[side] = roleIdx;
  const bar = el(`${side}CustomSubBar`);
  const roleEl = el(`${side}CustomSubRole`);
  const inp = el(`${side}CustomSubInput`);
  if (roleEl) roleEl.textContent = LINEUP_ROLES[roleIdx] || 'SUB';
  if (bar) bar.style.display = 'flex';
  if (inp) {
    inp.value = '';
    inp.focus();
  }
}

function closeCustomSubBar(side) {
  pendingCustomSub[side] = null;
  const bar = el(`${side}CustomSubBar`);
  if (bar) bar.style.display = 'none';
}

async function applyCustomSub(side) {
  const roleIdx = pendingCustomSub[side];
  const inp = el(`${side}CustomSubInput`);
  const name = String(inp?.value || '').trim();
  if (roleIdx === null || !name) {
    closeCustomSubBar(side);
    renderLineupSubPickers(client.lastGoodState?.config || null);
    return;
  }
  closeCustomSubBar(side);
  const roleLbl = LINEUP_ROLES[roleIdx] || `Slot ${roleIdx + 1}`;
  await cmd(
    'sub_player',
    { side, role_idx: roleIdx, player_name: name, persist: true },
    `Subbed in ${name} (${side.toUpperCase()} ${roleLbl})`
  );
}

function renderSideLineupSubPicker(side, team) {
  const box = el(`${side}LineupRows`);
  const resetBtn = el(side === 'blue' ? 'btnResetBlueRoster' : 'btnResetRedRoster');
  if (!box || !team) return;

  const preset = findTeamByTagOrName(team.tag) || findTeamByTagOrName(team.name);
  const roster = Array.isArray(team.roster) ? team.roster : [];
  const defaultStarters = Array.isArray(preset?.roster) ? preset.roster : roster;
  const activeSubs = team.active_subs && typeof team.active_subs === 'object' ? team.active_subs : {};

  // Merge official league subs + any custom stand-ins already on the team config
  const subSet = new Set();
  const subsList = [];
  for (const s of [...(preset?.subs || preset?.substitutes || []), ...(team.substitutes || [])]) {
    const clean = String(s || '').trim();
    if (clean && !subSet.has(clean.toLowerCase())) {
      subSet.add(clean.toLowerCase());
      subsList.push(clean);
    }
  }

  const hasAnySub = Object.keys(activeSubs).length > 0;
  if (resetBtn) resetBtn.style.display = hasAnySub ? '' : 'none';

  const sig = JSON.stringify([side, team.tag, roster.slice(0, 5), subsList, activeSubs, defaultStarters.slice(0, 5)]);
  if (box.dataset.sig === sig && box.children.length === 5) return;
  // Don't interrupt user while a lineup select inside this box is focused
  if (box.contains(document.activeElement)) return;
  box.dataset.sig = sig;

  const rowsHtml = LINEUP_ROLES.map((roleLbl, idx) => {
    const current = String(roster[idx] || defaultStarters[idx] || `Player ${idx + 1}`).trim();
    const starter = String(activeSubs[String(idx)] || defaultStarters[idx] || current).trim();
    const isSubbed = Boolean(activeSubs[String(idx)]) || (starter && current.toLowerCase() !== starter.toLowerCase());

    const usedLow = new Set();
    const opts = [];

    // 1. Official starter for this role
    if (starter) {
      usedLow.add(starter.toLowerCase());
      opts.push(
        `<option value="${escapeHtml(starter)}"${current.toLowerCase() === starter.toLowerCase() ? ' selected' : ''}>${escapeHtml(starter)} (Starter)</option>`
      );
    }

    // 2. If current player is an emergency sub not yet in subsList/starter, show it first so select displays cleanly
    if (current && !usedLow.has(current.toLowerCase()) && !subsList.some((s) => s.toLowerCase() === current.toLowerCase())) {
      usedLow.add(current.toLowerCase());
      opts.push(`<option value="${escapeHtml(current)}" selected>SUB · ${escapeHtml(current)}</option>`);
    }

    // 3. Official team substitutes
    const subOpts = [];
    for (const s of subsList) {
      if (usedLow.has(s.toLowerCase())) continue;
      usedLow.add(s.toLowerCase());
      subOpts.push(
        `<option value="${escapeHtml(s)}"${current.toLowerCase() === s.toLowerCase() ? ' selected' : ''}>SUB · ${escapeHtml(s)}</option>`
      );
    }
    if (subOpts.length) {
      opts.push(`<optgroup label="Team Substitutes">${subOpts.join('')}</optgroup>`);
    }

    // 4. Other starters on this team (quick role-swap)
    const swapOpts = [];
    defaultStarters.forEach((mate, mIdx) => {
      const mClean = String(mate || '').trim();
      if (!mClean || mIdx === idx || usedLow.has(mClean.toLowerCase())) return;
      usedLow.add(mClean.toLowerCase());
      swapOpts.push(
        `<option value="${escapeHtml(mClean)}"${current.toLowerCase() === mClean.toLowerCase() ? ' selected' : ''}>${escapeHtml(mClean)} (${LINEUP_ROLES[mIdx]})</option>`
      );
    });
    if (swapOpts.length) {
      opts.push(`<optgroup label="Role Swap (Teammates)">${swapOpts.join('')}</optgroup>`);
    }

    // 5. Custom / emergency stand-in option
    opts.push('<option value="__custom__">+ Custom / Stand-in Sub…</option>');

    return `
      <div class="lineup-row${isSubbed ? ' is-sub' : ''}">
        <span class="sub-role-chip">${roleLbl}</span>
        <select data-sub-side="${side}" data-sub-role="${idx}" aria-label="${side} ${roleLbl} player">${opts.join('')}</select>
        ${isSubbed ? '<span class="sub-badge" title="Substitute active">SUB</span>' : ''}
      </div>
    `;
  }).join('');

  box.innerHTML = rowsHtml;
  box.querySelectorAll('select[data-sub-side]').forEach((sel) => {
    sel.addEventListener('change', () => {
      const s = sel.dataset.subSide;
      const rIdx = Number(sel.dataset.subRole);
      const val = sel.value;
      if (val === '__custom__') {
        openCustomSubBar(s, rIdx);
        return;
      }
      closeCustomSubBar(s);
      const rLbl = LINEUP_ROLES[rIdx] || `Slot ${rIdx + 1}`;
      cmd(
        'sub_player',
        { side: s, role_idx: rIdx, player_name: val, persist: true },
        `${s.toUpperCase()} ${rLbl} → ${val}`
      );
    });
  });
}

function renderLineupSubPickers(cfg) {
  if (!cfg) return;
  renderSideLineupSubPicker('blue', cfg.blue_team);
  renderSideLineupSubPicker('red', cfg.red_team);
}

async function applyTeamPresetSelection(changedSide = null, swap = false) {
  const blueSel = el('presetBlueSelect');
  const redSel = el('presetRedSelect');
  const blueTag = blueSel?.value || '';
  const redTag = redSel?.value || '';
  const blueTeam = findTeamByTagOrName(blueTag);
  const redTeam = findTeamByTagOrName(redTag);

  if (swap) {
    await cmd('swap_sides', { persist: true }, 'Swapped Blue & Red Sides');
    return;
  }

  if (blueTeam && changedSide === 'blue') applyTeamToForm('blue', blueTeam);
  if (redTeam && changedSide === 'red') applyTeamToForm('red', redTeam);

  const side = changedSide === 'red' ? 'red' : 'blue';
  const tag = side === 'blue' ? blueTag : redTag;
  const teamObj = side === 'blue' ? blueTeam : redTeam;
  if (!tag) return;

  const label = `${side === 'blue' ? 'Blue' : 'Red'} Team → ${teamObj?.name || tag}`;
  const res = await cmd('load_team_preset', { side, tag, persist: true }, label);

  if (res && res.ok === false && teamObj) {
    const patch = {
      [side === 'blue' ? 'blue_team' : 'red_team']: {
        name: teamObj.name,
        tag: teamObj.tag,
        logo_url: teamObj.logo_url || null,
        color: teamObj.color || (side === 'blue' ? '#2B7FFF' : '#EE3E54'),
        roster: teamObj.roster || [],
        substitutes: teamObj.subs || [],
        active_subs: {},
      },
    };
    await cmd('update_config', { config: patch, persist: true }, label);
  }
}

/* ==========================================================================
   AUTO-CAMERA OBSERVER (F7) RENDERER & CONTROLS
   ========================================================================== */
function renderAutoCamera(camera, frame, cfg) {
  const cam = camera || {};
  const enabled = cam.enabled !== undefined ? Boolean(cam.enabled) : isFeatureEnabled(cfg, 'auto_camera');
  lastCameraEnabled = enabled;
  lastCameraMode = cam.mode || 'free_centroid';
  const isRiotDirected = cam.mode === 'riot_directed';
  const yieldRem = Number(cam.yield_remaining_s || 0);
  const isYielded = enabled && !isRiotDirected && (cam.mode === 'manual_yield' || yieldRem > 0.1);
  const apiConn = Boolean(cam.replay_api_connected);

  // Status Pill
  const stPill = el('camStatusPill');
  const stTxt = el('camStatusTxt');
  if (stPill && stTxt) {
    if (isRiotDirected) {
      stPill.className = 'st-pill warn';
      stTxt.textContent = 'RIOT DIRECTED FALLBACK';
    } else if (!enabled) {
      stPill.className = 'st-pill err';
      stTxt.textContent = 'DISABLED';
    } else if (isYielded) {
      stPill.className = 'st-pill warn';
      stTxt.textContent = `YIELDED TO MOUSE (${Math.ceil(yieldRem)}s)`;
    } else {
      stPill.className = 'st-pill ok';
      stTxt.textContent = 'ACTIVE';
    }
  }

  const cardEl = document.querySelector('.autocam-card');
  if (cardEl) cardEl.classList.toggle('riot-directed', isRiotDirected);

  // Riot /replay/render Connection LED
  const apiPill = el('camApiPill');
  const apiTxt = el('camApiTxt');
  if (apiPill && apiTxt) {
    apiPill.className = `st-pill ${apiConn ? 'ok' : 'warn'}`;
    apiTxt.textContent = apiConn ? 'REPLAY API LIVE' : 'REPLAY API STANDBY';
  }

  // Focused target card
  const focusName = cam.target_name || null;
  const focusChamp = cam.target_champ || null;
  const focusRole = cam.target_role ? roleShort(cam.target_role) : '';
  const portEl = el('camFocusPort');
  if (portEl) {
    const portSig = isRiotDirected ? 'riot_directed' : focusChamp || 'none';
    if (portEl.dataset.sig !== portSig) {
      portEl.dataset.sig = portSig;
      portEl.innerHTML = isRiotDirected
        ? '⚠'
        : focusChamp
        ? safeImgHtml(champIconUrl(focusChamp), focusChamp)
        : '🎥';
    }
  }

  el('camDwellTxt').textContent = isRiotDirected ? 'RIOT CLIENT' : `${Number(cam.dwell_s || 0).toFixed(1)}s DWELL`;
  el('camFocusTarget').textContent = isRiotDirected
    ? 'Riot Directed Camera Active'
    : focusName
    ? `${focusName}${focusChamp ? ` (${focusChamp})` : ''}${focusRole ? ` · ${focusRole}` : ''}`
    : enabled
    ? 'Scanning Summoner’s Rift...'
    : 'Auto-Camera Paused (F7 to Resume)';
  el('camFocusReason').textContent = isRiotDirected
    ? cam.reason || 'Emergency fallback active — Riot client automatic camera is controlling the view'
    : cam.reason || (enabled ? 'Auto-Camera armed' : 'Auto-Camera disabled');

  // Toggle & Mode buttons
  const togBtn = el('btnCamToggle');
  if (togBtn) {
    togBtn.textContent = isRiotDirected
      ? '🎥 Resume Worlds Cam (F7)'
      : enabled
      ? '🎥 Auto-Camera: ON (F7)'
      : '🎥 Auto-Camera: OFF (F7)';
    togBtn.className = `btn ${enabled && !isRiotDirected ? 'btn-primary' : isRiotDirected ? 'btn-gold' : 'btn-danger'}`;
  }

  const riotBtn = el('btnCamRiotDirected');
  if (riotBtn) {
    riotBtn.classList.toggle('is-active', isRiotDirected);
    riotBtn.textContent = isRiotDirected
      ? '⚠ Riot Directed: ON'
      : '⚠ Riot Directed (Emergency)';
  }

  const activeMode = cam.mode === 'free_centroid' ? 'free_centroid' : 'champion_lock';
  document.querySelectorAll('[data-cam-mode]').forEach((btn) => {
    btn.classList.toggle('active-override', enabled && !isYielded && !isRiotDirected && btn.dataset.camMode === activeMode);
  });

  // 10 Clickable Player Quick-Focus Chips (5 Blue + 5 Red)
  const chipsContainer = el('camPlayerChips');
  if (!chipsContainer) return;
  const players = Array.isArray(frame?.players) && frame.players.length
    ? frame.players
    : [
        ...(cfg.blue_team?.roster || []).slice(0, 5).map((nm, i) => ({
          team: 'blue',
          role: ['TOP', 'JUNGLE', 'MIDDLE', 'BOTTOM', 'UTILITY'][i],
          display_name: nm,
          champion: '',
          is_dead: false,
        })),
        ...(cfg.red_team?.roster || []).slice(0, 5).map((nm, i) => ({
          team: 'red',
          role: ['TOP', 'JUNGLE', 'MIDDLE', 'BOTTOM', 'UTILITY'][i],
          display_name: nm,
          champion: '',
          is_dead: false,
        })),
      ];

  const scores = cam.interest_scores || {};
  const focusedLow = String(focusName || '').toLowerCase();
  const chipsSig = JSON.stringify([
    focusedLow,
    players.map((p) => [p.team, p.display_name, p.champion, p.role, Boolean(p.is_dead), scores[p.display_name] ?? 0]),
  ]);

  if (chipsContainer.dataset.sig !== chipsSig) {
    chipsContainer.dataset.sig = chipsSig;
    const renderCol = (side) =>
      `<div class="cam-chip-col">${players
        .filter((p) => p.team === side)
        .slice(0, 5)
        .map((p) => {
          const name = p.display_name || p.riot_id || 'Player';
          const shortName = String(name).split('#')[0];
          const isFocused = focusedLow && (shortName.toLowerCase() === focusedLow || String(name).toLowerCase() === focusedLow);
          const sc = scores[p.display_name] ?? scores[shortName];
          return `
            <button class="cam-player-chip ${side} ${isFocused ? 'focused' : ''} ${p.is_dead ? 'dead' : ''}" data-focus-player="${escapeHtml(shortName)}" type="button">
              <div class="cam-chip-port">${p.champion ? safeImgHtml(champIconUrl(p.champion, p.champion_key), p.champion) : `<span class="icon-fallback" style="width:100%;height:100%;font-size:10px;">${escapeHtml(roleShort(p.role))}</span>`}</div>
              <div class="cam-chip-info">
                <div class="cam-chip-name">${escapeHtml(shortName)}</div>
                <div class="cam-chip-sub">${escapeHtml(roleShort(p.role))}${p.champion ? ` · ${escapeHtml(p.champion)}` : ''}${p.is_dead ? ' · DEAD' : ''}</div>
              </div>
              ${sc != null ? `<span class="cam-chip-score tabular">${Number(sc).toFixed(1)}</span>` : ''}
            </button>
          `;
        })
        .join('')}</div>`;

    chipsContainer.innerHTML = renderCol('blue') + renderCol('red');
    chipsContainer.querySelectorAll('[data-focus-player]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const target = btn.dataset.focusPlayer;
        cmd('camera_control', { focus_player: target }, `Camera Lock → ${target}`);
      });
    });
  }
}

/* ==========================================================================
   VDO.NINJA LINKS & CHAPTERS
   ========================================================================== */
async function refreshVdoLinks() {
  const listEl = el('vdoUrlList');
  if (!listEl) return;
  try {
    const res = await fetch('/api/vdo-links', { cache: 'no-store' });
    if (!res.ok) return;
    const data = await res.json();
    const casters = Array.isArray(data.casters) ? data.casters : [];
    const rows = [];
    if (casters[1]) {
      rows.push({ label: 'Co-Caster Invite', url: casters[1].invite_push_url });
      rows.push({ label: 'Co-Caster OBS View', url: casters[1].obs_view_url });
    }
    if (casters[0]) {
      rows.push({ label: 'Caster 1 OBS View', url: casters[0].obs_view_url });
    }
    if (data.director_url) {
      rows.push({ label: 'VDO Director Room', url: data.director_url });
    }
    listEl.innerHTML = rows
      .map(
        (r, i) => `
        <div class="vdo-url-row">
          <span class="lbl">${escapeHtml(r.label)}</span>
          <code title="${escapeHtml(r.url)}">${escapeHtml(r.url)}</code>
          <button class="btn" data-copy-idx="${i}" type="button" style="padding:4px 10px;font-size:11px;">Copy</button>
        </div>
      `
      )
      .join('');
    listEl.querySelectorAll('[data-copy-idx]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const item = rows[Number(btn.dataset.copyIdx)];
        if (item) copyText(item.url, item.label);
      });
    });
  } catch {
    // Endpoint may not be up yet during early boot
  }
}

function renderChapters(chapters) {
  const list = Array.isArray(chapters) && chapters.length ? chapters : DEFAULT_CHAPTERS;
  const grid = el('chapterGrid');
  if (grid.dataset.count === String(list.length)) return;
  grid.dataset.count = String(list.length);
  grid.innerHTML = list
    .map((c) => {
      const id = c.id || c.name || '';
      const label = c.label || c.title || id.replace(/_/g, ' ');
      const sub = c.sub || (c.t_game_s != null ? fmtClock(c.t_game_s) : '');
      return `
        <button class="btn chapter-btn" data-chapter="${escapeHtml(id)}" type="button">
          <span class="ct">${escapeHtml(label)}</span>
          <span class="cs tabular">${escapeHtml(sub)}</span>
        </button>
      `;
    })
    .join('');

  grid.querySelectorAll('[data-chapter]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const ch = btn.dataset.chapter;
      cmd('sim_control', { op: 'seek_chapter', chapter: ch }, `Jumped to ${ch}`);
    });
  });
}

function setInputSafe(id, val) {
  const node = el(id);
  if (!node || document.activeElement === node || node.dataset.dirty === '1') return;
  const nextVal = String(val ?? '');
  if (node.value !== nextVal) node.value = nextVal;
}

async function refreshObsInputs(preferredSource = null) {
  const sel = el('obsCam1Select');
  if (!sel) return;
  try {
    const res = await fetch('/api/obs/inputs', { cache: 'no-store' });
    if (!res.ok) return;
    const data = await res.json();
    const inputs = Array.isArray(data.inputs) ? data.inputs : [];
    const currentChoice =
      preferredSource ||
      (sel.dataset.dirty === '1' ? sel.value : '') ||
      data.caster1_obs_source ||
      sel.value ||
      '';
    const sorted = [...inputs].sort((a, b) => Number(Boolean(b.is_camera)) - Number(Boolean(a.is_camera)));
    const sig = JSON.stringify([Boolean(data.connected), currentChoice, sorted.map((x) => [x.name, Boolean(x.is_camera)])]);
    if (sig === lastObsInputsSig && sel.options.length > 1) return;
    lastObsInputsSig = sig;

    const opts = [];
    if (!sorted.length) {
      opts.push(`<option value="">${data.connected ? '— No OBS inputs found —' : '— Connect OBS to list cameras —'}</option>`);
    } else {
      opts.push('<option value="">— Select Caster 1 OBS Webcam —</option>');
      for (const inp of sorted) {
        const nm = String(inp.name || '').trim();
        if (!nm) continue;
        const prefix = inp.is_camera ? '📷 ' : '';
        opts.push(`<option value="${escapeHtml(nm)}">${prefix}${escapeHtml(nm)}</option>`);
      }
    }
    if (currentChoice && !sorted.some((x) => String(x.name || '') === currentChoice)) {
      opts.push(`<option value="${escapeHtml(currentChoice)}">📷 ${escapeHtml(currentChoice)} (saved)</option>`);
    }
    sel.innerHTML = opts.join('');
    if (currentChoice) sel.value = currentChoice;
  } catch {
    // Endpoint may not be up during early boot
  }
}

function renderDraftSyncStatus(state) {
  const badge = el('draftSyncBadge');
  const errEl = el('draftSyncError');
  if (!badge) return;

  const cfg = state.config || {};
  const ds = cfg.draft_source || {};
  const status = state.draft_status || {};
  const healthDrafter = state.health?.drafter || {};
  const urlSet = Boolean(String(ds.drafter_lol_url || cfg.draft_url || '').trim());
  const connected = Boolean(status.connected || healthDrafter.status === 'ok');
  const lastErr = String(status.last_error || healthDrafter.error || '').trim();
  const activeIdx = Number(status.active_game_index || 0);
  const totalGames = Number(status.total_games || 0);
  const tier = String(status.active_tier || '').trim();

  if (connected) {
    badge.className = 'draft-sync-badge ok';
    const gameTxt = totalGames > 0 && activeIdx > 0 ? ` · GAME ${activeIdx}/${totalGames}` : '';
    badge.textContent = `● SYNCED${gameTxt}`;
    badge.title = [status.series_slug, tier ? `Tier: ${tier}` : ''].filter(Boolean).join(' · ') || 'Drafter.lol connected';
  } else if (lastErr) {
    badge.className = 'draft-sync-badge err';
    badge.textContent = '✕ SYNC ERROR';
    badge.title = lastErr;
  } else if (urlSet) {
    badge.className = 'draft-sync-badge warn';
    badge.textContent = '◌ WAITING FOR DRAFT';
    badge.title = ds.drafter_lol_url || '';
  } else {
    badge.className = 'draft-sync-badge idle';
    badge.textContent = '○ NO LINK SET';
    badge.title = 'Paste a drafter.lol series or room URL and click Sync Draft';
  }

  if (errEl) {
    if (lastErr && !connected) {
      errEl.style.display = 'block';
      errEl.textContent = `Drafter.lol: ${lastErr}`;
    } else {
      errEl.style.display = 'none';
      errEl.textContent = '';
    }
  }
}

function setNextStepBanner({ tone, badge, title, sub, primary, secondary }) {
  const banner = el('nextStepBanner');
  if (!banner) return;
  banner.className = `next-step-banner tone-${tone || 'info'}`;
  if (el('nextStepBadge')) el('nextStepBadge').textContent = badge || 'NEXT STEP';
  if (el('nextStepTitle')) el('nextStepTitle').textContent = title || '';
  if (el('nextStepSub')) el('nextStepSub').textContent = sub || '';

  const pBtn = el('btnNextStepPrimary');
  const sBtn = el('btnNextStepSecondary');
  if (pBtn) {
    if (primary && primary.label) {
      pBtn.style.display = 'inline-flex';
      pBtn.textContent = primary.label;
      pBtn.className = `btn ${primary.cls || 'btn-primary'}`;
      nextStepPrimaryHandler = primary.onClick;
    } else {
      pBtn.style.display = 'none';
      nextStepPrimaryHandler = null;
    }
  }
  if (sBtn) {
    if (secondary && secondary.label) {
      sBtn.style.display = 'inline-flex';
      sBtn.textContent = secondary.label;
      sBtn.className = `btn ${secondary.cls || 'btn-gold'}`;
      nextStepSecondaryHandler = secondary.onClick;
    } else {
      sBtn.style.display = 'none';
      nextStepSecondaryHandler = null;
    }
  }
}

function renderNextStepBanner(state) {
  const cfg = state.config || {};
  const showFlow = state.show_flow || {};
  const obs = state.obs_status || {};
  const draft = state.draft || {};
  const draftStatus = state.draft_status || {};
  const frame = state.frame || {};
  const phase = String(showFlow.phase || 'pregame');
  const gameNum = Number(cfg.game_number || 1);
  const fmt = String(cfg.series_format || 'BO3').toUpperCase();
  const need = fmt === 'BO5' ? 3 : fmt === 'BO1' ? 1 : 2;
  const bTag = cfg.blue_team?.tag || 'BLU';
  const rTag = cfg.red_team?.tag || 'RED';
  const bScore = Number(cfg.blue_team?.series_score || 0);
  const rScore = Number(cfg.red_team?.series_score || 0);
  const seriesOver = bScore >= need || rScore >= need;
  const urlSet = Boolean(String(cfg.draft_source?.drafter_lol_url || cfg.draft_url || '').trim());
  const draftConnected = Boolean(draftStatus.connected);
  const replaysOn = isFeatureEnabled(cfg, 'instant_replays');

  // 1. Live mode with OBS disconnected
  if (state.mode === 'live' && !obs.connected && !obs.mock) {
    setNextStepBanner({
      tone: 'warn',
      badge: 'OBS OFFLINE',
      title: 'Open OBS Studio & Enable WebSocket',
      sub: 'OBS is disconnected — open OBS (Tools → WebSocket Server Settings) so scenes, cameras, and replays run automatically.',
      primary: { label: '↻ Check OBS', cls: 'btn-gold', onClick: () => refreshObsInputs() },
    });
    return;
  }

  // 2. OBS connected but Replay Buffer OFF (needed for real video replays & montage clips)
  if (
    obs.connected &&
    obs.replay_buffer_active === false &&
    replaysOn &&
    ['pregame', 'draft', 'loading', 'live'].includes(phase)
  ) {
    setNextStepBanner({
      tone: 'warn',
      badge: 'REPLAY BUFFER OFF',
      title: 'Start OBS Replay Buffer for Video Highlights & Replays',
      sub: 'Replay Buffer is currently stopped — start it with one click so Instant Replays and Post-Game Montage play real MP4 clips.',
      primary: {
        label: '● Start Replay Buffer',
        cls: 'btn-gold',
        onClick: () => cmd('start_replay_buffer', {}, 'Started OBS Replay Buffer ✓'),
      },
    });
    return;
  }

  // 3. Phase-specific guided guidance
  if (phase === 'pregame') {
    setNextStepBanner({
      tone: 'info',
      badge: `PRE-GAME · GAME ${gameNum}`,
      title: draftConnected
        ? `Drafter.lol Synced — Ready for Game ${gameNum} Draft`
        : `Paste Drafter.lol Link & Sync Draft for Game ${gameNum}`,
      sub: draftConnected
        ? `${bTag} vs ${rTag} (${fmt}) · Overlay auto-cuts when picks/bans begin, or click Start Draft now.`
        : 'Select Blue/Red teams below, paste your Drafter.lol link & click Sync Draft — or click Go to Draft manually.',
      primary: {
        label: `▶ Go to Game ${gameNum} Draft`,
        cls: 'btn-primary',
        onClick: () => cmd('set_show_phase', { phase: 'draft' }, `Switched to Game ${gameNum} Draft`),
      },
    });
    return;
  }

  if (phase === 'awaiting_next_draft') {
    const nextG = Number(showFlow.next_game_number || gameNum + 1);
    setNextStepBanner({
      tone: 'info',
      badge: seriesOver ? 'SERIES COMPLETE' : `UP NEXT · GAME ${nextG}`,
      title: seriesOver
        ? `Series Complete (${bTag} ${bScore}–${rScore} ${rTag})`
        : draftConnected
        ? `Listening for Game ${nextG} Draft on Drafter.lol`
        : `Ready for Game ${nextG} — Paste Next Draft Link or Start Draft`,
      sub: seriesOver
        ? 'Wrap up on the Post-Match Desk or switch to Break when finished.'
        : 'Overlay auto-transitions when the next draft room begins, or click Start Next Draft now.',
      primary: seriesOver
        ? { label: '☕ Switch to Break', cls: 'btn-gold', onClick: () => cmd('set_show_phase', { phase: 'break' }, 'Switched to Break') }
        : { label: `▶ Start Game ${nextG} Draft`, cls: 'btn-primary', onClick: () => cmd('start_next_draft', {}, `Started Game ${nextG} Draft`) },
      secondary: seriesOver ? null : { label: '☕ Start Break', cls: 'btn-gold', onClick: () => cmd('set_show_phase', { phase: 'break' }, 'Break Active · Mics Muted') },
    });
    return;
  }

  if (phase === 'draft') {
    if (draft.phase === 'COMPLETE') {
      setNextStepBanner({
        tone: 'auto',
        badge: 'DRAFT COMPLETE',
        title: 'All 10 Champions Locked — Moving to Loading Screen',
        sub: 'Auto-advances to Loading screen for spectator delay, or click Go to Loading now.',
        primary: { label: '▶ Go to Loading', cls: 'btn-primary', onClick: () => cmd('set_show_phase', { phase: 'loading' }, 'Switched to Loading Screen') },
      });
    } else if (draftStatus.last_error && !draftConnected) {
      setNextStepBanner({
        tone: 'warn',
        badge: 'DRAFT SYNC ERROR',
        title: 'Drafter.lol Could Not Sync — Re-Paste Link or Use Manual Draft',
        sub: String(draftStatus.last_error),
        primary: {
          label: '🔄 Retry Draft Sync',
          cls: 'btn-gold',
          onClick: () =>
            cmd(
              'set_draft_source',
              { mode: el('dsMode')?.value || 'auto', drafter_lol_url: el('dsUrl')?.value.trim() || '' },
              'Retrying Drafter.lol Sync'
            ),
        },
      });
    } else {
      setNextStepBanner({
        tone: draftConnected ? 'auto' : 'info',
        badge: draftConnected ? `DRAFT AUTO-SYNC · G${gameNum}` : `DRAFT · GAME ${gameNum}`,
        title: draftConnected ? 'ALL SYSTEMS AUTO — CAST THE DRAFT' : 'Draft Active — Paste Drafter.lol Link for Live Sync',
        sub: draftConnected
          ? `Connected to Drafter.lol (${bTag} vs ${rTag}) · Picks, bans & fearless pool update automatically.`
          : urlSet
          ? 'Waiting for Drafter.lol room activity (or League Client champ select).'
          : 'Paste your Drafter.lol link below & click Sync Draft, or open Advanced → Manual Draft.',
        primary: draftConnected
          ? null
          : { label: '▶ Go to Loading', cls: 'btn-primary', onClick: () => cmd('set_show_phase', { phase: 'loading' }, 'Switched to Loading Screen') },
      });
    }
    return;
  }

  if (phase === 'loading') {
    const remS = state.loading?.delay_remaining_s ?? showFlow.phase_remaining_s ?? 0;
    setNextStepBanner({
      tone: 'auto',
      badge: 'LOADING · AUTO-LIVE',
      title: `Waiting for Live Spectator Stream · ${fmtClock(remS)}`,
      sub: `${bTag} vs ${rTag} (Game ${gameNum}) · Auto-cuts to Live overlay the moment Summoner’s Rift loads.`,
      primary: { label: '▶ Cut to Live Now', cls: 'btn-primary', onClick: () => cmd('set_show_phase', { phase: 'live' }, 'Cut to Live Overlay') },
    });
    return;
  }

  if (phase === 'live') {
    const clk = fmtClock(frame.t_game_s || 0);
    setNextStepBanner({
      tone: 'auto',
      badge: `✓ LIVE · GAME ${gameNum}`,
      title: 'ALL SYSTEMS AUTO — JUST CAST',
      sub: `${bTag} ${bScore}–${rScore} ${rTag} (${fmt}) · Clock ${clk} · Hotkeys: F7 Auto-Cam · F9 Veto Replay · F10 Force Replay.`,
      primary: null,
    });
    return;
  }

  if (phase === 'break') {
    setNextStepBanner({
      tone: 'warn',
      badge: showFlow.break_mics_muted ? '☕ BREAK · MICS MUTED' : '☕ BREAK ACTIVE',
      title: 'On Break — Stream Playing Creator-Safe Music (No Cams)',
      sub: 'Click Resume Pre-Game Desk or Start Next Draft when you are back at your mic (auto-unmutes).',
      primary: { label: '▶ Resume Desk', cls: 'btn-primary', onClick: () => cmd('set_show_phase', { phase: 'pregame' }, 'Resumed Pre-Game Desk') },
      secondary: seriesOver ? null : { label: '▶ Start Next Draft', cls: 'btn-gold', onClick: () => cmd('start_next_draft', {}, 'Started Next Game Draft') },
    });
    return;
  }

  // Post-game phases (debrief / montage / breakdown)
  const pgLabel = phase.replace('postgame_', '').toUpperCase();
  const nextG = Number(showFlow.next_game_number || gameNum + 1);
  setNextStepBanner({
    tone: 'info',
    badge: `POST-GAME · ${pgLabel}`,
    title: seriesOver
      ? `Post-Game ${pgLabel} Running — Series Decided (${bTag} ${bScore}–${rScore} ${rTag})`
      : `Post-Game ${pgLabel} Auto-Running — Break or Prep Game ${nextG} Anytime`,
    sub: 'Debrief → Highlights Montage → Breakdown Slides cycle automatically with timers.',
    primary: { label: '☕ Start Break (Mute Mics)', cls: 'btn-gold', onClick: () => cmd('set_show_phase', { phase: 'break' }, 'Break Active · Mics Muted') },
    secondary: seriesOver ? null : { label: `▶ Game ${nextG} Draft`, cls: 'btn-primary', onClick: () => cmd('start_next_draft', {}, `Started Game ${nextG} Draft`) },
  });
}

function hydrateConfigForm(cfg) {
  if (!cfg) return;
  const sig = JSON.stringify([
    cfg.league_name,
    cfg.series_format,
    cfg.game_number,
    cfg.first_pick_side,
    cfg.featured_player,
    cfg.featured_player_blue,
    cfg.featured_player_red,
    cfg.blue_team?.name,
    cfg.blue_team?.tag,
    cfg.blue_team?.series_score,
    cfg.blue_team?.roster,
    cfg.blue_team?.substitutes,
    cfg.blue_team?.active_subs,
    cfg.red_team?.name,
    cfg.red_team?.tag,
    cfg.red_team?.series_score,
    cfg.red_team?.roster,
    cfg.red_team?.substitutes,
    cfg.red_team?.active_subs,
    cfg.postgame_timing,
    cfg.draft_source,
    cfg.caster_setup,
    cfg.spectator?.enable_screen_cv,
  ]);
  if (sig === lastConfigSig) return;
  const firstRun = !lastConfigSig;
  lastConfigSig = sig;

  setInputSafe('cfgLeague', cfg.league_name || '');
  setInputSafe('cfgFormat', cfg.series_format || 'BO3');
  setInputSafe('cfgGameNum', cfg.game_number ?? 1);
  setInputSafe('cfgBlueName', cfg.blue_team?.name || 'Blue Team');
  setInputSafe('cfgBlueTag', cfg.blue_team?.tag || 'BLU');
  setInputSafe('cfgRedName', cfg.red_team?.name || 'Red Team');
  setInputSafe('cfgRedTag', cfg.red_team?.tag || 'RED');
  setInputSafe('cfgBlueScore', cfg.blue_team?.series_score ?? 0);
  setInputSafe('cfgRedScore', cfg.red_team?.series_score ?? 0);
  setInputSafe('cfgFirstPick', cfg.first_pick_side || 'blue');
  const bRoster = cfg.blue_team?.roster || [];
  const rRoster = cfg.red_team?.roster || [];
  populateWatchDropdown(el('cfgFeaturedBlue'), bRoster, cfg.featured_player_blue || bRoster[2] || '');
  populateWatchDropdown(el('cfgFeaturedRed'), rRoster, cfg.featured_player_red || cfg.featured_player || rRoster[2] || '');
  setInputSafe('cfgBlueRoster', bRoster.join(', '));
  setInputSafe('cfgRedRoster', rRoster.join(', '));

  const timing = cfg.postgame_timing || {};
  setInputSafe('cfgDelayS', timing.spectator_delay_s ?? 180);
  setInputSafe('cfgDebriefS', timing.debrief_duration_s ?? 120);
  setInputSafe('cfgBreakdownS', timing.breakdown_duration_s ?? 120);
  setInputSafe('cfgSlideS', timing.breakdown_slide_duration_s ?? 20);

  const cvEl = el('cfgEnableScreenCv');
  if (cvEl && document.activeElement !== cvEl) {
    cvEl.checked = Boolean(cfg.spectator?.enable_screen_cv);
  }

  const ds = cfg.draft_source || {};
  setInputSafe('dsMode', ds.mode || 'auto');
  setInputSafe('dsUrl', ds.drafter_lol_url || cfg.draft_url || '');

  const cs = cfg.caster_setup || {};
  const casters = Array.isArray(cs.casters) ? cs.casters : [];
  setInputSafe('cam1NameIn', casters[0]?.name || 'Caster 1');
  setInputSafe('cam1HandleIn', casters[0]?.handle || '');
  setInputSafe('cam2NameIn', casters[1]?.name || 'Co-Caster');
  setInputSafe('cam2HandleIn', casters[1]?.handle || '@cocaster');
  setInputSafe('vdoRoomIn', cs.vdo_ninja_room || 'shark-dk-cast');
  if (cs.caster1_obs_source) setInputSafe('obsCam1Select', cs.caster1_obs_source);
  if (document.activeElement !== el('chkDraftCams')) {
    el('chkDraftCams').checked = cs.show_cams_in_draft !== false;
  }
  if (el('chkBreakdownCams') && document.activeElement !== el('chkBreakdownCams')) {
    el('chkBreakdownCams').checked = cs.show_cams_in_breakdown !== false;
  }

  populateTeamPresetSelects(cfg);
  renderLineupSubPickers(cfg);
  if (firstRun) {
    refreshVdoLinks();
    refreshObsInputs(cs.caster1_obs_source || null);
  }
}

/* ==========================================================================
   BROADCAST MUSIC ENGINE RENDERER
   ========================================================================== */
function renderMusicControls(music) {
  const m = music || {};
  const enabled = m.enabled !== false;
  const muted = Boolean(m.muted);
  const bucket = String(m.active_bucket || 'none');
  const silverActive = Boolean(m.silver_scrapes_active);
  const silverForced = Boolean(m.silver_scrapes_forced);
  const volPct = Math.round(Math.max(0, Math.min(1, Number(m.volume ?? 0.35))) * 100);
  const tracks = m.tracks || {};
  const fallbacks = m.fallback_urls || {};

  lastMusicMuted = muted;
  lastSilverForced = silverForced;

  const totalLocal = ['break', 'draft', 'postgame', 'silver_scrapes'].reduce(
    (sum, k) => sum + (Array.isArray(tracks[k]) ? tracks[k].length : 0),
    0
  );
  const hasAnyFallback = Object.values(fallbacks).some((v) => Boolean(String(v || '').trim()));

  const bar = el('musicBar');
  if (bar) bar.classList.toggle('silver-scrapes', silverActive || silverForced);

  const pill = el('musicBucketPill');
  if (pill) {
    if (!enabled || muted) {
      pill.className = 'music-bucket-pill idle';
      pill.textContent = muted ? '🔇 MUTED' : 'MUSIC OFF';
    } else if (silverActive || bucket === 'silver_scrapes') {
      pill.className = 'music-bucket-pill silver';
      pill.textContent = '🔥 SILVER SCRAPES';
    } else if (bucket === 'none') {
      pill.className = 'music-bucket-pill idle';
      pill.textContent = 'FADE OUT · LIVE';
    } else {
      const labelMap = { break: 'BREAK / DESK', draft: 'DRAFT', postgame: 'POST-GAME' };
      pill.className = 'music-bucket-pill';
      pill.textContent = labelMap[bucket] || bucket.toUpperCase();
    }
  }

  const nowEl = el('musicNowPlaying');
  if (nowEl) {
    if (m.current_track) {
      nowEl.textContent = m.current_track;
    } else if (totalLocal === 0 && !hasAnyFallback) {
      nowEl.textContent = 'Drop MP3s into music/ or set fallback URL';
    } else if (bucket === 'none' || muted) {
      nowEl.textContent = muted ? 'Muted — click Unmute to resume' : 'Auto-faded out during live gameplay';
    } else {
      nowEl.textContent = `Ready (${totalLocal} local tracks loaded)`;
    }
  }

  const muteBtn = el('btnMusicMute');
  if (muteBtn) {
    muteBtn.textContent = muted ? '🔇 Unmute' : '🔊 Mute';
    muteBtn.classList.toggle('btn-danger', muted);
  }

  const volSlider = el('musicVolSlider');
  if (volSlider && document.activeElement !== volSlider) {
    volSlider.value = String(volPct);
  }
  if (el('musicVolVal')) el('musicVolVal').textContent = `${volPct}%`;

  const ssBtn = el('btnSilverScrapes');
  if (ssBtn) {
    ssBtn.classList.toggle('is-active', silverActive || silverForced);
    ssBtn.textContent = silverForced
      ? '🔥 Silver Scrapes: ON'
      : silverActive
      ? '🔥 Silver Scrapes (G5!)'
      : '🔥 Silver Scrapes';
  }

  if (el('musicTracksSummary')) {
    el('musicTracksSummary').textContent = `${totalLocal} LOCAL TRACKS (B:${(tracks.break || []).length} · D:${(tracks.draft || []).length} · PG:${(tracks.postgame || []).length} · G5:${(tracks.silver_scrapes || []).length})`;
  }

  // 1-Click Riot Bo5 Music Importer progress & quick bar button
  const prog = m.import_progress || null;
  const quickImpBtn = el('btnQuickImportRiot');
  if (quickImpBtn) {
    quickImpBtn.style.display = totalLocal === 0 && !(prog && prog.running) ? 'inline-flex' : 'none';
  }
  const impBtn = el('btnImportRiotMusic');
  if (impBtn) {
    impBtn.disabled = Boolean(prog && prog.running);
    impBtn.textContent = prog && prog.running
      ? `⏳ Importing (${prog.current_idx || 0}/${prog.total || 11})…`
      : '⬇ Import Riot Bo5 Music Pack (11 Songs)';
  }
  const progWrap = el('musicImportProgressWrap');
  if (progWrap) {
    if (prog && (prog.running || prog.done || prog.message)) {
      progWrap.style.display = 'flex';
      const cur = Number(prog.current_idx || 0);
      const tot = Math.max(1, Number(prog.total || 11));
      const pct = prog.done ? 100 : Math.max(4, Math.min(100, Math.round((cur / tot) * 100)));
      if (el('musicImportFill')) el('musicImportFill').style.width = `${pct}%`;
      if (el('musicImportCount')) el('musicImportCount').textContent = prog.done ? 'DONE ✓' : `${cur} / ${tot}`;
      const statusTxt = prog.running
        ? `Downloading ${cur}/${tot}: ${prog.current_title || 'Riot Creator-Safe track'}…`
        : prog.message || `✓ Ready for full Bo5 (${prog.imported_count || 0} imported, ${prog.skipped_count || 0} existing)`;
      if (el('musicImportStatus')) el('musicImportStatus').textContent = statusTxt;
    } else {
      progWrap.style.display = 'none';
    }
  }

  const fbSig = JSON.stringify(fallbacks);
  if (fbSig !== lastFallbackUrlSig) {
    lastFallbackUrlSig = fbSig;
    setInputSafe('fbUrlBreak', fallbacks.break || '');
    setInputSafe('fbUrlDraft', fallbacks.draft || '');
    setInputSafe('fbUrlPostgame', fallbacks.postgame || '');
    setInputSafe('fbUrlSilver', fallbacks.silver_scrapes || '');
  }
}

/* ==========================================================================
   MASTER RENDER
   ========================================================================== */
function render(state) {
  const cfg = state.config || {};
  const frame = state.frame || {};
  const slots = state.slots || {};
  const metrics = state.director_metrics || {};
  const replay = state.replay || {};
  const showFlow = state.show_flow || {};
  const obs = state.obs_status || {};
  const sim = state.sim_status || {};
  const camera = state.camera || {};

  hydrateConfigForm(cfg);
  lastDraftSkin = state.draft?.skin || 'frame';
  lastTimerPaused = Boolean(showFlow.timer_paused);
  lastGameTimeS = Number(frame.t_game_s || 0);

  el('deckSubtitle').textContent = `${cfg.league_name || 'Shark Gaming-Ligaen'} · ${cfg.blue_team?.tag || 'BLU'} vs ${cfg.red_team?.tag || 'RED'} · Patch ${cfg.patch || '26.22'}`;
  el('pillModeTxt').textContent = state.mode === 'live' ? 'LIVE SPECTATOR' : 'SIM MODE';
  el('pillClock').textContent = fmtClock(frame.t_game_s || 0);

  const obsPill = el('pillObs');
  obsPill.className = `st-pill ${obs.connected ? 'ok' : obs.mock ? 'warn' : 'err'}`;
  el('pillObsTxt').textContent = obs.connected
    ? `OBS LIVE (${obs.current_scene || 'Live'})`
    : obs.mock
    ? `OBS MOCK (${obs.current_scene || 'Scene_Live'})`
    : 'OBS OFFLINE';

  const obsConnNow = Boolean(obs.connected);
  if (lastObsConnected !== obsConnNow) {
    lastObsConnected = obsConnNow;
    refreshObsInputs(cfg.caster_setup?.caster1_obs_source || null);
  }

  // Guided "NEXT STEP" Banner & Drafter.lol Auto-Sync Status Badge
  renderNextStepBanner(state);
  renderDraftSyncStatus(state);

  // Pro Broadcast Extras Bar (Panic Hide, Fog of War, Draft VO, Leaderboards, Sponsors, Twitch Predictions)
  lastCastersList = Array.isArray(cfg.caster_setup?.casters) ? cfg.caster_setup.casters : [];
  lastPanicHidden = Boolean(state.panic_hide_hud);
  const panicBtn = el('btnPanicHide');
  if (panicBtn) {
    panicBtn.classList.toggle('is-hidden-active', lastPanicHidden);
    panicBtn.textContent = lastPanicHidden ? '⚠ HUD HIDDEN · RESTORE (Shift+H)' : '👁 Hide HUD (Shift+H)';
  }
  const fogMode = String(state.fog_of_war || 'all').toLowerCase();
  document.querySelectorAll('[data-fog-mode]').forEach((btn) => {
    btn.classList.toggle('active-override', btn.dataset.fogMode === fogMode);
  });
  const dockKind = String(slots.bottom_dock?.kind || 'scoreboard');
  document.querySelectorAll('[data-lb-kind]').forEach((btn) => {
    const k = btn.dataset.lbKind;
    btn.classList.toggle('active-override', k !== 'auto' && dockKind === k);
  });
  lastDraftVoEnabled = isFeatureEnabled(cfg, 'draft_voice_lines');
  const voBtn = el('btnDraftVoToggle');
  if (voBtn) {
    voBtn.textContent = lastDraftVoEnabled ? '🔊 VO: ON' : '🔇 VO: OFF';
    voBtn.className = `btn btn-compact ${lastDraftVoEnabled ? 'btn-primary' : 'btn-danger'}`;
  }
  const voPct = Math.round(Math.max(0, Math.min(1, Number(cfg.draft_vo_volume ?? 0.7))) * 100);
  const voSlider = el('draftVoSlider');
  if (voSlider && document.activeElement !== voSlider) voSlider.value = String(voPct);
  if (el('draftVoVal')) el('draftVoVal').textContent = `${voPct}%`;

  const sponsors = Array.isArray(cfg.sponsors) ? cfg.sponsors : [];
  const spSig = JSON.stringify(sponsors);
  if (spSig !== lastSponsorsSig) {
    lastSponsorsSig = spSig;
    const spText = sponsors
      .map((s) => [s.name || '', s.tagline || '', s.logo_url || ''].filter((x, i) => i === 0 || x).join(' | '))
      .join('\n');
    setInputSafe('sponsorsText', spText);
  }

  const tp = state.twitch_prediction || {};
  const tpBadge = el('twitchPredBadge');
  if (tpBadge) {
    const tpStatus = String(tp.status || (tp.configured ? 'ready' : 'idle')).toUpperCase();
    tpBadge.className = `st-pill ${tpStatus === 'ACTIVE' ? 'ok' : tpStatus === 'LOCKED' ? 'warn' : ''}`;
    if (el('twitchPredTxt')) el('twitchPredTxt').textContent = `TWITCH ${tpStatus}`;
  }

  // Automatic OBS Audio Status Strip + Broadcast SFX Mixer
  const audSources = state.obs_audio_status?.sources || {};
  const audMap = [
    ['audPillMic', 'mic', 'Mic'],
    ['audPillLeague', 'league', 'League'],
    ['audPillDiscord', 'discord', 'Discord'],
    ['audPillMusic', 'music', 'Music'],
    ['audPillSfx', 'sfx', 'SFX'],
  ];
  for (const [id, key, lbl] of audMap) {
    const p = el(id);
    if (!p) continue;
    const info = audSources[key];
    const ready = Boolean(info && info.ready);
    p.className = `aud-pill ${ready ? 'ok' : obs.connected ? 'warn' : ''}`;
    p.title = info?.name ? `${info.name}${info.db != null ? ` (${Number(info.db).toFixed(1)} dB)` : ''}` : `${lbl} audio source`;
  }
  lastSfxMuted = Boolean(state.sfx_muted);
  const sfxMuteBtn = el('btnSfxMute');
  if (sfxMuteBtn) {
    sfxMuteBtn.textContent = lastSfxMuted ? '🔇 SFX: OFF' : '🔊 SFX: ON';
    sfxMuteBtn.className = `btn btn-compact ${lastSfxMuted ? 'btn-danger' : 'btn-primary'}`;
  }
  const sfxPct = Math.round(Math.max(0, Math.min(1, Number(state.sfx_volume ?? 0.75))) * 100);
  const sfxSlider = el('sfxVolSlider');
  if (sfxSlider && document.activeElement !== sfxSlider) sfxSlider.value = String(sfxPct);
  if (el('sfxVolVal')) el('sfxVolVal').textContent = `${sfxPct}%`;

  // Smart Flex-Role Quick-Swap Alert (only visible when draft.role_needs_review === true)
  const draftState = state.draft || {};
  const flexAlert = el('flexRoleAlert');
  if (flexAlert) {
    const needsReview = Boolean(draftState.role_needs_review);
    flexAlert.style.display = needsReview ? 'flex' : 'none';
    if (needsReview) {
      const confPct = Math.round(Math.max(0, Math.min(1, Number(draftState.role_confidence ?? 0.6))) * 100);
      if (el('flexRoleTitle')) el('flexRoleTitle').textContent = `Verify Flex Lanes (${confPct}% Auto-Role Confidence)`;
      const ambB = Array.isArray(draftState.ambiguous_roles_blue) ? draftState.ambiguous_roles_blue : [];
      const ambR = Array.isArray(draftState.ambiguous_roles_red) ? draftState.ambiguous_roles_red : [];
      const sig = JSON.stringify([ambB, ambR, cfg.blue_team?.tag, cfg.red_team?.tag]);
      if (sig !== lastFlexRoleSig) {
        lastFlexRoleSig = sig;
        const roleIdxMap = { TOP: 0, JUNGLE: 1, JGL: 1, MIDDLE: 2, MID: 2, BOTTOM: 3, BOT: 3, ADC: 3, UTILITY: 4, SUP: 4 };
        const roleDisp = ['TOP', 'JGL', 'MID', 'BOT', 'SUP'];
        const btns = [];
        const addSideSwap = (side, tag, amb) => {
          if (amb.length >= 2) {
            const a = roleIdxMap[String(amb[0]).toUpperCase()] ?? 0;
            const b = roleIdxMap[String(amb[1]).toUpperCase()] ?? 2;
            if (a !== b) {
              btns.push(`<button class="btn btn-compact btn-gold" data-swap-side="${side}" data-slot-a="${a}" data-slot-b="${b}" type="button">⇄ Swap ${escapeHtml(tag)} ${roleDisp[a]} ↔ ${roleDisp[b]}</button>`);
            }
          }
        };
        addSideSwap('blue', cfg.blue_team?.tag || 'Blue', ambB);
        addSideSwap('red', cfg.red_team?.tag || 'Red', ambR);
        if (!btns.length) {
          btns.push(`<button class="btn btn-compact btn-gold" data-swap-side="blue" data-slot-a="0" data-slot-b="2" type="button">⇄ Swap ${escapeHtml(cfg.blue_team?.tag || 'Blue')} TOP ↔ MID</button>`);
          btns.push(`<button class="btn btn-compact btn-gold" data-swap-side="red" data-slot-a="0" data-slot-b="2" type="button">⇄ Swap ${escapeHtml(cfg.red_team?.tag || 'Red')} TOP ↔ MID</button>`);
        }
        btns.push('<button id="btnDismissFlexReview" class="btn btn-compact btn-primary" type="button">✓ Roles Look Good</button>');
        const box = el('flexRoleBtns');
        if (box) {
          box.innerHTML = btns.join('');
          box.querySelectorAll('[data-swap-side]').forEach((b) => {
            b.addEventListener('click', () => {
              cmd(
                'swap_draft_roles',
                { side: b.dataset.swapSide, slot_a: Number(b.dataset.slotA), slot_b: Number(b.dataset.slotB) },
                `Swapped ${b.textContent.replace('⇄ Swap ', '')} ✓`
              );
            });
          });
          box.querySelector('#btnDismissFlexReview')?.addEventListener('click', () => {
            cmd('swap_draft_roles', { dismiss_review: true }, 'Lane Roles Confirmed ✓');
          });
        }
      }
    }
  }

  // Show Flow Phase Pills & Break / Mics-Muted Banner
  const isBreakPhase = showFlow.phase === 'break';
  document.querySelectorAll('[data-show-phase]').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.showPhase === showFlow.phase);
  });
  const showflowBar = document.querySelector('.showflow-bar');
  if (showflowBar) showflowBar.classList.toggle('on-break', isBreakPhase);
  const breakBadge = el('breakMutedBadge');
  if (breakBadge) {
    if (isBreakPhase) {
      breakBadge.style.display = 'inline-flex';
      breakBadge.textContent = showFlow.break_mics_muted
        ? '🔇 BREAK ACTIVE · MICS MUTED'
        : '☕ BREAK ACTIVE · NO CAMS';
    } else {
      breakBadge.style.display = 'none';
    }
  }

  // Show Timer, Spectator Delay & Breakdown Slides
  el('pgPhaseMeta').textContent = `MONTAGE: ${String(showFlow.montage_status || 'IDLE').toUpperCase()}`;
  el('pgTimerPhaseName').textContent = `${String(showFlow.phase || 'live').replace(/_/g, ' ').toUpperCase()}${showFlow.timer_paused ? ' (PAUSED)' : ''}`;
  const activeRemainingS =
    showFlow.phase === 'loading' && state.loading?.delay_remaining_s != null
      ? state.loading.delay_remaining_s
      : showFlow.phase_remaining_s || 0;
  el('pgTimerClock').textContent = fmtClock(activeRemainingS);
  el('btnTimerPause').textContent = showFlow.timer_paused ? '▶ Resume' : '⏸ Pause';

  document.querySelectorAll('[data-bd-slide]').forEach((btn) => {
    btn.classList.toggle('active-override', showFlow.phase === 'postgame_breakdown' && btn.dataset.bdSlide === showFlow.breakdown_slide_kind);
  });

  // Caster Camera count highlight
  const camCount = Number(cfg.caster_setup?.camera_count ?? 1);
  document.querySelectorAll('[data-cam-count]').forEach((btn) => {
    btn.classList.toggle('active-override', Number(btn.dataset.camCount) === camCount);
  });

  // Feature Toggles (22 switches)
  renderFeatureToggles(cfg);

  // Broadcast Music Strip & Silver Scrapes status
  renderMusicControls(state.music);

  // Auto-Camera Observer (F7)
  renderAutoCamera(camera, frame, cfg);

  // Discord Comms Recorder status & dB meter
  const commsEnabled = isFeatureEnabled(cfg, 'discord_comms');
  const funnyEnabled = isFeatureEnabled(cfg, 'funny_moments');
  const recOn = commsEnabled && Boolean(showFlow.comms_recording_active);
  const recBadge = el('commsRecBadge');
  recBadge.className = `st-pill ${!commsEnabled ? 'err' : recOn ? 'ok' : 'warn'}`;
  el('commsRecTxt').textContent = !commsEnabled ? 'COMMS DISABLED' : recOn ? 'RECORDING COMMS' : 'COMMS STANDBY';
  const db = commsEnabled ? Number(showFlow.comms_level_db ?? -60) : -60;
  const dbPct = Math.max(0, Math.min(100, ((db + 60) / 60) * 100));
  el('commsDbFill').style.width = `${Math.round(dbPct)}%`;
  el('commsDbVal').textContent = !commsEnabled ? 'OFF' : `${Math.round(db)} dB`;
  el('commsPeaksVal').textContent = !funnyEnabled ? 'FUNNY OFF' : `${showFlow.comms_funny_peaks || 0} FUNNY`;
  el('btnMarkFunny').disabled = !commsEnabled || !funnyEnabled;
  el('btnCommsStart').disabled = !commsEnabled;
  el('btnCommsStop').disabled = !commsEnabled;

  // Replay Banner
  const banner = el('replayBanner');
  banner.classList.remove('armed', 'playing');
  if (replay.status === 'countdown' || replay.status === 'buffering') {
    banner.classList.add('armed');
    el('replayTitle').textContent = `REPLAY ARMED · LAUNCHING IN ${Math.ceil(replay.countdown_s || 0)}S`;
    el('replaySub').textContent = `${replay.title || 'Highlight'} @ ${fmtClock(replay.fight_timestamp_s || 0)} · Score ${(replay.highlight_score || 0).toFixed(2)} — Press F9 to Veto or F10 to Launch Now`;
  } else if (replay.status === 'playing') {
    banner.classList.add('playing');
    el('replayTitle').textContent = `INSTANT REPLAY ON AIR · ${Math.round(replay.progress_pct || 0)}%`;
    el('replaySub').textContent = 'Live PIP active in Top-Right · Auto-aborts on re-engage · Press F9 to Abort Immediately';
  } else if (replay.status === 'aborted') {
    el('replayTitle').textContent = `REPLAY ABORTED · ${replay.abort_reason || 'Returned to Live'}`;
    el('replaySub').textContent = 'Returned cleanly to Scene_Live. Ready for next fight.';
  } else {
    el('replayTitle').textContent = 'INSTANT REPLAY · STANDBY';
    el('replaySub').textContent = 'Auto-triggers after high-impact fights during safe lulls. Hotkeys: F7 = Auto-Camera · F8 = Funny Comms · F9 = Veto Replay · F10 = Force Replay.';
  }

  // Telemetry Meters
  const intensity = Math.max(0, Math.min(1, Number(metrics.combat_intensity || 0)));
  const pLull = Math.max(0, Math.min(1, Number(metrics.p_lull ?? 1)));
  const wpBlue = Math.max(0, Math.min(1, Number(frame.win_prob_blue ?? 0.5)));

  el('fightStateBadge').textContent = `${metrics.fight_state || 'IDLE'}${metrics.manual_override ? ` · OVERRIDE (${metrics.manual_override})` : ''}`;
  el('mIntensity').textContent = intensity.toFixed(2);
  el('mIntensityBar').style.width = `${Math.round(intensity * 100)}%`;
  el('mLull').textContent = pLull.toFixed(2);
  el('mLullBar').style.width = `${Math.round(pLull * 100)}%`;
  el('mWp').textContent = `${Math.round(wpBlue * 100)}%`;
  el('mWpBar').style.width = `${Math.round(wpBlue * 100)}%`;

  el('slotScene').textContent = `${slots.scene || 'live'} · ${showFlow.phase || 'live'}`;
  el('slotBottom').textContent = `${slots.bottom_dock?.kind || 'scoreboard'}${slots.bottom_dock?.manual_override ? ' (LOCKED)' : ''}`;
  el('slotTopRight').textContent = slots.top_right_card?.kind || 'None';
  const ppTxt = slots.power_play?.active ? `${slots.power_play.type} (${fmtClock(slots.power_play.remaining_s)})` : null;
  el('slotToast').textContent = [slots.micro_toast?.kind, ppTxt].filter(Boolean).join(' · ') || 'None';

  el('directorReason').textContent = metrics.active_reason || slots.bottom_dock?.reason || 'Standard flow';

  const cdEntries = Object.entries(metrics.cooldowns || {})
    .filter(([, v]) => Number(v) > 0)
    .map(([k, v]) => `${k}:${Math.ceil(v)}s`);
  el('cooldownsLine').textContent = `Cooldowns: ${cdEntries.length ? cdEntries.join(' | ') : 'All ready'}`;

  document.querySelectorAll('[data-force-slot]').forEach((btn) => {
    const match = metrics.manual_override === `${btn.dataset.forceSlot}:${btn.dataset.kind}`;
    btn.classList.toggle('active-override', match);
  });

  // Pre-Game Team Spotlight active button state & dynamic team tags
  const spotMode = String(showFlow.pregame_spotlight || 'desk').toLowerCase();
  const bTag = cfg.blue_team?.tag || 'BLUE';
  const rTag = cfg.red_team?.tag || 'RED';
  if (el('btnSpotBlue')) el('btnSpotBlue').textContent = `Blue Roster: ${bTag}`;
  if (el('btnSpotRed')) el('btnSpotRed').textContent = `Red Roster: ${rTag}`;
  document.querySelectorAll('[data-pg-spotlight]').forEach((btn) => {
    const active = btn.dataset.pgSpotlight === spotMode;
    btn.classList.toggle('btn-gold', active && spotMode !== 'desk');
    btn.classList.toggle('btn-primary', active && spotMode === 'desk');
  });

  // Sim Transport (auto-open Practice Simulation drawer only when in SIM mode)
  const simDrawer = el('drawerSim');
  if (simDrawer && simDrawer.dataset.autoInit !== '1') {
    simDrawer.dataset.autoInit = '1';
    if (sim.active) simDrawer.open = true;
  }
  el('simStatusTxt').textContent = sim.active
    ? `${sim.playing ? 'PLAYING' : 'PAUSED'} · ${Number(sim.speed || 1).toFixed(1)}× · ${sim.current_chapter || ''}`
    : 'LIVE MODE';
  renderChapters(sim.chapters);
}

/* ==========================================================================
   EVENT LISTENERS & GLOBAL HOTKEYS
   ========================================================================== */
function toggleAutoCamera() {
  if (lastCameraMode === 'riot_directed') {
    lastCameraMode = 'free_centroid';
    lastCameraEnabled = true;
    cmd('camera_mode', { mode: 'free_centroid' }, 'Worlds Auto-Camera Resumed');
    return;
  }
  const next = !lastCameraEnabled;
  lastCameraEnabled = next;
  cmd('camera_control', { enabled: next, persist: true }, `Auto-Camera → ${next ? 'ON' : 'OFF'}`);
}

el('btnCamToggle').addEventListener('click', toggleAutoCamera);
el('btnCamRiotDirected').addEventListener('click', () => {
  if (lastCameraMode === 'riot_directed') {
    lastCameraMode = 'free_centroid';
    cmd('camera_mode', { mode: 'free_centroid' }, 'Returned to Worlds Auto-Camera');
  } else {
    lastCameraMode = 'riot_directed';
    cmd('camera_mode', { mode: 'riot_directed' }, '⚠ Emergency: Riot Directed Camera Active');
  }
});
document.querySelectorAll('[data-cam-mode]').forEach((btn) => {
  btn.addEventListener('click', () => {
    const mode = btn.dataset.camMode;
    cmd('camera_control', { mode }, `Camera Mode → ${mode === 'free_centroid' ? 'Fight Centroid' : 'Champion Lock'}`);
  });
});
el('btnCamYield').addEventListener('click', () => {
  cmd('camera_control', { yield_now: true, yield_s: 10 }, 'Auto-Camera Yielded 10s to Mouse');
});

// Shark Gaming-Ligaen Div 2 Quick Team Preset Controls
el('presetBlueSelect').addEventListener('change', () => {
  if (el('presetBlueSelect').value) applyTeamPresetSelection('blue', false);
});
el('presetRedSelect').addEventListener('change', () => {
  if (el('presetRedSelect').value) applyTeamPresetSelection('red', false);
});
el('btnSwapSides').addEventListener('click', () => {
  applyTeamPresetSelection(null, true);
});
el('btnResetBlueRoster')?.addEventListener('click', () => {
  closeCustomSubBar('blue');
  cmd('reset_roster', { side: 'blue', persist: true }, 'Blue Starters Restored');
});
el('btnResetRedRoster')?.addEventListener('click', () => {
  closeCustomSubBar('red');
  cmd('reset_roster', { side: 'red', persist: true }, 'Red Starters Restored');
});
el('btnBlueCustomSubApply')?.addEventListener('click', () => applyCustomSub('blue'));
el('btnBlueCustomSubCancel')?.addEventListener('click', () => {
  closeCustomSubBar('blue');
  renderLineupSubPickers(client.lastGoodState?.config || null);
});
el('blueCustomSubInput')?.addEventListener('keydown', (e) => {
  if (e.key === 'Enter') {
    e.preventDefault();
    applyCustomSub('blue');
  } else if (e.key === 'Escape') {
    closeCustomSubBar('blue');
    renderLineupSubPickers(client.lastGoodState?.config || null);
  }
});
el('btnRedCustomSubApply')?.addEventListener('click', () => applyCustomSub('red'));
el('btnRedCustomSubCancel')?.addEventListener('click', () => {
  closeCustomSubBar('red');
  renderLineupSubPickers(client.lastGoodState?.config || null);
});
el('redCustomSubInput')?.addEventListener('keydown', (e) => {
  if (e.key === 'Enter') {
    e.preventDefault();
    applyCustomSub('red');
  } else if (e.key === 'Escape') {
    closeCustomSubBar('red');
    renderLineupSubPickers(client.lastGoodState?.config || null);
  }
});

// Series Show Flow controls
document.querySelectorAll('[data-show-phase]').forEach((btn) => {
  btn.addEventListener('click', () => {
    cmd('set_show_phase', { phase: btn.dataset.showPhase }, `Phase → ${btn.dataset.showPhase}`);
  });
});

// Broadcast Music controls
el('btnMusicMute')?.addEventListener('click', () => {
  const nextMuted = !lastMusicMuted;
  lastMusicMuted = nextMuted;
  cmd('music_control', { muted: nextMuted }, nextMuted ? 'Broadcast Music Muted' : 'Broadcast Music Unmuted');
});
el('btnMusicSkip')?.addEventListener('click', () => {
  cmd('music_control', { skip: true }, 'Skipped to Next Track');
});
el('musicVolSlider')?.addEventListener('input', (e) => {
  const pct = Math.max(0, Math.min(100, Number(e.target.value) || 0));
  if (el('musicVolVal')) el('musicVolVal').textContent = `${pct}%`;
  if (volDebounceTimer) window.clearTimeout(volDebounceTimer);
  volDebounceTimer = window.setTimeout(() => {
    cmd('music_control', { volume: pct / 100 }, `Music Volume → ${pct}%`);
  }, 90);
});
el('btnSilverScrapes')?.addEventListener('click', () => {
  const nextForced = !lastSilverForced;
  lastSilverForced = nextForced;
  cmd(
    'music_control',
    { force_silver_scrapes: nextForced },
    nextForced ? '🔥 SILVER SCRAPES ACTIVATED!' : 'Silver Scrapes Returned to Auto'
  );
});
el('btnMusicRescan')?.addEventListener('click', () => {
  cmd('music_control', { rescan: true }, 'Rescanned music/ Folders');
});
el('btnSaveMusicUrls')?.addEventListener('click', () => {
  clearDirty(['fbUrlBreak', 'fbUrlDraft', 'fbUrlPostgame', 'fbUrlSilver']);
  cmd(
    'music_control',
    {
      fallback_urls: {
        break: el('fbUrlBreak')?.value.trim() || '',
        draft: el('fbUrlDraft')?.value.trim() || '',
        postgame: el('fbUrlPostgame')?.value.trim() || '',
        silver_scrapes: el('fbUrlSilver')?.value.trim() || '',
      },
    },
    'Saved Music Fallback URLs'
  );
});
el('btnTriggerGameEnd').addEventListener('click', () => cmd('trigger_game_end', {}, 'Game Ended → Post-Game Debrief'));
el('btnStartNextDraft').addEventListener('click', () => cmd('start_next_draft', {}, 'Started Next Game Draft'));

// Post-Game Timers & Breakdown Slides
el('btnTimerMinus30').addEventListener('click', () => cmd('adjust_timer', { delta_s: -30 }, 'Timer -30s'));
el('btnTimerPlus30').addEventListener('click', () => cmd('adjust_timer', { delta_s: 30 }, 'Timer +30s'));
el('btnTimerPause').addEventListener('click', () => {
  cmd('adjust_timer', lastTimerPaused ? { resume: true } : { pause: true }, lastTimerPaused ? 'Timer Resumed' : 'Timer Paused');
});
el('btnTimerSkip').addEventListener('click', () => cmd('adjust_timer', { skip: true }, 'Skipped to Next Phase'));
el('btnSaveTimings').addEventListener('click', () => {
  clearDirty(['cfgDelayS', 'cfgDebriefS', 'cfgBreakdownS', 'cfgSlideS']);
  const delayVal = Number(el('cfgDelayS').value);
  cmd(
    'adjust_timer',
    {
      spectator_delay_s: Number.isFinite(delayVal) ? Math.max(0, Math.min(600, Math.round(delayVal))) : 180,
      debrief_duration_s: Number(el('cfgDebriefS').value) || 120,
      breakdown_duration_s: Number(el('cfgBreakdownS').value) || 120,
      breakdown_slide_duration_s: Number(el('cfgSlideS').value) || 20,
    },
    'Saved Delay & Post-Game Timers'
  );
});
document.querySelectorAll('[data-bd-slide]').forEach((btn) => {
  btn.addEventListener('click', () => {
    cmd('set_breakdown_slide', { slide: btn.dataset.bdSlide }, `Slide → ${btn.dataset.bdSlide}`);
  });
});

// Discord Comms & Draft Source
el('btnMarkFunny').addEventListener('click', () => {
  cmd('mark_funny_moment', { t_game_s: lastGameTimeS, label: 'Caster Marked Funny Comms' }, '★ Funny Comms Moment Marked!');
});
el('btnCommsStart').addEventListener('click', () => cmd('comms_control', { op: 'start' }, 'Discord Comms Recording Armed'));
el('btnCommsStop').addEventListener('click', () => cmd('comms_control', { op: 'stop' }, 'Discord Comms Recording Stopped'));
function submitDraftSource() {
  clearDirty(['dsUrl', 'dsMode']);
  cmd(
    'set_draft_source',
    { mode: el('dsMode').value, drafter_lol_url: el('dsUrl').value.trim() },
    `Draft Synced (${el('dsMode').value})`
  );
}
el('btnSaveDraftSource').addEventListener('click', submitDraftSource);
el('dsUrl')?.addEventListener('keydown', (e) => {
  if (e.key === 'Enter') {
    e.preventDefault();
    submitDraftSource();
  }
});

// Guided "NEXT STEP" Banner Action Buttons
el('btnNextStepPrimary')?.addEventListener('click', () => {
  if (typeof nextStepPrimaryHandler === 'function') nextStepPrimaryHandler();
});
el('btnNextStepSecondary')?.addEventListener('click', () => {
  if (typeof nextStepSecondaryHandler === 'function') nextStepSecondaryHandler();
});

// OBS Camera Auto-Align Controls
el('btnRefreshObsInputs')?.addEventListener('click', async () => {
  lastObsInputsSig = '';
  await refreshObsInputs();
  showToast('Refreshed OBS Camera List ✓');
});
el('obsCam1Select')?.addEventListener('change', () => {
  const src = el('obsCam1Select').value.trim();
  clearDirty(['obsCam1Select']);
  if (src) {
    cmd('set_caster_cams', { caster1_obs_source: src }, `Caster 1 Webcam → ${src}`);
  }
});
el('btnAutoAlignCams')?.addEventListener('click', async () => {
  const src = el('obsCam1Select')?.value.trim() || '';
  clearDirty(['obsCam1Select']);
  const payload = src ? { caster1_obs_source: src } : {};
  const res = await cmd('auto_align_obs_cameras', payload, '📐 Auto-Aligned OBS Cameras!');
  if (res && res.ok === false && res.error) {
    showToast(`Auto-Align: ${res.error}`);
  }
});

// Pre-Game Team Spotlight (Desk <-> Blue Team <-> Red Team)
document.querySelectorAll('[data-pg-spotlight]').forEach((btn) => {
  btn.addEventListener('click', () => {
    const mode = btn.dataset.pgSpotlight || 'desk';
    const label = mode === 'desk' ? 'Pre-Game → Desk Cameras' : `Pre-Game Spotlight → ${btn.textContent}`;
    cmd('set_pregame_spotlight', { team: mode }, label);
  });
});

// Caster & Co-Caster Cameras (VDO.Ninja)
document.querySelectorAll('[data-cam-count]').forEach((btn) => {
  btn.addEventListener('click', async () => {
    await cmd('set_caster_cams', { camera_count: Number(btn.dataset.camCount) }, `Cameras → ${btn.dataset.camCount}`);
    refreshVdoLinks();
  });
});
el('btnSaveCams').addEventListener('click', async () => {
  clearDirty(['vdoRoomIn', 'cam1NameIn', 'cam1HandleIn', 'cam2NameIn', 'cam2HandleIn', 'obsCam1Select']);
  const cam1Src = el('obsCam1Select')?.value.trim() || '';
  await cmd(
    'set_caster_cams',
    {
      vdo_ninja_room: el('vdoRoomIn').value.trim() || 'shark-dk-cast',
      show_cams_in_draft: el('chkDraftCams').checked,
      show_cams_in_breakdown: el('chkBreakdownCams') ? el('chkBreakdownCams').checked : true,
      ...(cam1Src ? { caster1_obs_source: cam1Src } : {}),
      casters: [
        { name: el('cam1NameIn').value.trim() || 'Caster 1', handle: el('cam1HandleIn').value.trim(), role: 'Play-by-Play', vdo_push_id: 'caster1' },
        { name: el('cam2NameIn').value.trim() || 'Co-Caster', handle: el('cam2HandleIn').value.trim(), role: 'Color Analyst', vdo_push_id: 'caster2' },
      ],
    },
    'Caster Cameras Updated'
  );
  refreshVdoLinks();
});

// Replay / Override / Sim / Draft / Config controls
el('btnVetoReplay').addEventListener('click', () => cmd('veto_replay', { reason: 'caster_veto_f9' }, 'Replay Vetoed / Aborted'));
el('btnForceReplay').addEventListener('click', () => cmd('force_replay', {}, 'Instant Replay Forced'));
el('btnAutoMode').addEventListener('click', () => cmd('clear_override', {}, 'Returned to Auto Director'));
el('btnTriggerStinger').addEventListener('click', () => cmd('trigger_stinger', { label: 'SHARK GAMING-LIGAEN' }, 'Stinger Triggered'));
el('btnToggleDraftSkin').addEventListener('click', () => {
  const next = lastDraftSkin === 'frame' ? 'bottom' : 'frame';
  cmd('set_draft_skin', { skin: next }, `Draft Skin → ${next.toUpperCase()}`);
});

document.querySelectorAll('[data-force-slot]').forEach((btn) => {
  btn.addEventListener('click', () => {
    cmd(
      'force_slot',
      { slot: btn.dataset.forceSlot, kind: btn.dataset.kind },
      `Forced ${btn.dataset.forceSlot} → ${btn.dataset.kind}`
    );
  });
});

el('btnSimToggle').addEventListener('click', () => cmd('sim_control', { op: 'toggle' }, 'Toggled Play/Pause'));
el('btnSimRestart').addEventListener('click', () => cmd('sim_control', { op: 'restart' }, 'Restarted Simulation'));
document.querySelectorAll('[data-sim-speed]').forEach((btn) => {
  btn.addEventListener('click', () => {
    const spd = Number(btn.dataset.simSpeed);
    cmd('sim_control', { op: 'speed', speed: spd }, `Speed → ${spd}×`);
  });
});

el('btnDraftReset').addEventListener('click', () => cmd('draft_action', { op: 'reset' }, 'Draft Reset'));
el('btnQdSubmit').addEventListener('click', () => {
  const champ = el('qdChamp').value.trim();
  if (!champ) return showToast('Enter a champion name first');
  const payload = {
    op: el('qdOp').value,
    side: el('qdSide').value,
    champion: champ,
  };
  if (el('qdSlot').value !== '') {
    payload.slot_idx = Number(el('qdSlot').value);
  }
  cmd('draft_action', payload, `${payload.op.toUpperCase()}: ${champ}`);
  el('qdChamp').value = '';
});
document.querySelectorAll('[data-draft-phase]').forEach((btn) => {
  btn.addEventListener('click', () => {
    cmd('draft_action', { op: 'set_phase', phase: btn.dataset.draftPhase }, `Phase → ${btn.dataset.draftPhase}`);
  });
});

// Instant 1-click save when changing Blue or Red Player to Watch dropdown
['cfgFeaturedBlue', 'cfgFeaturedRed'].forEach((id) => {
  const sel = el(id);
  if (!sel) return;
  sel.addEventListener('change', () => {
    const featBlue = el('cfgFeaturedBlue')?.value.trim() || '';
    const featRed = el('cfgFeaturedRed')?.value.trim() || '';
    cmd(
      'update_config',
      {
        config: {
          featured_player_blue: featBlue,
          featured_player_red: featRed,
          featured_player: featRed || featBlue,
        },
        persist: true,
      },
      `Players to Watch → ${featBlue || '—'} vs ${featRed || '—'}`
    );
  });
});

el('btnSaveConfig').addEventListener('click', () => {
  clearDirty([
    'cfgLeague',
    'cfgFormat',
    'cfgGameNum',
    'cfgFirstPick',
    'cfgBlueName',
    'cfgBlueTag',
    'cfgBlueScore',
    'cfgBlueRoster',
    'cfgRedName',
    'cfgRedTag',
    'cfgRedScore',
    'cfgRedRoster',
  ]);
  const splitRoster = (s) =>
    String(s || '')
      .split(',')
      .map((x) => x.trim())
      .filter(Boolean);
  const featBlue = el('cfgFeaturedBlue')?.value.trim() || '';
  const featRed = el('cfgFeaturedRed')?.value.trim() || '';
  const patch = {
    league_name: el('cfgLeague').value.trim(),
    series_format: el('cfgFormat').value,
    game_number: Number(el('cfgGameNum').value) || 1,
    first_pick_side: el('cfgFirstPick').value,
    featured_player_blue: featBlue,
    featured_player_red: featRed,
    featured_player: featRed || featBlue,
    blue_team: {
      name: el('cfgBlueName').value.trim(),
      tag: el('cfgBlueTag').value.trim().toUpperCase(),
      series_score: Number(el('cfgBlueScore').value) || 0,
      roster: splitRoster(el('cfgBlueRoster').value),
    },
    red_team: {
      name: el('cfgRedName').value.trim(),
      tag: el('cfgRedTag').value.trim().toUpperCase(),
      series_score: Number(el('cfgRedScore').value) || 0,
      roster: splitRoster(el('cfgRedRoster').value),
    },
    spectator: {
      enable_screen_cv: Boolean(el('cfgEnableScreenCv')?.checked),
    },
  };
  cmd('update_config', { config: patch, persist: true }, 'Match Config Updated & Saved');
});

// 1-Click Feature Presets (All 23 Toggles)
el('btnPresetFull').addEventListener('click', () => {
  const worldsDefault = Object.fromEntries(ALL_FEATURE_KEYS.map((k) => [k, !DEFAULT_OFF_FEATURES.has(k)]));
  cmd('set_features', { features: worldsDefault, persist: true }, 'Preset: Worlds Default (20 ON · Loading & Auto-Cam ON, Comms & Setup OFF)');
});
el('btnPresetWithComms').addEventListener('click', () => {
  const withComms = Object.fromEntries(
    ALL_FEATURE_KEYS.map((k) => [k, k !== 'objective_setup_card'])
  );
  cmd('set_features', { features: withComms, persist: true }, 'Preset: Worlds + Team Comms ON (22 ON)');
});
el('btnPresetMinimal').addEventListener('click', () => {
  cmd(
    'set_features',
    {
      features: {
        discord_comms: false,
        funny_moments: false,
        instant_replays: false,
        auto_camera: true,
        teamfight_overlay: true,
        post_fight_damage: false,
        gold_graph: false,
        win_prob_card: false,
        objective_setup_card: false,
        player_matchup_card: false,
        power_play_bar: true,
        item_quest_toasts: false,
        major_event_toasts: false,
        role_quest_pips: false,
        stinger_transitions: true,
        draft_analytics: false,
        fearless_draft: true,
        loading_screen: true,
        caster_cameras: true,
        postgame_debrief: true,
        postgame_montage: false,
        postgame_breakdown: false,
        auto_next_draft: true,
      },
      persist: true,
    },
    'Preset: Clean Minimal HUD'
  );
});

// Pro Broadcast Extras Bar Listeners (Panic Hide, Fog of War, Leaderboards, Draft VO, Lower-Thirds, Sponsors, Stage URL, Twitch)
function togglePanicHideHud() {
  lastPanicHidden = !lastPanicHidden;
  cmd('set_panic_hide_hud', { hidden: lastPanicHidden }, lastPanicHidden ? '⚠ HUD HIDDEN (Clean Feed)' : '👁 HUD Restored');
}
el('btnPanicHide')?.addEventListener('click', togglePanicHideHud);

document.querySelectorAll('[data-fog-mode]').forEach((btn) => {
  btn.addEventListener('click', () => {
    const mode = btn.dataset.fogMode || 'all';
    cmd('set_fog_of_war', { mode }, `Fog of War → ${mode.toUpperCase()}`);
  });
});

document.querySelectorAll('[data-lb-kind]').forEach((btn) => {
  btn.addEventListener('click', () => {
    const kind = btn.dataset.lbKind || 'auto';
    cmd('force_leaderboard', { kind }, `Leaderboard → ${kind.replace('leaderboard_', '').toUpperCase()}`);
  });
});

el('btnDraftVoToggle')?.addEventListener('click', () => {
  lastDraftVoEnabled = !lastDraftVoEnabled;
  cmd('set_draft_audio', { enabled: lastDraftVoEnabled, persist: true }, `Draft Voice Lines → ${lastDraftVoEnabled ? 'ON' : 'OFF'}`);
});
el('draftVoSlider')?.addEventListener('input', (e) => {
  const pct = Math.max(0, Math.min(100, Number(e.target.value) || 0));
  if (el('draftVoVal')) el('draftVoVal').textContent = `${pct}%`;
  if (draftVoDebounce) window.clearTimeout(draftVoDebounce);
  draftVoDebounce = window.setTimeout(() => {
    cmd('set_draft_audio', { volume: pct / 100, persist: true }, `Draft VO Volume → ${pct}%`);
  }, 110);
});

el('btnLtCaster1')?.addEventListener('click', () => {
  const c = lastCastersList[0] || { name: el('cam1NameIn')?.value.trim() || 'Caster 1', role: 'Play-by-Play', handle: el('cam1HandleIn')?.value.trim() || '' };
  cmd('trigger_lower_third', { title: c.name || 'Caster 1', subtitle: [c.role || 'Play-by-Play', c.handle].filter(Boolean).join(' · '), accent: 'gold', duration_s: 8 }, 'Lower-Third: Caster 1');
});
el('btnLtCaster2')?.addEventListener('click', () => {
  const c = lastCastersList[1] || { name: el('cam2NameIn')?.value.trim() || 'Co-Caster', role: 'Color Analyst', handle: el('cam2HandleIn')?.value.trim() || '' };
  cmd('trigger_lower_third', { title: c.name || 'Co-Caster', subtitle: [c.role || 'Color Analyst', c.handle].filter(Boolean).join(' · '), accent: 'blue', duration_s: 8 }, 'Lower-Third: Co-Caster');
});
el('btnLtShow')?.addEventListener('click', () => {
  const title = el('ltTitleIn')?.value.trim() || '';
  const subtitle = el('ltSubIn')?.value.trim() || '';
  if (!title) return showToast('Enter a Lower-Third title first');
  cmd('trigger_lower_third', { title, subtitle, accent: 'gold', duration_s: 8 }, `Lower-Third → ${title}`);
});
el('btnLtClear')?.addEventListener('click', () => {
  cmd('clear_lower_third', {}, 'Lower-Third Cleared');
});

el('btnSaveSponsors')?.addEventListener('click', () => {
  clearDirty(['sponsorsText']);
  const lines = String(el('sponsorsText')?.value || '')
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean);
  const sponsors = lines.map((line) => {
    const parts = line.split('|').map((p) => p.trim());
    return { name: parts[0] || '', tagline: parts[1] || '', logo_url: parts[2] || '' };
  }).filter((s) => s.name);
  cmd('update_sponsors', { sponsors, persist: true }, `Saved ${sponsors.length} Sponsor(s) ✓`);
});

el('btnCopyStageUrl')?.addEventListener('click', () => {
  const url = `${window.location.origin}/stage`;
  copyText(url, 'Unified /stage OBS URL');
});

el('btnTwitchCreate')?.addEventListener('click', () => cmd('twitch_prediction_control', { op: 'create' }, 'Twitch Prediction Created'));
el('btnTwitchWinBlue')?.addEventListener('click', () => cmd('twitch_prediction_control', { op: 'resolve', winner_side: 'blue' }, 'Twitch Prediction → Blue Wins'));
el('btnTwitchWinRed')?.addEventListener('click', () => cmd('twitch_prediction_control', { op: 'resolve', winner_side: 'red' }, 'Twitch Prediction → Red Wins'));
el('btnTwitchCancel')?.addEventListener('click', () => cmd('twitch_prediction_control', { op: 'cancel' }, 'Twitch Prediction Cancelled'));

// 1-Click Riot Bo5 Music Importer, Automatic OBS Audio Setup & SFX Mixer
function startRiotBo5Import() {
  const drawer = el('drawerMusic');
  if (drawer) drawer.open = true;
  cmd('import_riot_music', {}, '⬇ Importing Riot Bo5 Music Pack (11 Songs)…');
}
el('btnImportRiotMusic')?.addEventListener('click', startRiotBo5Import);
el('btnQuickImportRiot')?.addEventListener('click', startRiotBo5Import);
el('btnImportCustomMusic')?.addEventListener('click', () => {
  const url = el('customPlaylistUrlIn')?.value.trim() || '';
  const bucket = el('customPlaylistBucket')?.value || 'break';
  if (!url) return showToast('Paste a YouTube playlist or track URL first');
  cmd('import_riot_music', { custom_playlist_url: url, bucket }, `⬇ Importing custom URL into ${bucket}/…`);
});

el('btnSetupObsAudio')?.addEventListener('click', () => {
  cmd('setup_obs_audio', {}, '🔊 Setting up Mic, League, Discord, Music & SFX in OBS…');
});
el('btnSfxMute')?.addEventListener('click', () => {
  lastSfxMuted = !lastSfxMuted;
  cmd('sfx_control', { muted: lastSfxMuted }, lastSfxMuted ? '🔇 Broadcast SFX Muted' : '🔊 Broadcast SFX Unmuted');
});
el('sfxVolSlider')?.addEventListener('input', (e) => {
  const pct = Math.max(0, Math.min(100, Number(e.target.value) || 0));
  if (el('sfxVolVal')) el('sfxVolVal').textContent = `${pct}%`;
  if (sfxVolDebounce) window.clearTimeout(sfxVolDebounce);
  sfxVolDebounce = window.setTimeout(() => {
    cmd('sfx_control', { volume: pct / 100 }, `Broadcast SFX Volume → ${pct}%`);
  }, 100);
});
el('btnTestSfx')?.addEventListener('click', () => {
  cmd('test_sfx', { kind: 'stinger_in', team: 'blue' }, '▶ Test SFX Fired!');
});

// Single-Caster Global Hotkeys: F7 = Auto-Camera, F8 = Funny Comms, F9 = Veto Replay, F10 = Force Replay, Shift+H = Panic Hide HUD
window.addEventListener('keydown', (e) => {
  const tag = String(document.activeElement?.tagName || '').toUpperCase();
  const isTyping = tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT';
  if (e.shiftKey && !e.ctrlKey && !e.altKey && (e.key === 'H' || e.key === 'h') && !isTyping) {
    e.preventDefault();
    togglePanicHideHud();
    return;
  }
  if (e.key === 'F7') {
    e.preventDefault();
    toggleAutoCamera();
  } else if (e.key === 'F8') {
    e.preventDefault();
    if (lastFeatures.discord_comms === false || lastFeatures.funny_moments === false) {
      showToast('Comms / Funny Moments toggled OFF');
      return;
    }
    cmd('mark_funny_moment', { t_game_s: lastGameTimeS, label: 'Hotkey F8 Funny Comms' }, 'F8: ★ Funny Comms Marked!');
  } else if (e.key === 'F9') {
    e.preventDefault();
    cmd('veto_replay', { reason: 'hotkey_f9' }, 'F9: Replay Vetoed / Aborted');
  } else if (e.key === 'F10') {
    e.preventDefault();
    cmd('force_replay', {}, 'F10: Instant Replay Forced');
  }
});

bindDirtyTracking();
buildFeatureTogglesDom();
renderChapters(DEFAULT_CHAPTERS);
fetchDiv2Teams();
refreshObsInputs();
client.start();
