/* ==========================================================================
   Worlds In-Game Overlay Controller (10 Hz WebSocket Renderer)
   Zero 10Hz innerHTML destruction — Persistent Stable DOM Trees + GPU Motion
   ========================================================================== */

import {
  BroadcastClient,
  animateNumber,
  champDisplayName,
  champIconUrl,
  drakeCssClass,
  drakeFullName,
  ensureRunesMapLoaded,
  escapeHtml,
  featureOn,
  fmtCdShort,
  fmtClock,
  fmtGold,
  fmtGoldDelta,
  fmtInt,
  itemIconUrl,
  renderLeagueCrestHtml,
  renderTeamLogoHtml,
  roleLetter,
  roleShort,
  runeIconUrl,
  safeImgHtml,
  sanitizeBroadcastText,
  seriesWinNeed,
  spellIconUrl,
  svgBaronIcon,
  svgDrakeIcon,
  svgGoldCoinIcon,
  svgGrubIcon,
  svgHeraldIcon,
  svgRoleIcon,
  svgTurretIcon,
  triggerStinger,
  ultIconUrl,
  updateLowerThird,
  updateSponsorBug,
} from '/ui/shared.js';

const params = new URLSearchParams(window.location.search);
if (params.get('preview') === '1' || params.get('debug') === 'backdrop') {
  document.body.classList.add('debug-backdrop');
}

const el = (id) => document.getElementById(id);
const ROLE_ORDER = ['TOP', 'JUNGLE', 'MIDDLE', 'BOTTOM', 'UTILITY'];

let lastStingerSeq = -1;
let currentDockKind = 'scoreboard';
let currentTopRightKind = '';
let prevBlueKills = null;
let prevRedKills = null;
let sb10Initialized = false;
let sidebarsInitialized = false;
let questsInitialized = false;
let tfDomInitialized = false;
let pfDomInitialized = false;
let staticIconsInitialized = false;
let lastGoldGraphSig = '';
let lastPostFightSig = '';
let lastLeaderboardSig = '';
const prevTfHp = {};
const prevTfUlt = {};

function sortTeamPlayers(players, side) {
  const list = (players || []).filter((p) => p.team === side);
  list.sort((a, b) => {
    const ia = ROLE_ORDER.indexOf(String(a.role || '').toUpperCase());
    const ib = ROLE_ORDER.indexOf(String(b.role || '').toUpperCase());
    if (ia !== ib) return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib);
    return (a.slot || 0) - (b.slot || 0);
  });
  return list;
}

function ensureStaticIcons() {
  if (staticIconsInitialized) return;
  staticIconsInitialized = true;
  const turretSvg = svgTurretIcon();
  const grubSvg = svgGrubIcon();
  const coinSvg = svgGoldCoinIcon();
  if (el('sbBlueTurretIco')) el('sbBlueTurretIco').innerHTML = turretSvg;
  if (el('sbRedTurretIco')) el('sbRedTurretIco').innerHTML = turretSvg;
  if (el('sbBlueGrubIco')) el('sbBlueGrubIco').innerHTML = grubSvg;
  if (el('sbRedGrubIco')) el('sbRedGrubIco').innerHTML = grubSvg;
  if (el('sbBlueGoldIco')) el('sbBlueGoldIco').innerHTML = coinSvg;
  if (el('sbRedGoldIco')) el('sbRedGoldIco').innerHTML = coinSvg;
}

function ensureQuestPipsDom() {
  if (questsInitialized) return;
  questsInitialized = true;
  const buildSide = (side) =>
    ROLE_ORDER.map(
      (r) =>
        `<span class="quest-pip" data-q-pip="${side}-${r}" title="${r} Quest">${svgRoleIcon(r)}</span>`
    ).join('');
  el('sbBlueQuests').innerHTML = buildSide('blue');
  el('sbRedQuests').innerHTML = buildSide('red');
}

function triggerClassPulse(node, cls, durationMs = 560) {
  if (!node) return;
  node.classList.remove(cls);
  void node.offsetWidth;
  node.classList.add(cls);
  window.setTimeout(() => node.classList.remove(cls), durationMs);
}

/* ==========================================================================
   1. PERSISTENT TOP SCOREBAR (960px Worlds Hub + Inline Gold Diff + Seam Bar)
   ========================================================================== */
function renderTopScorebar(frame, config) {
  ensureStaticIcons();
  ensureQuestPipsDom();

  const b = frame.blue || {};
  const r = frame.red || {};
  const cfgB = config.blue_team || {};
  const cfgR = config.red_team || {};
  const need = seriesWinNeed(config.series_format);

  const bTag = b.tag || cfgB.tag || 'BLU';
  const rTag = r.tag || cfgR.tag || 'RED';
  const bLogo = b.logo_url || cfgB.logo_url || '';
  const rLogo = r.logo_url || cfgR.logo_url || '';

  // Team Logos (patch only when tag/logo changes)
  const bCrestEl = el('sbBlueCrest');
  const bCrestSig = `${bTag}|${bLogo}`;
  if (bCrestEl.dataset.sig !== bCrestSig) {
    bCrestEl.dataset.sig = bCrestSig;
    bCrestEl.innerHTML = renderTeamLogoHtml({ tag: bTag, logo_url: bLogo }, 'blue');
  }

  const rCrestEl = el('sbRedCrest');
  const rCrestSig = `${rTag}|${rLogo}`;
  if (rCrestEl.dataset.sig !== rCrestSig) {
    rCrestEl.dataset.sig = rCrestSig;
    rCrestEl.innerHTML = renderTeamLogoHtml({ tag: rTag, logo_url: rLogo }, 'red');
  }

  el('sbBlueTag').textContent = bTag;
  el('sbRedTag').textContent = rTag;

  // League Crest (Shark Gaming-Ligaen) + No-Wrap Micro-Plate
  const leagueCrestEl = el('sbLeagueCrest');
  const leagueSig = `${config.league_logo_url || ''}|${config.league_name || ''}`;
  if (leagueCrestEl.dataset.sig !== leagueSig) {
    leagueCrestEl.dataset.sig = leagueSig;
    leagueCrestEl.innerHTML = renderLeagueCrestHtml(config, 'crest');
  }
  el('sbGameShort').textContent = `GAME ${config.game_number || 1} · ${config.series_format || 'BO3'}`;

  // Series Pips (patch only when score or format changes)
  const bScore = b.series_score ?? cfgB.series_score ?? 0;
  const rScore = r.series_score ?? cfgR.series_score ?? 0;
  const updatePips = (container, score, side) => {
    const sig = `${need}:${score}`;
    if (container.dataset.sig === sig) return;
    container.dataset.sig = sig;
    let s = '';
    for (let i = 0; i < need; i += 1) {
      s += `<span class="sb-pip ${i < score ? `won ${side}` : ''}"></span>`;
    }
    container.innerHTML = s;
  };
  updatePips(el('sbBluePips'), bScore, 'blue');
  updatePips(el('sbRedPips'), rScore, 'red');

  // Towers & Smooth Rolling Gold
  el('sbBlueTowers').textContent = String(b.towers || 0);
  el('sbRedTowers').textContent = String(r.towers || 0);
  animateNumber(el('sbBlueGold'), Number(b.gold || 0), fmtGold, 300);
  animateNumber(el('sbRedGold'), Number(r.gold || 0), fmtGold, 300);

  // Kills with increment pop + team flash sweep
  const bKills = Number(b.kills || 0);
  const rKills = Number(r.kills || 0);
  const bKillsEl = el('sbBlueKills');
  const rKillsEl = el('sbRedKills');
  bKillsEl.textContent = String(bKills);
  rKillsEl.textContent = String(rKills);
  if (prevBlueKills !== null && bKills > prevBlueKills) {
    triggerClassPulse(bKillsEl, 'pop', 460);
    triggerClassPulse(el('sbBlueTeam'), 'kill-flash', 580);
  }
  if (prevRedKills !== null && rKills > prevRedKills) {
    triggerClassPulse(rKillsEl, 'pop', 460);
    triggerClassPulse(el('sbRedTeam'), 'kill-flash', 580);
  }
  prevBlueKills = bKills;
  prevRedKills = rKills;

  // Worlds-Style Gold Lead Pill (directly underneath leading team's gold total) + 2px Gold-Momentum Seam Bar
  const gDiff = Number(b.gold || 0) - Number(r.gold || 0);
  const bDiffEl = el('sbBlueGoldDiff');
  const rDiffEl = el('sbRedGoldDiff');
  if (gDiff >= 500) {
    animateNumber(bDiffEl, gDiff, (v) => fmtGoldDelta(v), 280);
    bDiffEl.classList.add('visible');
    rDiffEl.classList.remove('visible');
  } else if (gDiff <= -500) {
    animateNumber(rDiffEl, -gDiff, (v) => fmtGoldDelta(v), 280);
    rDiffEl.classList.add('visible');
    bDiffEl.classList.remove('visible');
  } else {
    bDiffEl.classList.remove('visible');
    rDiffEl.classList.remove('visible');
  }

  const seamPct = Math.min(50, (Math.abs(gDiff) / 10000) * 50);
  el('goldSeamBlue').style.width = gDiff > 0 ? `${seamPct.toFixed(1)}%` : '0%';
  el('goldSeamRed').style.width = gDiff < 0 ? `${seamPct.toFixed(1)}%` : '0%';

  el('sbClock').textContent = fmtClock(frame.t_game_s || 0);

  // Void Grubs & Elemental Dragons (SVG icons + Soul Point / Soul Gold Aura)
  el('sbBlueGrubs').textContent = String(b.grubs || 0);
  el('sbRedGrubs').textContent = String(r.grubs || 0);

  const updateDrakes = (container, drakes, soulType, isSoulPoint) => {
    const list = (drakes || []).slice(0, 4);
    const sig = `${list.join(',')}|${soulType || ''}|${isSoulPoint ? 1 : 0}`;
    if (container.dataset.sig === sig) return;
    const prevCount = Number(container.dataset.count || 0);
    container.dataset.sig = sig;
    container.dataset.count = String(list.length);
    container.innerHTML = list
      .map((d, idx) => {
        const cls = drakeCssClass(d);
        const isSoul = idx === 3 || Boolean(soulType && idx === list.length - 1 && list.length >= 4);
        const isPoint = !isSoul && list.length === 3 && (isSoulPoint || idx === 2);
        const isNew = idx >= prevCount && prevCount > 0;
        const pipCls = [
          'drake-pip',
          cls,
          isSoul ? 'soul' : isPoint ? 'soul-point' : '',
          isNew ? 'new-pop' : '',
        ]
          .filter(Boolean)
          .join(' ');
        return `<span class="${pipCls}" title="${escapeHtml(d)}">${svgDrakeIcon(d)}</span>`;
      })
      .join('');
  };
  const spTeam = frame.objectives?.soul_point_team || null;
  updateDrakes(el('sbBlueDrakes'), b.drakes, b.soul_type, spTeam === 'blue');
  updateDrakes(el('sbRedDrakes'), r.drakes, r.soul_type, spTeam === 'red');

  // 2026 Role Quest completion micro-pips (Persistent DOM, SVG role icons)
  const showRoleQuests = featureOn(config, 'role_quest_pips');
  el('sbBlueQuests').style.display = showRoleQuests ? 'flex' : 'none';
  el('sbRedQuests').style.display = showRoleQuests ? 'flex' : 'none';
  if (showRoleQuests) {
    const patchQuests = (doneList, side) => {
      const doneSet = new Set((doneList || []).map((x) => String(x).toUpperCase()));
      for (const rName of ROLE_ORDER) {
        const pip = document.querySelector(`[data-q-pip="${side}-${rName}"]`);
        if (!pip) continue;
        const done = doneSet.has(rName) || doneSet.has(roleLetter(rName));
        const wasDone = pip.dataset.done === '1';
        if (done !== wasDone) {
          pip.dataset.done = done ? '1' : '0';
          pip.classList.toggle('done', done);
          pip.classList.toggle(side, done);
          if (done) triggerClassPulse(pip, 'just-unlocked', 540);
        }
      }
    };
    patchQuests(b.role_quests_done, 'blue');
    patchQuests(r.role_quests_done, 'red');
  }
}

/* ==========================================================================
   2. TOP-LEFT OBJECTIVE & SMOOTH SLIDE-DOWN POWER-PLAY RAIL
   ========================================================================== */
function renderTopLeftRail(frame, config, powerPlay) {
  el('patchPill').textContent = config.patch || '26.22';
  const obj = frame.objectives || {};

  const topType = String(obj.top_pit_type || 'GRUBS').toUpperCase();
  el('topPitLabel').textContent = topType;
  const topIcoEl = el('topPitIco');
  if (topIcoEl.dataset.sig !== topType) {
    topIcoEl.dataset.sig = topType;
    topIcoEl.innerHTML =
      topType === 'BARON'
        ? svgBaronIcon()
        : topType.includes('HERALD')
        ? svgHeraldIcon()
        : svgGrubIcon();
  }

  const topVal = el('topPitVal');
  if (obj.top_pit_alive || (obj.top_pit_eta_s != null && obj.top_pit_eta_s <= 0)) {
    topVal.textContent = 'LIVE';
    topVal.className = 'obj-timer-val live';
    el('topPitPill').classList.add('imminent');
  } else {
    topVal.textContent = fmtClock(obj.top_pit_eta_s || 0);
    topVal.className = 'obj-timer-val tabular';
    el('topPitPill').classList.toggle('imminent', (obj.top_pit_eta_s || 999) <= 45);
  }

  const drakeRaw = obj.next_drake_type || 'Dragon';
  const isNeutralDrake = ['dragon', 'neutral', 'unknown', ''].includes(String(drakeRaw).trim().toLowerCase());
  el('drakeLabel').textContent = isNeutralDrake ? 'DRAGON' : drakeFullName(drakeRaw);
  const drakeIcoEl = el('drakeIco');
  const drakeSig = isNeutralDrake ? 'neutral-dragon' : drakeCssClass(drakeRaw);
  if (drakeIcoEl.dataset.sig !== drakeSig) {
    drakeIcoEl.dataset.sig = drakeSig;
    drakeIcoEl.innerHTML = isNeutralDrake
      ? `<img class="obj-asset-ico" src="/assets/objectives/dragon.png" alt="Dragon" loading="eager" onerror="this.outerHTML=''">`
      : svgDrakeIcon(drakeRaw);
  }

  const drakeVal = el('drakeVal');
  if (obj.drake_alive || (obj.next_drake_eta_s != null && obj.next_drake_eta_s <= 0)) {
    drakeVal.textContent = 'LIVE';
    drakeVal.className = 'obj-timer-val live';
    el('drakePill').classList.add('imminent');
  } else {
    drakeVal.textContent = fmtClock(obj.next_drake_eta_s || 0);
    drakeVal.className = 'obj-timer-val tabular';
    el('drakePill').classList.toggle('imminent', (obj.next_drake_eta_s || 999) <= 45);
  }

  // Smooth Slide-Down Baron / Elder Power-Play Bar
  const collapseEl = el('powerPlayCollapse');
  const ppEl = el('powerPlayBar');
  if (featureOn(config, 'power_play_bar') && powerPlay && powerPlay.active && powerPlay.remaining_s > 0) {
    const isElder = String(powerPlay.type || '').toUpperCase() === 'ELDER';
    ppEl.classList.toggle('elder', isElder);
    collapseEl.classList.add('visible');
    el('ppTitle').textContent = isElder ? 'ELDER POWER PLAY' : 'BARON POWER PLAY';
    const tTag = powerPlay.team === 'red' ? frame.red.tag : frame.blue.tag;
    const tagEl = el('ppTeamTag');
    tagEl.textContent = tTag || (powerPlay.team === 'red' ? 'RED' : 'BLUE');
    tagEl.className = `pp-team-tag ${powerPlay.team}`;
    el('ppTimer').textContent = fmtClock(powerPlay.remaining_s);
    animateNumber(el('ppGold'), Number(powerPlay.gold_diff_during || 0), fmtGoldDelta, 280);
    el('ppBuffed').textContent = `${powerPlay.buffed_alive ?? 5}/5 BUFFED`;
    el('ppStats').textContent = `${powerPlay.kills_during || 0}K · ${powerPlay.towers_during || 0}T`;
    const pct = Math.max(0, Math.min(100, (powerPlay.remaining_s / Math.max(1, powerPlay.total_s || 180)) * 100));
    el('ppFill').style.width = `${pct.toFixed(1)}%`;
  } else {
    collapseEl.classList.remove('visible');
  }
}

/* ==========================================================================
   3. MICRO-TOAST RAIL (Patch icon only when changed)
   ========================================================================== */
function renderMicroToast(toast) {
  const wrap = el('microToast');
  if (!toast || !toast.kind) {
    wrap.classList.remove('visible');
    return;
  }
  const d = toast.data || {};
  const side = d.team === 'red' ? 'red' : d.team === 'blue' ? 'blue' : 'alert';
  wrap.className = `micro-toast visible ${side}`;

  const eyebrows = {
    item_spike: 'ITEM POWER SPIKE',
    role_quest: '2026 ROLE QUEST UNLOCKED',
    shutdown: 'SHUTDOWN BOUNTY CLAIMED',
    steal: 'OBJECTIVE STOLEN!',
    ace: 'TEAM ACE!',
    first_blood: 'FIRST BLOOD',
  };
  el('toastEyebrow').textContent = sanitizeBroadcastText(d.eyebrow || eyebrows[toast.kind] || String(toast.kind).toUpperCase());
  el('toastTitle').textContent = sanitizeBroadcastText(d.title || toast.reason || 'Key Moment');
  el('toastSub').textContent = sanitizeBroadcastText(d.subtitle || '');

  let imgSrc = '';
  const alt = d.champion || d.title || '!';
  if (d.item_id) {
    imgSrc = itemIconUrl(d.item_id);
  } else if (d.champion || d.champion_key) {
    imgSrc = champIconUrl(d.champion, d.champion_key);
  }
  const iconEl = el('toastIcon');
  const iconSig = `${imgSrc}|${alt}|${d.badge || ''}`;
  if (iconEl.dataset.sig !== iconSig) {
    iconEl.dataset.sig = iconSig;
    iconEl.innerHTML = safeImgHtml(imgSrc, alt, d.badge || null);
  }
}

/* ==========================================================================
   4. TOP-RIGHT CONTEXTUAL CARD (3 Persistent Sub-Views — Zero innerHTML Churn)
   ========================================================================== */
function renderTopRightCard(card, frame, config) {
  const wrap = el('topRightCard');
  if (!card || !card.kind) {
    wrap.classList.remove('visible');
    currentTopRightKind = '';
    return;
  }
  const d = card.data || {};
  const kind = card.kind;
  wrap.classList.add('visible');

  if (kind !== currentTopRightKind) {
    currentTopRightKind = kind;
    el('ctxWinProb').classList.toggle('active', kind === 'win_prob');
    el('ctxObjSetup').classList.toggle('active', kind === 'objective_setup');
    el('ctxMatchup').classList.toggle('active', kind === 'player_matchup');
  }

  if (kind === 'win_prob') {
    const wpBlue = Math.max(0.01, Math.min(0.99, Number(d.wp_blue ?? frame.win_prob_blue ?? 0.5)));
    const bPct = Math.round(wpBlue * 100);
    const rPct = 100 - bPct;
    const deltaPp = d.delta_pp != null ? Number(d.delta_pp) : Number(d.delta_90s ?? 0) * 100;
    const deltaSign = deltaPp >= 0 ? '+' : '';
    const driver = sanitizeBroadcastText(d.driver || frame.win_prob_driver || 'Live gold, towers & objective pressure');

    el('wpPhaseBadge').textContent = d.phase || frame.game_phase || 'LIVE';
    el('wpBlueTag').textContent = frame.blue?.tag || config.blue_team?.tag || 'BLU';
    el('wpRedTag').textContent = frame.red?.tag || config.red_team?.tag || 'RED';
    animateNumber(el('wpBlueVal'), bPct, (v) => `${Math.round(v)}%`, 320);
    animateNumber(el('wpRedVal'), rPct, (v) => `${Math.round(v)}%`, 320);
    el('wpBarBlue').style.width = `${bPct}%`;
    el('wpDriver').textContent = driver;

    const deltaEl = el('wpDelta');
    deltaEl.textContent = `Δ ${deltaSign}${deltaPp.toFixed(1)} pp`;
    deltaEl.className = `wp-delta tabular ${deltaPp >= 0 ? 'pos' : 'neg'}`;
    return;
  }

  if (kind === 'objective_setup') {
    const objName = d.objective || frame.objectives?.next_drake_type || 'OBJECTIVE';
    const eta = d.eta_s ?? frame.objectives?.next_drake_eta_s ?? 0;
    const precursor = d.precursor || frame.objectives?.precursor_label || 'SETUP FORMING';
    const gDiff = d.gold_diff ?? ((frame.blue?.gold || 0) - (frame.red?.gold || 0));
    const bluePlayers = sortTeamPlayers(frame.players, 'blue');
    const redPlayers = sortTeamPlayers(frame.players, 'red');
    const bUlts =
      d.ults_blue ?? d.blue_ults_ready ?? bluePlayers.filter((p) => p.ult_ready && !p.is_dead).length;
    const rUlts =
      d.ults_red ?? d.red_ults_ready ?? redPlayers.filter((p) => p.ult_ready && !p.is_dead).length;
    const bFlash =
      d.flashes_blue ??
      d.blue_flashes_up ??
      bluePlayers.filter((p) => (p.summs || []).some((s) => s.name === 'Flash' && s.ready)).length;
    const rFlash =
      d.flashes_red ??
      d.red_flashes_up ??
      redPlayers.filter((p) => (p.summs || []).some((s) => s.name === 'Flash' && s.ready)).length;

    el('objPrecursor').textContent = precursor;
    el('objName').textContent = String(objName).toUpperCase();
    el('objEta').textContent = eta <= 0 ? 'LIVE' : fmtClock(eta);
    el('objGoldDiff').textContent = fmtGoldDelta(gDiff);
    el('objUlts').textContent = `${bUlts} v ${rUlts}`;
    el('objFlashes').textContent = `${bFlash} v ${rFlash}`;
    return;
  }

  if (kind === 'player_matchup') {
    const bp = d.blue_player || d.left || sortTeamPlayers(frame.players, 'blue')[2] || {};
    const rp = d.red_player || d.right || sortTeamPlayers(frame.players, 'red')[2] || {};
    const wpaNote = sanitizeBroadcastText(d.wpa_note || d.driver || 'Lane Matchup Spotlight');
    const gDiff = d.gold_diff ?? ((bp.gold_est ?? bp.gold ?? 0) - (rp.gold_est ?? rp.gold ?? 0));
    const csDiff = d.cs_diff ?? ((bp.cs || 0) - (rp.cs || 0));

    el('matchupEyebrow').textContent = d.eyebrow || `FEATURED MATCHUP · ${(config.featured_team || 'SPOTLIGHT').toUpperCase()}`;
    el('matchupRole').textContent = String(d.role || bp.role || 'MID').toUpperCase();

    const bPort = el('matchupBluePort');
    const bChampSig = `${bp.champion || ''}|${bp.champion_key || ''}`;
    if (bPort.dataset.sig !== bChampSig) {
      bPort.dataset.sig = bChampSig;
      bPort.innerHTML = safeImgHtml(champIconUrl(bp.champion, bp.champion_key), bp.champion);
    }
    const rPort = el('matchupRedPort');
    const rChampSig = `${rp.champion || ''}|${rp.champion_key || ''}`;
    if (rPort.dataset.sig !== rChampSig) {
      rPort.dataset.sig = rChampSig;
      rPort.innerHTML = safeImgHtml(champIconUrl(rp.champion, rp.champion_key), rp.champion);
    }

    el('matchupBlueName').textContent = bp.display_name || bp.name || 'Blue';
    el('matchupBlueChamp').textContent = bp.champion || '';
    el('matchupRedName').textContent = rp.display_name || rp.name || 'Red';
    el('matchupRedChamp').textContent = rp.champion || '';
    el('matchupGoldDiff').textContent = fmtGoldDelta(gDiff);
    el('matchupCsDiff').textContent = `${csDiff >= 0 ? '+' : ''}${csDiff}`;
    el('matchupWpaEdge').textContent = d.wpa_edge || '+1.8%';
    el('matchupNote').textContent = wpaNote;
  }
}

/* ==========================================================================
   BOTTOM DOCK VIEW A: Standard 10-Player Scoreboard (Persistent Stable DOM)
   ========================================================================== */
function ensureStandardScoreboardDom() {
  if (sb10Initialized) return;
  sb10Initialized = true;

  const makeSide = (side, i) => {
    const key = `${side}-${i}`;
    let itemSlots = '';
    for (let k = 0; k < 6; k += 1) {
      itemSlots += `<div class="sb10-item" data-sb-item="${key}-${k}"></div>`;
    }
    return `
      <div class="sb10-side ${side}" data-sb-side="${key}">
        <div class="sb10-items">${itemSlots}</div>
        <div class="sb10-summs" data-sb-summs="${key}">
          <div class="sb10-summ" data-sb-summ="${key}-0"></div>
          <div class="sb10-summ" data-sb-summ="${key}-1"></div>
        </div>
        <div class="sb10-portrait">
          <div data-sb-port="${key}" style="width:100%;height:100%;"></div>
          <span class="sb10-rune-pip" data-sb-rune="${key}"></span>
          <span class="sb10-lvl tabular" data-sb-lvl="${key}">1</span>
          <span class="sb10-dead-timer tabular" data-sb-dead="${key}"></span>
        </div>
        <div class="sb10-meta">
          <div class="sb10-meta-top">
            <span class="sb10-name" data-sb-name="${key}">—</span>
            <span class="sb10-cs tabular" data-sb-cs="${key}">0</span>
          </div>
          <div class="sb10-meta-bot">
            <div class="sb10-bars">
              <div class="sb10-hp-bar"><div class="sb10-hp-fill ${side}" data-sb-hp="${key}" style="width:100%;"></div></div>
              <div class="sb10-mana-bar" data-sb-mana-wrap="${key}"><div class="sb10-mana-fill ${side} mana" data-sb-mana="${key}" style="width:100%;"></div></div>
            </div>
            <span class="sb10-kda tabular" data-sb-kda="${key}">0/0/0</span>
          </div>
        </div>
      </div>
    `;
  };

  let html = '';
  for (let i = 0; i < 5; i += 1) {
    html += `
      <div class="sb10-row">
        ${makeSide('blue', i)}
        <div class="sb10-diff-col tabular" data-sb-diff="${i}">
          <span class="sb10-diff-bar blue"></span>
          <span class="sb10-diff-bar red"></span>
          <span class="sb10-diff-txt" data-sb-diff-txt="${i}">0</span>
        </div>
        ${makeSide('red', i)}
      </div>
    `;
  }
  el('sb10Grid').innerHTML = html;
}

function renderStandardScoreboard(frame, config) {
  ensureStandardScoreboardDom();
  const blues = sortTeamPlayers(frame.players, 'blue');
  const reds = sortTeamPlayers(frame.players, 'red');

  const patchSide = (p, side, i) => {
    const key = `${side}-${i}`;
    const sideEl = document.querySelector(`[data-sb-side="${key}"]`);
    if (!sideEl) return;
    if (!p) {
      sideEl.style.visibility = 'hidden';
      return;
    }
    sideEl.style.visibility = 'visible';

    sideEl.classList.toggle('dead', Boolean(p.is_dead));
    sideEl.classList.remove('featured');

    // Portrait (patch only when champion changes)
    const portEl = document.querySelector(`[data-sb-port="${key}"]`);
    const champSig = `${p.champion || ''}|${p.champion_key || ''}`;
    if (portEl && portEl.dataset.sig !== champSig) {
      portEl.dataset.sig = champSig;
      portEl.innerHTML = safeImgHtml(champIconUrl(p.champion, p.champion_key), p.champion);
    }

    // Keystone micro-icon badge
    const runeEl = document.querySelector(`[data-sb-rune="${key}"]`);
    if (runeEl) {
      const rUrl = runeIconUrl(p.keystone || p.primary_rune_tree, p.keystone_icon);
      if (runeEl.dataset.sig !== rUrl) {
        runeEl.dataset.sig = rUrl;
        runeEl.innerHTML = rUrl ? `<img src="${escapeHtml(rUrl)}" alt="${escapeHtml(p.keystone || 'Rune')}" onerror="this.remove()">` : '';
      }
    }

    // Level & respawn
    const lvlEl = document.querySelector(`[data-sb-lvl="${key}"]`);
    if (lvlEl) lvlEl.textContent = String(p.level || 1);
    const deadEl = document.querySelector(`[data-sb-dead="${key}"]`);
    if (deadEl) {
      const rem = Math.ceil(p.respawn_s || 0);
      deadEl.textContent = p.is_dead && rem > 0 ? String(rem) : '';
      deadEl.classList.toggle('has-timer', Boolean(p.is_dead && rem > 0));
    }

    // Items (6 stable slots, patch only when item ID changes)
    const items = p.items || [];
    for (let k = 0; k < 6; k += 1) {
      const slotEl = document.querySelector(`[data-sb-item="${key}-${k}"]`);
      if (!slotEl) continue;
      const id = items[k] ? String(items[k]) : '';
      if (slotEl.dataset.sig !== id) {
        slotEl.dataset.sig = id;
        slotEl.innerHTML = id ? safeImgHtml(itemIconUrl(id), id, '') : '';
      }
    }

    // Summoners (2 stable slots, patch icon only on key change, toggle CD class)
    const summs = p.summs || [];
    for (let sIdx = 0; sIdx < 2; sIdx += 1) {
      const s = summs[sIdx];
      const sEl = document.querySelector(`[data-sb-summ="${key}-${sIdx}"]`);
      if (!sEl) continue;
      if (!s) {
        if (sEl.dataset.sig !== '') {
          sEl.dataset.sig = '';
          sEl.innerHTML = '';
        }
        sEl.classList.remove('on-cd');
        continue;
      }
      const sSig = `${s.name || ''}|${s.icon_key || ''}`;
      if (sEl.dataset.sig !== sSig) {
        sEl.dataset.sig = sSig;
        sEl.innerHTML = safeImgHtml(spellIconUrl(s.name, s.icon_key), s.name);
      }
      sEl.classList.toggle('on-cd', !s.ready);
    }

    // Name, CS (Worlds clean numeric), KDA & slim live HP indicator
    const nameEl = document.querySelector(`[data-sb-name="${key}"]`);
    if (nameEl) nameEl.textContent = p.display_name || '';
    const csEl = document.querySelector(`[data-sb-cs="${key}"]`);
    if (csEl) csEl.textContent = String(p.cs || 0);
    const kdaEl = document.querySelector(`[data-sb-kda="${key}"]`);
    if (kdaEl) kdaEl.textContent = `${p.kills || 0}/${p.deaths || 0}/${p.assists || 0}`;
    const hpEl = document.querySelector(`[data-sb-hp="${key}"]`);
    if (hpEl) {
      const hpPct = p.is_dead ? 0 : Math.max(0, Math.min(100, Math.round((p.hp_pct ?? 1) * 100)));
      hpEl.style.width = `${hpPct}%`;
      hpEl.classList.toggle('low', hpPct > 18 && hpPct <= 35);
      hpEl.classList.toggle('crit', hpPct > 0 && hpPct <= 18);
    }
    const manaEl = document.querySelector(`[data-sb-mana="${key}"]`);
    const manaWrap = document.querySelector(`[data-sb-mana-wrap="${key}"]`);
    if (manaEl) {
      const rType = String(p.resource_type || 'mana').toLowerCase();
      const noRes = rType === 'none';
      const mpPct = p.is_dead || noRes ? 0 : Math.max(0, Math.min(100, Math.round((p.mana_pct ?? 1) * 100)));
      manaEl.style.width = `${mpPct}%`;
      manaEl.className = `sb10-mana-fill ${side} ${rType}`;
      if (manaWrap) manaWrap.classList.toggle('empty-res', noRes);
    }
  };

  for (let i = 0; i < 5; i += 1) {
    const bp = blues[i];
    const rp = reds[i];
    patchSide(bp, 'blue', i);
    patchSide(rp, 'red', i);

    const diff = (bp?.gold_est || 0) - (rp?.gold_est || 0);
    const absDiff = Math.abs(diff);
    const leadBlue = diff > 150;
    const leadRed = diff < -150;
    const valTxt = absDiff >= 1000 ? `${(absDiff / 1000).toFixed(1)}K` : `${Math.round(absDiff / 10) * 10}`;
    const diffCol = document.querySelector(`[data-sb-diff="${i}"]`);
    const diffTxtEl = document.querySelector(`[data-sb-diff-txt="${i}"]`);
    if (diffCol) {
      diffCol.classList.toggle('lead-blue', leadBlue);
      diffCol.classList.toggle('lead-red', leadRed);
    }
    if (diffTxtEl) {
      diffTxtEl.textContent = valTxt;
    }
  }
}

/* ==========================================================================
   BOTTOM DOCK VIEW B: Teamfight Overlay Strip (Stable DOM + Burst Flash + Ult Pulse)
   ========================================================================== */
function ensureTeamfightDom() {
  if (tfDomInitialized) return;
  tfDomInitialized = true;
  const makeCol = (side) => {
    let html = '';
    for (let i = 0; i < 5; i += 1) {
      const key = `${side}-${i}`;
      html += `
        <div class="tf-row" data-tf-row="${key}">
          <div class="tf-port" data-tf-port="${key}"></div>
          <div class="tf-ult" data-tf-ult="${key}"></div>
          <div class="tf-summs" data-tf-summs="${key}"></div>
          <div class="tf-bars">
            <div class="tf-name-line">
              <span data-tf-name="${key}">—</span>
              <span class="tabular" data-tf-hp-txt="${key}">100%</span>
            </div>
            <div class="tf-hp-track">
              <div class="tf-hp-drain" data-tf-drain="${key}" style="width:100%;"></div>
              <div class="tf-hp-fill" data-tf-hp="${key}" style="width:100%;"></div>
            </div>
            <div class="tf-mana-track">
              <div class="tf-mana-fill" data-tf-mana="${key}" style="width:100%;"></div>
            </div>
          </div>
        </div>
      `;
    }
    return html;
  };
  el('tfBlueCol').innerHTML = makeCol('blue');
  el('tfRedCol').innerHTML = makeCol('red');
}

function renderTeamfightStrip(frame, metrics, config = {}) {
  ensureTeamfightDom();
  const blues = sortTeamPlayers(frame.players, 'blue');
  const reds = sortTeamPlayers(frame.players, 'red');

  el('tfDuration').textContent = `FIGHT ${fmtClock(metrics?.fight_duration_s || 0)}`;
  const gDiff = (frame.blue?.gold || 0) - (frame.red?.gold || 0);
  const bTag = frame.blue?.tag || config.blue_team?.tag || 'BLU';
  const rTag = frame.red?.tag || config.red_team?.tag || 'RED';
  el('tfSwing').textContent = `${bTag} ${frame.blue?.kills || 0} — ${frame.red?.kills || 0} ${rTag}  ·  ${fmtGoldDelta(gDiff)}`;

  const updateSide = (players, side) => {
    for (let i = 0; i < 5; i += 1) {
      const p = players[i];
      const key = `${side}-${i}`;
      const row = document.querySelector(`[data-tf-row="${key}"]`);
      if (!p || !row) continue;

      row.classList.toggle('dead', Boolean(p.is_dead));
      const portEl = document.querySelector(`[data-tf-port="${key}"]`);
      if (portEl.dataset.champ !== p.champion_key) {
        portEl.dataset.champ = p.champion_key;
        portEl.innerHTML = safeImgHtml(champIconUrl(p.champion, p.champion_key), p.champion);
      }

      const ultEl = document.querySelector(`[data-tf-ult="${key}"]`);
      if (ultEl.dataset.champ !== p.champion_key) {
        ultEl.dataset.champ = p.champion_key;
        ultEl.innerHTML = safeImgHtml(ultIconUrl(p.champion, p.champion_key), 'R', 'R');
      }
      const ultReady = Boolean(p.ult_ready) && !p.is_dead;
      if (prevTfUlt[key] === true && !ultReady && !p.is_dead) {
        triggerClassPulse(ultEl, 'ult-cast', 700);
      }
      prevTfUlt[key] = ultReady;
      ultEl.classList.toggle('down', !ultReady);

      const summsEl = document.querySelector(`[data-tf-summs="${key}"]`);
      const summsSig = (p.summs || [])
        .slice(0, 2)
        .map((s) => `${s.name}:${s.ready}:${fmtCdShort(s.cd_s || 0)}`)
        .join('|');
      if (summsEl.dataset.sig !== summsSig) {
        summsEl.dataset.sig = summsSig;
        summsEl.innerHTML = (p.summs || [])
          .slice(0, 2)
          .map((s) => {
            const cdTxt = !s.ready && s.cd_s > 0 ? fmtCdShort(s.cd_s) : '';
            return `
              <div class="tf-summ ${s.ready ? '' : 'down'}">
                ${safeImgHtml(spellIconUrl(s.name, s.icon_key), s.name)}
                ${cdTxt ? `<span class="tf-summ-cd tabular">${cdTxt}</span>` : ''}
              </div>
            `;
          })
          .join('');
      }

      document.querySelector(`[data-tf-name="${key}"]`).textContent = `${p.display_name} · L${p.level}`;
      const hpPct = p.is_dead ? 0 : Math.max(0, Math.min(100, Math.round((p.hp_pct ?? 1) * 100)));
      const manaPct = p.is_dead ? 0 : Math.max(0, Math.min(100, Math.round((p.mana_pct ?? 1) * 100)));

      // Burst damage portrait flash when HP drops >= 12% in a tick
      if (typeof prevTfHp[key] === 'number' && prevTfHp[key] - hpPct >= 12) {
        triggerClassPulse(portEl, 'burst-hit', 260);
      }
      prevTfHp[key] = hpPct;

      document.querySelector(`[data-tf-hp-txt="${key}"]`).textContent = p.is_dead
        ? `DEAD ${Math.ceil(p.respawn_s || 0)}s`
        : `${hpPct}%`;

      const hpFill = document.querySelector(`[data-tf-hp="${key}"]`);
      const hpDrain = document.querySelector(`[data-tf-drain="${key}"]`);
      hpFill.style.width = `${hpPct}%`;
      hpFill.classList.toggle('low', hpPct > 0 && hpPct <= 28);
      hpDrain.style.width = `${hpPct}%`;

      const manaFill = document.querySelector(`[data-tf-mana="${key}"]`);
      manaFill.style.width = `${manaPct}%`;
      manaFill.style.background =
        p.resource_type === 'energy'
          ? 'var(--energy-bar)'
          : p.resource_type === 'fury'
          ? 'var(--fury-bar)'
          : 'var(--mana-bar)';
    }
  };
  updateSide(blues, 'blue');
  updateSide(reds, 'red');
}

/* ==========================================================================
   BOTTOM DOCK VIEW C: Post-Fight Damage / Impact Breakdown (Persistent DOM + 40ms Sweep)
   ========================================================================== */
function ensurePostFightDom() {
  if (pfDomInitialized) return;
  pfDomInitialized = true;
  const makeCol = (side) => {
    let html = '';
    for (let i = 0; i < 5; i += 1) {
      const key = `${side}-${i}`;
      html += `
        <div class="pf-row empty" data-pf-row="${key}" style="--stagger:${i * 40}ms;">
          <div class="pf-champ-box">
            <div class="pf-port" data-pf-port="${key}"></div>
            <div style="min-width:0;">
              <div class="pf-pname" data-pf-name="${key}">—</div>
              <div class="pf-kda-mini tabular" data-pf-kda="${key}">0/0/0</div>
            </div>
          </div>
          <div class="pf-bar-wrap">
            <div class="pf-seg impact-${side}" data-pf-imp="${key}" style="width:0%;"></div>
            <div class="pf-seg phys" data-pf-phys="${key}" style="width:0%;"></div>
            <div class="pf-seg magic" data-pf-mag="${key}" style="width:0%;"></div>
            <div class="pf-seg true" data-pf-true="${key}" style="width:0%;"></div>
          </div>
          <div class="pf-val tabular" data-pf-val="${key}">0</div>
        </div>
      `;
    }
    return html;
  };
  el('pfBlueCol').innerHTML = makeCol('blue');
  el('pfRedCol').innerHTML = makeCol('red');
}

function triggerPostFightSweep() {
  document.querySelectorAll('[data-pf-row]').forEach((row) => {
    if (!row.classList.contains('empty')) {
      row.classList.remove('sweep-in');
      void row.offsetWidth;
      row.classList.add('sweep-in');
    }
  });
}

function renderPostFight(fight, frame, justEntered = false, config = {}) {
  if (!fight || !Array.isArray(fight.players) || fight.players.length === 0) return;
  ensurePostFightDom();

  const fightSig = `${fight.fight_id || ''}:${fight.damage_mode || 'impact'}:${fight.kills_blue}:${fight.kills_red}:${fight.gold_swing_blue}:${fight.players.length}`;
  if (fightSig === lastPostFightSig && !justEntered) {
    return;
  }
  const isNewFight = fightSig !== lastPostFightSig;
  lastPostFightSig = fightSig;

  const mode = fight.damage_mode || 'impact';
  el('pfTitle').textContent =
    mode === 'exact'
      ? 'DAMAGE DEALT · LAST FIGHT'
      : mode === 'estimated'
      ? 'EST. DAMAGE SHARE · LAST FIGHT'
      : 'FIGHT IMPACT BREAKDOWN';

  el('pfModePill').textContent =
    mode === 'exact' ? 'EXACT' : mode === 'estimated' ? 'ESTIMATED' : 'EXACT TELEMETRY';
  el('pfLegend').style.display = mode === 'impact' ? 'none' : 'flex';

  const wpDeltaPp = (Number(fight.wp_delta_blue || 0) * 100).toFixed(1);
  const wpSign = Number(fight.wp_delta_blue || 0) >= 0 ? '+' : '';
  const pfBlueTag = frame.blue?.tag || config.blue_team?.tag || 'BLU';
  const pfRedTag = frame.red?.tag || config.red_team?.tag || 'RED';
  const summaryParts = [
    `<span style="color:var(--blue-bright);">${escapeHtml(pfBlueTag)} ${fight.kills_blue || 0}</span>`,
    `<span style="color:var(--text-muted);">—</span>`,
    `<span style="color:var(--red-bright);">${fight.kills_red || 0} ${escapeHtml(pfRedTag)}</span>`,
    `<span style="color:var(--gold-bright);">${escapeHtml(fmtGoldDelta(fight.gold_swing_blue || 0))}</span>`,
    `<span style="color:var(--text-secondary);">ΔWP ${wpSign}${wpDeltaPp}pp</span>`,
  ];
  if (fight.multikill_tag) {
    summaryParts.push(`<span class="pf-mode-pill">${escapeHtml(fight.multikill_tag)}</span>`);
  }
  if (fight.objective_tag) {
    summaryParts.push(`<span class="pf-mode-pill">${escapeHtml(fight.objective_tag)}</span>`);
  }
  el('pfSummaryPills').innerHTML = summaryParts.join('');

  const rows = fight.players;
  const maxVal = Math.max(100, ...rows.map((r) => Math.max(r.damage_value || 0, r.hp_lost || 0)));

  const patchCol = (side) => {
    const teamRows = rows
      .filter((r) => r.team === side)
      .sort((a, b) => (b.damage_value || b.hp_lost || 0) - (a.damage_value || a.hp_lost || 0));

    for (let i = 0; i < 5; i += 1) {
      const key = `${side}-${i}`;
      const rowEl = document.querySelector(`[data-pf-row="${key}"]`);
      if (!rowEl) continue;
      const r = teamRows[i];
      if (!r) {
        rowEl.classList.add('empty');
        rowEl.classList.remove('mvp');
        continue;
      }
      rowEl.classList.remove('empty');
      rowEl.classList.toggle('mvp', Boolean(r.mvp));

      const portEl = document.querySelector(`[data-pf-port="${key}"]`);
      const cSig = `${r.champion || ''}|${r.champion_key || ''}`;
      if (portEl && portEl.dataset.sig !== cSig) {
        portEl.dataset.sig = cSig;
        portEl.innerHTML = safeImgHtml(champIconUrl(r.champion, r.champion_key), r.champion);
      }

      document.querySelector(`[data-pf-name="${key}"]`).textContent = r.display_name || '';
      document.querySelector(`[data-pf-kda="${key}"]`).textContent = `${r.kills}/${r.deaths}/${r.assists}${r.ult_used ? ' · R' : ''}`;

      const val = mode === 'impact' ? (r.damage_value || r.hp_lost || 0) : (r.damage_value || 0);
      const totalPct = Math.max(2, Math.min(100, (val / maxVal) * 100));

      const impEl = document.querySelector(`[data-pf-imp="${key}"]`);
      const physEl = document.querySelector(`[data-pf-phys="${key}"]`);
      const magEl = document.querySelector(`[data-pf-mag="${key}"]`);
      const trueEl = document.querySelector(`[data-pf-true="${key}"]`);

      if (mode === 'impact') {
        impEl.style.width = `${totalPct.toFixed(1)}%`;
        physEl.style.width = '0%';
        magEl.style.width = '0%';
        trueEl.style.width = '0%';
      } else {
        impEl.style.width = '0%';
        physEl.style.width = `${(totalPct * (r.phys_share ?? 0.5)).toFixed(1)}%`;
        magEl.style.width = `${(totalPct * (r.magic_share ?? 0.4)).toFixed(1)}%`;
        trueEl.style.width = `${(totalPct * (r.true_share ?? 0.1)).toFixed(1)}%`;
      }

      document.querySelector(`[data-pf-val="${key}"]`).textContent = fmtInt(val);
    }
  };

  patchCol('blue');
  patchCol('red');

  if (justEntered || isNewFight) {
    triggerPostFightSweep();
  }
}

/* ==========================================================================
   BOTTOM DOCK VIEW D: Live Gold Difference Graph (SVG Path Draw-In)
   ========================================================================== */
function renderGoldGraph(history, frame, justEntered = false, config = {}) {
  const svg = el('goldGraphSvg');
  const pts =
    Array.isArray(history) && history.length >= 2
      ? history
      : [
          { t: 0, diff: 0 },
          { t: Math.max(60, frame.t_game_s || 60), diff: (frame.blue?.gold || 0) - (frame.red?.gold || 0) },
        ];

  const lastPt = pts[pts.length - 1];
  const graphSig = `${pts.length}:${Math.round(lastPt.t || 0)}:${Math.round(lastPt.diff || 0)}:${frame.blue?.tag}:${frame.red?.tag}`;
  if (graphSig === lastGoldGraphSig && !justEntered) {
    return;
  }
  lastGoldGraphSig = graphSig;

  const W = 1188;
  const H = 162;
  const padL = 56;
  const padR = 24;
  const padT = 16;
  const padB = 24;
  const midY = padT + (H - padT - padB) / 2;
  const halfH = (H - padT - padB) / 2;

  const maxT = Math.max(300, ...pts.map((p) => Number(p.t) || 0));
  const rawMaxAbs = Math.max(1500, ...pts.map((p) => Math.abs(Number(p.diff) || 0)));
  const scaleStep =
    rawMaxAbs <= 2000
      ? 2000
      : rawMaxAbs <= 5000
      ? 5000
      : rawMaxAbs <= 8000
      ? 8000
      : Math.ceil(rawMaxAbs / 4000) * 4000;

  const xOf = (t) => padL + (Math.max(0, Number(t) || 0) / maxT) * (W - padL - padR);
  const yOf = (diff) => midY - (Math.max(-scaleStep, Math.min(scaleStep, Number(diff) || 0)) / scaleStep) * halfH;

  const coords = pts.map((p) => ({
    x: xOf(p.t),
    y: yOf(p.diff),
    t: p.t,
    diff: Number(p.diff) || 0,
    event: p.event,
  }));
  const lineD = coords.map((c, i) => `${i === 0 ? 'M' : 'L'}${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(' ');
  const areaD = `${lineD} L${coords[coords.length - 1].x.toFixed(1)},${midY.toFixed(1)} L${coords[0].x.toFixed(1)},${midY.toFixed(1)} Z`;

  // Compute approximate path length for smooth SVG stroke-dashoffset draw-in
  let pathLen = 0;
  for (let i = 1; i < coords.length; i += 1) {
    const dx = coords[i].x - coords[i - 1].x;
    const dy = coords[i].y - coords[i - 1].y;
    pathLen += Math.hypot(dx, dy);
  }
  const lenVal = Math.max(200, Math.ceil(pathLen));

  const last = coords[coords.length - 1];
  const peak = coords.reduce((best, c) => (Math.abs(c.diff) > Math.abs(best.diff) ? c : best), coords[0]);
  const leadTeam =
    last.diff >= 0
      ? frame.blue?.tag || config.blue_team?.tag || 'BLU'
      : frame.red?.tag || config.red_team?.tag || 'RED';
  const leadCol = last.diff >= 0 ? 'var(--blue-bright)' : 'var(--red-bright)';

  el('ggCallouts').innerHTML = `
    <span style="color:${leadCol};">CURRENT: ${escapeHtml(leadTeam)} ${escapeHtml(fmtGoldDelta(Math.abs(last.diff)))}</span>
    <span style="color:var(--text-secondary);">PEAK: ${escapeHtml(fmtGoldDelta(peak.diff))} @ ${fmtClock(peak.t)}</span>
  `;

  const markersHtml = coords
    .filter((c) => c.event)
    .map((c) => {
      const col = String(c.event).toLowerCase().includes('baron')
        ? '#a855f7'
        : String(c.event).toLowerCase().includes('drake') || String(c.event).toLowerCase().includes('dragon')
        ? '#e8c266'
        : '#f8fafc';
      return `
        <g>
          <line x1="${c.x.toFixed(1)}" y1="${padT}" x2="${c.x.toFixed(1)}" y2="${H - padB}" stroke="rgba(255,255,255,0.10)" stroke-dasharray="3 3"/>
          <circle cx="${c.x.toFixed(1)}" cy="${c.y.toFixed(1)}" r="4.5" fill="${col}" stroke="#0b0f19" stroke-width="1.5"/>
          <text x="${c.x.toFixed(1)}" y="${Math.max(12, c.y - 9).toFixed(1)}" text-anchor="middle" fill="${col}" font-size="10" font-weight="800" font-family="Inter, sans-serif">${escapeHtml(String(c.event).toUpperCase().slice(0, 10))}</text>
        </g>
      `;
    })
    .join('');

  let xTicks = '';
  for (let m = 0; m <= Math.floor(maxT / 60); m += 5) {
    const tx = xOf(m * 60);
    xTicks += `<text x="${tx.toFixed(1)}" y="${H - 6}" text-anchor="middle" fill="#647087" font-size="10" font-weight="700" font-family="Inter, sans-serif">${m}:00</text>`;
  }

  const drawCls = justEntered ? 'gg-line-draw' : '';

  svg.innerHTML = `
    <defs>
      <clipPath id="ggClipBlue">
        <rect x="${padL}" y="${padT}" width="${W - padL - padR}" height="${halfH}" />
      </clipPath>
      <clipPath id="ggClipRed">
        <rect x="${padL}" y="${midY}" width="${W - padL - padR}" height="${halfH}" />
      </clipPath>
      <linearGradient id="ggBlueGrad" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="#2B7FFF" stop-opacity="0.55"/>
        <stop offset="100%" stop-color="#2B7FFF" stop-opacity="0.06"/>
      </linearGradient>
      <linearGradient id="ggRedGrad" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="#EE3E54" stop-opacity="0.06"/>
        <stop offset="100%" stop-color="#EE3E54" stop-opacity="0.55"/>
      </linearGradient>
    </defs>

    <line x1="${padL}" y1="${padT}" x2="${W - padR}" y2="${padT}" stroke="rgba(255,255,255,0.08)" stroke-width="1"/>
    <line x1="${padL}" y1="${midY}" x2="${W - padR}" y2="${midY}" stroke="rgba(255,255,255,0.28)" stroke-width="1.2"/>
    <line x1="${padL}" y1="${H - padB}" x2="${W - padR}" y2="${H - padB}" stroke="rgba(255,255,255,0.08)" stroke-width="1"/>

    <text x="${padL - 8}" y="${padT + 4}" text-anchor="end" fill="#5CA0FF" font-size="11" font-weight="800" font-family="Inter, sans-serif">+${(scaleStep / 1000).toFixed(0)}K</text>
    <text x="${padL - 8}" y="${midY + 4}" text-anchor="end" fill="#9AA4B8" font-size="11" font-weight="700" font-family="Inter, sans-serif">0</text>
    <text x="${padL - 8}" y="${H - padB + 4}" text-anchor="end" fill="#FF6B7D" font-size="11" font-weight="800" font-family="Inter, sans-serif">-${(scaleStep / 1000).toFixed(0)}K</text>

    <path d="${areaD}" fill="url(#ggBlueGrad)" clip-path="url(#ggClipBlue)"/>
    <path d="${areaD}" fill="url(#ggRedGrad)" clip-path="url(#ggClipRed)"/>

    <path class="${drawCls}" style="--path-len:${lenVal};" d="${lineD}" fill="none" stroke="#5CA0FF" stroke-width="2.5" clip-path="url(#ggClipBlue)"/>
    <path class="${drawCls}" style="--path-len:${lenVal};" d="${lineD}" fill="none" stroke="#FF6B7D" stroke-width="2.5" clip-path="url(#ggClipRed)"/>

    ${markersHtml}
    ${xTicks}

    <circle cx="${last.x.toFixed(1)}" cy="${last.y.toFixed(1)}" r="5" fill="${last.diff >= 0 ? '#5CA0FF' : '#FF6B7D'}" stroke="#fff" stroke-width="2"/>
  `;
}

/* ==========================================================================
   5A. BOTTOM-LEFT SELECTED CHAMPION STATS PANEL (Persistent Zero-Churn DOM)
   Binds to frame.selected_champion_stats with graceful frame.players fallback.
   ========================================================================== */
function renderChampionFocusPanel(frame, config, camera) {
  const panel = el('champFocusPanel');
  if (!panel) return;

  const scs = frame.selected_champion_stats && typeof frame.selected_champion_stats === 'object'
    ? frame.selected_champion_stats
    : null;

  // Resolve player fallback if selected_champion_stats is not populated yet
  const players = Array.isArray(frame.players) ? frame.players : [];
  let p = scs;
  if (!p && players.length) {
    const camTarget = String(camera?.target_name || '').trim().toLowerCase();
    const featName = String(config.featured_player || '').trim().toLowerCase();
    p =
      (camTarget && players.find((x) => String(x.display_name || '').toLowerCase() === camTarget)) ||
      (featName && players.find((x) => String(x.display_name || '').toLowerCase().includes(featName))) ||
      players.find((x) => !x.is_dead) ||
      players[0];
  }

  if (!p || (!p.champion && !p.display_name)) {
    panel.classList.add('hidden');
    return;
  }
  panel.classList.remove('hidden');

  const side = String(p.team || 'blue').toLowerCase() === 'red' ? 'red' : 'blue';
  const isDead = Boolean(p.is_dead);
  panel.classList.toggle('blue', side === 'blue');
  panel.classList.toggle('red', side === 'red');
  panel.classList.toggle('dead', isDead);

  const teamTag =
    side === 'red'
      ? frame.red?.tag || config.red_team?.tag || 'RED'
      : frame.blue?.tag || config.blue_team?.tag || 'BLU';
  const tagEl = el('cfTeamTag');
  if (tagEl) {
    tagEl.textContent = teamTag;
    tagEl.className = `cf-team-tag ${side}`;
  }
  if (el('cfPlayerName')) el('cfPlayerName').textContent = p.display_name || '—';
  if (el('cfChampName')) el('cfChampName').textContent = String(p.champion || '—').toUpperCase();

  // Portrait (patch only on champion change)
  const portEl = el('cfPortrait');
  const champSig = `${p.champion || ''}|${p.champion_key || ''}`;
  if (portEl && portEl.dataset.sig !== champSig) {
    portEl.dataset.sig = champSig;
    portEl.innerHTML = safeImgHtml(champIconUrl(p.champion, p.champion_key), p.champion);
  }

  const lvl = Math.max(1, Number(p.level || 1));
  if (el('cfLevel')) el('cfLevel').textContent = String(lvl);
  const deadEl = el('cfDeadOverlay');
  if (deadEl) {
    const rem = Math.ceil(Number(p.respawn_s || 0));
    deadEl.textContent = isDead && rem > 0 ? String(rem) : isDead ? 'DEAD' : '';
    deadEl.classList.toggle('has-timer', isDead);
  }

  // Live HP & Resource Bars
  const hpPct = isDead ? 0 : Math.max(0, Math.min(100, Math.round((p.hp_pct ?? 1) * 100)));
  const hpMax = Math.max(1, Math.round(Number(p.hp_max ?? (580 + (lvl - 1) * 95))));
  const hpCur = isDead ? 0 : Math.max(0, Math.round(Number(p.hp_cur ?? (hpMax * hpPct) / 100)));
  const hpFill = el('cfHpFill');
  if (hpFill) {
    hpFill.style.width = `${hpPct}%`;
    hpFill.classList.toggle('low', hpPct > 18 && hpPct <= 35);
    hpFill.classList.toggle('crit', hpPct > 0 && hpPct <= 18);
  }
  if (el('cfHpText')) el('cfHpText').textContent = `${hpCur} / ${hpMax}`;

  const rType = String(p.resource_type || 'mana').toLowerCase();
  const noRes = rType === 'none' || Number(p.mana_max) === 0;
  const mpPct = isDead || noRes ? 0 : Math.max(0, Math.min(100, Math.round((p.mana_pct ?? 1) * 100)));
  const manaMax = noRes ? 0 : Math.max(1, Math.round(Number(p.mana_max ?? (rType === 'energy' ? 200 : 320 + (lvl - 1) * 45))));
  const manaCur = isDead || noRes ? 0 : Math.max(0, Math.round(Number(p.mana_cur ?? (manaMax * mpPct) / 100)));
  const manaFill = el('cfManaFill');
  if (manaFill) {
    manaFill.style.width = `${mpPct}%`;
    manaFill.className = `cf-bar-fill ${noRes ? 'none' : rType}`;
  }
  if (el('cfManaWrap')) el('cfManaWrap').classList.toggle('empty-res', noRes);
  if (el('cfManaText')) el('cfManaText').textContent = noRes ? 'NO RESOURCE' : `${manaCur} / ${manaMax}`;

  // 2x4 Worlds Combat Stat Grid
  const adVal = Math.round(Number(p.ad ?? (60 + (lvl - 1) * 3.5)));
  const apVal = Math.round(Number(p.ap ?? 0));
  const armVal = Math.round(Number(p.armor ?? (32 + (lvl - 1) * 4.2)));
  const mrVal = Math.round(Number(p.mr ?? (30 + (lvl - 1) * 1.3)));
  const asNum = Number(p.attack_speed ?? (0.65 + (lvl - 1) * 0.025));
  const ahVal = Math.round(Number(p.ability_haste ?? 0));
  const critVal = Math.round(Number(p.crit_pct ?? 0));
  const msVal = Math.round(Number(p.move_speed ?? 335));

  if (el('cfStatAd')) el('cfStatAd').textContent = String(adVal);
  if (el('cfStatAp')) el('cfStatAp').textContent = String(apVal);
  if (el('cfStatArm')) el('cfStatArm').textContent = String(armVal);
  if (el('cfStatMr')) el('cfStatMr').textContent = String(mrVal);
  if (el('cfStatAs')) el('cfStatAs').textContent = Number.isFinite(asNum) ? asNum.toFixed(2) : '0.65';
  if (el('cfStatAh')) el('cfStatAh').textContent = String(ahVal);
  if (el('cfStatCrit')) el('cfStatCrit').textContent = `${critVal}%`;
  if (el('cfStatMs')) el('cfStatMs').textContent = String(msVal);

  // Footer KDA, CS, Runes & Summoners
  if (el('cfKda')) el('cfKda').textContent = `${p.kills ?? 0}/${p.deaths ?? 0}/${p.assists ?? 0}`;
  if (el('cfCs')) el('cfCs').textContent = `${p.cs ?? 0} CS`;

  const ksEl = el('cfRuneKeystone');
  if (ksEl) {
    const ksUrl = runeIconUrl(p.keystone || p.primary_rune_tree, p.keystone_icon);
    if (ksEl.dataset.sig !== ksUrl) {
      ksEl.dataset.sig = ksUrl;
      ksEl.innerHTML = ksUrl ? `<img src="${escapeHtml(ksUrl)}" alt="${escapeHtml(p.keystone || 'Keystone')}" onerror="this.remove()">` : '';
    }
  }
  const secEl = el('cfRuneSecondary');
  if (secEl) {
    const secUrl = runeIconUrl(p.secondary_rune_tree, p.secondary_rune_icon);
    if (secEl.dataset.sig !== secUrl) {
      secEl.dataset.sig = secUrl;
      secEl.innerHTML = secUrl ? `<img src="${escapeHtml(secUrl)}" alt="${escapeHtml(p.secondary_rune_tree || 'Secondary')}" onerror="this.remove()">` : '';
    }
  }

  const summs = Array.isArray(p.summs) ? p.summs : [];
  for (let sIdx = 0; sIdx < 2; sIdx += 1) {
    const sEl = el(`cfSumm${sIdx}`);
    if (!sEl) continue;
    const s = summs[sIdx];
    if (!s) {
      if (sEl.dataset.sig !== '') {
        sEl.dataset.sig = '';
        sEl.innerHTML = '';
      }
      sEl.classList.remove('on-cd');
      continue;
    }
    const sSig = `${s.name || ''}|${s.icon_key || ''}`;
    if (sEl.dataset.sig !== sSig) {
      sEl.dataset.sig = sSig;
      sEl.innerHTML = safeImgHtml(spellIconUrl(s.name, s.icon_key), s.name);
    }
    sEl.classList.toggle('on-cd', !s.ready);
  }
}

/* ==========================================================================
   5B & 5C. WORLDS FEATURED PLAYER CAM PLACEHOLDER CARDS (30s Role Rotation)
   Rotates TOP vs TOP -> JGL vs JGL -> MID vs MID -> BOT vs BOT -> SUP vs SUP
   every 30 seconds with a clean 260ms fade/slide micro-animation.
   ========================================================================== */
let lastPlayerCamRoleIdx = -1;

function renderPlayerCamCards(frame, config) {
  const b = frame.blue || {};
  const r = frame.red || {};
  const cfgB = config.blue_team || {};
  const cfgR = config.red_team || {};
  const bTag = b.tag || cfgB.tag || 'BLU';
  const rTag = r.tag || cfgR.tag || 'RED';
  const bLogo = b.logo_url || cfgB.logo_url || '';
  const rLogo = r.logo_url || cfgR.logo_url || '';

  const blues = sortTeamPlayers(frame.players, 'blue');
  const reds = sortTeamPlayers(frame.players, 'red');
  const roleShortArr = ['TOP', 'JGL', 'MID', 'BOT', 'SUP'];

  const tGame = Number(frame.t_game_s || 0);
  const roleIdx = tGame > 0 ? Math.floor(Math.max(0, tGame) / 30) % 5 : Math.floor(Date.now() / 30000) % 5;
  const roleLabel = roleShortArr[roleIdx] || 'TOP';

  const blueRoster = Array.isArray(cfgB.roster) ? cfgB.roster : [];
  const redRoster = Array.isArray(cfgR.roster) ? cfgR.roster : [];
  const blueName = blues[roleIdx]?.display_name || blueRoster[roleIdx] || 'PLAYER';
  const redName = reds[roleIdx]?.display_name || redRoster[roleIdx] || 'PLAYER';

  if (lastPlayerCamRoleIdx !== -1 && roleIdx !== lastPlayerCamRoleIdx) {
    triggerClassPulse(el('bluePlayerCamCard'), 'swapping', 280);
    triggerClassPulse(el('redPlayerCamCard'), 'swapping', 280);
  }
  lastPlayerCamRoleIdx = roleIdx;

  if (el('pcamBlueTag')) el('pcamBlueTag').textContent = bTag;
  if (el('pcamBlueRole')) el('pcamBlueRole').textContent = roleLabel;
  if (el('pcamBlueName')) el('pcamBlueName').textContent = String(blueName).toUpperCase();

  if (el('pcamRedTag')) el('pcamRedTag').textContent = rTag;
  if (el('pcamRedRole')) el('pcamRedRole').textContent = roleLabel;
  if (el('pcamRedName')) el('pcamRedName').textContent = String(redName).toUpperCase();

  const bWm = el('pcamBlueWatermark');
  if (bWm && bWm.dataset.sig !== `${bTag}|${bLogo}`) {
    bWm.dataset.sig = `${bTag}|${bLogo}`;
    bWm.innerHTML = renderTeamLogoHtml({ tag: bTag, logo_url: bLogo }, 'blue');
  }
  const rWm = el('pcamRedWatermark');
  if (rWm && rWm.dataset.sig !== `${rTag}|${rLogo}`) {
    rWm.dataset.sig = `${rTag}|${rLogo}`;
    rWm.innerHTML = renderTeamLogoHtml({ tag: rTag, logo_url: rLogo }, 'red');
  }
}

/* ==========================================================================
   PRO BROADCAST UPGRADES: CUSTOM SIDEBARS, POPUPS, INHIBITORS, KILLFEED,
   MULTIKILL, OBJECTIVE SPAWN BANNER & MULTI-TAB LULL LEADERBOARDS
   ========================================================================== */
function ensureCustomSidebarsDom() {
  if (sidebarsInitialized) return;
  sidebarsInitialized = true;
  const buildSide = (side) => {
    let html = '';
    for (let i = 0; i < 5; i += 1) {
      const k = `${side}-${i}`;
      html += `
        <div class="csb-card" data-csb-card="${k}">
          <div class="csb-name-row">
            <span class="csb-player-name" data-csb-name="${k}"></span>
          </div>
          <div class="csb-main">
            <div class="csb-top">
              <div class="csb-port-wrap">
                <div class="csb-port" data-csb-port="${k}"></div>
                <span class="csb-lvl tabular" data-csb-lvl="${k}">1</span>
                <span class="csb-dead-num tabular" data-csb-dead="${k}"></span>
              </div>
              <span class="csb-rune" data-csb-rune="${k}"></span>
            </div>
            <div class="csb-mid-row">
              <div class="csb-summs">
                <div class="csb-summ" data-csb-summ="${k}-0"></div>
                <div class="csb-summ" data-csb-summ="${k}-1"></div>
              </div>
              <div class="csb-ult-kda">
                <span class="csb-ult-diamond" data-csb-ult="${k}" title="Ultimate Ready"></span>
                <span class="csb-kda tabular" data-csb-kda="${k}">0/0/0</span>
              </div>
            </div>
          </div>
          <div class="csb-bars">
            <div class="csb-hp-track"><div class="csb-hp-fill ${side}" data-csb-hp="${k}" style="width:100%;"></div></div>
            <div class="csb-mana-track"><div class="csb-mana-fill" data-csb-mana="${k}" style="width:100%;"></div></div>
          </div>
          <div class="csb-popup-slot" data-csb-popup="${k}"></div>
        </div>
      `;
    }
    return html;
  };
  if (el('sidebarBlue')) el('sidebarBlue').innerHTML = buildSide('blue');
  if (el('sidebarRed')) el('sidebarRed').innerHTML = buildSide('red');
}

function renderCustomSidebars(frame, config, portraitPopups = []) {
  const show = featureOn(config, 'custom_sidebars');
  const canvas = el('overlayCanvas');
  const sbB = el('sidebarBlue');
  const sbR = el('sidebarRed');
  if (canvas) canvas.classList.toggle('has-sidebars', show);
  if (sbB) sbB.classList.toggle('hidden', !show);
  if (sbR) sbR.classList.toggle('hidden', !show);
  if (!show) return;

  ensureCustomSidebarsDom();
  const blues = sortTeamPlayers(frame.players, 'blue');
  const reds = sortTeamPlayers(frame.players, 'red');
  const tGame = Number(frame.t_game_s || 0);
  const activePopups = (Array.isArray(portraitPopups) ? portraitPopups : []).filter(
    (pp) => pp && (!pp.expires_at_s || pp.expires_at_s >= tGame)
  );

  const patchSide = (list, side) => {
    for (let i = 0; i < 5; i += 1) {
      const p = list[i];
      const k = `${side}-${i}`;
      const card = document.querySelector(`[data-csb-card="${k}"]`);
      if (!card) continue;
      if (!p) {
        card.style.visibility = 'hidden';
        continue;
      }
      card.style.visibility = 'visible';
      const isDead = Boolean(p.is_dead);
      card.classList.toggle('dead', isDead);

      const nameEl = document.querySelector(`[data-csb-name="${k}"]`);
      if (nameEl) {
        const dispName = String(p.display_name || p.summoner_name || p.champion || '');
        if (nameEl.textContent !== dispName) nameEl.textContent = dispName;
      }

      const kdaEl = document.querySelector(`[data-csb-kda="${k}"]`);
      if (kdaEl) {
        const kdaTxt = `${p.kills || 0}/${p.deaths || 0}/${p.assists || 0}`;
        if (kdaEl.textContent !== kdaTxt) kdaEl.textContent = kdaTxt;
      }

      const portEl = document.querySelector(`[data-csb-port="${k}"]`);
      const cSig = `${p.champion || ''}|${p.champion_key || ''}`;
      if (portEl && portEl.dataset.sig !== cSig) {
        portEl.dataset.sig = cSig;
        portEl.innerHTML = safeImgHtml(champIconUrl(p.champion, p.champion_key), p.champion);
      }

      const lvlEl = document.querySelector(`[data-csb-lvl="${k}"]`);
      if (lvlEl) lvlEl.textContent = String(p.level || 1);

      const deadEl = document.querySelector(`[data-csb-dead="${k}"]`);
      if (deadEl) {
        const rem = Math.ceil(Number(p.respawn_s || 0));
        deadEl.textContent = isDead && rem > 0 ? String(rem) : '';
        deadEl.classList.toggle('has-timer', isDead && rem > 0);
      }

      const runeEl = document.querySelector(`[data-csb-rune="${k}"]`);
      if (runeEl) {
        const rUrl = runeIconUrl(p.keystone || p.primary_rune_tree, p.keystone_icon);
        if (runeEl.dataset.sig !== rUrl) {
          runeEl.dataset.sig = rUrl;
          runeEl.innerHTML = rUrl ? `<img src="${escapeHtml(rUrl)}" alt="${escapeHtml(p.keystone || '')}" onerror="this.remove()">` : '';
        }
      }

      const ultEl = document.querySelector(`[data-csb-ult="${k}"]`);
      if (ultEl) {
        const ultUp = Boolean(p.ult_ready) && Number(p.level || 1) >= 6 && !isDead;
        ultEl.classList.toggle('ready', ultUp);
      }

      const summs = Array.isArray(p.summs) ? p.summs : [];
      for (let sIdx = 0; sIdx < 2; sIdx += 1) {
        const sEl = document.querySelector(`[data-csb-summ="${k}-${sIdx}"]`);
        if (!sEl) continue;
        const s = summs[sIdx];
        if (!s) {
          if (sEl.dataset.sig !== '') {
            sEl.dataset.sig = '';
            sEl.innerHTML = '';
          }
          sEl.classList.remove('on-cd');
          continue;
        }
        const sSig = `${s.name || ''}|${s.icon_key || ''}`;
        if (sEl.dataset.sig !== sSig) {
          sEl.dataset.sig = sSig;
          sEl.innerHTML = safeImgHtml(spellIconUrl(s.name, s.icon_key), s.name);
        }
        sEl.classList.toggle('on-cd', !s.ready);
      }

      const hpPct = isDead ? 0 : Math.max(0, Math.min(100, Math.round((p.hp_pct ?? 1) * 100)));
      const hpEl = document.querySelector(`[data-csb-hp="${k}"]`);
      if (hpEl) {
        hpEl.style.width = `${hpPct}%`;
        hpEl.classList.toggle('low', hpPct > 18 && hpPct <= 35);
        hpEl.classList.toggle('crit', hpPct > 0 && hpPct <= 18);
      }

      const rType = String(p.resource_type || 'mana').toLowerCase();
      const noRes = rType === 'none' || Number(p.mana_max) === 0;
      const mpPct = isDead || noRes ? 0 : Math.max(0, Math.min(100, Math.round((p.mana_pct ?? 1) * 100)));
      const mpEl = document.querySelector(`[data-csb-mana="${k}"]`);
      if (mpEl) {
        mpEl.style.width = `${mpPct}%`;
        mpEl.className = `csb-mana-fill ${rType}`;
      }

      // Portrait Popup matching this player slot
      const popSlot = document.querySelector(`[data-csb-popup="${k}"]`);
      if (popSlot) {
        const match = activePopups.find(
          (pp) =>
            String(pp.team || '').toLowerCase() === side &&
            (Number(pp.slot) === Number(p.slot) || Number(pp.slot) === i || Number(pp.slot) === (side === 'red' ? i + 5 : i))
        );
        const popSig = match ? `${match.popup_id}|${match.title}|${match.icon_url || match.item_id || match.level || ''}` : '';
        if (popSlot.dataset.sig !== popSig) {
          popSlot.dataset.sig = popSig;
          if (!match) {
            popSlot.innerHTML = '';
          } else {
            const isLvl = match.kind === 'level';
            const icoUrl = match.icon_url || (match.item_id ? itemIconUrl(match.item_id) : '');
            const icoHtml = isLvl
              ? `<span>L${escapeHtml(match.level || '')}</span>`
              : icoUrl
              ? safeImgHtml(icoUrl, match.title, '★')
              : '<span>★</span>';
            popSlot.innerHTML = `
              <div class="csb-popup-pill ${isLvl ? 'level' : 'item'}">
                <div class="csb-popup-ico">${icoHtml}</div>
                <div class="csb-popup-copy">
                  <div class="csb-popup-title">${escapeHtml(sanitizeBroadcastText(match.title || ''))}</div>
                  ${match.subtitle ? `<div class="csb-popup-sub">${escapeHtml(sanitizeBroadcastText(match.subtitle))}</div>` : ''}
                </div>
              </div>
            `;
          }
        }
      }
    }
  };

  patchSide(blues, 'blue');
  patchSide(reds, 'red');
}

function renderInhibitors(inhibitors, config, frame) {
  const bar = el('inhibitorBar');
  if (!bar) return false;
  const list = featureOn(config, 'inhibitor_timers') && Array.isArray(inhibitors)
    ? inhibitors.filter((x) => x && Number(x.remaining_s || 0) > 0)
    : [];
  if (!list.length) {
    bar.classList.remove('visible');
    if (bar.dataset.sig !== '') {
      bar.dataset.sig = '';
      bar.innerHTML = '';
    }
    return false;
  }
  bar.classList.add('visible');
  const bTag = frame.blue?.tag || config.blue_team?.tag || 'BLU';
  const rTag = frame.red?.tag || config.red_team?.tag || 'RED';
  const sig = JSON.stringify(list.map((x) => [x.team, x.lane, Math.ceil(Number(x.remaining_s || 0)), Boolean(x.respawning_soon)]));
  if (bar.dataset.sig === sig) return true;
  bar.dataset.sig = sig;
  const chips = list
    .map((x) => {
      const side = x.team === 'red' ? 'red' : 'blue';
      const soon = Boolean(x.respawning_soon) || Number(x.remaining_s || 0) <= 15;
      return `
        <span class="inhib-chip ${side} ${soon ? 'soon' : ''} tabular">
          <span>${escapeHtml(side === 'blue' ? bTag : rTag)} ${escapeHtml(String(x.lane || '').toUpperCase())}</span>
          <span>${fmtClock(x.remaining_s)}</span>
        </span>
      `;
    })
    .join('');
  bar.innerHTML = `<span class="inhib-group-lbl">INHIBITORS</span>${chips}`;
  return true;
}

function renderObjSpawnBanner(banner, config, inhibVisible) {
  const node = el('objSpawnBanner');
  if (!node) return false;
  const enabled = featureOn(config, 'objective_spawn_banners');
  const active = Boolean(enabled && banner && banner.label);
  node.classList.toggle('visible', active);
  node.classList.toggle('below-inhib', Boolean(inhibVisible));
  if (!active) return false;
  const lbl = sanitizeBroadcastText(banner.label || '', { allowWpa: false });
  if (node.dataset.sig === lbl) return true;
  node.dataset.sig = lbl;
  node.innerHTML = `<span class="osb-dot"></span><span class="osb-label tabular">${escapeHtml(lbl)}</span>`;
  return true;
}

function renderMultikillBanner(banner, inhibVisible = false, spawnVisible = false) {
  const node = el('multikillBanner');
  if (!node) return;
  const active = Boolean(banner && banner.title);
  node.classList.toggle('visible', active);
  node.classList.toggle('below-both', Boolean(inhibVisible && spawnVisible));
  node.classList.toggle('below-spawn', Boolean(!inhibVisible && spawnVisible));
  node.classList.toggle('below-inhib', Boolean(inhibVisible && !spawnVisible));
  if (!active) return;
  const side = banner.team === 'red' ? 'red' : 'blue';
  const streak = Number(banner.kill_streak || 2);
  node.classList.toggle('blue', side === 'blue');
  node.classList.toggle('red', side === 'red');
  node.classList.toggle('penta', streak >= 5);
  const sig = `${banner.title}|${banner.killer_name}|${banner.killer_champ}|${side}|${streak}`;
  if (node.dataset.sig === sig) return;
  node.dataset.sig = sig;
  const champDisp = champDisplayName(banner.killer_champ || '');
  node.innerHTML = `
    <div class="mk-port">${safeImgHtml(champIconUrl(banner.killer_champ, banner.killer_champ_key), champDisp)}</div>
    <div>
      <div class="mk-title">${escapeHtml(String(banner.title).toUpperCase())}</div>
      <div class="mk-sub">${escapeHtml(banner.killer_name || 'Player')}${champDisp ? ` · ${escapeHtml(champDisp)}` : ''}</div>
    </div>
  `;
}

function renderKillfeed(killfeed, config, topRightVisible) {
  const rail = el('killfeedRail');
  if (!rail) return;
  rail.classList.toggle('below-card', Boolean(topRightVisible));
  const enabled = featureOn(config, 'killfeed');
  const entries = enabled && Array.isArray(killfeed) ? killfeed.slice(-4) : [];
  const sig = JSON.stringify(entries.map((e) => [e.event_id, e.killer_name, e.victim_name, e.kill_streak]));
  if (rail.dataset.sig === sig) return;
  rail.dataset.sig = sig;
  if (!entries.length) {
    rail.innerHTML = '';
    return;
  }
  const streakLabels = { 2: '2×', 3: '3×', 4: '4×', 5: 'PENTA' };
  rail.innerHTML = entries
    .map((e) => {
      const kSide = e.killer_team === 'red' ? 'red' : e.killer_team === 'blue' ? 'blue' : '';
      const vSide = kSide === 'blue' ? 'red' : kSide === 'red' ? 'blue' : '';
      const assists = Array.isArray(e.assister_champs) && e.assister_champs.length
        ? `<div class="kf-assists">${e.assister_champs.slice(0, 4).map((c) => `<span class="kf-assist-port">${safeImgHtml(champIconUrl(c), c)}</span>`).join('')}</div>`
        : '';
      const streak = Number(e.kill_streak || 1) >= 2
        ? `<span class="kf-streak">${streakLabels[Number(e.kill_streak)] || `${e.kill_streak}×`}</span>`
        : '';
      return `
        <div class="kf-row ${kSide}">
          ${assists}
          <div class="kf-port">${safeImgHtml(champIconUrl(e.killer_champ), e.killer_champ)}</div>
          <span class="kf-name ${kSide}">${escapeHtml(e.killer_name || '')}</span>
          ${streak}
          <span class="kf-sword">⚔</span>
          <span class="kf-name ${vSide}">${escapeHtml(e.victim_name || '')}</span>
          <div class="kf-port">${safeImgHtml(champIconUrl(e.victim_champ), e.victim_champ)}</div>
        </div>
      `;
    })
    .join('');
}

function renderLeaderboard(dockKind, dockData, frame, config) {
  const data = dockData || {};
  const players = Array.isArray(frame.players) ? frame.players : [];
  const durMin = Math.max(1, Number(frame.t_game_s || 60) / 60);

  if (dockKind === 'leaderboard_role_gold') {
    const blues = sortTeamPlayers(players, 'blue');
    const reds = sortTeamPlayers(players, 'red');
    const rows = Array.isArray(data.rows) && data.rows.length
      ? data.rows
      : ROLE_ORDER.map((r, i) => {
          const b = blues[i] || {};
          const rd = reds[i] || {};
          const bg = Number(b.gold_est ?? b.gold ?? 0);
          const rg = Number(rd.gold_est ?? rd.gold ?? 0);
          return {
            role: r,
            blue_name: b.display_name || '—',
            blue_champ: b.champion || '',
            blue_champ_key: b.champion_key || '',
            blue_gold: bg,
            red_name: rd.display_name || '—',
            red_champ: rd.champion || '',
            red_champ_key: rd.champion_key || '',
            red_gold: rg,
            diff: bg - rg,
          };
        });
    const sig = JSON.stringify(['role_gold', rows.map((r) => [r.role, Math.round(r.diff || 0), r.blue_champ, r.red_champ])]);
    if (sig === lastLeaderboardSig) return;
    lastLeaderboardSig = sig;
    el('lbEyebrow').textContent = 'ROLE-BY-ROLE ECONOMY';
    el('lbTitle').textContent = sanitizeBroadcastText(data.title || 'GOLD DIFFERENCE BY ROLE');
    el('lbMetricBadge').textContent = data.metric || 'GOLD DIFF BY ROLE';
    const maxDiff = Math.max(1000, ...rows.map((r) => Math.abs(Number(r.diff || 0))));
    el('lbBody').innerHTML = rows
      .slice(0, 5)
      .map((r) => {
        const diff = Number(r.diff || 0);
        const pct = Math.min(100, (Math.abs(diff) / maxDiff) * 100);
        const bW = diff > 0 ? pct : 0;
        const rW = diff < 0 ? pct : 0;
        const diffCol = diff > 250 ? 'var(--blue-bright)' : diff < -250 ? 'var(--red-bright)' : 'var(--text-secondary)';
        return `
          <div class="lb-role-row">
            <div class="lb-role-side blue">
              <div class="lb-port">${safeImgHtml(champIconUrl(r.blue_champ, r.blue_champ_key), r.blue_champ)}</div>
              <span class="lb-pname">${escapeHtml(r.blue_name)}</span>
              <span class="tabular" style="margin-left:auto;font-size:12px;font-weight:700;color:var(--text-secondary);">${fmtGold(r.blue_gold)}</span>
            </div>
            <div class="lb-role-bar-half blue"><div class="lb-role-fill blue" style="width:${bW.toFixed(1)}%;"></div></div>
            <div class="lb-role-badge tabular" style="color:${diffCol};">${escapeHtml(roleShort(r.role))}<br><span style="font-size:10px;">${escapeHtml(fmtGoldDelta(diff))}</span></div>
            <div class="lb-role-bar-half red"><div class="lb-role-fill red" style="width:${rW.toFixed(1)}%;"></div></div>
            <div class="lb-role-side red">
              <div class="lb-port">${safeImgHtml(champIconUrl(r.red_champ, r.red_champ_key), r.red_champ)}</div>
              <span class="lb-pname">${escapeHtml(r.red_name)}</span>
              <span class="tabular" style="margin-right:auto;font-size:12px;font-weight:700;color:var(--text-secondary);">${fmtGold(r.red_gold)}</span>
            </div>
          </div>
        `;
      })
      .join('');
    return;
  }

  const isVision = dockKind === 'leaderboard_vision';
  const rows = Array.isArray(data.rows) && data.rows.length
    ? data.rows.slice(0, 5)
    : [...players]
        .map((p) => {
          const val = isVision ? Number(p.ward_score || 0) : Number(((p.cs || 0) / durMin).toFixed(1));
          return {
            team: p.team,
            display_name: p.display_name || 'Player',
            champion: p.champion || '',
            champion_key: p.champion_key || '',
            value: val,
            display: isVision ? `${Math.round(val)} VS` : `${p.cs || 0} (${val.toFixed(1)}/m)`,
          };
        })
        .sort((a, b) => Number(b.value || 0) - Number(a.value || 0))
        .slice(0, 5);

  const sig = JSON.stringify([dockKind, rows.map((r) => [r.display_name, r.value, r.display])]);
  if (sig === lastLeaderboardSig) return;
  lastLeaderboardSig = sig;
  el('lbEyebrow').textContent = isVision ? 'MAP CONTROL LEADERS' : 'FARM EFFICIENCY LEADERS';
  el('lbTitle').textContent = sanitizeBroadcastText(data.title || (isVision ? 'TOP 5 VISION SCORE' : 'TOP 5 CS PER MINUTE'));
  el('lbMetricBadge').textContent = data.metric || (isVision ? 'WARD SCORE' : 'CS / MIN');
  const maxVal = Math.max(1, ...rows.map((r) => Number(r.value || 0)));
  el('lbBody').innerHTML = rows
    .map((r, i) => {
      const side = r.team === 'red' ? 'red' : 'blue';
      const pct = Math.max(6, Math.min(100, (Number(r.value || 0) / maxVal) * 100));
      return `
        <div class="lb-rank-row ${side}">
          <span class="lb-rank-num tabular">#${i + 1}</span>
          <div class="lb-port">${safeImgHtml(champIconUrl(r.champion, r.champion_key), r.champion)}</div>
          <div style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">
            <span class="lb-pname">${escapeHtml(r.display_name)}</span>
            <span class="lb-pchamp">${escapeHtml(champDisplayName(r.champion))}</span>
          </div>
          <div class="lb-bar-track"><div class="lb-bar-fill ${side}" style="width:${pct.toFixed(1)}%;"></div></div>
          <span class="lb-val tabular">${escapeHtml(r.display || String(r.value || 0))}</span>
        </div>
      `;
    })
    .join('');
}

/* ==========================================================================
   MASTER RENDER TICK
   ========================================================================== */
function setBottomDockView(kind) {
  const mapping = {
    scoreboard: 'viewScoreboard',
    teamfight: 'viewTeamfight',
    post_fight: 'viewPostFight',
    gold_graph: 'viewGoldGraph',
    leaderboard_vision: 'viewLeaderboard',
    leaderboard_cs: 'viewLeaderboard',
    leaderboard_role_gold: 'viewLeaderboard',
  };
  const resolved = mapping[kind] ? kind : 'scoreboard';
  const changed = resolved !== currentDockKind;
  currentDockKind = resolved;
  const targetId = mapping[resolved];
  for (const id of new Set(Object.values(mapping))) {
    const node = el(id);
    if (node) node.classList.toggle('active', id === targetId);
  }
  if (changed && resolved === 'teamfight') {
    triggerClassPulse(el('tfWrap'), 'engage-flash', 660);
  }
  return changed;
}

function render(state) {
  const config = state.config || {
    league_name: 'SHARK GAMING-LIGAEN',
    league_logo_url: '/assets/teams/shark_crest.png',
    patch: '26.22',
    series_format: 'BO3',
    game_number: 1,
    featured_player: '',
    blue_team: { tag: 'BLU', name: 'Blue', series_score: 0 },
    red_team: { tag: 'RED', name: 'Red', series_score: 0 },
  };
  const frame = state.frame || { blue: { tag: 'BLU' }, red: { tag: 'RED' }, players: [], objectives: {} };
  const slots = state.slots || {};
  let dockKind = slots.bottom_dock?.kind || 'scoreboard';

  // Panic Hide HUD (Instant clean-feed)
  const canvas = el('overlayCanvas');
  if (canvas) canvas.classList.toggle('panic-hidden', Boolean(state.panic_hide_hud));

  // Post-fight empty-data guard: never flash an empty damage card
  const fightData = state.last_fight || slots.bottom_dock?.data;
  if (dockKind === 'post_fight' && (!fightData || !Array.isArray(fightData.players) || fightData.players.length === 0)) {
    dockKind = 'scoreboard';
  }

  renderTopScorebar(frame, config);
  renderTopLeftRail(frame, config, slots.power_play);
  renderMicroToast(slots.micro_toast);
  renderTopRightCard(slots.top_right_card, frame, config);
  renderChampionFocusPanel(frame, config, state.camera);
  renderPlayerCamCards(frame, config);

  // Pro Broadcast Upgrades
  renderCustomSidebars(frame, config, state.portrait_popups || frame.portrait_popups);
  const inhibVisible = renderInhibitors(state.inhibitors || frame.inhibitors, config, frame);
  const spawnVisible = renderObjSpawnBanner(state.objective_spawn_banner, config, inhibVisible);
  renderMultikillBanner(state.multikill_banner, inhibVisible, spawnVisible);
  renderKillfeed(state.killfeed || frame.killfeed, config, Boolean(slots.top_right_card && slots.top_right_card.kind));
  updateLowerThird(el('lowerThird'), state.lower_third);
  updateSponsorBug(el('sponsorBug'), config.sponsors, featureOn(config, 'sponsor_carousel'));

  const dockChanged = setBottomDockView(dockKind);
  if (dockKind === 'scoreboard') {
    renderStandardScoreboard(frame, config);
  } else if (dockKind === 'teamfight') {
    renderTeamfightStrip(frame, state.director_metrics, config);
  } else if (dockKind === 'post_fight') {
    renderPostFight(fightData, frame, dockChanged, config);
  } else if (dockKind === 'gold_graph') {
    renderGoldGraph(state.gold_history, frame, dockChanged, config);
  } else if (dockKind.startsWith('leaderboard_')) {
    renderLeaderboard(dockKind, slots.bottom_dock?.data, frame, config);
  }

  // Trigger 3-Blade Worlds Stinger Wipe on increment
  if (typeof slots.stinger_seq === 'number' && slots.stinger_seq !== lastStingerSeq) {
    if (lastStingerSeq !== -1 && featureOn(config, 'stinger_transitions')) {
      triggerStinger(
        el('stingerLayer'),
        config.league_name,
        slots.stinger_label || 'INSTANT REPLAY',
        config.league_logo_url || '/assets/teams/shark_crest.png'
      );
    }
    lastStingerSeq = slots.stinger_seq;
  }
}

ensureRunesMapLoaded();
const client = new BroadcastClient({ onState: render });
client.start();
