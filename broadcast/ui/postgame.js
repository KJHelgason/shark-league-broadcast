/* ==========================================================================
   Worlds Post-Game Automated Sequence Controller
   Handles: postgame_debrief | postgame_montage | postgame_breakdown | awaiting_next_draft
   - Zero 10 Hz innerHTML destruction (dataset.sig caching across all 4 phases)
   - Phase swaps synchronized to 310ms midpoint of the Worlds stinger wipe
   - Directional Breakdown slide transitions + gliding active tab countdown bar
   - Cinematic Gameplay Montage with Ken Burns splash art + telemetry + scrub bar
   - Collision-free turning-point pills + SVG stroke-dashoffset curve draw-in
   Supports ?preview=1, ?phase=..., ?slide=..., ?cams=0|1|2 for inspection
   ========================================================================== */

import {
  BroadcastClient,
  champIconUrl,
  champKey,
  escapeHtml,
  featureOn,
  fmtClock,
  fmtGold,
  fmtInt,
  fmtSignedGold,
  itemIconUrl,
  roleShort,
  safeImgHtml,
  seriesWinNeed,
  triggerStinger,
} from '/ui/shared.js';

const params = new URLSearchParams(window.location.search);
if (params.get('preview') === '1' || params.get('debug') === 'backdrop') {
  document.body.classList.add('preview-mode');
}
const forcedPhase = params.get('phase');
const forcedSlide = params.get('slide');
const forcedCams = params.get('cams');

const el = (id) => document.getElementById(id);

const PHASE_MAP = {
  postgame_debrief: 'phaseDebrief',
  postgame_montage: 'phaseMontage',
  postgame_breakdown: 'phaseBreakdown',
  awaiting_next_draft: 'phaseAwait',
};

const SLIDE_ORDER = ['combat_share', 'gold_wp_story', 'player_wpa', 'series_fearless'];

let lastStingerSeq = -1;
let lastStingerFiredAt = 0;
let displayedPhase = null;
let pendingPhaseTimer = null;
let activeAudioUrl = null;
let activeVideoUrl = null;
let lastMontageClipKey = null;
let lastServerMontageIdx = -1;
let localPlaylistOffset = 0;
let lastMontageCount = 0;
let videoPlayActive = false;
let waveformInitialized = false;
let lastSlideKind = null;
let lastSlideDataSig = null;
let slideChangedAtMs = performance.now();

function isSafeMediaUrl(raw) {
  const s = String(raw || '').trim();
  return Boolean(s && /^(\/|https?:\/\/)/i.test(s));
}

function hasRealDamage(p) {
  return Boolean(p && Number(p.damage_dealt || 0) > 0 && !p.damage_estimated);
}

function hasRealWpa(val, pg) {
  if (val == null || Number.isNaN(Number(val))) return false;
  if (pg?.stats_source === 'live' && Number(val) === 0) return false;
  return true;
}

function setText(node, text) {
  if (!node) return;
  const val = String(text ?? '');
  if (node.textContent !== val) node.textContent = val;
}

function setHtmlCached(node, sig, buildHtml) {
  if (!node) return false;
  if (node.dataset.sig === sig) return false;
  node.dataset.sig = sig;
  node.innerHTML = buildHtml();
  return true;
}

function plural(n, singular, pluralWord = null) {
  const count = Math.round(Number(n) || 0);
  const word = count === 1 ? singular : (pluralWord || `${singular}S`);
  return `${count} ${word}`;
}

function cleanRiotName(riotId) {
  return String(riotId || '').split('#')[0] || 'Player';
}

function splashUrl(champName, explicitKey = null) {
  const k = champKey(champName, explicitKey);
  return k ? `/assets/splash/${encodeURIComponent(k)}.jpg` : '';
}

function renderTeamLogoMarkup(team, side) {
  const tag = escapeHtml(team?.tag || (side === 'blue' ? 'BLU' : 'RED'));
  const name = escapeHtml(team?.name || side);
  const url = team?.logo_url;
  if (url) {
    return `<img src="${escapeHtml(url)}" alt="${name}" loading="eager" onerror="this.outerHTML='<div class=\\'team-crest ${side}\\'>${tag}</div>'">`;
  }
  return `<div class="team-crest ${side}">${tag}</div>`;
}

function renderBurnedTile(champ) {
  const label = escapeHtml(String(champ || ''));
  return `
    <div class="pg-burned-tile" title="${label}">
      ${safeImgHtml(champIconUrl(champ), champ)}
      <span class="pg-burned-lbl">${label}</span>
    </div>
  `;
}

function buildFallbackPostgame(state) {
  const frame = state.frame || {};
  const cfg = state.config || {};
  const blueTag = frame.blue?.tag || cfg.blue_team?.tag || 'BLU';
  const redTag = frame.red?.tag || cfg.red_team?.tag || 'RED';
  const blue = frame.blue || { tag: blueTag, kills: 0, gold: 0, towers: 0, drakes: [], barons: 0 };
  const red = frame.red || { tag: redTag, kills: 0, gold: 0, towers: 0, drakes: [], barons: 0 };
  const durS = Math.max(0, Number(frame.t_game_s || 0));
  const durMin = Math.max(1, durS / 60);
  const players = (frame.players || []).map((p, idx) => {
    const teamKills = Math.max(1, p.team === 'blue' ? (blue.kills || 0) : (red.kills || 0));
    const k = Number(p.kills || 0);
    const d = Number(p.deaths || 0);
    const a = Number(p.assists || 0);
    const cs = Number(p.cs || 0);
    return {
      slot: p.slot ?? idx,
      team: p.team,
      role: p.role,
      riot_id: p.display_name || p.riot_id || `Player ${idx + 1}`,
      champ: p.champion || '',
      champion_key: p.champion_key || '',
      level: p.level || 1,
      kda: `${k}/${d}/${a}`,
      cs,
      cs_per_min: durS > 0 ? Number((cs / durMin).toFixed(1)) : 0,
      gold: Number(p.gold_est || 0),
      damage_dealt: 0,
      dpm: 0,
      damage_share: 0,
      damage_taken: 0,
      damage_estimated: true,
      kp_pct: (blue.kills || red.kills) ? Math.min(100, Math.round(((k + a) / teamKills) * 100)) : 0,
      vision_score: Math.round(Number(p.ward_score || 0)),
      items: p.items || [],
      role_quest_done: Boolean(p.role_quest_done),
      build_wpa_pp: null,
      keystone_wpa_pp: null,
      is_mvp: false,
    };
  });
  const winnerSide = (blue.gold || 0) >= (red.gold || 0) ? 'blue' : 'red';
  return {
    game_number: cfg.game_number || 1,
    stats_source: 'live',
    winner_side: winnerSide,
    winner_tag: winnerSide === 'blue' ? blueTag : redTag,
    duration_s: durS,
    blue_kills: blue.kills || 0,
    red_kills: red.kills || 0,
    blue_gold: blue.gold || 0,
    red_gold: red.gold || 0,
    blue_towers: blue.towers || 0,
    red_towers: red.towers || 0,
    blue_drakes: blue.drakes || [],
    red_drakes: red.drakes || [],
    blue_barons: blue.barons || 0,
    red_barons: red.barons || 0,
    mvp: null,
    players,
    gold_history: state.gold_history || [],
    wp_history: state.wp_history || [],
    turning_points: [],
    series_update: {
      blue_wins: Number(cfg.blue_team?.series_score || 0),
      red_wins: Number(cfg.red_team?.series_score || 0),
      next_game_number: (cfg.game_number || 1) + 1,
      fearless_burned_next: state.draft?.fearless_burned || [],
    },
    highlights: [],
  };
}

let lastCasterSig = '';
function updateCasterNameplates(casterSetup) {
  const casters = Array.isArray(casterSetup?.casters) ? casterSetup.casters : [];
  const sig = JSON.stringify(casters.slice(0, 2));
  if (sig === lastCasterSig) return;
  lastCasterSig = sig;
  [0, 1].forEach((idx) => {
    const c = casters[idx] || {
      name: idx === 0 ? 'Caster 1' : 'Co-Caster',
      role: idx === 0 ? 'Play-by-Play' : 'Color Analyst',
      handle: '',
    };
    document.querySelectorAll(`[data-cam-name="${idx}"]`).forEach((n) => {
      n.textContent = String(c.name || `CASTER ${idx + 1}`).toUpperCase();
    });
    document.querySelectorAll(`[data-cam-sub="${idx}"]`).forEach((h) => {
      h.textContent = [c.role, c.handle].filter(Boolean).join(' · ').toUpperCase() || 'CASTING DESK';
    });
  });
}

/* ==========================================================================
   COLLISION-FREE DUAL GOLD + WIN PROBABILITY SVG WITH DRAW-IN ANIMATION
   ========================================================================== */
function renderMiniGoldSvg(svgEl, history, blueTag, redTag, wpHistory = null, turningPoints = [], animate = false) {
  if (!svgEl) return;
  const vb = (svgEl.getAttribute('viewBox') || '0 0 680 156').split(' ').map(Number);
  const W = vb[2] || 680;
  const H = vb[3] || 156;
  if (!Array.isArray(history) || history.length < 2) {
    svgEl.innerHTML = `
      <line x1="40" y1="${(H / 2).toFixed(1)}" x2="${W - 24}" y2="${(H / 2).toFixed(1)}" stroke="rgba(255,255,255,0.16)" stroke-dasharray="5 5"/>
      <text x="${(W / 2).toFixed(1)}" y="${(H / 2 + 4).toFixed(1)}" text-anchor="middle" fill="#7D889F" font-size="12" font-weight="700" font-family="Inter, sans-serif">NO GOLD TIMELINE RECORDED FOR THIS GAME</text>
    `;
    return;
  }
  const pts = history;
  const isLarge = W >= 900;
  const padL = isLarge ? 58 : 46;
  const padR = isLarge && Array.isArray(wpHistory) && wpHistory.length >= 2 ? 52 : 16;
  const padT = isLarge ? 48 : 16;
  const padB = isLarge ? 32 : 22;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const midY = padT + plotH / 2;
  const halfH = plotH / 2;

  const maxT = Math.max(300, ...pts.map((p) => Number(p.t ?? p.t_s ?? 0) || 0));
  const maxAbs = Math.max(2000, ...pts.map((p) => Math.abs(Number(p.diff) || 0)));
  const scale = maxAbs <= 3000 ? 3000 : maxAbs <= 6000 ? 6000 : Math.ceil(maxAbs / 4000) * 4000;

  const xOf = (t) => padL + (Math.max(0, Math.min(maxT, Number(t) || 0)) / maxT) * plotW;
  const yOf = (d) => midY - (Math.max(-scale, Math.min(scale, Number(d) || 0)) / scale) * halfH;

  const coords = pts.map((p) => {
    const tVal = Number(p.t ?? p.t_s ?? 0) || 0;
    return { x: xOf(tVal), y: yOf(p.diff), t: tVal, diff: Number(p.diff) || 0, event: p.event };
  });
  const lineD = coords.map((c, i) => `${i === 0 ? 'M' : 'L'}${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(' ');
  const areaD = `${lineD} L${coords[coords.length - 1].x.toFixed(1)},${midY.toFixed(1)} L${coords[0].x.toFixed(1)},${midY.toFixed(1)} Z`;

  // X-axis minute ticks + subtle vertical gridlines
  const totalMin = Math.max(5, Math.ceil(maxT / 60));
  const stepMin = totalMin <= 20 ? 5 : totalMin <= 40 ? 5 : 10;
  let xTicksHtml = '';
  for (let m = 0; m <= totalMin; m += stepMin) {
    const tSec = m * 60;
    if (tSec > maxT * 1.02) break;
    const tx = xOf(Math.min(tSec, maxT));
    xTicksHtml += `
      <line x1="${tx.toFixed(1)}" y1="${padT}" x2="${tx.toFixed(1)}" y2="${H - padB}" stroke="rgba(255,255,255,0.06)" stroke-width="1"/>
      <text x="${tx.toFixed(1)}" y="${H - 8}" text-anchor="middle" fill="#7D889F" font-size="${isLarge ? 11 : 9.5}" font-weight="700" font-family="Inter, sans-serif">${m}m</text>
    `;
  }

  // Optional right-axis WP grid + dashed gold curve
  let wpLineHtml = '';
  let wpAxisHtml = '';
  if (Array.isArray(wpHistory) && wpHistory.length >= 2) {
    const wpD = wpHistory
      .map((w, i) => {
        const wx = xOf(w.t ?? w.t_s ?? 0);
        const wp = Math.max(0.02, Math.min(0.98, Number(w.wp_blue ?? 0.5)));
        const wy = padT + (1 - wp) * plotH;
        return `${i === 0 ? 'M' : 'L'}${wx.toFixed(1)},${wy.toFixed(1)}`;
      })
      .join(' ');
    wpLineHtml = `<path d="${wpD}" fill="none" stroke="#E8C266" stroke-width="2.6" ${animate ? 'pathLength="1000" class="svg-anim-wp"' : 'stroke-dasharray="7 4"'}/>`;
    if (isLarge) {
      wpAxisHtml = `
        <text x="${W - padR + 8}" y="${padT + 4}" text-anchor="start" fill="#E8C266" font-size="10.5" font-weight="800" font-family="Inter, sans-serif">100%</text>
        <text x="${W - padR + 8}" y="${midY + 4}" text-anchor="start" fill="#9AA4B8" font-size="10" font-weight="700" font-family="Inter, sans-serif">50%</text>
        <text x="${W - padR + 8}" y="${H - padB + 4}" text-anchor="start" fill="#E8C266" font-size="10.5" font-weight="800" font-family="Inter, sans-serif">0%</text>
      `;
    }
  }

  // Collision-avoiding turning-point pills (read tp.t ?? tp.t_s ?? tp.t_game_s ?? 0)
  const rawTps = (Array.isArray(turningPoints) && turningPoints.length ? turningPoints : coords.filter((c) => c.event)).slice(0, 6);
  const parsedTps = rawTps
    .map((tp) => {
      const tSec = Number(tp.t ?? tp.t_s ?? tp.t_game_s ?? 0) || 0;
      const lbl = String(tp.label || tp.title || tp.event || 'Key Play').slice(0, 18);
      return { tSec, rawX: xOf(tSec), lbl, clock: tp.clock || fmtClock(tSec) };
    })
    .filter((tp) => tp.tSec > 0 || rawTps.length === 1)
    .sort((a, b) => a.rawX - b.rawX);

  const minPillX = padL + (isLarge ? 72 : 52);
  const maxPillX = W - padR - (isLarge ? 72 : 52);
  const rowLastRight = [-9999, -9999];

  const markers = parsedTps
    .map((tp) => {
      const pillText = isLarge ? `${tp.clock} · ${tp.lbl}` : tp.lbl;
      const pillW = Math.min(isLarge ? 186 : 118, Math.max(76, pillText.length * (isLarge ? 6.6 : 5.8) + 18));
      let px = Math.max(minPillX + pillW / 2, Math.min(maxPillX - pillW / 2, tp.rawX));
      // Pick non-colliding vertical tier (row 0 or row 1)
      let row = 0;
      if (isLarge) {
        if (px - pillW / 2 < rowLastRight[0] + 10) {
          if (px - pillW / 2 >= rowLastRight[1] + 10) {
            row = 1;
          } else {
            row = rowLastRight[0] <= rowLastRight[1] ? 0 : 1;
            px = Math.min(maxPillX - pillW / 2, Math.max(px, rowLastRight[row] + 10 + pillW / 2));
          }
        }
      } else if (px - pillW / 2 < rowLastRight[0] + 8) {
        px = Math.min(maxPillX - pillW / 2, rowLastRight[0] + 8 + pillW / 2);
      }
      rowLastRight[row] = px + pillW / 2;

      const py = isLarge ? (row === 0 ? 10 : 30) : 2;
      const pillH = isLarge ? 18 : 14;
      const lineTop = py + pillH;

      return `
        <line x1="${tp.rawX.toFixed(1)}" y1="${padT}" x2="${tp.rawX.toFixed(1)}" y2="${H - padB}" stroke="rgba(232,194,102,0.36)" stroke-dasharray="3 3"/>
        <line x1="${tp.rawX.toFixed(1)}" y1="${padT}" x2="${px.toFixed(1)}" y2="${lineTop}" stroke="rgba(232,194,102,0.55)" stroke-width="1"/>
        <circle cx="${tp.rawX.toFixed(1)}" cy="${padT}" r="2.8" fill="#F6DA8A"/>
        <rect x="${(px - pillW / 2).toFixed(1)}" y="${py}" width="${pillW.toFixed(1)}" height="${pillH}" rx="3" fill="rgba(11,15,25,0.94)" stroke="rgba(232,194,102,0.72)" stroke-width="1"/>
        <text x="${px.toFixed(1)}" y="${py + pillH - 4.5}" text-anchor="middle" fill="#F6DA8A" font-size="${isLarge ? 10 : 8.5}" font-weight="800" font-family="Inter, sans-serif">${escapeHtml(pillText)}</text>
      `;
    })
    .join('');

  const clipId = `${svgEl.id || 'pgG'}_${isLarge ? 'lg' : 'sm'}`;
  const animLineCls = animate ? 'pathLength="1000" class="svg-anim-line"' : '';
  const animAreaCls = animate ? 'class="svg-anim-area"' : '';

  svgEl.innerHTML = `
    <defs>
      <clipPath id="${clipId}B"><rect x="${padL}" y="${padT}" width="${plotW}" height="${halfH}"/></clipPath>
      <clipPath id="${clipId}R"><rect x="${padL}" y="${midY}" width="${plotW}" height="${halfH}"/></clipPath>
    </defs>
    ${xTicksHtml}
    <line x1="${padL}" y1="${padT}" x2="${W - padR}" y2="${padT}" stroke="rgba(255,255,255,0.08)" stroke-width="1"/>
    <line x1="${padL}" y1="${midY}" x2="${W - padR}" y2="${midY}" stroke="rgba(255,255,255,0.30)" stroke-width="1"/>
    <line x1="${padL}" y1="${H - padB}" x2="${W - padR}" y2="${H - padB}" stroke="rgba(255,255,255,0.10)" stroke-width="1"/>
    <text x="${padL - 8}" y="${padT + 4}" text-anchor="end" fill="#5CA0FF" font-size="${isLarge ? 11 : 10}" font-weight="800" font-family="Inter, sans-serif">+${(scale / 1000).toFixed(0)}K</text>
    <text x="${padL - 8}" y="${midY + 4}" text-anchor="end" fill="#9AA4B8" font-size="${isLarge ? 10.5 : 10}" font-weight="700" font-family="Inter, sans-serif">0</text>
    <text x="${padL - 8}" y="${H - padB + 4}" text-anchor="end" fill="#FF6B7D" font-size="${isLarge ? 11 : 10}" font-weight="800" font-family="Inter, sans-serif">-${(scale / 1000).toFixed(0)}K</text>
    ${wpAxisHtml}
    <path d="${areaD}" fill="rgba(43,127,255,0.28)" clip-path="url(#${clipId}B)" ${animAreaCls}/>
    <path d="${areaD}" fill="rgba(238,62,84,0.28)" clip-path="url(#${clipId}R)" ${animAreaCls}/>
    <path d="${lineD}" fill="none" stroke="#5CA0FF" stroke-width="${isLarge ? 2.8 : 2.3}" clip-path="url(#${clipId}B)" ${animLineCls}/>
    <path d="${lineD}" fill="none" stroke="#FF6B7D" stroke-width="${isLarge ? 2.8 : 2.3}" clip-path="url(#${clipId}R)" ${animLineCls}/>
    ${wpLineHtml}
    ${markers}
  `;
}

/* ==========================================================================
   PHASE 1: POST-GAME DEBRIEF (Signature-Cached, Real Logos, Pluralized Grammar)
   ========================================================================== */
function renderDebrief(pg, showFlow, config) {
  const blueTeam = config.blue_team || { tag: 'BLU', name: 'Blue Team' };
  const redTeam = config.red_team || { tag: 'RED', name: 'Red Team' };
  const blueTag = blueTeam.tag || 'BLU';
  const redTag = redTeam.tag || 'RED';
  const blueName = blueTeam.name || 'Blue Team';
  const redName = redTeam.name || 'Red Team';
  const winSide = pg.winner_side === 'red' ? 'red' : 'blue';
  const winTeam = winSide === 'blue' ? blueTeam : redTeam;
  const winName = winTeam.name || (winSide === 'blue' ? blueName : redName);

  // Header Logos & Victory Pill (cached)
  const winLogoEl = el('dbWinLogo');
  if (winLogoEl) {
    winLogoEl.className = `post-header-logo ${winSide}`;
    setHtmlCached(winLogoEl, `${winSide}|${winTeam.tag}|${winTeam.logo_url || ''}`, () =>
      renderTeamLogoMarkup(winTeam, winSide)
    );
  }
  setHtmlCached(el('dbBlueMiniLogo'), `b|${blueTag}|${blueTeam.logo_url || ''}`, () =>
    renderTeamLogoMarkup(blueTeam, 'blue')
  );
  setHtmlCached(el('dbRedMiniLogo'), `r|${redTag}|${redTeam.logo_url || ''}`, () =>
    renderTeamLogoMarkup(redTeam, 'red')
  );

  const vp = el('dbVictoryPill');
  vp.className = `victory-pill ${winSide}`;
  const winBadgeTag = winTeam.tag || pg.winner_tag || winName;
  setHtmlCached(vp, `${winBadgeTag}`, () => `<span>${escapeHtml(winBadgeTag)} VICTORY</span>`);

  setText(el('dbHeadline'), `${String(winName).toUpperCase()} TAKES GAME ${pg.game_number}`);
  setText(el('dbSubline'), `${config.league_name || 'SHARK GAMING-LIGAEN'} · POST-GAME DEBRIEF · PATCH ${config.patch || '26.22'}`);

  setText(el('dbBlueTag'), blueTag);
  setText(el('dbRedTag'), redTag);
  setText(el('dbBlueKills'), String(pg.blue_kills || 0));
  setText(el('dbRedKills'), String(pg.red_kills || 0));
  setText(el('dbDuration'), fmtClock(pg.duration_s || 0));

  // Lightweight 10 Hz timer updates (textContent only, zero DOM rebuild)
  const timerEl = el('dbTimer');
  setText(timerEl, fmtClock(showFlow.phase_remaining_s || 0));
  timerEl.classList.toggle('paused', Boolean(showFlow.timer_paused));

  const commsOn = featureOn(config, 'discord_comms');
  const montageOn = featureOn(config, 'postgame_montage');
  const breakdownOn = featureOn(config, 'postgame_breakdown');
  setText(
    el('dbNextLabel'),
    montageOn
      ? commsOn
        ? 'UP NEXT: VOICE COMMS MONTAGE'
        : 'UP NEXT: HIGHLIGHTS REEL'
      : breakdownOn
      ? 'UP NEXT: DEEP BREAKDOWN'
      : 'UP NEXT: NEXT DRAFT'
  );
  setText(
    el('dbMontageStatus'),
    !montageOn
      ? 'MONTAGE SKIPPED'
      : showFlow.montage_status === 'ready'
      ? 'MONTAGE READY ✓'
      : showFlow.montage_status === 'building'
      ? commsOn
        ? 'COMPILING COMMS REEL...'
        : 'COMPILING HIGHLIGHTS...'
      : `STATUS: ${String(showFlow.montage_status || 'IDLE').toUpperCase()}`
  );

  // Background-preload montage clip 0 during Debrief so Scene_Montage opens with ZERO black flash!
  if (montageOn && Array.isArray(showFlow.montage_clips) && showFlow.montage_clips.length) {
    preloadMontageUrls(showFlow.montage_clips.slice(0, 2).map((c) => c?.url || c?.video_url));
  }

  // 10-Player Stat Table (signature-cached!)
  const players = pg.players || [];
  const tableSig = JSON.stringify([
    pg.game_number,
    pg.blue_gold,
    pg.red_gold,
    pg.blue_towers,
    pg.red_towers,
    pg.blue_barons,
    pg.red_barons,
    (pg.blue_drakes || []).length,
    (pg.red_drakes || []).length,
    blueName,
    redName,
    players.map((p) => [p.riot_id, p.champ, p.kda, p.cs, p.gold, p.damage_dealt, p.kp_pct, p.build_wpa_pp, p.is_mvp, p.items]),
  ]);

  setHtmlCached(el('dbStatsBody'), tableSig, () => {
    const anyRealDmg = players.some((p) => hasRealDamage(p));
    const maxDmg = Math.max(1000, ...players.map((p) => (hasRealDamage(p) ? Number(p.damage_dealt || 0) : 0)));
    const renderRows = (side) =>
      players
        .filter((p) => p.team === side)
        .map((p) => {
          const realDmg = hasRealDamage(p);
          const pct = realDmg ? Math.max(4, Math.min(100, (Number(p.damage_dealt || 0) / maxDmg) * 100)) : 0;
          const itemsHtml = (p.items || [])
            .slice(0, 6)
            .map((id) => `<div class="pgr-item">${safeImgHtml(itemIconUrl(id), String(id), '')}</div>`)
            .join('');
          const wpaValid = hasRealWpa(p.build_wpa_pp, pg);
          const wpa = wpaValid ? Number(p.build_wpa_pp) : 0;
          const wpaTxt = wpaValid ? `${wpa >= 0 ? '+' : ''}${wpa.toFixed(1)}pp` : '—';
          const wpaCls = !wpaValid ? 'neutral' : wpa >= 0 ? 'pos' : 'neg';
          return `
            <div class="pg-player-row ${p.is_mvp ? 'mvp' : ''}">
              <div class="pgr-champ">
                <div class="pgr-port">
                  ${safeImgHtml(champIconUrl(p.champ, p.champion_key), p.champ)}
                  <span class="pgr-lvl tabular">${p.level}</span>
                </div>
                <div style="min-width:0;">
                  <div class="pgr-name">${p.is_mvp ? '★ ' : ''}${escapeHtml(cleanRiotName(p.riot_id))}</div>
                  <div class="pgr-role">${escapeHtml(roleShort(p.role))} · ${escapeHtml(p.champ)}</div>
                </div>
              </div>
              <div class="tabular">${escapeHtml(p.kda)}</div>
              <div class="tabular">${p.cs} <span style="color:var(--text-muted);font-size:11px;">(${Number(p.cs_per_min || 0).toFixed(1)})</span></div>
              <div class="tabular" style="color:var(--text-cream);">${Number(p.gold || 0) > 0 ? fmtGold(p.gold) : '—'}</div>
              <div class="pgr-dmg-bar-wrap">
                <div class="pgr-dmg-track">${realDmg ? `<div class="pgr-dmg-fill ${side}" style="width:${pct.toFixed(1)}%;"></div>` : ''}</div>
                <span class="pgr-dmg-val tabular" style="${realDmg ? '' : 'color:var(--text-muted);'}">${realDmg ? fmtGold(p.damage_dealt) : (anyRealDmg ? '0' : '—')}</span>
              </div>
              <div class="pgr-kp-val tabular">${Math.round(p.kp_pct || 0)}%</div>
              <div class="pgr-items">${itemsHtml}</div>
              <div class="wpa-pill tabular ${wpaCls}">${wpaTxt}</div>
            </div>
          `;
        })
        .join('');

    return `
      <div class="pg-team-divider blue">
        <span>${escapeHtml(blueName)} (${escapeHtml(blueTag)})</span>
        <span class="tabular">${fmtGold(pg.blue_gold)} GOLD · ${plural(pg.blue_towers, 'TOWER')} · ${plural((pg.blue_drakes || []).length, 'DRAKE')} · ${plural(pg.blue_barons, 'BARON')}</span>
      </div>
      ${renderRows('blue')}
      <div class="pg-team-divider red">
        <span>${escapeHtml(redName)} (${escapeHtml(redTag)})</span>
        <span class="tabular">${fmtGold(pg.red_gold)} GOLD · ${plural(pg.red_towers, 'TOWER')} · ${plural((pg.red_drakes || []).length, 'DRAKE')} · ${plural(pg.red_barons, 'BARON')}</span>
      </div>
      ${renderRows('red')}
    `;
  });

  // Gold Diff Mini Graph (signature-cached!)
  const gDiff = (pg.blue_gold || 0) - (pg.red_gold || 0);
  setText(el('dbGoldSummary'), `FINAL DIFF: ${gDiff >= 0 ? blueTag : redTag} ${fmtSignedGold(Math.abs(gDiff))}`);
  const goldSvg = el('dbGoldSvg');
  const goldSig = JSON.stringify([pg.game_number, (pg.gold_history || []).length, gDiff, blueTag, redTag]);
  if (goldSvg && goldSvg.dataset.sig !== goldSig) {
    goldSvg.dataset.sig = goldSig;
    renderMiniGoldSvg(goldSvg, pg.gold_history, blueTag, redTag, null, [], true);
  }

  // Objectives Summary (signature-cached with pluralized labels!)
  const objSig = JSON.stringify([
    blueTag,
    redTag,
    pg.blue_towers,
    pg.red_towers,
    pg.blue_drakes,
    pg.red_drakes,
    pg.blue_barons,
    pg.red_barons,
    pg.blue_gold,
    pg.red_gold,
  ]);
  setHtmlCached(el('dbObjSummary'), objSig, () => `
    <div style="background:var(--bg-elevated);padding:10px;border-left:3px solid var(--blue-primary);">
      <div class="eyebrow">${escapeHtml(blueTag)} OBJECTIVES</div>
      <div class="display" style="font-size:21px;margin-top:4px;color:#fff;">${plural(pg.blue_towers, 'TOWER')} · ${plural((pg.blue_drakes || []).length, 'DRAKE')} · ${plural(pg.blue_barons, 'BARON')}</div>
      <div style="font-size:11px;color:var(--text-secondary);margin-top:2px;">${escapeHtml((pg.blue_drakes || []).join(', ') || 'No Drakes')}</div>
    </div>
    <div style="background:var(--bg-elevated);padding:10px;border-left:3px solid var(--red-primary);">
      <div class="eyebrow">${escapeHtml(redTag)} OBJECTIVES</div>
      <div class="display" style="font-size:21px;margin-top:4px;color:#fff;">${plural(pg.red_towers, 'TOWER')} · ${plural((pg.red_drakes || []).length, 'DRAKE')} · ${plural(pg.red_barons, 'BARON')}</div>
      <div style="font-size:11px;color:var(--text-secondary);margin-top:2px;">${escapeHtml((pg.red_drakes || []).join(', ') || 'No Drakes')}</div>
    </div>
    <div style="grid-column:span 2;background:var(--bg-elevated);padding:8px 12px;display:flex;justify-content:space-between;align-items:center;">
      <span class="eyebrow">TOTAL GOLD COMPARISON</span>
      <span class="tabular" style="font-size:15px;font-weight:800;"><span style="color:var(--blue-bright);">${fmtGold(pg.blue_gold)}</span> vs <span style="color:var(--red-bright);">${fmtGold(pg.red_gold)}</span></span>
    </div>
  `);

  // MVP Card (signature-cached)
  const mvp = pg.mvp || players.find((p) => p.is_mvp) || players[0];
  if (mvp) {
    const mvpDpmStr = hasRealDamage(mvp) && Number(mvp.dpm || 0) > 0 ? `${fmtInt(mvp.dpm)} DPM` : `${mvp.cs || 0} CS`;
    const mvpSig = JSON.stringify([mvp.riot_id, mvp.champ, mvp.kda, mvpDpmStr, mvp.kp_pct]);
    setHtmlCached(el('dbMvpCard'), mvpSig, () => `
      <div class="mvp-port">${safeImgHtml(champIconUrl(mvp.champ, mvp.champion_key), mvp.champ)}</div>
      <div style="min-width:0;">
        <div class="eyebrow" style="color:var(--gold-bright);">★ PLAYER OF THE GAME</div>
        <div class="display" style="font-size:30px;color:#fff;line-height:1;">${escapeHtml(cleanRiotName(mvp.riot_id))}</div>
        <div style="font-size:13px;color:var(--text-secondary);font-weight:700;margin-top:3px;" class="tabular">
          ${escapeHtml(mvp.champ)} · ${escapeHtml(mvp.kda)} · ${escapeHtml(mvpDpmStr)} · ${Math.round(mvp.kp_pct || 0)}% KP
        </div>
      </div>
    `);
  } else {
    setHtmlCached(el('dbMvpCard'), 'empty', () => '');
  }
}

/* ==========================================================================
   PHASE 2: WORLDS CINEMATIC HIGHLIGHTS & VOICE COMMS MONTAGE
   ========================================================================== */
function ensureWaveformDom() {
  if (waveformInitialized) return;
  waveformInitialized = true;
  const container = el('waveformBars');
  let html = '';
  for (let i = 0; i < 64; i += 1) {
    html += `<div class="wf-bar" data-wf-idx="${i}" style="height:24%;"></div>`;
  }
  container.innerHTML = html;
}

const montagePreloadPool = new Map();

function preloadMontageUrls(urls) {
  const valid = (Array.isArray(urls) ? urls : [])
    .filter((u) => isSafeMediaUrl(u))
    .map((u) => String(u).trim());
  const keep = new Set(valid.slice(0, 2));
  // Release old preloaders outside the active lookahead window
  for (const [u, v] of montagePreloadPool.entries()) {
    if (!keep.has(u)) {
      try {
        v.pause();
        v.removeAttribute('src');
        v.load();
      } catch {}
      montagePreloadPool.delete(u);
    }
  }
  for (const u of keep) {
    if (montagePreloadPool.has(u)) continue;
    try {
      const pv = document.createElement('video');
      pv.preload = 'auto';
      pv.muted = true;
      pv.playsInline = true;
      pv.src = u;
      pv.load();
      montagePreloadPool.set(u, pv);
    } catch {}
  }
}

function clearMontagePreloadPool() {
  for (const v of montagePreloadPool.values()) {
    try {
      v.pause();
      v.removeAttribute('src');
      v.load();
    } catch {}
  }
  montagePreloadPool.clear();
}

function stopMontageMedia() {
  const audio = el('montageAudio');
  const video = el('montageVideo');
  const hero = el('montageHero');
  const unmuteBtn = el('btnUnmuteComms');
  if (audio && !audio.paused) {
    audio.pause();
    audio.currentTime = 0;
  }
  if (video) {
    video.classList.remove('has-src', 'ready');
    try { video.pause(); } catch {}
    video.removeAttribute('src');
  }
  if (hero) hero.classList.remove('video-playing');
  if (unmuteBtn) {
    unmuteBtn.classList.remove('visible', 'video-unmute-needed');
  }
  activeAudioUrl = null;
  activeVideoUrl = null;
  videoPlayActive = false;
  localPlaylistOffset = 0;
  lastServerMontageIdx = -1;
}

function resolveClipChampion(clip, pg, clipIndex) {
  const players = pg.players || [];
  if (clip?.champion || clip?.champ) {
    const cName = clip.champion || clip.champ;
    const match = players.find((p) => String(p.champ || '').toLowerCase() === String(cName).toLowerCase());
    return { champ: cName, key: match?.champion_key || clip.champion_key || '', player: match ? cleanRiotName(match.riot_id) : '' };
  }
  // Try matching speaker or title/subtitle mention against roster players/champions
  const speakers = Array.isArray(clip?.comms_speakers) ? clip.comms_speakers : [];
  const textBlob = `${clip?.title || ''} ${clip?.subtitle || ''}`.toLowerCase();
  for (const p of players) {
    const cLow = String(p.champ || '').toLowerCase();
    const nLow = cleanRiotName(p.riot_id).toLowerCase();
    if ((cLow && textBlob.includes(cLow)) || (nLow && textBlob.includes(nLow))) {
      return { champ: p.champ, key: p.champion_key || '', player: cleanRiotName(p.riot_id) };
    }
  }
  for (const sp of speakers) {
    const spLow = String(sp || '').toLowerCase();
    const hit = players.find((p) => cleanRiotName(p.riot_id).toLowerCase().includes(spLow));
    if (hit) {
      return { champ: hit.champ, key: hit.champion_key || '', player: cleanRiotName(hit.riot_id) };
    }
  }
  // Spread across winning-team players so each highlight card has a distinct Worlds splash portrait
  const winPlayers = players.filter((p) => p.team === (pg.winner_side || 'blue'));
  const pool = winPlayers.length ? winPlayers : players;
  if (pool.length) {
    const picked = clipIndex === 0 && pg.mvp ? pg.mvp : pool[clipIndex % pool.length];
    return { champ: picked.champ, key: picked.champion_key || '', player: cleanRiotName(picked.riot_id) };
  }
  return { champ: 'Orianna', key: 'Orianna', player: '' };
}

function findMatchingTurningPoint(clip, pg) {
  const tps = pg.turning_points || [];
  if (!clip || !tps.length) return null;
  const ct = Number(clip.t_start_s || 0);
  let best = null;
  let bestDist = 45;
  for (const tp of tps) {
    const tt = Number(tp.t ?? tp.t_s ?? tp.t_game_s ?? 0);
    const d = Math.abs(tt - ct);
    if (d < bestDist) {
      bestDist = d;
      best = tp;
    }
  }
  return best;
}

function buildClipTelemetryBadges(clip, pg, config) {
  const badges = [];
  const tp = findMatchingTurningPoint(clip, pg);
  const blueTag = config.blue_team?.tag || 'BLU';
  const sub = String(clip.subtitle || '');

  // Timestamp badge
  badges.push({ k: 'GAME TIME', v: `@ ${fmtClock(clip.t_start_s || 0)}`, cls: '' });

  // Kills / Fight ratio from clip or subtitle
  const killMatch = sub.match(/(\d+\s*-\s*for\s*-\s*\d+|\d+\s*-\s*\d+\s*kills?)/i);
  if (clip.kills_summary) {
    badges.push({ k: 'FIGHT TRADE', v: String(clip.kills_summary), cls: 'blue' });
  } else if (killMatch) {
    badges.push({ k: 'FIGHT TRADE', v: killMatch[1].toUpperCase(), cls: 'blue' });
  }

  // Gold swing from turning point or subtitle
  const goldMatch = sub.match(/([+-]?\d+(?:\.\d+)?K?\s*gold)/i);
  if (tp && tp.gold_swing_blue != null && Number(tp.gold_swing_blue) !== 0) {
    const gs = Number(tp.gold_swing_blue);
    badges.push({ k: 'GOLD SWING', v: `${blueTag} ${fmtSignedGold(gs)}`, cls: gs >= 0 ? 'blue' : 'red' });
  } else if (goldMatch) {
    badges.push({ k: 'GOLD SWING', v: goldMatch[1].toUpperCase(), cls: 'green' });
  }

  // ΔWP from turning point
  if (tp && tp.wp_delta_blue != null && Number(tp.wp_delta_blue) !== 0) {
    const dw = Number(tp.wp_delta_blue);
    badges.push({ k: 'WIN PROB Δ', v: `${dw >= 0 ? '+' : ''}${dw.toFixed(1)}%`, cls: dw >= 0 ? 'green' : 'red' });
  }

  // Impact Score
  if (clip.score != null) {
    badges.push({ k: 'IMPACT RATING', v: `${Math.round(Number(clip.score) * 100)} / 100`, cls: '' });
  }

  return badges
    .slice(0, 4)
    .map((b) => `<div class="mt-stat-badge ${b.cls}"><span class="k">${escapeHtml(b.k)}</span><span class="v tabular">${escapeHtml(b.v)}</span></div>`)
    .join('');
}

function renderMontage(pg, showFlow, config) {
  ensureWaveformDom();
  const commsOn = featureOn(config, 'discord_comms');
  const montageSection = el('phaseMontage');
  montageSection.classList.toggle('no-comms', !commsOn);

  // Deduplicated Worlds header!
  const topPill = el('mtTopPill');
  if (topPill) {
    topPill.style.background = commsOn ? 'var(--baron-purple)' : 'var(--blue-primary)';
    setHtmlCached(topPill, commsOn ? 'comms' : 'hl', () => `<span>${commsOn ? 'VOICE COMMS' : 'HIGHLIGHTS'}</span>`);
  }
  setText(
    el('mtHeadline'),
    commsOn ? `GAME ${pg.game_number} · TEAM VOICE COMMS` : `GAME ${pg.game_number} TOP PLAYS`
  );
  setText(
    el('mtSubline'),
    commsOn
      ? 'RECORDED DISCORD TEAM CALLS · POST-GAME MONTAGE REEL'
      : 'WORLDS POST-GAME HIGHLIGHT STAGE · KEY FIGHTS & OUTPLAYS'
  );

  // Merge showFlow.montage_clips (real HTTP /api/clips/... entries from ReplayClipRecorder) with pg.highlights
  const sfClips = Array.isArray(showFlow.montage_clips) ? showFlow.montage_clips : [];
  const rawHighlights = Array.isArray(pg.highlights) ? pg.highlights : [];
  let highlights = [];
  if (rawHighlights.length) {
    const sfById = new Map(sfClips.filter((c) => c && c.moment_id).map((c) => [c.moment_id, c]));
    highlights = rawHighlights.map((h, i) => {
      const matched = (h.moment_id && sfById.get(h.moment_id)) || sfClips[i] || null;
      const resolvedUrl =
        (isSafeMediaUrl(h.video_url) && h.video_url) ||
        (matched && isSafeMediaUrl(matched.url) && matched.url) ||
        (matched && isSafeMediaUrl(matched.video_url) && matched.video_url) ||
        (isSafeMediaUrl(h.video_clip_path) && h.video_clip_path) ||
        null;
      return {
        ...h,
        video_url: resolvedUrl,
        seek_from_end_s: matched?.seek_from_end_s ?? h.duration_s ?? 12,
        is_trimmed_segment: Boolean(matched?.is_trimmed_segment || (resolvedUrl && resolvedUrl.startsWith('/api/montage/'))),
        comms_audio_url: h.comms_audio_url || matched?.comms_audio_url || null,
      };
    });
  } else if (sfClips.length) {
    highlights = sfClips.map((c, i) => ({
      moment_id: c.moment_id || `clip_${i + 1}`,
      title: c.title || `HIGHLIGHT CLIP ${i + 1}`,
      subtitle: c.subtitle || '',
      t_start_s: Number(c.t_start_s || 0),
      duration_s: Math.max(1, Number(c.duration_s || 12)),
      seek_from_end_s: Number(c.seek_from_end_s || c.duration_s || 12),
      is_trimmed_segment: Boolean(c.is_trimmed_segment || String(c.url || c.video_url || '').startsWith('/api/montage/')),
      kind: c.kind || 'teamfight',
      video_url: isSafeMediaUrl(c.url || c.video_url) ? (c.url || c.video_url) : null,
      comms_audio_url: c.comms_audio_url || null,
      score: c.score,
    }));
  }

  const stitchedUrl = isSafeMediaUrl(showFlow.montage_video_url) ? String(showFlow.montage_video_url).trim() : null;
  const serverIdx = Number(showFlow.montage_active_index || 0);
  if (serverIdx !== lastServerMontageIdx) {
    lastServerMontageIdx = serverIdx;
    localPlaylistOffset = 0;
  }
  lastMontageCount = highlights.length;

  const rawIdx = highlights.length
    ? (serverIdx + localPlaylistOffset) % highlights.length
    : 0;
  const idx = Math.max(0, Math.min(Math.max(0, highlights.length - 1), rawIdx));
  const clip = highlights[idx] || null;

  setText(el('mtClipCounter'), `${highlights.length ? idx + 1 : 0} / ${highlights.length}`);
  setText(el('mtPlaylistTotal'), `${plural(highlights.length, 'CLIP')}`);

  if (!clip && !stitchedUrl) {
    setText(el('mtTitle'), commsOn ? 'NO VOICE COMMS CLIPS RECORDED' : 'NO VIDEO HIGHLIGHTS RECORDED');
    setText(el('mtSub'), 'Enable OBS Replay Buffer before game start to record real gameplay highlights.');
    setText(el('mtAudioStatus'), '● VISUAL RECAP · NO VIDEO CLIPS RECORDED');
    el('montageHero')?.classList.remove('video-playing');
    el('mtPlaylistItems').innerHTML = '';
    return;
  }

  const activeClip = clip || {
    moment_id: 'stitched_montage',
    title: `GAME ${pg.game_number || 1} HIGHLIGHTS`,
    subtitle: 'Compiled post-game gameplay highlight reel',
    t_start_s: 0,
    duration_s: 30,
    kind: 'teamfight',
    video_url: stitchedUrl,
  };

  // Optional MP4 montage video playback (per-clip HTTP /api/clips/... or stitched montage URL)
  const video = el('montageVideo');
  const heroEl = el('montageHero');
  const unmuteBtn = el('btnUnmuteComms');
  const clipVideoUrl = isSafeMediaUrl(activeClip.video_url)
    ? String(activeClip.video_url).trim()
    : stitchedUrl;

  if (video) {
    if (video.dataset.bound !== '1') {
      video.dataset.bound = '1';
      video.playsInline = true;
      video.loop = false;
      video.onerror = () => {
        videoPlayActive = false;
        video.classList.remove('has-src');
        heroEl?.classList.remove('video-playing');
        try { video.pause(); } catch {}
        video.removeAttribute('src');
        if (lastMontageCount > 1) {
          localPlaylistOffset = (localPlaylistOffset + 1) % lastMontageCount;
        }
      };
      video.onended = () => {
        if (lastMontageCount > 1 && !stitchedUrl) {
          localPlaylistOffset = (localPlaylistOffset + 1) % lastMontageCount;
          activeVideoUrl = null;
        } else {
          try { video.pause(); } catch {}
        }
      };
    }

    if (clipVideoUrl && clipVideoUrl !== activeVideoUrl) {
      activeVideoUrl = clipVideoUrl;
      videoPlayActive = true;
      video.muted = false;
      video.volume = 0.9;
      video.preload = 'auto';
      // Prefetch the NEXT clip in background while the current clip plays (zero black cut!)
      if (highlights.length > 1) {
        const nextClip = highlights[(idx + 1) % highlights.length];
        preloadMontageUrls([nextClip?.video_url]);
      }
      // Fallback for untrimmed raw OBS rolling buffers (/api/clips/...): seek to the action tail
      // at the end of the 45s replay buffer so viewers never sit through 35s of pre-fight laning!
      const needsTailSeek = Boolean(
        !activeClip.is_trimmed_segment && clipVideoUrl.startsWith('/api/clips/')
      );
      const desiredTailWindow = Math.max(7, Math.min(20, Number(activeClip.seek_from_end_s || activeClip.duration_s || 12)));
      video.dataset.tailStart = '0';
      let awaitingTailSeek = false;
      const revealDecodedVideo = () => {
        if (activeVideoUrl !== clipVideoUrl) return;
        video.classList.add('ready');
        heroEl?.classList.add('video-playing');
      };
      // Keep Worlds highlight splash visible until the exact target frame is decoded (ZERO black flash!)
      video.classList.remove('ready');
      video.onloadedmetadata = () => {
        if (needsTailSeek && Number.isFinite(video.duration) && video.duration > desiredTailWindow + 2.0) {
          const seekStart = Math.max(0, video.duration - desiredTailWindow);
          video.dataset.tailStart = String(seekStart);
          awaitingTailSeek = true;
          try { video.currentTime = seekStart; } catch { awaitingTailSeek = false; }
        }
      };
      video.onseeked = () => {
        if (awaitingTailSeek) {
          awaitingTailSeek = false;
          revealDecodedVideo();
        }
      };
      video.oncanplay = () => {
        if (!awaitingTailSeek) revealDecodedVideo();
      };
      video.onplaying = () => {
        if (!awaitingTailSeek) revealDecodedVideo();
      };
      video.src = clipVideoUrl;
      video.currentTime = 0;
      video.classList.add('has-src');
      const vp = video.play();
      if (vp && typeof vp.catch === 'function') {
        vp.then(() => {
          if (unmuteBtn && !commsOn) unmuteBtn.classList.remove('visible', 'video-unmute-needed');
          if (!awaitingTailSeek && video.readyState >= 2) revealDecodedVideo();
        }).catch(() => {
          // Browser autoplay blocked unmuted video — gracefully retry muted & show unmute button
          video.muted = true;
          video.play().then(() => {
            if (unmuteBtn && !commsOn) {
              unmuteBtn.textContent = '🔊 CLICK TO UNMUTE CLIP';
              unmuteBtn.classList.add('visible', 'video-unmute-needed');
            }
            if (!awaitingTailSeek && video.readyState >= 2) revealDecodedVideo();
          }).catch(() => {
            videoPlayActive = false;
            video.classList.remove('has-src', 'ready');
            heroEl?.classList.remove('video-playing');
          });
        });
      }
    } else if (!clipVideoUrl && activeVideoUrl !== null) {
      activeVideoUrl = null;
      videoPlayActive = false;
      video.classList.remove('has-src', 'ready');
      heroEl?.classList.remove('video-playing');
      try { video.pause(); } catch {}
      video.removeAttribute('src');
    } else if (!clipVideoUrl) {
      videoPlayActive = false;
      video.classList.remove('has-src', 'ready');
      heroEl?.classList.remove('video-playing');
    }
  }

  const hasLiveVideoTime = Boolean(video && videoPlayActive && Number.isFinite(video.duration) && video.duration > 0.5);
  const tailStartOffset = hasLiveVideoTime ? Math.max(0, Number(video.dataset.tailStart || 0)) : 0;
  const dur = hasLiveVideoTime
    ? Math.max(1, video.duration - tailStartOffset)
    : Math.max(1, Number(activeClip.duration_s || 12));
  const elapsed = hasLiveVideoTime
    ? Math.max(0, Math.min(dur, (video.currentTime || 0) - tailStartOffset))
    : Math.max(0, Math.min(dur, Number(showFlow.montage_clip_elapsed_s || 0)));
  const rem = Math.max(0, dur - elapsed);
  const progressPct = Math.max(0, Math.min(100, (elapsed / dur) * 100));

  // Lightweight 10 Hz clock & scrub updates
  setText(el('mtClipTimestamp'), `@ ${fmtClock(activeClip.t_start_s || 0)}`);
  setText(el('mtClipTimer'), fmtClock(rem));
  setText(el('mtProgressTxt'), `${elapsed.toFixed(1)}s / ${dur.toFixed(1)}s`);
  setText(el('mtScrubClock'), `${elapsed.toFixed(1)}s / ${dur.toFixed(1)}s`);
  if (el('mtScrubFill')) el('mtScrubFill').style.width = `${progressPct.toFixed(1)}%`;
  if (el('mtScrubDot')) el('mtScrubDot').style.left = `${progressPct.toFixed(1)}%`;

  // Smooth clip cross-fade + zoom ONLY when active clip changes!
  const clipKey = `${pg.game_number}|${idx}|${activeClip.moment_id || activeClip.title}|${commsOn ? 1 : 0}|${clipVideoUrl || 'splash'}`;
  if (clipKey !== lastMontageClipKey) {
    lastMontageClipKey = clipKey;
    if (heroEl && !videoPlayActive) {
      heroEl.classList.remove('clip-entering');
      void heroEl.offsetWidth;
      heroEl.classList.add('clip-entering');
    }

    const kindLabels = {
      teamfight: 'TEAMFIGHT HIGHLIGHT',
      solo_kill: 'SOLO KILL OUTPLAY',
      steal: 'OBJECTIVE STEAL',
      funny_comms: '★ FUNNY COMMS MOMENT',
      ace: 'TEAM ACE · CLIMAX',
      baron: 'BARON CALL & FIGHT',
    };
    const kp = el('mtKindPill');
    kp.className = `moment-kind-pill ${activeClip.kind || 'teamfight'}`;
    kp.innerHTML = `<span>${escapeHtml(kindLabels[activeClip.kind] || String(activeClip.kind || 'HIGHLIGHT').toUpperCase())}</span>`;

    // Spotlight Champion Splash Art (used as fallback ONLY when no real video clip is playing)
    const spot = resolveClipChampion(activeClip, pg, idx);
    const splashEl = el('mtSplashImg');
    if (splashEl) {
      const sUrl = splashUrl(spot.champ, spot.key);
      const fallbackIcon = champIconUrl(spot.champ, spot.key);
      splashEl.classList.remove('hidden');
      splashEl.onerror = () => {
        if (splashEl.dataset.fallbackTried !== '1' && fallbackIcon) {
          splashEl.dataset.fallbackTried = '1';
          splashEl.src = fallbackIcon;
        } else {
          splashEl.classList.add('hidden');
          splashEl.removeAttribute('src');
        }
      };
      splashEl.dataset.fallbackTried = '0';
      if (sUrl) {
        splashEl.src = sUrl;
      } else {
        splashEl.classList.add('hidden');
        splashEl.removeAttribute('src');
      }
    }

    const champChip = el('mtChampChip');
    if (champChip) {
      champChip.innerHTML = `
        ${safeImgHtml(champIconUrl(spot.champ, spot.key), spot.champ)}
        <span>${escapeHtml(spot.player ? `${spot.player} · ${spot.champ}` : spot.champ)}</span>
      `;
    }

    setText(
      el('mtEyebrow'),
      `CLIP ${idx + 1} OF ${Math.max(1, highlights.length)} · @ ${fmtClock(activeClip.t_start_s || 0)} · ${Math.round(dur)}S ${videoPlayActive ? 'VIDEO REPLAY' : 'RECAP'}`
    );
    setText(el('mtTitle'), String(activeClip.title || 'HIGHLIGHT MOMENT').toUpperCase());
    setText(el('mtSub'), activeClip.subtitle || '');
    el('mtTelemetryRow').innerHTML = buildClipTelemetryBadges(activeClip, pg, config);
    setText(el('mtTranscript'), activeClip.comms_transcript || '"Voice comms audio active"');
    el('mtSpeakers').innerHTML = (activeClip.comms_speakers || [])
      .map((s) => `<span class="speaker-pill">🎙 ${escapeHtml(s)}</span>`)
      .join('');

    // Scrub timeline segments
    el('mtScrubSegs').innerHTML = highlights
      .map((_, i) => `<div class="mt-scrub-seg ${i === idx ? 'active' : i < idx ? 'done' : ''}"></div>`)
      .join('');
  }

  // Sync real WAV audio playback only when discord_comms is enabled
  const audio = el('montageAudio');
  if (!commsOn) {
    if (audio && !audio.paused) audio.pause();
    if (audio && audio.src) audio.removeAttribute('src');
    activeAudioUrl = null;
    if (unmuteBtn && !unmuteBtn.classList.contains('video-unmute-needed')) {
      unmuteBtn.classList.remove('visible');
    }
    setText(
      el('mtAudioStatus'),
      videoPlayActive
        ? '● PLAYING RECORDED HIGHLIGHT VIDEO'
        : '● VISUAL RECAP · NO VIDEO CLIPS RECORDED'
    );
  } else if (activeClip.comms_audio_url && activeClip.comms_audio_url !== activeAudioUrl) {
    activeAudioUrl = activeClip.comms_audio_url;
    audio.src = activeClip.comms_audio_url;
    audio.volume = 0.92;
    const playPromise = audio.play();
    if (playPromise && typeof playPromise.catch === 'function') {
      playPromise
        .then(() => {
          unmuteBtn.classList.remove('visible', 'video-unmute-needed');
          setText(el('mtAudioStatus'), '● DISCORD COMMS PLAYING');
        })
        .catch(() => {
          unmuteBtn.textContent = '🔊 CLICK TO ENABLE COMMS AUDIO';
          unmuteBtn.classList.add('visible');
          setText(el('mtAudioStatus'), '● AUDIO READY (CLICK UNMUTE)');
        });
    }
  } else if (!activeClip.comms_audio_url) {
    setText(
      el('mtAudioStatus'),
      videoPlayActive ? '● PLAYING RECORDED HIGHLIGHT VIDEO' : '● VISUAL RECAP · NO VIDEO CLIPS RECORDED'
    );
  }

  // Animate 64-bar waveform synced to clip progress (only when comms enabled)
  if (commsOn) {
    const peaks = Array.isArray(activeClip.waveform_peaks) && activeClip.waveform_peaks.length ? activeClip.waveform_peaks : null;
    const headIdx = Math.floor((elapsed / dur) * 64);
    for (let i = 0; i < 64; i += 1) {
      const bar = document.querySelector(`[data-wf-idx="${i}"]`);
      if (!bar) continue;
      const raw = peaks ? Number(peaks[Math.floor((i / 64) * peaks.length)] ?? 0.3) : 0.25 + 0.55 * Math.abs(Math.sin(i * 0.38));
      const hPct = Math.max(12, Math.min(100, Math.round(raw * 100)));
      bar.style.height = `${hPct}%`;
      bar.classList.toggle('played', i < headIdx);
      bar.classList.toggle('head', i === headIdx);
    }
  }

  // Rich Right-Side Playlist with Champion Portraits & Timestamps (signature-cached!)
  const plSig = JSON.stringify([idx, commsOn, highlights.map((h) => [h.moment_id, h.title, h.t_start_s, h.kind])]);
  setHtmlCached(el('mtPlaylistItems'), plSig, () =>
    highlights
      .map((h, i) => {
        const cls = i === idx ? 'active' : i < idx ? 'done' : '';
        const sp = resolveClipChampion(h, pg, i);
        return `
          <div class="pl-item ${cls}">
            <div class="pl-port">${safeImgHtml(champIconUrl(sp.champ, sp.key), sp.champ)}</div>
            <div class="pl-body">
              <div class="pl-top">
                <span class="eyebrow" style="font-size:10px;color:${h.kind === 'funny_comms' ? 'var(--gold-bright)' : 'var(--blue-bright)'};">
                  ${i + 1}. ${escapeHtml(String(h.kind || 'highlight').replace(/_/g, ' '))}
                </span>
                <span class="eyebrow tabular" style="font-size:10px;color:var(--gold-bright);">@ ${fmtClock(h.t_start_s || 0)}</span>
              </div>
              <div class="pl-title">${escapeHtml(h.title)}</div>
              <div class="pl-sub">${commsOn ? escapeHtml((h.comms_speakers || []).join(', ') || h.subtitle || '') : escapeHtml(h.subtitle || sp.champ)}</div>
            </div>
          </div>
        `;
      })
      .join('')
  );
}

/* ==========================================================================
   PHASE 3: AUTO-CYCLING 4 DEEP BREAKDOWN SLIDES (Directional Slide + Progress)
   ========================================================================== */
function renderBreakdownSnapshot(pg, config) {
  const blueTeam = config.blue_team || { tag: 'BLU', name: 'Blue Team', series_score: 0 };
  const redTeam = config.red_team || { tag: 'RED', name: 'Red Team', series_score: 0 };
  const su = pg.series_update || {};
  const bWins = su.blue_wins ?? blueTeam.series_score ?? 0;
  const rWins = su.red_wins ?? redTeam.series_score ?? 0;
  const mvp = pg.mvp || (pg.players || []).find((p) => p.is_mvp) || (pg.players || [])[0];
  const mvpMetric = mvp && hasRealDamage(mvp) && Number(mvp.dpm || 0) > 0 ? `${fmtInt(mvp.dpm)} DPM` : mvp ? `${mvp.cs || 0} CS` : '';

  const sig = JSON.stringify([
    blueTeam.tag,
    blueTeam.logo_url,
    redTeam.tag,
    redTeam.logo_url,
    bWins,
    rWins,
    pg.duration_s,
    pg.blue_kills,
    pg.red_kills,
    mvp?.riot_id,
    mvp?.champ,
    mvp?.kda,
    mvpMetric,
  ]);

  setHtmlCached(el('bdSnapshotCard'), sig, () => `
    <div style="display:flex;justify-content:space-between;align-items:center;">
      <span class="eyebrow" style="color:var(--gold-bright);">SERIES &amp; MVP SNAPSHOT</span>
      <span class="eyebrow tabular">${escapeHtml(config.series_format || 'BO3')} · ${fmtClock(pg.duration_s)}</span>
    </div>
    <div class="bd-snap-score-row">
      <div class="bd-snap-team">
        <div class="bd-snap-logo">${renderTeamLogoMarkup(blueTeam, 'blue')}</div>
        <span class="display" style="font-size:24px;color:var(--blue-bright);">${escapeHtml(blueTeam.tag || 'BLU')}</span>
      </div>
      <div class="display tabular" style="font-size:34px;color:#fff;line-height:1;">
        ${bWins} <span style="color:var(--text-muted);font-size:22px;">—</span> ${rWins}
      </div>
      <div class="bd-snap-team">
        <span class="display" style="font-size:24px;color:var(--red-bright);">${escapeHtml(redTeam.tag || 'RED')}</span>
        <div class="bd-snap-logo">${renderTeamLogoMarkup(redTeam, 'red')}</div>
      </div>
    </div>
    ${
      mvp
        ? `<div class="bd-snap-mvp">
            <div class="bd-snap-mvp-port">${safeImgHtml(champIconUrl(mvp.champ, mvp.champion_key), mvp.champ)}</div>
            <div style="min-width:0;flex:1;">
              <div class="eyebrow" style="font-size:10px;color:var(--gold-bright);">★ GAME ${pg.game_number} MVP</div>
              <div class="display" style="font-size:24px;color:#fff;line-height:1.05;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${escapeHtml(cleanRiotName(mvp.riot_id))}</div>
              <div style="font-size:12px;color:var(--text-secondary);font-weight:700;" class="tabular">${escapeHtml(mvp.champ)} · ${escapeHtml(mvp.kda)} · ${escapeHtml(mvpMetric)}</div>
            </div>
          </div>`
        : ''
    }
  `);
}

function buildCombatShareSlideHtml(pg, config) {
  const players = pg.players || [];
  const blueTag = config.blue_team?.tag || 'BLU';
  const redTag = config.red_team?.tag || 'RED';
  const anyRealDmg = players.some((p) => hasRealDamage(p));
  const maxDmg = Math.max(1000, ...players.map((p) => (hasRealDamage(p) ? Number(p.damage_dealt || 0) : 0)));
  const maxTaken = Math.max(1000, ...players.map((p) => (hasRealDamage(p) ? Number(p.damage_taken || 0) : 0)));

  // Global DPM rank (#1..#10)
  const dpmSorted = [...players].sort((a, b) => Number(b.dpm || 0) - Number(a.dpm || 0));
  const dpmRankMap = new Map();
  dpmSorted.forEach((p, i) => dpmRankMap.set(`${p.team}|${p.riot_id}|${p.champ}`, i + 1));

  const blueTotal = anyRealDmg ? players.filter((p) => p.team === 'blue').reduce((s, p) => s + Number(p.damage_dealt || 0), 0) : 0;
  const redTotal = anyRealDmg ? players.filter((p) => p.team === 'red').reduce((s, p) => s + Number(p.damage_dealt || 0), 0) : 0;
  const sumTot = Math.max(1, blueTotal + redTotal);
  const blueTotPct = anyRealDmg ? Math.round((blueTotal / sumTot) * 100) : 50;

  const renderCol = (side, tag) => `
    <div class="cs-col ${side}">
      <div style="display:flex;justify-content:space-between;align-items:center;padding:0 2px;">
        <span class="eyebrow" style="color:${side === 'blue' ? 'var(--blue-bright)' : 'var(--red-bright)'};">${escapeHtml(tag)} · ${anyRealDmg ? 'DAMAGE DEALT &amp; TAKEN' : 'COMBAT CONTRIBUTION (LIVE STATS)'}</span>
        <span class="eyebrow tabular">${anyRealDmg ? `${fmtGold(side === 'blue' ? blueTotal : redTotal)} TOTAL` : 'DMG N/A IN LIVE API'}</span>
      </div>
      ${players
        .filter((p) => p.team === side)
        .sort((a, b) => (anyRealDmg ? Number(b.damage_dealt || 0) - Number(a.damage_dealt || 0) : Number(b.kp_pct || 0) - Number(a.kp_pct || 0)))
        .map((p) => {
          const realDmg = hasRealDamage(p);
          const wDealt = realDmg ? Math.max(4, Math.min(100, (Number(p.damage_dealt || 0) / maxDmg) * 100)) : 0;
          const wTaken = realDmg && Number(p.damage_taken || 0) > 0 ? Math.max(4, Math.min(100, (Number(p.damage_taken || 0) / maxTaken) * 100)) : 0;
          const rank = dpmRankMap.get(`${p.team}|${p.riot_id}|${p.champ}`) || 10;
          const rankCls = realDmg ? (rank === 1 ? 'top1' : rank <= 3 ? 'top3' : '') : '';
          return `
            <div class="cs-row">
              <div class="cs-row-head">
                <div class="cs-player-meta">
                  <div class="pgr-port" style="width:30px;height:30px;">${safeImgHtml(champIconUrl(p.champ, p.champion_key), p.champ)}</div>
                  <div>
                    <strong style="font-size:14px;color:#fff;">${escapeHtml(cleanRiotName(p.riot_id))}</strong>
                    <span style="font-size:11px;color:var(--text-secondary);margin-left:6px;">${escapeHtml(p.champ)}</span>
                  </div>
                </div>
                <div style="display:flex;align-items:center;gap:8px;">
                  <span class="dpm-rank-badge ${rankCls} tabular">${realDmg ? `#${rank} DPM · ${fmtInt(p.dpm)}` : `${escapeHtml(p.kda)} · ${p.cs || 0} CS`}</span>
                  <span class="tabular" style="font-size:12px;font-weight:800;color:var(--text-secondary);">${realDmg ? `${Math.round((p.damage_share || 0) * 100)}% · ` : ''}${Math.round(p.kp_pct || 0)}% KP</span>
                </div>
              </div>
              <div class="cs-dual-bars">
                <div class="cs-bar-line">
                  <span class="cs-bar-lbl">DEALT</span>
                  <div class="cs-bar-track">${realDmg ? `<div class="cs-bar-fill dealt-${side}" style="width:${wDealt.toFixed(1)}%;"></div>` : ''}</div>
                  <span class="cs-bar-num tabular" style="color:${realDmg ? 'var(--text-cream)' : 'var(--text-muted)'};">${realDmg ? fmtGold(p.damage_dealt) : '—'}</span>
                </div>
                <div class="cs-bar-line">
                  <span class="cs-bar-lbl">TAKEN</span>
                  <div class="cs-bar-track taken">${wTaken > 0 ? `<div class="cs-bar-fill taken-fill" style="width:${wTaken.toFixed(1)}%;"></div>` : ''}</div>
                  <span class="cs-bar-num tabular">${wTaken > 0 ? fmtGold(p.damage_taken) : '—'}</span>
                </div>
              </div>
            </div>
          `;
        })
        .join('')}
    </div>
  `;

  return `
    <div class="cs-team-totals">
      <div>
        <div class="eyebrow" style="color:var(--blue-bright);">${escapeHtml(blueTag)} ${anyRealDmg ? 'TOTAL DAMAGE' : 'KILLS / GOLD'}</div>
        <div class="display tabular" style="font-size:28px;color:#fff;line-height:1;">${anyRealDmg ? `${fmtInt(blueTotal)} (${blueTotPct}%)` : `${pg.blue_kills || 0}K · ${fmtGold(pg.blue_gold)}`}</div>
      </div>
      <div style="width:340px;">
        <div class="eyebrow" style="text-align:center;">${anyRealDmg ? 'TEAM COMBAT SHARE SPLIT' : 'POST-GAME DAMAGE NOT PROVIDED BY LIVE API'}</div>
        <div class="cs-tot-bar-wrap"><div class="cs-tot-bar-blue" style="width:${blueTotPct}%;"></div></div>
      </div>
      <div style="text-align:right;">
        <div class="eyebrow" style="color:var(--red-bright);">${escapeHtml(redTag)} ${anyRealDmg ? 'TOTAL DAMAGE' : 'KILLS / GOLD'}</div>
        <div class="display tabular" style="font-size:28px;color:#fff;line-height:1;">${anyRealDmg ? `${fmtInt(redTotal)} (${100 - blueTotPct}%)` : `${pg.red_kills || 0}K · ${fmtGold(pg.red_gold)}`}</div>
      </div>
    </div>
    <div class="combat-share-grid">${renderCol('blue', blueTag)}${renderCol('red', redTag)}</div>
  `;
}

function buildGoldWpStorySlideHtml(pg, config) {
  const blueTag = config.blue_team?.tag || 'BLU';
  const tps = (pg.turning_points || []).slice(0, 4);
  const cards = tps.length
    ? tps
    : [{ t_s: 0, clock: '—', label: 'No Key Swings Logged', detail: 'Turning points appear automatically when major gold or win-probability swings occur.' }];

  return `
    <div style="display:flex;justify-content:space-between;align-items:center;flex-shrink:0;">
      <span class="eyebrow">DUAL TIMELINE · SOLID = GOLD DIFF · GOLD LINE = LIVE WIN PROBABILITY</span>
      <span class="eyebrow tabular" style="color:var(--gold-bright);">DURATION ${fmtClock(pg.duration_s)}</span>
    </div>
    <div style="flex:1;min-height:0;background:var(--bg-inset);border:1px solid var(--border-subtle);padding:12px 14px;margin:10px 0;">
      <svg id="bdDualSvg" viewBox="0 0 1280 410" preserveAspectRatio="none" style="width:100%;height:100%;display:block;"></svg>
    </div>
    <div class="tp-cards-grid">
      ${cards
        .map((tp) => {
          const tVal = Number(tp.t ?? tp.t_s ?? tp.t_game_s ?? 0) || 0;
          const clockStr = tp.clock || fmtClock(tVal);
          const autoDetail = [
            tp.gold_swing_blue != null && Number(tp.gold_swing_blue) !== 0
              ? `${blueTag} ${fmtSignedGold(tp.gold_swing_blue)} gold`
              : '',
            tp.wp_delta_blue != null && Number(tp.wp_delta_blue) !== 0
              ? `${Number(tp.wp_delta_blue) >= 0 ? '+' : ''}${Number(tp.wp_delta_blue).toFixed(1)}% WP`
              : '',
          ]
            .filter(Boolean)
            .join(' · ');
          const detail = tp.detail || tp.note || autoDetail || 'Decisive macro inflection point';
          return `
            <div class="tp-card">
              <div class="eyebrow tabular" style="color:var(--gold-bright);">@ ${escapeHtml(clockStr)}</div>
              <div style="font-size:14.5px;font-weight:800;color:#fff;margin-top:3px;">${escapeHtml(tp.label || tp.title || 'Turning Point')}</div>
              <div style="font-size:12px;color:var(--text-secondary);margin-top:3px;">${escapeHtml(detail)}</div>
            </div>
          `;
        })
        .join('')}
    </div>
  `;
}

function buildPlayerWpaSlideHtml(pg, config) {
  const players = pg.players || [];
  const featName = String(config.featured_team || '').toLowerCase();
  const featuredSide =
    featName &&
    (featName === String(config.red_team?.name || '').toLowerCase() ||
      featName === String(config.red_team?.tag || '').toLowerCase())
      ? 'red'
      : 'blue';
  const rosterRows = players.filter((p) => p.team === featuredSide).slice(0, 5);
  const teamLabel = featuredSide === 'red' ? (config.red_team?.name || 'RED TEAM') : (config.blue_team?.name || 'BLUE TEAM');

  return `
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;flex-shrink:0;">
      <span class="eyebrow" style="color:var(--gold-bright);">${escapeHtml(teamLabel)} · PLAYER SPOTLIGHT &amp; WPA GRADES</span>
      <span class="eyebrow">ITEMIZATION &amp; KEYSTONE IMPACT (PERCENTAGE POINTS)</span>
    </div>
    <div class="wpa-cards-grid">
      ${rosterRows
        .map((p) => {
          const bwpaValid = hasRealWpa(p.build_wpa_pp, pg);
          const kwpaValid = hasRealWpa(p.keystone_wpa_pp, pg);
          const bwpa = bwpaValid ? Number(p.build_wpa_pp) : 0;
          const kwpa = kwpaValid ? Number(p.keystone_wpa_pp) : 0;
          const realDmg = hasRealDamage(p);
          const sUrl = splashUrl(p.champ, p.champion_key);
          const iUrl = champIconUrl(p.champ, p.champion_key);
          const items = (p.items || []).slice(0, 6);
          while (items.length < 6) items.push(0);
          const itemsHtml = items
            .map((id) => `<div class="wpa-item-slot">${id ? safeImgHtml(itemIconUrl(id), String(id), '') : ''}</div>`)
            .join('');
          const dmgPct = Math.round((Number(p.damage_share || 0)) * 100);
          return `
            <div class="wpa-player-card ${featuredSide === 'red' ? 'red-side' : ''} ${p.is_mvp ? 'mvp' : ''}">
              <div class="wpa-splash-header">
                <img class="wpa-splash-img" src="${escapeHtml(sUrl || iUrl)}" alt="${escapeHtml(p.champ)}" loading="eager" onerror="this.onerror=null;this.src='${escapeHtml(iUrl)}';">
                <div class="wpa-splash-scrim"></div>
                <span class="wpa-role-badge">${escapeHtml(roleShort(p.role))}</span>
                ${p.is_mvp ? '<span class="wpa-mvp-ribbon">★ MVP</span>' : ''}
                <div class="wpa-splash-identity">
                  <div class="wpa-player-name">${escapeHtml(cleanRiotName(p.riot_id))}</div>
                  <div class="wpa-player-champ">${escapeHtml(p.champ)} · LVL ${p.level || 1}</div>
                </div>
              </div>

              <div class="wpa-card-mid">
                <div class="wpa-kda-hero">
                  <span class="eyebrow" style="font-size:10px;">KDA</span>
                  <span class="wpa-kda-val tabular">${escapeHtml(p.kda)}</span>
                </div>

                <div class="wpa-stat-grid">
                  <div class="wpa-mini-stat">
                    <div class="k">CS / MIN</div>
                    <div class="v tabular">${p.cs || 0} <span style="color:var(--text-muted);font-size:11px;">(${Number(p.cs_per_min || 0).toFixed(1)})</span></div>
                  </div>
                  <div class="wpa-mini-stat">
                    <div class="k">${realDmg ? 'DMG SHARE' : 'GOLD'}</div>
                    <div class="v tabular" style="color:var(--gold-bright);">${realDmg ? `${dmgPct}% · ${fmtInt(p.dpm)}` : (Number(p.gold || 0) > 0 ? fmtGold(p.gold) : '—')}</div>
                  </div>
                  <div class="wpa-mini-stat">
                    <div class="k">KILL PART.</div>
                    <div class="v tabular">${Math.round(p.kp_pct || 0)}% KP</div>
                  </div>
                  <div class="wpa-mini-stat">
                    <div class="k">VISION / QUEST</div>
                    <div class="v tabular">${Math.round(p.vision_score || 0)} · ${p.role_quest_done ? '✓' : '—'}</div>
                  </div>
                </div>

                <div class="wpa-items-row">${itemsHtml}</div>
              </div>

              <div class="wpa-card-bottom">
                <div class="wpa-grade-box ${bwpaValid ? (bwpa >= 0 ? 'pos' : 'neg') : ''}">
                  <div class="eyebrow" style="font-size:9px;">BUILD WPA</div>
                  <div class="wpa-grade-val tabular" style="color:${!bwpaValid ? 'var(--text-muted)' : bwpa >= 0 ? 'var(--status-live)' : 'var(--red-bright)'};">${bwpaValid ? `${bwpa >= 0 ? '+' : ''}${bwpa.toFixed(1)}pp` : '—'}</div>
                </div>
                <div class="wpa-grade-box ${kwpaValid ? (kwpa >= 0 ? 'ks-pos' : 'neg') : ''}">
                  <div class="eyebrow" style="font-size:9px;">KEYSTONE</div>
                  <div class="wpa-grade-val tabular" style="color:${!kwpaValid ? 'var(--text-muted)' : kwpa >= 0 ? 'var(--blue-bright)' : 'var(--red-bright)'};">${kwpaValid ? `${kwpa >= 0 ? '+' : ''}${kwpa.toFixed(1)}pp` : '—'}</div>
                </div>
              </div>
            </div>
          `;
        })
        .join('')}
    </div>
  `;
}

function buildSeriesFearlessSlideHtml(pg, showFlow, config) {
  const blueTeam = config.blue_team || { tag: 'BLU', name: 'Blue Team', series_score: 0 };
  const redTeam = config.red_team || { tag: 'RED', name: 'Red Team', series_score: 0 };
  const blueTag = blueTeam.tag || 'BLU';
  const redTag = redTeam.tag || 'RED';
  const su = pg.series_update || {};
  const bWins = su.blue_wins ?? blueTeam.series_score ?? 0;
  const rWins = su.red_wins ?? redTeam.series_score ?? 0;
  const need = su.wins_needed || seriesWinNeed(config.series_format);
  const seriesOver = Boolean(su.series_over) || bWins >= need || rWins >= need;
  const seriesWinnerSide = bWins >= rWins ? 'blue' : 'red';
  const seriesWinnerTeam = seriesWinnerSide === 'blue' ? blueTeam : redTeam;
  const seriesWinnerLabel = su.series_winner_tag || seriesWinnerTeam.name || seriesWinnerTeam.tag;
  const nextPBlue = Math.round(
    Math.max(0.05, Math.min(0.95, Number(su.next_game_p_blue ?? su.p_series_blue ?? 0.58))) * 100
  );
  const burnedNext = su.next_fearless_burned || su.fearless_burned_next || config.fearless_burned || [];
  const scoreDist = su.score_dist || {};
  const showFearless = featureOn(config, 'fearless_draft');
  const nextGameNum = su.next_game_number || showFlow.next_game_number || (pg.game_number + 1);

  const seriesBannerHtml = seriesOver
    ? `
      <div class="series-complete-banner">
        <div style="display:flex;align-items:center;gap:18px;">
          <div class="post-header-logo ${seriesWinnerSide}" style="width:68px;height:68px;">${renderTeamLogoMarkup(seriesWinnerTeam, seriesWinnerSide)}</div>
          <div>
            <div class="eyebrow" style="color:var(--gold-bright);">★ ${escapeHtml(config.series_format || 'BO3')} MATCH DECIDED</div>
            <div class="series-complete-title">SERIES COMPLETE · ${escapeHtml(String(seriesWinnerLabel).toUpperCase())} WINS ${bWins} — ${rWins}</div>
          </div>
        </div>
        <div class="eyebrow" style="color:var(--text-cream);padding:8px 14px;background:rgba(7,10,18,0.85);border:1px solid var(--border-gold);">
          FINAL SCORE · ${escapeHtml(blueTag)} ${bWins}–${rWins} ${escapeHtml(redTag)}
        </div>
      </div>
    `
    : '';

  return `
    ${seriesBannerHtml}
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:18px;margin-bottom:14px;flex-shrink:0;">
      <div style="background:var(--bg-elevated);padding:18px 20px;border:1px solid var(--border-subtle);border-left:4px solid var(--blue-primary);">
        <div class="eyebrow">${seriesOver ? 'FINAL SERIES SCORE' : `UPDATED SERIES STANDING (${escapeHtml(config.series_format || 'BO3')})`}</div>
        <div class="display tabular" style="font-size:58px;color:#fff;line-height:1;margin-top:8px;">
          <span style="color:var(--blue-bright);">${escapeHtml(blueTag)} ${bWins}</span>
          <span style="color:var(--text-muted);margin:0 12px;">—</span>
          <span style="color:var(--red-bright);">${rWins} ${escapeHtml(redTag)}</span>
        </div>
        <div style="font-size:14px;color:${seriesOver ? 'var(--gold-bright)' : 'var(--text-secondary)'};font-weight:700;margin-top:8px;">
          ${seriesOver ? `Series Complete · ${escapeHtml(seriesWinnerTeam.name || seriesWinnerLabel)} takes the ${escapeHtml(config.series_format || 'BO3')}` : `Next Up: Game ${nextGameNum} · First to ${need} Wins`}
        </div>
      </div>

      <div style="background:var(--bg-elevated);padding:18px 20px;border:1px solid var(--border-subtle);border-left:4px solid var(--gold);">
        <div class="eyebrow">${seriesOver ? 'MATCH SUMMARY & SERIES TELEMETRY' : 'SERIES MODEL WIN PROBABILITY'}</div>
        ${
          seriesOver
            ? `
              <div style="display:flex;justify-content:space-between;align-items:baseline;margin-top:12px;">
                <span class="display" style="font-size:38px;color:var(--gold-bright);">${escapeHtml(seriesWinnerTeam.name || seriesWinnerLabel)}</span>
                <span class="display tabular" style="font-size:38px;color:#fff;">${bWins} — ${rWins}</span>
              </div>
              <div style="font-size:13px;color:var(--text-secondary);margin-top:10px;">
                ${escapeHtml(config.league_name || 'Shark Gaming-Ligaen')} · Patch ${escapeHtml(config.patch || '26.22')} · ${plural(burnedNext.length, 'CHAMPION')} played in series
              </div>
            `
            : `
              <div style="display:flex;justify-content:space-between;align-items:baseline;margin-top:10px;">
                <span class="display tabular" style="font-size:44px;color:var(--blue-bright);">${escapeHtml(blueTag)} ${nextPBlue}%</span>
                <span class="display tabular" style="font-size:44px;color:var(--red-bright);">${100 - nextPBlue}% ${escapeHtml(redTag)}</span>
              </div>
              <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:10px;">
                ${Object.entries(scoreDist)
                  .map(([k, v]) => `<span class="eyebrow tabular" style="padding:4px 8px;background:var(--bg-inset);color:var(--text-cream);">${escapeHtml(k)}: ${Math.round(Number(v) * 100)}%</span>`)
                  .join('')}
              </div>
            `
        }
      </div>
    </div>

    ${
      showFearless
        ? `<div style="flex:1;min-height:0;background:var(--bg-elevated);padding:16px 20px;border:1px solid var(--border-gold);display:flex;flex-direction:column;">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;flex-shrink:0;">
        <span class="eyebrow" style="color:var(--gold-bright);">
          ${seriesOver ? 'HARD-FEARLESS SERIES CHAMPION POOL (ALL GAMES)' : `HARD-FEARLESS BURNED CHAMPIONS FOR GAME ${nextGameNum}`}
        </span>
        <span class="eyebrow tabular">${plural(burnedNext.length, 'CHAMPION')} LOCKED OUT</span>
      </div>
      <div class="pg-burned-pool-grid" style="flex:1;">
        ${
          burnedNext.length
            ? burnedNext.slice(0, 40).map((c) => renderBurnedTile(c)).join('')
            : '<span style="font-size:14px;color:var(--text-muted);">No champions burned yet.</span>'
        }
      </div>
    </div>`
        : ''
    }
  `;
}

function renderBreakdown(pg, showFlow, config) {
  const slideKind = forcedSlide && SLIDE_ORDER.includes(forcedSlide)
    ? forcedSlide
    : SLIDE_ORDER.includes(showFlow.breakdown_slide_kind)
    ? showFlow.breakdown_slide_kind
    : 'combat_share';
  const slideIdx = Math.max(0, SLIDE_ORDER.indexOf(slideKind));

  // Lightweight 10 Hz timer & progress bar update
  const timerEl = el('bdTimer');
  setText(timerEl, fmtClock(showFlow.phase_remaining_s || 0));
  timerEl.classList.toggle('paused', Boolean(showFlow.timer_paused));

  const labels = {
    combat_share: 'SLIDE 1 / 4 · COMBAT & DAMAGE SHARE',
    gold_wp_story: 'SLIDE 2 / 4 · GOLD & WIN PROBABILITY STORY',
    player_wpa: `SLIDE 3 / 4 · ${String(config.featured_team || config.blue_team?.name || 'ROSTER').toUpperCase()} WPA GRADES & MVP`,
    series_fearless: 'SLIDE 4 / 4 · SERIES ODDS & HARD-FEARLESS POOL',
  };
  setText(el('bdSlideLabel'), labels[slideKind] || `SLIDE ${slideIdx + 1} / 4`);

  // Update slide tabs + gliding countdown progress bar across active tab
  const slideDurS = Math.max(3, Number(config.postgame_timing?.breakdown_slide_duration_s || 20));
  const slideChanged = slideKind !== lastSlideKind;
  if (slideChanged) {
    slideChangedAtMs = performance.now();
  }
  const elapsedInSlideS = showFlow.timer_paused
    ? 0
    : Math.min(slideDurS, (performance.now() - slideChangedAtMs) / 1000);
  const tabProgPct = Math.max(2, Math.min(100, (elapsedInSlideS / slideDurS) * 100));

  SLIDE_ORDER.forEach((k) => {
    const t = el(`tab_${k}`);
    if (!t) return;
    const isActive = k === slideKind;
    t.classList.toggle('active', isActive);
    const bar = t.querySelector('.slide-tab-progress');
    if (bar && isActive) {
      bar.style.width = `${tabProgPct.toFixed(1)}%`;
    }
  });

  // Update compact right-column Series & MVP snapshot card (signature-cached)
  renderBreakdownSnapshot(pg, config);

  // Build slide data signature so we NEVER nuke DOM 10x/sec (preserves CSS bar & SVG animations!)
  const slideDataSig = JSON.stringify([
    slideKind,
    pg.game_number,
    pg.duration_s,
    (pg.players || []).length,
    (pg.gold_history || []).length,
    (pg.wp_history || []).length,
    (pg.turning_points || []).length,
    pg.series_update?.blue_wins,
    pg.series_update?.red_wins,
    pg.series_update?.series_over,
    (pg.series_update?.next_fearless_burned || []).length,
    config.featured_team,
    featureOn(config, 'fearless_draft'),
  ]);

  if (!slideChanged && slideDataSig === lastSlideDataSig) {
    return;
  }

  const prevIdx = lastSlideKind ? SLIDE_ORDER.indexOf(lastSlideKind) : -1;
  const goingForward = prevIdx === -1 || slideIdx > prevIdx || (prevIdx === 3 && slideIdx === 0);

  const activePane = el('bdSlideContent');
  const outPane = el('bdSlideOutgoing');

  // Directional cross-slide transition when switching between slides
  if (slideChanged && lastSlideKind && activePane && outPane) {
    outPane.innerHTML = activePane.innerHTML;
    outPane.className = `slide-pane outgoing ${goingForward ? 'exit-left' : 'exit-right'}`;
    void outPane.offsetWidth;
  }

  lastSlideKind = slideKind;
  lastSlideDataSig = slideDataSig;

  let html = '';
  if (slideKind === 'combat_share') {
    html = buildCombatShareSlideHtml(pg, config);
  } else if (slideKind === 'gold_wp_story') {
    html = buildGoldWpStorySlideHtml(pg, config);
  } else if (slideKind === 'player_wpa') {
    html = buildPlayerWpaSlideHtml(pg, config);
  } else {
    html = buildSeriesFearlessSlideHtml(pg, showFlow, config);
  }

  activePane.innerHTML = html;
  activePane.className = 'slide-pane active';
  if (slideChanged) {
    void activePane.offsetWidth;
    activePane.classList.add(goingForward ? 'enter-right' : 'enter-left');
  }

  if (slideKind === 'gold_wp_story') {
    const svgEl = el('bdDualSvg');
    renderMiniGoldSvg(
      svgEl,
      pg.gold_history,
      config.blue_team?.tag || 'BLU',
      config.red_team?.tag || 'RED',
      pg.wp_history,
      pg.turning_points,
      true
    );
  }
}

/* ==========================================================================
   PHASE 4: AWAITING NEXT DRAFT STANDBY SCREEN
   ========================================================================== */
function renderAwait(pg, showFlow, config) {
  const blueTeam = config.blue_team || { tag: 'BLU', name: 'Blue Team', series_score: 0 };
  const redTeam = config.red_team || { tag: 'RED', name: 'Red Team', series_score: 0 };
  const nextGame = showFlow.next_game_number || (pg.game_number || 1) + 1;
  const su = pg.series_update || {};
  const bWins = su.blue_wins ?? blueTeam.series_score ?? 0;
  const rWins = su.red_wins ?? redTeam.series_score ?? 0;
  const need = su.wins_needed || seriesWinNeed(config.series_format);
  const seriesOver = Boolean(su.series_over) || bWins >= need || rWins >= need;
  const srcMode = config.draft_source?.mode || showFlow.awaiting_draft_source || 'auto';

  setHtmlCached(el('awBlueLogo'), `b|${blueTeam.tag}|${blueTeam.logo_url || ''}`, () =>
    renderTeamLogoMarkup(blueTeam, 'blue')
  );
  setHtmlCached(el('awRedLogo'), `r|${redTeam.tag}|${redTeam.logo_url || ''}`, () =>
    renderTeamLogoMarkup(redTeam, 'red')
  );

  setText(el('awHeadline'), seriesOver ? 'SERIES COMPLETE · POST-MATCH DESK' : `NEXT GAME READY · GAME ${nextGame}`);
  setText(el('awSeriesScore'), `${blueTeam.tag || 'BLU'} ${bWins} — ${rWins} ${redTeam.tag || 'RED'}`);
  setHtmlCached(el('awSourceBadge'), srcMode, () => `<div class="ptb-label">DRAFT SOURCE: ${escapeHtml(String(srcMode).toUpperCase())}</div>`);
  setText(
    el('awListenText'),
    seriesOver
      ? `SERIES COMPLETE (${blueTeam.tag} ${bWins}–${rWins} ${redTeam.tag}) · READY FOR NEXT MATCH`
      : `LISTENING FOR NEXT DRAFT (${String(srcMode).toUpperCase()}${config.draft_source?.drafter_lol_url ? ' · URL SET' : ''})`
  );
  setText(
    el('awBigTitle'),
    seriesOver
      ? `${String(bWins >= rWins ? blueTeam.name : redTeam.name).toUpperCase()} WINS THE SERIES`
      : `GAME ${nextGame} CHAMPION SELECT UP NEXT`
  );

  const showFearless = featureOn(config, 'fearless_draft');
  if (el('awBurnedWrap')) el('awBurnedWrap').style.display = showFearless ? '' : 'none';
  const burned = su.next_fearless_burned || su.fearless_burned_next || config.fearless_burned || [];
  setText(el('awBurnedCount'), `${burned.length} BURNED`);
  setHtmlCached(el('awBurnedGrid'), JSON.stringify(burned.slice(0, 40)), () =>
    burned.length
      ? burned.slice(0, 40).map((c) => renderBurnedTile(c)).join('')
      : '<span style="font-size:13px;color:var(--text-muted);">Clean champion pool ready.</span>'
  );
}

/* ==========================================================================
   SYNCHRONIZED PHASE TRANSITIONS (310ms Stinger Wipe Midpoint)
   ========================================================================== */
function activatePhaseDom(targetPhase) {
  displayedPhase = targetPhase;
  for (const [ph, id] of Object.entries(PHASE_MAP)) {
    const node = el(id);
    if (node) node.classList.toggle('active', ph === targetPhase);
  }
  if (targetPhase !== 'postgame_montage') {
    stopMontageMedia();
  }
}

function transitionToPhase(targetPhase, cfg, stingerLabel = null) {
  if (displayedPhase === null || forcedPhase) {
    activatePhaseDom(targetPhase);
    return;
  }
  if (targetPhase === displayedPhase) return;

  if (pendingPhaseTimer) {
    window.clearTimeout(pendingPhaseTimer);
    pendingPhaseTimer = null;
  }

  const stingerOn = featureOn(cfg, 'stinger_transitions');
  if (!stingerOn) {
    activatePhaseDom(targetPhase);
    return;
  }

  const now = performance.now();
  // Fire stinger if one hasn't already fired within the last 300ms
  if (now - lastStingerFiredAt > 300) {
    lastStingerFiredAt = now;
    const phaseLabels = {
      postgame_debrief: 'POST-GAME DEBRIEF',
      postgame_montage: featureOn(cfg, 'discord_comms') ? 'VOICE COMMS REEL' : 'TOP PLAYS REEL',
      postgame_breakdown: 'DEEP ANALYTICS',
      awaiting_next_draft: 'NEXT GAME UP NEXT',
    };
    triggerStinger(el('stingerLayer'), cfg.league_name, stingerLabel || phaseLabels[targetPhase] || 'POST-GAME');
  }

  // Swap visible phase at the exact 310ms midpoint while the stinger panel covers the canvas!
  displayedPhase = targetPhase;
  pendingPhaseTimer = window.setTimeout(() => {
    pendingPhaseTimer = null;
    activatePhaseDom(targetPhase);
  }, 310);
}

/* ==========================================================================
   MASTER RENDER
   ========================================================================== */
function render(state) {
  const cfg = state.config || {};
  const showFlow = state.show_flow || {};
  const slots = state.slots || {};
  const pg = state.postgame || buildFallbackPostgame(state);

  const casterSetup = cfg.caster_setup || {};
  const camsAllowed = featureOn(cfg, 'caster_cameras');
  const rawCams = !camsAllowed ? 0 : forcedCams != null ? Number(forcedCams) : Number(casterSetup.camera_count ?? 1);
  const camCount = Math.max(0, Math.min(2, Number.isNaN(rawCams) ? 1 : rawCams));
  const canvas = el('postgameCanvas');
  const camCls = `cams-${camCount}`;
  if (!canvas.classList.contains(camCls)) {
    canvas.classList.remove('cams-0', 'cams-1', 'cams-2');
    canvas.classList.add(camCls);
  }
  canvas.classList.toggle('hide-bd-cams', casterSetup.show_cams_in_breakdown === false);
  updateCasterNameplates(casterSetup);

  // Handle server-triggered stingers cleanly before phase transition check
  if (typeof slots.stinger_seq === 'number' && slots.stinger_seq !== lastStingerSeq) {
    if (lastStingerSeq !== -1 && featureOn(cfg, 'stinger_transitions')) {
      lastStingerFiredAt = performance.now();
      triggerStinger(el('stingerLayer'), cfg.league_name, slots.stinger_label || 'POST-GAME');
    }
    lastStingerSeq = slots.stinger_seq;
  }

  const targetPhase = forcedPhase && PHASE_MAP[forcedPhase]
    ? forcedPhase
    : PHASE_MAP[showFlow.phase]
    ? showFlow.phase
    : 'postgame_debrief';

  transitionToPhase(targetPhase, cfg, slots.stinger_label || null);

  if (targetPhase !== 'postgame_montage' && activeVideoUrl !== null) {
    const video = el('montageVideo');
    if (video) {
      video.classList.remove('has-src');
      try { video.pause(); } catch {}
      video.removeAttribute('src');
    }
    activeVideoUrl = null;
  }

  if (targetPhase === 'postgame_debrief') {
    renderDebrief(pg, showFlow, cfg);
  } else if (targetPhase === 'postgame_montage') {
    renderMontage(pg, showFlow, cfg);
  } else if (targetPhase === 'postgame_breakdown') {
    renderBreakdown(pg, showFlow, cfg);
  } else if (targetPhase === 'awaiting_next_draft') {
    renderAwait(pg, showFlow, cfg);
  }
}

el('btnUnmuteComms').addEventListener('click', () => {
  const btn = el('btnUnmuteComms');
  if (btn.classList.contains('video-unmute-needed')) {
    const video = el('montageVideo');
    if (video) {
      video.muted = false;
      video.volume = 0.9;
      video.play().catch(() => {});
    }
    btn.classList.remove('visible', 'video-unmute-needed');
    setText(el('mtAudioStatus'), '● PLAYING RECORDED HIGHLIGHT VIDEO');
    return;
  }
  const audio = el('montageAudio');
  audio
    .play()
    .then(() => {
      btn.classList.remove('visible');
      setText(el('mtAudioStatus'), '● DISCORD COMMS PLAYING');
    })
    .catch(() => {});
});

const client = new BroadcastClient({ onState: render });
client.start();
