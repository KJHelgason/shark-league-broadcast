/* ==========================================================================
   Worlds Caster Break / Intermission Overlay Controller (/break)
   - Zero webcams — full-bleed obsidian-gold studio screen for OBS Scene_Break
   - Live WebSocket synced to BroadcastState (series score, break countdown,
     next game number, and Hard-Fearless burned champion pool).
   ========================================================================== */

import {
  BroadcastClient,
  champIconUrl,
  escapeHtml,
  featureOn,
  renderLeagueCrestHtml,
  renderTeamLogoHtml,
  safeImgHtml,
  sanitizeBroadcastText,
  seriesWinNeed,
  triggerStinger,
  updateLowerThird,
  updateSponsorBug,
} from '/ui/shared.js';

const el = (id) => document.getElementById(id);
const MAX_VISIBLE_BURNED = 14;
let lastStingerSeq = -1;

function setText(node, text) {
  if (!node) return;
  const val = String(text ?? '');
  if (node.textContent !== val) node.textContent = val;
}

function setHtmlCached(node, sig, buildHtml) {
  if (!node) return;
  if (node.dataset.sig === sig) return;
  node.dataset.sig = sig;
  node.innerHTML = buildHtml();
}

function fmtCountdown(sec) {
  const s = Math.max(0, Math.ceil(Number(sec) || 0));
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return `${String(m).padStart(2, '0')}:${String(rem).padStart(2, '0')}`;
}

function renderPips(container, wins, need, side) {
  const sig = `${wins}|${need}|${side}`;
  setHtmlCached(container, sig, () => {
    let html = '';
    for (let i = 0; i < need; i += 1) {
      html += `<span class="brk-pip ${i < wins ? `won ${side}` : ''}"></span>`;
    }
    return html;
  });
}

function render(state) {
  const cfg = state.config || {};
  const blue = cfg.blue_team || { tag: 'BLU', name: 'Blue Team', series_score: 0 };
  const red = cfg.red_team || { tag: 'RED', name: 'Red Team', series_score: 0 };
  const draft = state.draft || {};
  const showFlow = state.show_flow || {};
  const slots = state.slots || {};

  const leagueName = sanitizeBroadcastText(cfg.league_name || 'SHARK GAMING-LIGAEN', { allowWpa: false }).toUpperCase();
  const fmt = cfg.series_format || 'BO3';
  const patch = cfg.patch || '26.22';
  const matchLabel = sanitizeBroadcastText(cfg.match_label || `2. DIVISION · ${fmt}`, { allowWpa: false }).toUpperCase();

  // Header Brand
  setHtmlCached(
    el('brkLeagueCrest'),
    `${cfg.league_logo_url || ''}|${leagueName}`,
    () => renderLeagueCrestHtml(cfg, 'crest')
  );
  setText(el('brkLeagueName'), leagueName);
  setText(el('brkLeagueSub'), `${matchLabel} · PATCH ${patch}`);

  // Teams & Series Score
  const need = seriesWinNeed(fmt);
  const bScore = Number(blue.series_score ?? 0);
  const rScore = Number(red.series_score ?? 0);

  setHtmlCached(el('brkBlueLogo'), `${blue.tag}|${blue.logo_url || ''}`, () => renderTeamLogoHtml(blue, 'blue'));
  setHtmlCached(el('brkRedLogo'), `${red.tag}|${red.logo_url || ''}`, () => renderTeamLogoHtml(red, 'red'));
  setText(el('brkBlueName'), String(blue.name || 'BLUE').toUpperCase());
  setText(el('brkRedName'), String(red.name || 'RED').toUpperCase());
  renderPips(el('brkBluePips'), bScore, need, 'blue');
  renderPips(el('brkRedPips'), rScore, need, 'red');

  setText(el('brkSeriesFormat'), fmt === 'BO5' ? 'BEST OF 5' : fmt === 'BO1' ? 'BEST OF 1' : 'BEST OF 3');
  setText(el('brkBlueScore'), String(bScore));
  setText(el('brkRedScore'), String(rScore));
  setText(el('brkMatchLabel'), matchLabel);

  // Break Countdown Clock & Progress Bar
  const totalBreakS = Math.max(10, Number(cfg.postgame_timing?.break_duration_s ?? 300));
  const isBreakPhase = showFlow.phase === 'break';
  const remS = isBreakPhase
    ? Math.max(0, Number(showFlow.phase_remaining_s ?? 0))
    : totalBreakS;
  const isPaused = isBreakPhase && Boolean(showFlow.timer_paused);
  const isSoon = isBreakPhase && remS <= 0;

  const clockEl = el('brkCdClock');
  const eyeEl = el('brkCdEyebrow');
  const badgeEl = el('brkCdStateBadge');
  const fillEl = el('brkCdFill');

  if (isSoon) {
    setText(eyeEl, 'BROADCAST RESUMING');
    setText(clockEl, 'STARTING SOON');
    if (clockEl) clockEl.classList.add('soon');
    setText(badgeEl, 'STANDBY');
    if (badgeEl) badgeEl.classList.remove('paused');
    if (fillEl) fillEl.style.width = '0%';
  } else {
    setText(eyeEl, isPaused ? 'COUNTDOWN PAUSED' : 'NEXT GAME IN');
    setText(clockEl, fmtCountdown(remS));
    if (clockEl) clockEl.classList.remove('soon');
    setText(badgeEl, isPaused ? 'PAUSED' : 'INTERMISSION');
    if (badgeEl) badgeEl.classList.toggle('paused', isPaused);
    const pct = Math.max(0, Math.min(100, (remS / totalBreakS) * 100));
    if (fillEl) fillEl.style.width = `${pct.toFixed(1)}%`;
  }

  // Up Next & Hard-Fearless Burned Pool
  const nextGameNum = Number(showFlow.next_game_number || cfg.game_number || 1);
  setText(el('brkUpNextTitle'), `GAME ${nextGameNum} · CHAMPION SELECT`);
  setText(
    el('brkUpNextMeta'),
    `${cfg.hard_fearless ? 'HARD-FEARLESS DRAFT' : 'STANDARD DRAFT'} · PATCH ${patch}`
  );

  const showFearless = featureOn(cfg, 'fearless_draft');
  const fearlessSec = el('brkFearlessSection');
  if (fearlessSec) fearlessSec.style.display = showFearless ? 'flex' : 'none';

  const burned = draft.fearless_burned?.length
    ? draft.fearless_burned
    : Array.isArray(cfg.fearless_burned)
    ? cfg.fearless_burned
    : [];
  setText(el('brkBurnedCount'), `${burned.length} BURNED`);

  const sig = JSON.stringify(burned);
  setHtmlCached(el('brkBurnedRow'), sig, () => {
    if (!burned.length) {
      return '<div class="brk-burned-empty">CLEAN CHAMPION POOL · GAME 1</div>';
    }
    const visible = burned.slice(0, MAX_VISIBLE_BURNED);
    const overflow = burned.length - visible.length;
    const tiles = visible
      .map((c) => `<div class="brk-burned-tile" title="${escapeHtml(c)}">${safeImgHtml(champIconUrl(c), c)}</div>`)
      .join('');
    const moreBadge = overflow > 0 ? `<div class="brk-burned-more tabular">+${overflow}</div>` : '';
    return tiles + moreBadge;
  });

  // Dynamic Caster Lower-Third & Sponsor Carousel
  updateLowerThird(el('lowerThird'), state.lower_third);
  updateSponsorBug(el('sponsorBug'), cfg.sponsors, featureOn(cfg, 'sponsor_carousel'));

  // Stinger trigger
  if (typeof slots.stinger_seq === 'number' && slots.stinger_seq !== lastStingerSeq) {
    if (lastStingerSeq !== -1 && featureOn(cfg, 'stinger_transitions')) {
      triggerStinger(el('stingerLayer'), cfg.league_name, slots.stinger_label || 'LIVE BROADCAST');
    }
    lastStingerSeq = slots.stinger_seq;
  }
}

const client = new BroadcastClient({ onState: render });
client.start();
