/* ==========================================================================
   Worlds Match Loading Screen Controller (/loading)
   - Pure 5v5 Champions (Blue Top Row / Red Bottom Row) + Centered Countdown
   - Zero cameras, zero storylines, zero "Spectator Delay" text
   - Zero Demon / XElo / Coachless / WPA text on viewer screen
   ========================================================================== */

import {
  BroadcastClient,
  champDisplayName,
  ensureRunesMapLoaded,
  escapeHtml,
  featureOn,
  renderLeagueCrestHtml,
  renderTeamLogoHtml,
  runeIconUrl,
  safeSplashImgHtml,
  sanitizeBroadcastText,
  seriesWinNeed,
  svgRoleIcon,
  triggerStinger,
} from '/ui/shared.js';

const el = (id) => document.getElementById(id);
const ROLES = ['TOP', 'JUNGLE', 'MIDDLE', 'BOTTOM', 'UTILITY'];
const ROLE_SHORT = {
  TOP: 'TOP',
  JUNGLE: 'JGL',
  MIDDLE: 'MID',
  BOTTOM: 'BOT',
  UTILITY: 'SUP',
};
const FALLBACK_CHAMPS = {
  blue: ['KSante', 'Vi', 'Orianna', 'Jinx', 'Nautilus'],
  red: ['Rumble', 'Sejuani', 'Azir', 'Kaisa', 'Rell'],
};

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
      html += `<span class="ld-pip ${i < wins ? `won ${side}` : ''}"></span>`;
    }
    return html;
  });
}

function resolveSidePlayers(state, side) {
  const loading = state.loading || {};
  const cfg = state.config || {};
  const draft = state.draft || {};
  const frame = state.frame || {};
  const teamCfg = side === 'blue' ? (cfg.blue_team || {}) : (cfg.red_team || {});
  const roster = Array.isArray(teamCfg.roster) ? teamCfg.roster : [];

  const rawLoading = side === 'blue' ? loading.blue_players : loading.red_players;
  const rawDraft = side === 'blue' ? draft.picks_blue : draft.picks_red;
  const rawFrame = Array.isArray(frame.players)
    ? frame.players.filter((p) => String(p.team || '').toLowerCase() === side)
    : [];

  return ROLES.map((role, idx) => {
    const ld = Array.isArray(rawLoading)
      ? rawLoading.find((p) => String(p?.role || '').toUpperCase() === role) || rawLoading[idx]
      : null;
    const dp = Array.isArray(rawDraft)
      ? rawDraft.find((p) => String(p?.role || '').toUpperCase() === role) || rawDraft[idx]
      : null;
    const fp = rawFrame.find((p) => String(p?.role || '').toUpperCase() === role) || rawFrame[idx] || null;

    const rawChamp = ld?.champion || dp?.champion || fp?.champion || FALLBACK_CHAMPS[side][idx];
    const champ = champDisplayName(rawChamp);
    const champKey = ld?.champion_key || dp?.champion_key || fp?.champion_key || '';
    const playerName = ld?.player_name || dp?.player_name || fp?.display_name || fp?.summoner_name || roster[idx] || `Player ${idx + 1}`;
    const gamesPlayed = Number(ld?.games_played ?? 0);
    const winRatePct = ld?.win_rate_pct != null ? Math.round(Number(ld.win_rate_pct)) : null;
    const avgKda = ld?.avg_kda || '—';
    const keyLabel = sanitizeBroadcastText(ld?.key_stat_label || (role === 'UTILITY' ? 'KP%' : 'CS/M'), { allowWpa: false }) || 'STAT';
    const keyVal = sanitizeBroadcastText(ld?.key_stat_value || '—', { allowWpa: false }) || '—';
    const note = sanitizeBroadcastText(ld?.signature_note || '', { allowWpa: false });
    const keystoneIcon = runeIconUrl(
      ld?.keystone || fp?.keystone || fp?.primary_rune_tree,
      ld?.keystone_icon || fp?.keystone_icon
    );
    const secondaryIcon = runeIconUrl(
      ld?.secondary_rune_tree || fp?.secondary_rune_tree,
      ld?.secondary_rune_icon || fp?.secondary_rune_icon
    );

    return {
      role,
      side,
      playerName,
      champ,
      champKey,
      gamesPlayed,
      winRatePct,
      avgKda,
      keyLabel,
      keyVal,
      note,
      keystoneIcon,
      secondaryIcon,
    };
  });
}

function buildPlayerCardHtml(p, idx) {
  const wrHtml = p.gamesPlayed > 0 && p.winRatePct != null
    ? `<span class="ld-wr-pill tabular">${p.winRatePct}% WR · ${p.gamesPlayed}G</span>`
    : `<span class="ld-wr-pill tabular">${escapeHtml(p.champ)}</span>`;

  const wrVal = p.winRatePct != null ? `${p.winRatePct}%` : '—';
  const noteHtml = p.note ? `<div class="ld-sig-note">${escapeHtml(p.note)}</div>` : '';
  const runesHtml = p.keystoneIcon || p.secondaryIcon
    ? `<span class="ld-runes">
        ${p.keystoneIcon ? `<img class="ld-rune-ico" src="${escapeHtml(p.keystoneIcon)}" alt="Keystone" onerror="this.remove()">` : ''}
        ${p.secondaryIcon ? `<img class="ld-rune-ico secondary" src="${escapeHtml(p.secondaryIcon)}" alt="Secondary Rune" onerror="this.remove()">` : ''}
      </span>`
    : '';

  return `
    <article class="ld-player-card ${p.side}" style="--col-i:${idx};">
      ${safeSplashImgHtml(p.champ, p.champKey, 'ld-splash')}
      <div class="ld-scrim"></div>
      <div class="ld-card-top-badge">
        <span class="ld-role-chip">${svgRoleIcon(p.role)} ${ROLE_SHORT[p.role] || p.role}</span>
        <div class="ld-top-right">
          ${runesHtml}
          ${wrHtml}
        </div>
      </div>
      <div class="ld-player-content">
        <div class="ld-identity">
          <span class="ld-player-name">${escapeHtml(p.playerName)}</span>
          <span class="ld-champ-name">${escapeHtml(p.champ)}</span>
        </div>
        <div class="ld-stats-strip">
          <div class="ld-stat-cell">
            <span class="ld-stat-k">WIN RATE</span>
            <span class="ld-stat-v tabular">${escapeHtml(wrVal)}</span>
          </div>
          <div class="ld-stat-cell">
            <span class="ld-stat-k">AVG KDA</span>
            <span class="ld-stat-v tabular">${escapeHtml(p.avgKda)}</span>
          </div>
          <div class="ld-stat-cell">
            <span class="ld-stat-k">${escapeHtml(p.keyLabel)}</span>
            <span class="ld-stat-v tabular">${escapeHtml(p.keyVal)}</span>
          </div>
        </div>
        ${noteHtml}
      </div>
    </article>
  `;
}

function render(state) {
  const cfg = state.config || {};
  const blue = cfg.blue_team || { tag: 'BLU', name: 'Blue Team', series_score: 0, roster: [] };
  const red = cfg.red_team || { tag: 'RED', name: 'Red Team', series_score: 0, roster: [] };
  const loading = state.loading || {};
  const showFlow = state.show_flow || {};
  const slots = state.slots || {};

  // Header Logos, League Wordmark & Series Pips
  const need = seriesWinNeed(cfg.series_format);
  setHtmlCached(el('ldBlueLogo'), `${blue.tag}|${blue.logo_url || ''}`, () => renderTeamLogoHtml(blue, 'blue'));
  setHtmlCached(el('ldRedLogo'), `${red.tag}|${red.logo_url || ''}`, () => renderTeamLogoHtml(red, 'red'));
  setHtmlCached(
    el('ldLeagueBrand'),
    `${cfg.league_name || ''}|${cfg.league_wordmark_url || ''}|${cfg.league_logo_url || ''}`,
    () => renderLeagueCrestHtml(cfg, 'wordmark')
  );
  setText(el('ldBlueName'), String(blue.name || 'BLUE').toUpperCase());
  setText(el('ldRedName'), String(red.name || 'RED').toUpperCase());
  renderPips(el('ldBluePips'), blue.series_score || 0, need, 'blue');
  renderPips(el('ldRedPips'), red.series_score || 0, need, 'red');

  const patch = cfg.patch || '26.22';
  const gNum = cfg.game_number || 1;
  const fmt = cfg.series_format || 'BO3';
  setText(el('ldSubPill'), `${fmt} · GAME ${gNum} · PATCH ${patch}`);

  // Centered 3-Minute Countdown Between Blue & Red Teams (no "Spectator Delay" text)
  const totalS = Math.max(
    1,
    Number(loading.delay_total_s || cfg.postgame_timing?.spectator_delay_s || 180)
  );
  const remainingS = loading.delay_remaining_s != null
    ? Number(loading.delay_remaining_s)
    : showFlow.phase === 'loading' && showFlow.phase_remaining_s != null
      ? Number(showFlow.phase_remaining_s)
      : totalS;

  const isLiveReady = Boolean(loading.live_client_ready) || loading.delay_source === 'live_detected';
  const isPaused = Boolean(showFlow.timer_paused) && showFlow.phase === 'loading';
  const timerEl = el('ldDelayTimer');
  const fillEl = el('ldTimerFill');

  if (isLiveReady) {
    setText(timerEl, 'LIVE');
    if (timerEl) { timerEl.classList.add('ready'); timerEl.classList.remove('paused'); }
    if (fillEl) { fillEl.style.width = '100%'; fillEl.classList.add('ready'); }
  } else {
    const clampedRem = Math.max(0, remainingS);
    setText(timerEl, fmtCountdown(clampedRem));
    if (timerEl) {
      timerEl.classList.remove('ready');
      timerEl.classList.toggle('paused', isPaused);
    }
    if (fillEl) {
      const pct = Math.max(0, Math.min(100, (clampedRem / totalS) * 100));
      fillEl.style.width = `${pct.toFixed(1)}%`;
      fillEl.classList.remove('ready');
    }
  }

  // Blue Row (Top) & Red Row (Bottom) — 5v5 Champions Only
  const bluePlayers = resolveSidePlayers(state, 'blue');
  const redPlayers = resolveSidePlayers(state, 'red');
  setHtmlCached(el('ldBlueRow'), JSON.stringify(bluePlayers), () =>
    bluePlayers.map((p, idx) => buildPlayerCardHtml(p, idx)).join('')
  );
  setHtmlCached(el('ldRedRow'), JSON.stringify(redPlayers), () =>
    redPlayers.map((p, idx) => buildPlayerCardHtml(p, idx)).join('')
  );

  // Stinger trigger
  if (typeof slots.stinger_seq === 'number' && slots.stinger_seq !== lastStingerSeq) {
    if (lastStingerSeq !== -1 && featureOn(cfg, 'stinger_transitions')) {
      triggerStinger(el('stingerLayer'), cfg.league_name, slots.stinger_label || "ENTERING SUMMONER'S RIFT");
    }
    lastStingerSeq = slots.stinger_seq;
  }
}

ensureRunesMapLoaded();
const client = new BroadcastClient({ onState: render });
client.start();
