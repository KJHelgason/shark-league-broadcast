/* ==========================================================================
   Worlds + lolhud Draft Overlay Controller
   Supports ?skin=frame | ?skin=bottom | ?bg=transparent
   High-Res Splash Art + Real Logos + Zero 10Hz innerHTML Destruction
   ========================================================================== */

import {
  BroadcastClient,
  animateNumber,
  champIconUrl,
  champKey,
  escapeHtml,
  featureOn,
  renderLeagueCrestHtml,
  renderTeamLogoHtml,
  roleShort,
  safeImgHtml,
  sanitizeBroadcastText,
  seriesWinNeed,
  setSplashImg,
  svgRoleIcon,
  triggerStinger,
} from '/ui/shared.js';

const params = new URLSearchParams(window.location.search);
const forcedSkin = params.get('skin'); // null -> follow state.draft.skin
const forcedCams = params.get('cams');
const forceLocalVo = params.get('vo') === 'local';
if (params.get('bg') === 'transparent') {
  document.body.classList.add('transparent-bg');
}
if (params.get('preview') === '1' || params.get('debug') === 'backdrop') {
  document.body.classList.add('preview-mode');
}

const el = (id) => document.getElementById(id);

let lastLockSeq = -1;
let lockBurstTimer = null;
let lockBurstActive = false;
let lastStingerSeq = -1;
let frameDomInitialized = false;
let bottomDomInitialized = false;
let completeDomInitialized = false;
let completeStageVisible = false;
let lastCurveSig = '';
let lastCompSig = '';
let prevRolesConfirmed = null;
const prevPickOrderSig = { blue: '', red: '' };
let draftAudioHydrated = false;
let draftVoEnabled = true;
let draftVoVolume = 0.7;
let obsAudioSfxOwnsVo = false;
let lastDraftTimerInt = null;
let voAudioEl = null;
let sfxAudioCtx = null;
let lastSwapNoticeSig = '';
let swapNoticeHideTimer = null;

function ensureSfxCtx() {
  if (!sfxAudioCtx) {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (Ctx) {
      try {
        sfxAudioCtx = new Ctx();
      } catch {
        return null;
      }
    }
  }
  if (sfxAudioCtx && sfxAudioCtx.state === 'suspended') {
    sfxAudioCtx.resume().catch(() => {});
  }
  return sfxAudioCtx;
}

function playSynthSfx(kind) {
  if (!draftVoEnabled || draftVoVolume <= 0.01) return;
  const ctx = ensureSfxCtx();
  if (!ctx) return;
  try {
    const now = ctx.currentTime;
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    const vol = Math.max(0.02, Math.min(0.35, draftVoVolume * 0.28));
    if (kind === 'pick') {
      osc.type = 'triangle';
      osc.frequency.setValueAtTime(190, now);
      osc.frequency.exponentialRampToValueAtTime(92, now + 0.24);
      gain.gain.setValueAtTime(vol, now);
      gain.gain.exponentialRampToValueAtTime(0.001, now + 0.28);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now);
      osc.stop(now + 0.3);
    } else if (kind === 'ban') {
      osc.type = 'sawtooth';
      osc.frequency.setValueAtTime(145, now);
      osc.frequency.exponentialRampToValueAtTime(58, now + 0.22);
      gain.gain.setValueAtTime(vol * 0.85, now);
      gain.gain.exponentialRampToValueAtTime(0.001, now + 0.24);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now);
      osc.stop(now + 0.26);
    } else if (kind === 'tick') {
      osc.type = 'sine';
      osc.frequency.setValueAtTime(880, now);
      gain.gain.setValueAtTime(vol * 0.42, now);
      gain.gain.exponentialRampToValueAtTime(0.001, now + 0.06);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now);
      osc.stop(now + 0.07);
    }
  } catch {
    // Gracefully ignore autoplay restrictions
  }
}

function playChampionVo(champName, explicitKey, kind = 'pick') {
  // When OBS Audio_SFX (/sfx) is active, avoid double VO echo unless ?vo=local is explicitly passed
  if (!draftAudioHydrated || !draftVoEnabled || draftVoVolume <= 0.01) return;
  if (obsAudioSfxOwnsVo && !forceLocalVo) return;
  const key = champKey(champName, explicitKey);
  if (!key) return;
  playSynthSfx(kind === 'ban' ? 'ban' : 'pick');
  try {
    if (!voAudioEl) voAudioEl = new Audio();
    voAudioEl.pause();
    voAudioEl.currentTime = 0;
    voAudioEl.volume = Math.max(0, Math.min(1, Number(draftVoVolume || 0.7)));
    voAudioEl.src = `/api/vo/${kind === 'ban' ? 'ban' : 'pick'}/${encodeURIComponent(key)}`;
    const p = voAudioEl.play();
    if (p && typeof p.catch === 'function') p.catch(() => {});
  } catch {
    // Ignore autoplay/offline errors gracefully
  }
}

const PHASE_LABELS = {
  IDLE: 'STANDBY',
  BAN_PHASE_1: 'BAN PHASE 1',
  PICK_PHASE_1: 'PICK PHASE 1',
  BAN_PHASE_2: 'BAN PHASE 2',
  PICK_PHASE_2: 'PICK PHASE 2',
  FINALIZATION: 'FINALIZATION',
  COMPLETE: 'DRAFT COMPLETE',
};

const ROLES = ['TOP', 'JUNGLE', 'MIDDLE', 'BOTTOM', 'UTILITY'];

function triggerClassPulse(node, cls, durationMs = 540) {
  if (!node) return;
  node.classList.remove(cls);
  void node.offsetWidth;
  node.classList.add(cls);
  window.setTimeout(() => node.classList.remove(cls), durationMs);
}

function renderPips(container, wins, need) {
  const sig = `${need}:${wins}`;
  if (container.dataset.sig === sig) return;
  container.dataset.sig = sig;
  let html = '';
  for (let i = 0; i < need; i += 1) {
    html += `<span class="series-pip ${i < wins ? 'won' : ''}"></span>`;
  }
  container.innerHTML = html;
}

function buildPickSlots(picks, roster, side, rolesConfirmed = false) {
  const raw = [];
  for (let i = 0; i < 5; i += 1) {
    const p = (picks && picks[i]) || {};
    raw.push({
      slot_idx: p.slot_idx != null ? Number(p.slot_idx) : i,
      raw_idx: i,
      pick_order: Number(p.pick_order || 0),
      side,
      role: p.role || ROLES[i],
      player_name: p.player_name || (roster && roster[i]) || `Player ${i + 1}`,
      champion: p.champion || null,
      champion_key: p.champion_key || null,
      locked: Boolean(p.locked),
      hovering: Boolean(p.hovering),
      timed_out: Boolean(p.timed_out),
    });
  }

  // If roles are confirmed, sort canonically by TOP -> JG -> MID -> BOT -> SUP.
  // Otherwise, keep picks top-to-bottom by pick_order (1..5), with unpicked slots cleanly below.
  if (rolesConfirmed) {
    raw.sort((a, b) => {
      const ia = ROLES.indexOf(String(a.role || '').toUpperCase());
      const ib = ROLES.indexOf(String(b.role || '').toUpperCase());
      if (ia !== ib) return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib);
      return a.raw_idx - b.raw_idx;
    });
  } else if (raw.some((p) => p.pick_order > 0)) {
    raw.sort((a, b) => {
      const pa = a.pick_order > 0 ? a.pick_order : 99 + a.raw_idx;
      const pb = b.pick_order > 0 ? b.pick_order : 99 + b.raw_idx;
      return pa - pb;
    });
  }
  return raw;
}

function isSlotActive(activeSlot, side, actionType, idx) {
  return (
    activeSlot &&
    activeSlot.side === side &&
    activeSlot.action_type === actionType &&
    Number(activeSlot.index) === idx
  );
}

/* ==========================================================================
   PERSISTENT STABLE DOM INITIALIZERS (ZERO 10Hz innerHTML DESTRUCTION)
   ========================================================================== */
function ensureFrameDom() {
  if (frameDomInitialized) return;
  frameDomInitialized = true;

  const buildPickCol = (side) => {
    let html = '';
    for (let i = 0; i < 5; i += 1) {
      const key = `${side}-${i}`;
      html += `
        <div class="pick-card ${side}" data-pick-card="${key}">
          <div class="pick-bg-art">
            <img class="pick-splash-img" data-pick-img="${key}" alt="">
          </div>
          <div class="pick-shimmer"></div>
          <div class="pick-vignette"></div>
          <div class="pick-flash-edge"></div>
          <div class="pick-card-content">
            <div class="pick-top-row">
              <span class="pick-champ-name" data-pick-champ="${key}"></span>
              <span class="pick-role-chip" data-pick-role="${key}">${svgRoleIcon(ROLES[i])}<span>${roleShort(ROLES[i])}</span></span>
            </div>
            <div class="pick-bottom-row">
              <span class="pick-player-name" data-pick-player="${key}"></span>
              <span class="pick-state-tag" data-pick-state="${key}"></span>
            </div>
          </div>
        </div>
      `;
    }
    return html;
  };
  el('bluePicksCol').innerHTML = buildPickCol('blue');
  el('redPicksCol').innerHTML = buildPickCol('red');

  const buildBanSlots = (side, indices) =>
    indices
      .map(
        (idx) => `
          <div class="ban-slot ${side} empty" data-ban-slot="${side}-${idx}">
            <div class="ban-img-wrap" data-ban-img="${side}-${idx}"></div>
          </div>
        `
      )
      .join('');

  el('blueBansPhase1').innerHTML = buildBanSlots('blue', [0, 1, 2]);
  el('blueBansPhase2').innerHTML = buildBanSlots('blue', [3, 4]);
  el('redBansPhase1').innerHTML = buildBanSlots('red', [0, 1, 2]);
  el('redBansPhase2').innerHTML = buildBanSlots('red', [3, 4]);

  if (!el('draftSwapNotice')) {
    const notice = document.createElement('div');
    notice.id = 'draftSwapNotice';
    notice.className = 'draft-swap-notice';
    notice.setAttribute('aria-live', 'polite');
    const host = el('draftCanvas') || document.body;
    host.appendChild(notice);
  }
}

function ensureCompleteDom() {
  if (completeDomInitialized) return;
  completeDomInitialized = true;
  let html = '';
  for (let i = 0; i < 10; i += 1) {
    const side = i < 5 ? 'blue' : 'red';
    html += `
      <div class="slice-col ${side}" data-complete-slice="${i}" style="--slice-delay:${i * 42}ms;">
        <img class="slice-img" data-complete-img="${i}" alt="">
      </div>
    `;
  }
  el('completeSlices').innerHTML = html;
}

function ensureBottomDom() {
  if (bottomDomInitialized) return;
  bottomDomInitialized = true;

  const buildMiniBans = (side) => {
    let html = '';
    for (let i = 0; i < 5; i += 1) {
      html += `<div class="bottom-ban-mini" data-bban="${side}-${i}"></div>`;
    }
    return html;
  };
  el('bBlueBans').innerHTML = buildMiniBans('blue');
  el('bRedBans').innerHTML = buildMiniBans('red');

  const buildVPicks = (side) => {
    let html = '';
    for (let i = 0; i < 5; i += 1) {
      const key = `${side}-${i}`;
      html += `
        <div class="vpick-card ${side}" data-vpick-card="${key}">
          <div class="pick-bg-art">
            <img class="pick-splash-img" data-vpick-img="${key}" alt="">
          </div>
          <div class="vpick-shade"></div>
          <div class="vpick-top">
            <div class="vpick-champ" data-vpick-champ="${key}"></div>
            <span class="vpick-role-badge" data-vpick-role="${key}">${svgRoleIcon(ROLES[i])}<span>${roleShort(ROLES[i])}</span></span>
          </div>
          <div class="vpick-player" data-vpick-player="${key}"></div>
        </div>
      `;
    }
    return html;
  };
  el('bBluePicks').innerHTML = buildVPicks('blue');
  el('bRedPicks').innerHTML = buildVPicks('red');
}

/* ==========================================================================
   PATCHERS (60fps GPU-Friendly State Updates)
   ========================================================================== */
function patchPickColumn(slots, side, activeSlot, featuredPlayer, rolesConfirmed = false) {
  const featLow = String(featuredPlayer || '').toLowerCase();
  const orderSig = slots.map((s) => `${s.champion || ''}:${s.role}`).join('|');
  const orderChanged =
    prevPickOrderSig[side] !== '' &&
    prevPickOrderSig[side] !== orderSig &&
    (rolesConfirmed || prevRolesConfirmed === false);
  prevPickOrderSig[side] = orderSig;

  for (let idx = 0; idx < 5; idx += 1) {
    const s = slots[idx];
    const key = `${side}-${idx}`;
    const card = document.querySelector(`[data-pick-card="${key}"]`);
    if (!card) continue;

    const active = isSlotActive(activeSlot, side, 'pick', s.raw_idx ?? idx) || isSlotActive(activeSlot, side, 'pick', idx);
    const champ = s.champion || (active && activeSlot.champion) || '';
    const cKey = s.champion_key || (active && activeSlot.champion_key) || null;
    const hasChamp = Boolean(champ);
    const isLocked = Boolean(s.locked);
    const isHovering = !isLocked && hasChamp;
    const isFeat = Boolean(featLow && String(s.player_name).toLowerCase().includes(featLow));

    const prevChamp = card.dataset.champ || '';
    const wasLocked = card.dataset.locked === '1';
    const isTimedOut = Boolean(s.timed_out) && !hasChamp;
    const isChampReplaced = wasLocked && isLocked && hasChamp && prevChamp && prevChamp !== champ;
    if ((!wasLocked && isLocked && hasChamp) || isChampReplaced) {
      triggerClassPulse(card, 'just-locked', 580);
      playChampionVo(champ, cKey, 'pick');
    } else if (orderChanged && prevChamp && champ && prevChamp !== champ) {
      triggerClassPulse(card, 'role-swapped', 440);
    }
    card.dataset.locked = isLocked ? '1' : '0';
    card.dataset.champ = champ;

    card.classList.toggle('locked', isLocked);
    card.classList.toggle('has-champ', hasChamp);
    card.classList.toggle('hovering', isHovering);
    card.classList.toggle('active', active);
    card.classList.toggle('featured', isFeat);
    card.classList.toggle('timed-out', isTimedOut);

    const imgEl = document.querySelector(`[data-pick-img="${key}"]`);
    setSplashImg(imgEl, champ, cKey);

    const champEl = document.querySelector(`[data-pick-champ="${key}"]`);
    if (champEl) champEl.textContent = champ ? champ.toUpperCase() : isTimedOut ? 'MISSED PICK' : '';

    const roleEl = document.querySelector(`[data-pick-role="${key}"]`);
    const roleChipSig = rolesConfirmed ? `role:${s.role}` : s.pick_order > 0 ? `pick:${s.pick_order}` : `slot:${idx + 1}`;
    if (roleEl && roleEl.dataset.role !== roleChipSig) {
      roleEl.dataset.role = roleChipSig;
      if (rolesConfirmed) {
        roleEl.innerHTML = `${svgRoleIcon(s.role)}<span>${escapeHtml(roleShort(s.role))}</span>`;
      } else {
        const pNum = s.pick_order > 0 ? s.pick_order : idx + 1;
        roleEl.innerHTML = `<span>${side === 'blue' ? 'B' : 'R'}${pNum}</span>`;
      }
    }

    const playerEl = document.querySelector(`[data-pick-player="${key}"]`);
    if (playerEl) playerEl.textContent = rolesConfirmed ? s.player_name || '' : s.player_name || '';

    const stateEl = document.querySelector(`[data-pick-state="${key}"]`);
    if (stateEl) {
      stateEl.textContent = isTimedOut
        ? 'TIMED OUT · PENDING FIX'
        : active
        ? 'PICKING...'
        : isLocked
        ? 'LOCKED'
        : s.hovering
        ? 'HOVER'
        : '';
    }
  }
}

function patchBanSide(bans, side, activeSlot) {
  for (let i = 0; i < 5; i += 1) {
    const key = `${side}-${i}`;
    const slotEl = document.querySelector(`[data-ban-slot="${key}"]`);
    const imgWrap = document.querySelector(`[data-ban-img="${key}"]`);
    if (!slotEl || !imgWrap) continue;

    const lockedChamp = (bans && bans[i]) || '';
    const active = isSlotActive(activeSlot, side, 'ban', i);
    const hoverChamp = !lockedChamp && active && activeSlot?.champion ? activeSlot.champion : '';
    const displayChamp = lockedChamp || hoverChamp;
    const isHover = Boolean(hoverChamp);

    const prevLocked = slotEl.dataset.lockedChamp || '';
    const prevDisplay = slotEl.dataset.displayChamp || '';
    const prevActive = slotEl.dataset.activeBan === '1';

    if (lockedChamp && !prevLocked) {
      triggerClassPulse(slotEl, 'just-banned', 450);
      playChampionVo(lockedChamp, null, 'ban');
    }
    if (prevDisplay !== displayChamp || prevActive !== active) {
      slotEl.dataset.displayChamp = displayChamp;
      slotEl.dataset.activeBan = active ? '1' : '0';
      slotEl.title = displayChamp;
      const imgHtml = displayChamp ? safeImgHtml(champIconUrl(displayChamp), displayChamp) : '';
      const badgeHtml = active && !lockedChamp ? '<span class="ban-hover-tag">BANNING</span>' : '';
      imgWrap.innerHTML = imgHtml + badgeHtml;
    }
    slotEl.dataset.lockedChamp = lockedChamp;

    slotEl.classList.toggle('filled', Boolean(lockedChamp));
    slotEl.classList.toggle('hovering', isHover);
    slotEl.classList.toggle('empty', !displayChamp);
    slotEl.classList.toggle('active', active);
  }
}

function renderFearless(gridEl, countEl, burned) {
  const list = Array.isArray(burned) ? burned : [];
  if (countEl) countEl.textContent = `${list.length} BURNED`;
  const sig = list.slice(0, 20).join('|');
  if (gridEl.dataset.sig === sig) return;
  gridEl.dataset.sig = sig;

  if (!list.length) {
    gridEl.innerHTML = '<span class="fearless-empty">No prior-game champions burned yet (Game 1)</span>';
    return;
  }
  gridEl.innerHTML = list
    .slice(0, 20)
    .map((c) => {
      const url = champIconUrl(c);
      return `<div class="fearless-icon" title="${escapeHtml(c)}">${safeImgHtml(url, c)}</div>`;
    })
    .join('');
}

function renderPowerCurves(svgEl, gp) {
  let bluePts = null;
  let redPts = null;
  if (gp && gp.curves && Array.isArray(gp.curves.blue) && gp.curves.blue.length >= 2) {
    bluePts = gp.curves.blue.map(Number);
    redPts = Array.isArray(gp.curves.red) ? gp.curves.red.map(Number) : bluePts.map((v) => 1 - v);
  } else if (gp && gp.power_curve && typeof gp.power_curve === 'object') {
    const mins = Object.keys(gp.power_curve)
      .map(Number)
      .filter((n) => !Number.isNaN(n))
      .sort((a, b) => a - b);
    if (mins.length >= 2) {
      bluePts = mins.map((m) => {
        const entry = gp.power_curve[m] || gp.power_curve[String(m)] || {};
        const diff = Number(entry.diff ?? ((entry.blue || 0) - (entry.red || 0)));
        return Math.max(0.36, Math.min(0.64, 0.5 + diff * 0.015));
      });
      redPts = bluePts.map((v) => 1 - v);
    }
  }
  if (!bluePts) {
    bluePts = [0.5, 0.52, 0.54, 0.53, 0.51, 0.5, 0.49];
    redPts = bluePts.map((v) => 1 - v);
  }

  const curveSig = bluePts.map((v) => v.toFixed(3)).join(',');
  if (curveSig === lastCurveSig) return;
  lastCurveSig = curveSig;

  const W = 300;
  const H = 100;
  const padX = 8;
  const padY = 12;

  const toCoords = (arr) =>
    arr.map((v, i) => {
      const x = padX + (i / Math.max(1, arr.length - 1)) * (W - padX * 2);
      const clamped = Math.max(0.35, Math.min(0.65, Number(v) || 0.5));
      const norm = (clamped - 0.35) / 0.3;
      const y = H - padY - norm * (H - padY * 2);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    });

  const bLine = toCoords(bluePts).join(' ');
  const rLine = toCoords(redPts).join(' ');

  svgEl.innerHTML = `
    <line x1="0" y1="${H / 2}" x2="${W}" y2="${H / 2}" stroke="rgba(255,255,255,0.16)" stroke-dasharray="4 4" stroke-width="1"/>
    <line x1="${W * 0.33}" y1="0" x2="${W * 0.33}" y2="${H}" stroke="rgba(255,255,255,0.06)" stroke-width="1"/>
    <line x1="${W * 0.66}" y1="0" x2="${W * 0.66}" y2="${H}" stroke="rgba(255,255,255,0.06)" stroke-width="1"/>
    <polyline fill="none" stroke="#EE3E54" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" points="${rLine}" opacity="0.88"/>
    <polyline fill="none" stroke="#2B7FFF" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" points="${bLine}"/>
  `;
}

function extractIdentityTags(raw) {
  if (!raw) return [];
  if (typeof raw === 'string') {
    return raw
      .split(/[·,|]/)
      .map((s) => sanitizeBroadcastText(s.trim(), { allowWpa: false }))
      .filter(Boolean)
      .slice(0, 3);
  }
  if (Array.isArray(raw)) {
    return raw
      .map((x) => sanitizeBroadcastText(String(x), { allowWpa: false }))
      .filter(Boolean)
      .slice(0, 3);
  }
  if (typeof raw === 'object') {
    const map = raw.archetypes && typeof raw.archetypes === 'object' ? raw.archetypes : raw;
    return Object.entries(map)
      .filter(([, v]) => typeof v === 'number' && v > 0)
      .sort((a, b) => b[1] - a[1])
      .slice(0, 3)
      .map(([k]) => sanitizeBroadcastText(String(k).replace(/_/g, ' '), { allowWpa: false }));
  }
  return [];
}

function renderAnalytics(draft, config) {
  const xelo = draft.xelo_preview || {};
  const gp = draft.game_plan_preview || {};
  const verdict = draft.draft_verdict || {};
  const blueTag = config.blue_team?.tag || 'BLU';
  const redTag = config.red_team?.tag || 'RED';

  // Column 1: Clean Win Probability
  const pBlue = Math.max(0.05, Math.min(0.95, Number(xelo.p_game_blue ?? xelo.p_blue ?? xelo.p_game ?? 0.52)));
  const bPct = Math.round(pBlue * 100);
  const rPct = 100 - bPct;

  el('xeloBarFill').style.width = `${bPct}%`;
  animateNumber(el('xeloBluePct'), bPct, (v) => `${Math.round(v)}%`, 360);
  animateNumber(el('xeloRedPct'), rPct, (v) => `${Math.round(v)}%`, 360);
  if (el('winProbTagPair')) el('winProbTagPair').textContent = `${blueTag} VS ${redTag}`;
  el('bXeloFill').style.width = `${bPct}%`;
  el('bXeloSummary').textContent = `${blueTag} ${bPct}% — ${rPct}% ${redTag}`;

  // Column 2: Comp Identity + Dual-Team AD/AP Damage Mix Bars (Blue + Red)
  const bTags = extractIdentityTags(verdict.blue_identity || gp.blue_identity || gp.blue_tags || gp.identity?.blue);
  const rTags = extractIdentityTags(verdict.red_identity || gp.red_identity || gp.red_tags || gp.identity?.red);
  const compSig = `${blueTag}:${bTags.join(',')}|${redTag}:${rTags.join(',')}`;
  if (compSig !== lastCompSig) {
    lastCompSig = compSig;
    const tagsHtml = [
      ...bTags.slice(0, 2).map((t) => `<span class="comp-chip blue">${escapeHtml(blueTag)} · ${escapeHtml(t)}</span>`),
      ...rTags.slice(0, 2).map((t) => `<span class="comp-chip red">${escapeHtml(redTag)} · ${escapeHtml(t)}</span>`),
    ].join('');
    el('compTags').innerHTML = tagsHtml || '<span class="comp-chip">COMP IDENTITY BUILDING</span>';
  }

  const dm = verdict.damage_mix || gp.damage_mix || {};
  const resolveSideAdPct = (sideObj, fallbackPhys) => {
    if (sideObj && typeof sideObj === 'object' && sideObj.physical != null) {
      const p = Number(sideObj.physical);
      const m = Number(sideObj.magic ?? 0);
      if (Number.isFinite(p) && Number.isFinite(m) && p + m > 0) {
        return Math.max(10, Math.min(90, Math.round((p / (p + m)) * 100)));
      }
      if (Number.isFinite(p)) {
        const pct = p > 0 && p <= 1.0 ? p * 100 : p;
        return Math.max(10, Math.min(90, Math.round(pct)));
      }
    }
    const fb = Number(fallbackPhys);
    if (Number.isFinite(fb)) {
      const pct = fb > 0 && fb <= 1.0 ? fb * 100 : fb;
      return Math.max(10, Math.min(90, Math.round(pct)));
    }
    return 50;
  };

  const blueAd = resolveSideAdPct(dm.blue, dm.blue_phys_pct ?? dm.phys_pct ?? 52);
  const blueAp = 100 - blueAd;
  const redAd = resolveSideAdPct(dm.red, dm.red_phys_pct ?? 50);
  const redAp = 100 - redAd;

  if (el('dmgBlueTag')) el('dmgBlueTag').textContent = blueTag;
  if (el('dmgBluePhys')) el('dmgBluePhys').style.width = `${blueAd}%`;
  if (el('dmgBlueMagic')) el('dmgBlueMagic').style.width = `${blueAp}%`;
  if (el('dmgBlueVal')) el('dmgBlueVal').textContent = `AD ${blueAd} / AP ${blueAp}`;

  if (el('dmgRedTag')) el('dmgRedTag').textContent = redTag;
  if (el('dmgRedPhys')) el('dmgRedPhys').style.width = `${redAd}%`;
  if (el('dmgRedMagic')) el('dmgRedMagic').style.width = `${redAp}%`;
  if (el('dmgRedVal')) el('dmgRedVal').textContent = `AD ${redAd} / AP ${redAp}`;
  el('dmgProfileBadge').textContent = 'AD / AP MIX';

  // Column 3: Purely Visual Draft Edge Tug-of-War Meter (ZERO prose text below!)
  const winnerSide = verdict.winner_side || (Math.abs(bPct - 50) >= 2 ? (bPct > 50 ? 'blue' : 'red') : 'even');
  const edgePp = verdict.edge_pp != null ? Math.abs(Number(verdict.edge_pp)) : Math.abs(bPct - 50);
  const vTitleEl = el('verdictTitle');
  const vBadgeEl = el('verdictBadge');

  let titleTxt = 'EVEN';
  let badgeTxt = 'BALANCED';
  let bottomSummary = 'EVEN DRAFT';
  if (winnerSide === 'blue') {
    titleTxt = `+${edgePp.toFixed(1)}%`;
    badgeTxt = `${blueTag} FAVORED`;
    bottomSummary = `${blueTag} DRAFT EDGE +${edgePp.toFixed(1)}%`;
  } else if (winnerSide === 'red') {
    titleTxt = `+${edgePp.toFixed(1)}%`;
    badgeTxt = `${redTag} FAVORED`;
    bottomSummary = `${redTag} DRAFT EDGE +${edgePp.toFixed(1)}%`;
  }
  if (vTitleEl) {
    vTitleEl.textContent = titleTxt;
    vTitleEl.className = `verdict-title ${winnerSide} tabular`;
  }
  if (vBadgeEl) vBadgeEl.textContent = badgeTxt;

  if (el('edgeBlueTag')) el('edgeBlueTag').textContent = blueTag;
  if (el('edgeRedTag')) el('edgeRedTag').textContent = redTag;
  const tugHalfPct = Math.max(0, Math.min(50, (edgePp / 10) * 50));
  if (el('edgeTugBlue')) el('edgeTugBlue').style.width = winnerSide === 'blue' ? `${tugHalfPct.toFixed(1)}%` : '0%';
  if (el('edgeTugRed')) el('edgeTugRed').style.width = winnerSide === 'red' ? `${tugHalfPct.toFixed(1)}%` : '0%';

  if (el('bClashNotes')) el('bClashNotes').textContent = bottomSummary;
}

/* ==========================================================================
   LOCK-IN BURST & DRAFT COMPLETE (ZERO OVERLAP GUARANTEED)
   ========================================================================== */
function hideLockBurst() {
  if (lockBurstTimer) {
    window.clearTimeout(lockBurstTimer);
    lockBurstTimer = null;
  }
  lockBurstActive = false;
  el('lockinBurst').classList.remove('visible');
  el('draftCanvas').classList.remove('burst-active');
}

function maybeFireLockBurst(draft, isCompletePhase) {
  const lock = draft.last_lock_in;
  if (!lock || !lock.champion || lock.lock_seq === lastLockSeq) return;
  const isInitialLoad = lastLockSeq === -1;
  lastLockSeq = lock.lock_seq;

  // Never overlap burst over Draft Complete on initial load / direct COMPLETE jump
  if (isCompletePhase && isInitialLoad) {
    hideLockBurst();
    return;
  }

  const burst = el('lockinBurst');
  const artImg = el('lockinArtImg');
  const eye = el('lockinEyebrow');
  const title = el('lockinTitle');

  // High-res splash art with automatic fallback to icon
  setSplashImg(artImg, lock.champion, lock.champion_key);

  const sideLabel = lock.side === 'red' ? 'RED' : 'BLUE';
  const actLabel = lock.action_type === 'ban' ? 'BAN' : 'PICK';
  eye.className = `lockin-eyebrow ${lock.side}`;
  eye.textContent = `${sideLabel} ${actLabel} ${Number(lock.index) + 1}${lock.player_name ? ` · ${lock.player_name.toUpperCase()}` : ''}`;
  title.textContent = String(lock.champion).toUpperCase();

  // Ensure Draft Complete stays hidden while burst plays
  el('draftCompleteStage').classList.remove('visible');
  completeStageVisible = false;

  burst.classList.add('visible');
  el('draftCanvas').classList.add('burst-active');
  lockBurstActive = true;

  if (lockBurstTimer) window.clearTimeout(lockBurstTimer);
  const holdMs = isCompletePhase ? 1500 : 2500;
  lockBurstTimer = window.setTimeout(() => {
    hideLockBurst();
  }, holdMs);
}

function renderCompleteStage(draft, blueSlots, redSlots, config) {
  ensureCompleteDom();
  const stage = el('draftCompleteStage');
  const isComplete = draft.phase === 'COMPLETE' || draft.phase === 'FINALIZATION';

  // Never show Draft Complete simultaneously with Lock-In Burst
  const shouldShow = isComplete && !lockBurstActive;
  if (shouldShow && !completeStageVisible) {
    completeStageVisible = true;
    stage.classList.add('visible');
    document.querySelectorAll('[data-complete-slice]').forEach((slice) => {
      slice.classList.remove('cascade');
      void slice.offsetWidth;
      slice.classList.add('cascade');
    });
  } else if (!shouldShow && completeStageVisible) {
    completeStageVisible = false;
    stage.classList.remove('visible');
  }

  if (!isComplete) return;

  const all = [...blueSlots, ...redSlots];
  for (let i = 0; i < 10; i += 1) {
    const s = all[i];
    const imgEl = document.querySelector(`[data-complete-img="${i}"]`);
    if (s && imgEl) {
      setSplashImg(imgEl, s.champion, s.champion_key);
    }
  }

  el('completeMatchup').textContent = `${config.blue_team.tag}  VS  ${config.red_team.tag}`;
  const cd = el('completeCountdown');
  if (draft.post_draft_countdown_s != null && draft.post_draft_countdown_s > 0) {
    cd.style.display = 'inline-block';
    cd.textContent = `GAME LOADING IN ${Math.ceil(draft.post_draft_countdown_s)}S`;
  } else {
    cd.style.display = 'none';
  }
}

/* ==========================================================================
   BOTTOM-BAR SKIN (?skin=bottom) — Persistent Stable DOM + High-Res Splashes
   ========================================================================== */
function renderBottomSkin(draft, config, blueSlots, redSlots, need) {
  ensureBottomDom();

  const bCrestEl = el('bLeagueCrest');
  const leagueSig = `${config.league_logo_url || ''}|${config.league_name || ''}`;
  if (bCrestEl && bCrestEl.dataset.sig !== leagueSig) {
    bCrestEl.dataset.sig = leagueSig;
    bCrestEl.innerHTML = renderLeagueCrestHtml(config, 'crest');
  }

  const bLogoEl = el('bBlueLogo');
  const bLogoSig = `${config.blue_team.tag}|${config.blue_team.logo_url || ''}`;
  if (bLogoEl && bLogoEl.dataset.sig !== bLogoSig) {
    bLogoEl.dataset.sig = bLogoSig;
    bLogoEl.innerHTML = renderTeamLogoHtml(config.blue_team, 'blue');
  }

  const rLogoEl = el('bRedLogo');
  const rLogoSig = `${config.red_team.tag}|${config.red_team.logo_url || ''}`;
  if (rLogoEl && rLogoEl.dataset.sig !== rLogoSig) {
    rLogoEl.dataset.sig = rLogoSig;
    rLogoEl.innerHTML = renderTeamLogoHtml(config.red_team, 'red');
  }

  el('bLeagueTag').textContent = config.league_name;
  el('bPatchTag').textContent = `PATCH ${config.patch} · ${config.series_format} · G${config.game_number}`;
  el('bBlueTag').textContent = config.blue_team.tag;
  el('bRedTag').textContent = config.red_team.tag;
  renderPips(el('bBluePips'), config.blue_team.series_score, need);
  renderPips(el('bRedPips'), config.red_team.series_score, need);
  const hideBottomTimer = draft.phase === 'COMPLETE' || draft.phase === 'FINALIZATION';
  el('bTimer').style.display = hideBottomTimer ? 'none' : '';
  el('bTimer').textContent = String(Math.max(0, Math.ceil(draft.timer_s || 0)));
  if (el('bReadyPlate')) el('bReadyPlate').style.display = hideBottomTimer ? 'inline-block' : 'none';

  const firstSide = draft.first_pick_side || config.first_pick_side || 'blue';
  el('bOrderNote').textContent = `${firstSide === 'blue' ? config.blue_team.tag : config.red_team.tag} · 1ST PICK`;

  const activeSide = draft.active_slot ? draft.active_slot.side : '';
  const phaseClass = draft.phase === 'COMPLETE' ? 'complete' : activeSide;
  const bPhaseEl = el('bPhaseBadge');
  bPhaseEl.className = `phase-badge ${phaseClass}`;
  const bPhaseTxt = PHASE_LABELS[draft.phase] || draft.phase || 'DRAFT';
  if (bPhaseEl.dataset.txt !== bPhaseTxt) {
    bPhaseEl.dataset.txt = bPhaseTxt;
    bPhaseEl.innerHTML = `<span>${escapeHtml(bPhaseTxt)}</span>`;
  }

  renderFearless(el('bFearlessGrid'), el('bFearlessCount'), draft.fearless_burned || config.fearless_burned);

  const patchMiniBans = (bans, side) => {
    for (let i = 0; i < 5; i += 1) {
      const cell = document.querySelector(`[data-bban="${side}-${i}"]`);
      if (!cell) continue;
      const locked = (bans && bans[i]) || '';
      const active = isSlotActive(draft.active_slot, side, 'ban', i);
      const display = locked || (active && draft.active_slot?.champion) || '';
      if (cell.dataset.champ !== display) {
        cell.dataset.champ = display;
        cell.title = display;
        cell.innerHTML = display ? safeImgHtml(champIconUrl(display), display) : '';
      }
      cell.classList.toggle('filled', Boolean(locked));
      cell.classList.toggle('active', active);
    }
  };
  patchMiniBans(draft.bans_blue, 'blue');
  patchMiniBans(draft.bans_red, 'red');

  const patchVPicks = (slots, side) => {
    for (let idx = 0; idx < 5; idx += 1) {
      const s = slots[idx];
      const key = `${side}-${idx}`;
      const card = document.querySelector(`[data-vpick-card="${key}"]`);
      if (!card) continue;
      const active = isSlotActive(draft.active_slot, side, 'pick', idx);
      const champ = s.champion || (active && draft.active_slot.champion) || '';
      const cKey = s.champion_key || (active && draft.active_slot.champion_key) || null;
      const hasChamp = Boolean(champ);
      const isHovering = !s.locked && hasChamp;

      card.classList.toggle('has-champ', hasChamp);
      card.classList.toggle('hovering', isHovering);
      card.classList.toggle('active', active);

      const imgEl = document.querySelector(`[data-vpick-img="${key}"]`);
      setSplashImg(imgEl, champ, cKey);

      const champEl = document.querySelector(`[data-vpick-champ="${key}"]`);
      if (champEl) champEl.textContent = champ ? champ.toUpperCase() : '';

      const roleEl = document.querySelector(`[data-vpick-role="${key}"]`);
      if (roleEl && roleEl.dataset.role !== s.role) {
        roleEl.dataset.role = s.role;
        roleEl.innerHTML = `${svgRoleIcon(s.role)}<span>${escapeHtml(roleShort(s.role))}</span>`;
      }

      const playerEl = document.querySelector(`[data-vpick-player="${key}"]`);
      if (playerEl) playerEl.textContent = s.player_name || '';
    }
  };
  patchVPicks(blueSlots, 'blue');
  patchVPicks(redSlots, 'red');
}

/* ==========================================================================
   MASTER RENDER TICK
   ========================================================================== */
function render(state) {
  ensureFrameDom();

  const config = state.config || {
    league_name: 'SHARK GAMING-LIGAEN',
    league_logo_url: '/assets/teams/shark_crest.png',
    patch: '26.22',
    series_format: 'BO3',
    game_number: 1,
    hard_fearless: true,
    first_pick_side: 'blue',
    blue_team: { tag: 'BLU', name: 'Blue Team', series_score: 0, roster: [] },
    red_team: { tag: 'RED', name: 'Red Team', series_score: 0, roster: [] },
  };
  const draft = state.draft || {};
  const slots = state.slots || {};

  // Skin selection
  const skin = forcedSkin || draft.skin || 'frame';
  el('draftCanvas').classList.toggle('skin-bottom', skin === 'bottom');

  // Optional 1- or 2-caster transparent camera cutouts in Draft center stage
  const casterSetup = config.caster_setup || {};
  const camsAllowed = featureOn(config, 'caster_cameras');
  const camCount = !camsAllowed ? 0 : forcedCams != null ? Number(forcedCams) : Number(casterSetup.camera_count ?? 0);
  const isCompletePhase = draft.phase === 'COMPLETE' || draft.phase === 'FINALIZATION';
  const showDraftCams =
    camCount > 0 && (forcedCams != null || casterSetup.show_cams_in_draft !== false) && !isCompletePhase;
  el('draftCanvas').classList.toggle('show-draft-cams', showDraftCams);

  // Honor draft_analytics & fearless_draft feature toggles
  const showAnalytics = featureOn(config, 'draft_analytics');
  const showFearless = featureOn(config, 'fearless_draft');
  document.querySelectorAll('.analytics-panel, .bottom-analytics-floating').forEach((n) => {
    n.style.display = showAnalytics ? '' : 'none';
  });
  document.querySelectorAll('.fearless-tray, .bottom-fearless-floating').forEach((n) => {
    n.style.visibility = showFearless ? 'visible' : 'hidden';
  });

  const camDock = el('draftCamsDock');
  if (camDock) {
    camDock.classList.remove('cams-1', 'cams-2');
    camDock.classList.add(camCount >= 2 ? 'cams-2' : 'cams-1');
    const casters = Array.isArray(casterSetup.casters) ? casterSetup.casters : [];
    const c1 = casters[0] || { name: 'Caster 1', role: 'Play-by-Play', handle: '' };
    const c2 = casters[1] || { name: 'Co-Caster', role: 'Color Analyst', handle: '' };
    el('draftCam1Name').textContent = String(c1.name || 'CASTER 1').toUpperCase();
    el('draftCam1Sub').textContent = [c1.role, c1.handle].filter(Boolean).join(' · ').toUpperCase() || 'DRAFT DESK';
    el('draftCam2Name').textContent = String(c2.name || 'CO-CASTER').toUpperCase();
    el('draftCam2Sub').textContent = [c2.role, c2.handle].filter(Boolean).join(' · ').toUpperCase() || 'CO-CASTER';
  }

  // Header Logos & League Crest (patch only when changed)
  const need = seriesWinNeed(config.series_format);
  const blueLogoEl = el('blueLogo');
  const bLogoSig = `${config.blue_team.tag}|${config.blue_team.logo_url || ''}`;
  if (blueLogoEl.dataset.sig !== bLogoSig) {
    blueLogoEl.dataset.sig = bLogoSig;
    blueLogoEl.innerHTML = renderTeamLogoHtml(config.blue_team, 'blue');
  }
  const redLogoEl = el('redLogo');
  const rLogoSig = `${config.red_team.tag}|${config.red_team.logo_url || ''}`;
  if (redLogoEl.dataset.sig !== rLogoSig) {
    redLogoEl.dataset.sig = rLogoSig;
    redLogoEl.innerHTML = renderTeamLogoHtml(config.red_team, 'red');
  }

  const leagueCrestEl = el('draftLeagueCrest');
  const standbyCrestEl = el('standbyCrest');
  const lCrestSig = `${config.league_logo_url || ''}|${config.league_name || ''}`;
  if (leagueCrestEl.dataset.sig !== lCrestSig) {
    leagueCrestEl.dataset.sig = lCrestSig;
    leagueCrestEl.innerHTML = renderLeagueCrestHtml(config, 'crest');
  }
  if (standbyCrestEl && standbyCrestEl.dataset.sig !== lCrestSig) {
    standbyCrestEl.dataset.sig = lCrestSig;
    standbyCrestEl.innerHTML = renderLeagueCrestHtml(config, 'crest');
  }

  el('blueName').textContent = String(config.blue_team.name || 'BLUE').toUpperCase();
  el('redName').textContent = String(config.red_team.name || 'RED').toUpperCase();
  renderPips(el('bluePips'), config.blue_team.series_score || 0, need);
  renderPips(el('redPips'), config.red_team.series_score || 0, need);

  const firstPickSide = draft.first_pick_side || config.first_pick_side || 'blue';
  el('blueFirstPick').style.display = firstPickSide === 'blue' ? 'inline-block' : 'none';
  el('redFirstPick').style.display = firstPickSide === 'red' ? 'inline-block' : 'none';

  el('leagueTag').textContent = config.league_name;
  el('patchTag').textContent = `PATCH ${config.patch} · GAME ${config.game_number} · ${config.hard_fearless ? 'HARD FEARLESS' : 'STANDARD'}`;

  const rolesConfirmed = Boolean(draft.roles_confirmed || isCompletePhase);
  const blueSlots = buildPickSlots(draft.picks_blue, config.blue_team.roster, 'blue', rolesConfirmed);
  const redSlots = buildPickSlots(draft.picks_red, config.red_team.roster, 'red', rolesConfirmed);
  const allTenLocked = blueSlots.every((p) => p.locked) && redSlots.every((p) => p.locked);
  const hideTimer = isCompletePhase || allTenLocked;

  draftVoEnabled = featureOn(config, 'draft_voice_lines');
  draftVoVolume = Math.max(0, Math.min(1, Number(config.draft_vo_volume ?? 0.7)));
  obsAudioSfxOwnsVo = Boolean(state.obs_status?.connected || state.obs_audio_status?.sources?.sfx?.ready);

  // Swap / Late-Fill Notice Banner (shows for ~5.5s when draft.swap_notice updates)
  const swapEl = el('draftSwapNotice');
  const swapTxt = String(draft.swap_notice || '').trim();
  if (swapEl) {
    if (swapTxt && swapTxt !== lastSwapNoticeSig) {
      lastSwapNoticeSig = swapTxt;
      swapEl.textContent = `⇄ ${swapTxt.toUpperCase()}`;
      swapEl.classList.add('visible');
      if (swapNoticeHideTimer) window.clearTimeout(swapNoticeHideTimer);
      swapNoticeHideTimer = window.setTimeout(() => swapEl.classList.remove('visible'), 5500);
    } else if (!swapTxt && lastSwapNoticeSig) {
      lastSwapNoticeSig = '';
      swapEl.classList.remove('visible');
    }
  }

  const timerVal = Math.max(0, Math.ceil(draft.timer_s || 0));
  el('draftTimer').style.display = hideTimer ? 'none' : '';
  el('draftTimer').textContent = String(timerVal);
  el('draftTimer').classList.toggle('urgent', !hideTimer && timerVal <= 7 && draft.phase !== 'IDLE');
  if (el('draftReadyPlate')) el('draftReadyPlate').style.display = hideTimer ? 'inline-block' : 'none';

  // Final-10s turn countdown tick SFX (after initial hydration)
  if (
    draftAudioHydrated &&
    !hideTimer &&
    draft.phase !== 'IDLE' &&
    timerVal > 0 &&
    timerVal <= 10 &&
    lastDraftTimerInt !== null &&
    timerVal < lastDraftTimerInt
  ) {
    playSynthSfx('tick');
  }
  lastDraftTimerInt = hideTimer ? null : timerVal;

  const activeSide = draft.active_slot ? draft.active_slot.side : '';
  const phaseClass = draft.phase === 'COMPLETE' ? 'complete' : activeSide;
  const phaseEl = el('phaseBadge');
  phaseEl.className = `phase-badge ${phaseClass}`;
  const phaseTxt = PHASE_LABELS[draft.phase] || draft.phase || 'DRAFT';
  if (phaseEl.dataset.txt !== phaseTxt) {
    phaseEl.dataset.txt = phaseTxt;
    phaseEl.innerHTML = `<span>${escapeHtml(phaseTxt)}</span>`;
  }

  el('standbyVs').textContent = `${config.blue_team.tag}  VS  ${config.red_team.tag}`;

  patchPickColumn(blueSlots, 'blue', draft.active_slot, config.featured_player, rolesConfirmed);
  patchPickColumn(redSlots, 'red', draft.active_slot, config.featured_player, rolesConfirmed);
  prevRolesConfirmed = rolesConfirmed;
  patchBanSide(draft.bans_blue, 'blue', draft.active_slot);
  patchBanSide(draft.bans_red, 'red', draft.active_slot);
  renderFearless(el('fearlessGrid'), el('fearlessCount'), draft.fearless_burned || config.fearless_burned);
  renderAnalytics(draft, config);
  maybeFireLockBurst(draft, isCompletePhase);
  renderCompleteStage(draft, blueSlots, redSlots, config);
  renderBottomSkin(draft, config, blueSlots, redSlots, need);
  draftAudioHydrated = true;

  // 3-Blade Worlds Stinger Trigger
  if (typeof slots.stinger_seq === 'number' && slots.stinger_seq !== lastStingerSeq) {
    if (lastStingerSeq !== -1 && featureOn(config, 'stinger_transitions')) {
      triggerStinger(
        el('stingerLayer'),
        config.league_name,
        slots.stinger_label || 'LIVE GAME',
        config.league_logo_url || '/assets/teams/shark_crest.png'
      );
    }
    lastStingerSeq = slots.stinger_seq;
  }
}

ensureFrameDom();
const client = new BroadcastClient({ onState: render });
client.start();
