/* ==========================================================================
   Pre-Game Desk Overlay Controller (0 / 1 / 2 Caster Camera Cutouts)
   Signature-cached DOM updates (zero 10 Hz innerHTML nuking), real team logos,
   Shark Gaming-Ligaen branding, and smart Series Intel / Lineups footer swap.
   Supports ?preview=1 and ?cams=0|1|2 override for quick visual inspection.
   ========================================================================== */

import {
  BroadcastClient,
  champIconUrl,
  escapeHtml,
  featureOn,
  safeImgHtml,
  sanitizeBroadcastText,
  seriesWinNeed,
  svgRoleIcon,
  triggerStinger,
  updateLowerThird,
  updateSponsorBug,
} from '/ui/shared.js';

const params = new URLSearchParams(window.location.search);
if (params.get('preview') === '1' || params.get('debug') === 'backdrop') {
  document.body.classList.add('preview-mode');
}
const forcedCams = params.get('cams');
const forcedSpotlight = params.get('spotlight');

const el = (id) => document.getElementById(id);
const ROLES = ['TOP', 'JUNGLE', 'MIDDLE', 'BOTTOM', 'UTILITY'];
const ROLE_SHORT = ['TOP', 'JG', 'MID', 'BOT', 'SUP'];
const ROLE_FALLBACK_POOLS = {
  TOP: ['KSante', 'Rumble', 'Renekton'],
  JUNGLE: ['Vi', 'Sejuani', 'LeeSin'],
  MIDDLE: ['Orianna', 'Azir', 'Ahri'],
  BOTTOM: ['Jinx', 'Kaisa', 'Ezreal'],
  UTILITY: ['Nautilus', 'Rell', 'Thresh'],
};
let lastStingerSeq = -1;
let lastStateCache = null;
let teamsCatalog = [];

async function loadTeamsCatalog() {
  try {
    const res = await fetch('/api/teams', { cache: 'no-store' });
    if (!res.ok) return;
    const data = await res.json();
    const list = Array.isArray(data) ? data : Array.isArray(data?.teams) ? data.teams : [];
    if (list.length) {
      teamsCatalog = list;
      if (lastStateCache) render(lastStateCache);
    }
  } catch {
    // Offline or standalone preview — fallback pools handle gracefully
  }
}
loadTeamsCatalog();

function extractChampName(entry) {
  if (!entry) return '';
  if (typeof entry === 'string') return entry;
  return entry.champion || entry.champion_key || entry.name || entry.key || '';
}

function findTeamRecord(team) {
  const tagLow = String(team?.tag || '').trim().toLowerCase();
  const teamNameLow = String(team?.name || '').trim().toLowerCase();
  return (
    teamsCatalog.find((t) => {
      const tTag = String(t?.tag || '').trim().toLowerCase();
      const tName = String(t?.name || '').trim().toLowerCase();
      return (tagLow && tTag === tagLow) || (teamNameLow && tName === teamNameLow);
    }) || null
  );
}

function isSlotSub(team, roleIdx) {
  return Boolean(team?.active_subs && team.active_subs[String(roleIdx)]);
}

function resolvePlayerRecord(team, playerName, roleIdx) {
  const roleKey = ROLES[roleIdx] || 'TOP';
  const lowName = String(playerName || '').trim().toLowerCase();
  const sources = [];
  if (Array.isArray(team?.players)) sources.push(...team.players);
  const matchedTeam = findTeamRecord(team);
  if (matchedTeam && Array.isArray(matchedTeam.players)) {
    sources.push(...matchedTeam.players);
  }
  let pObj = sources.find((p) => lowName && String(p?.gamertag || p?.name || '').trim().toLowerCase() === lowName);
  if (!pObj && !isSlotSub(team, roleIdx)) {
    pObj = sources.find((p) => String(p?.role || '').toUpperCase() === roleKey);
  }
  return pObj || null;
}

function resolvePlayerPool(team, playerName, roleIdx) {
  const roleKey = ROLES[roleIdx] || 'TOP';
  const pObj = resolvePlayerRecord(team, playerName, roleIdx);
  const rawPool = pObj?.champion_pool || pObj?.top_champions || pObj?.signature_champions || [];
  const parsed = Array.isArray(rawPool)
    ? rawPool.map(extractChampName).filter(Boolean).slice(0, 3)
    : [];
  if (parsed.length >= 3) return parsed;

  // Pad cleanly with role signature champions so every card shows 3 crisp portraits
  const fallback = ROLE_FALLBACK_POOLS[roleKey] || ['Ahri', 'LeeSin', 'Thresh'];
  const out = [...parsed];
  for (const fb of fallback) {
    if (out.length >= 3) break;
    if (!out.some((x) => x.toLowerCase() === fb.toLowerCase())) out.push(fb);
  }
  return out.slice(0, 3);
}

function fmtMasteryK(kVal) {
  const k = Number(kVal);
  if (!Number.isFinite(k) || k <= 0) return '—';
  if (k >= 1000) return `${(k / 1000).toFixed(1)}M`;
  return `${Math.round(k)}K`;
}

function summarizePlayerStats(pObj, roleIdx, isSub = false) {
  const pool = Array.isArray(pObj?.champion_pool) ? pObj.champion_pool : [];
  let totalGames = 0;
  let wrWeighted = 0;
  let kdaWeighted = 0;
  let kdaGames = 0;
  let peakMasteryK = 0;
  for (const c of pool) {
    const g = Math.max(1, Number(c?.games || 0));
    const wr = Number(c?.win_rate_pct);
    const kda = Number(c?.avg_kda);
    const mast = Number(c?.mastery_k || 0);
    if (Number.isFinite(wr)) {
      totalGames += g;
      wrWeighted += wr * g;
    }
    if (Number.isFinite(kda) && kda > 0) {
      kdaGames += g;
      kdaWeighted += kda * g;
    }
    if (Number.isFinite(mast) && mast > peakMasteryK) {
      peakMasteryK = mast;
    }
  }
  const avgWr = totalGames > 0 ? wrWeighted / totalGames : null;
  const avgKda = kdaGames > 0 ? kdaWeighted / kdaGames : null;
  const topChamps = pool.slice(0, 6).map((c) => ({
    name: extractChampName(c),
    wr: Number.isFinite(Number(c?.win_rate_pct)) ? Math.round(Number(c.win_rate_pct)) : null,
    kda: Number.isFinite(Number(c?.avg_kda)) ? Number(c.avg_kda).toFixed(1) : null,
    mastery: fmtMasteryK(c?.mastery_k),
  }));
  if (topChamps.length === 0 && !isSub) {
    const fallbackNames = ROLE_FALLBACK_POOLS[ROLES[roleIdx] || 'TOP'] || ['Ahri', 'LeeSin', 'Thresh'];
    for (const fb of fallbackNames) {
      topChamps.push({ name: fb, wr: null, kda: null, mastery: '—' });
    }
  }
  const riotIds = Array.isArray(pObj?.riot_ids) ? pObj.riot_ids : [];
  return {
    rank: pObj?.soloq_rank || (isSub ? 'Substitute' : 'Division 2 Starter'),
    riotId: riotIds[0] || '',
    nationality: pObj?.nationality || '',
    avgWr,
    avgKda,
    peakMastery: fmtMasteryK(peakMasteryK),
    topChamps: topChamps.slice(0, 6),
  };
}

function renderTeamSpotlight(container, cfg, team, side, featuredPlayer) {
  if (!container) return;
  const roster = Array.isArray(team?.roster) ? team.roster : [];
  const featLow = String(featuredPlayer || '').trim().toLowerCase();
  const teamRec = findTeamRecord(team);

  const playerEntries = [];
  for (let i = 0; i < 5; i += 1) {
    const name = roster[i] || teamRec?.roster?.[i] || `Player ${i + 1}`;
    const subbed = isSlotSub(team, i);
    const rec = resolvePlayerRecord(team, name, i);
    const stats = summarizePlayerStats(rec, i, subbed);
    const isFeat = Boolean(featLow && String(name).toLowerCase().includes(featLow));
    playerEntries.push({ name, role: ROLES[i], roleShort: ROLE_SHORT[i], stats, isFeat, isSub: subbed });
  }

  const matchSub = sanitizeBroadcastText(cfg.match_label || `${cfg.series_format || 'BO3'} · GAME ${cfg.game_number || 1}`, { allowWpa: false });

  container.classList.toggle('blue', side === 'blue');
  container.classList.toggle('red', side === 'red');

  const sig = JSON.stringify([side, team?.name, team?.tag, team?.logo_url, team?.series_score, featLow, matchSub, playerEntries]);
  setHtmlCached(container, sig, () => {
    const cardsHtml = playerEntries
      .map((p, idx) => {
        const wrText = p.stats.avgWr !== null ? `${p.stats.avgWr.toFixed(1)}%` : '—';
        const wrCls = p.stats.avgWr !== null && p.stats.avgWr >= 55 ? 'good' : '';
        const kdaText = p.stats.avgKda !== null ? p.stats.avgKda.toFixed(1) : '—';
        const mastText = p.stats.peakMastery || '—';

        const poolHtml = p.stats.topChamps
          .map((c) => {
            const detailParts = [];
            if (c.kda) detailParts.push(`${c.kda} KDA`);
            if (c.mastery && c.mastery !== '—') detailParts.push(`${c.mastery} MP`);
            const detailTxt = detailParts.join(' · ') || 'Signature Pick';
            const wrChip = c.wr !== null ? `${c.wr}%` : '—';
            const wrGood = c.wr !== null && c.wr >= 56 ? 'good' : '';
            return `
              <div class="sp-champ-row" title="${escapeHtml(c.name)}">
                <div class="sp-champ-ico">${safeImgHtml(champIconUrl(c.name), c.name)}</div>
                <div class="sp-champ-info">
                  <div class="sp-champ-name-row">
                    <span class="sp-champ-name">${escapeHtml(c.name)}</span>
                  </div>
                  <span class="sp-champ-sub tabular">${escapeHtml(detailTxt)}</span>
                </div>
                <div class="sp-champ-wr tabular ${wrGood}">${escapeHtml(wrChip)}</div>
              </div>
            `;
          })
          .join('');

        return `
          <article class="sp-player-card ${p.isFeat ? 'featured' : ''}" style="--card-i:${idx};">
            <div class="sp-headshot-frame">
              <span class="sp-role-pill">${svgRoleIcon(p.role)} ${p.roleShort}${p.isSub ? ' · SUB' : ''}</span>
              ${p.isFeat ? '<span class="sp-watch-pill">★ PLAYER TO WATCH</span>' : ''}
              <svg class="sp-headshot-silhouette" viewBox="0 0 120 120" fill="currentColor" aria-hidden="true">
                <circle cx="60" cy="40" r="24"/>
                <path d="M18 116c2-26 20-42 42-42s40 16 42 42H18z"/>
              </svg>
              ${p.stats.nationality ? `<span class="sp-nat-pill">${escapeHtml(p.stats.nationality)}</span>` : ''}
            </div>
            <div class="sp-card-body">
              <div class="sp-name-block">
                <div class="sp-player-name">${escapeHtml(p.name)}</div>
                <div class="sp-player-subrow">
                  <span class="sp-player-rank">${escapeHtml(p.stats.rank)}</span>
                  ${p.stats.riotId ? `<span class="sp-player-riotid">${escapeHtml(p.stats.riotId)}</span>` : ''}
                </div>
              </div>
              <div class="sp-stats-row tabular">
                <div class="sp-stat-box">
                  <div class="sp-stat-k">WIN RATE</div>
                  <div class="sp-stat-v ${wrCls}">${wrText}</div>
                </div>
                <div class="sp-stat-box">
                  <div class="sp-stat-k">AVG KDA</div>
                  <div class="sp-stat-v ${p.isFeat ? 'gold' : ''}">${kdaText}</div>
                </div>
                <div class="sp-stat-box">
                  <div class="sp-stat-k">TOP MASTERY</div>
                  <div class="sp-stat-v gold">${escapeHtml(mastText)}</div>
                </div>
              </div>
              <div class="sp-pool-head">
                <span>SIGNATURE CHAMPIONS</span>
                <span>WIN RATE</span>
              </div>
              <div class="sp-pool-list">${poolHtml}</div>
            </div>
          </article>
        `;
      })
      .join('');

    return `
      <div class="sp-banner">
        <div class="sp-banner-wing left"></div>
        <div class="sp-banner-center">
          <div class="sp-logo">${renderTeamLogoMarkup(team, side)}</div>
          <div class="sp-title-wrap">
            <div class="sp-eyebrow">${side.toUpperCase()} SIDE · STARTING ROSTER</div>
            <div class="sp-team-name">${escapeHtml(String(team?.name || side).toUpperCase())}</div>
            <div class="sp-team-sub">${escapeHtml(team?.tag || side.toUpperCase())} · ${escapeHtml(matchSub)}</div>
          </div>
        </div>
        <div class="sp-banner-wing right"></div>
      </div>
      <div class="sp-cards-grid">${cardsHtml}</div>
    `;
  });
}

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

function renderTeamLogoMarkup(team, side) {
  const tag = escapeHtml(team?.tag || (side === 'blue' ? 'BLU' : 'RED'));
  const name = escapeHtml(team?.name || side);
  const url = team?.logo_url;
  if (url) {
    return `<img class="team-logo-img" src="${escapeHtml(url)}" alt="${name}" loading="eager" onerror="this.outerHTML='<div class=\\'team-crest ${side}\\'>${tag}</div>'">`;
  }
  return `<div class="team-crest ${side}">${tag}</div>`;
}

function renderCenterBrandMarkup(cfg) {
  const leagueName = escapeHtml(cfg.league_name || 'SHARK GAMING-LIGAEN');
  const wordmark = cfg.league_wordmark_url;
  const crest = cfg.league_logo_url;
  if (wordmark) {
    return `<img class="pg-league-wordmark" src="${escapeHtml(wordmark)}" alt="${leagueName}" loading="eager" onerror="this.outerHTML='<div class=\\'pg-league\\'>${leagueName}</div>'">`;
  }
  if (crest) {
    return `
      <img class="pg-league-crest-mini" src="${escapeHtml(crest)}" alt="" loading="eager" onerror="this.style.display='none'">
      <div class="pg-league">${leagueName}</div>
    `;
  }
  return `<div class="pg-league">${leagueName}</div>`;
}

function renderPips(container, wins, need, side) {
  const sig = `${wins}|${need}|${side}`;
  setHtmlCached(container, sig, () => {
    let html = '';
    for (let i = 0; i < need; i += 1) {
      html += `<span class="pg-pip ${i < wins ? `won ${side}` : ''}"></span>`;
    }
    return html;
  });
}

function resolveSideFeatured(cfg, team, side) {
  const explicit = String(
    side === 'blue' ? cfg?.featured_player_blue || '' : cfg?.featured_player_red || ''
  ).trim();
  if (explicit) return explicit;
  const roster = Array.isArray(team?.roster) ? team.roster : [];
  const legacy = String(cfg?.featured_player || '').trim();
  if (legacy && roster.some((n) => String(n).toLowerCase().includes(legacy.toLowerCase()))) {
    return legacy;
  }
  return roster[2] || roster[0] || '';
}

function renderSideRoster(container, team, side, featuredPlayer) {
  const roster = Array.isArray(team?.roster) ? team.roster : [];
  const featLow = String(featuredPlayer || '').trim().toLowerCase();
  const pools = [];
  for (let i = 0; i < 5; i += 1) {
    pools.push(resolvePlayerPool(team, roster[i] || `Player ${i + 1}`, i));
  }
  const sig = JSON.stringify([team?.name, team?.tag, side, featLow, roster.slice(0, 5), team?.active_subs || {}, pools]);
  setHtmlCached(container, sig, () => {
    const rows = [];
    for (let i = 0; i < 5; i += 1) {
      const name = roster[i] || `Player ${i + 1}`;
      const isFeat = featLow && String(name).toLowerCase().includes(featLow);
      const subbed = isSlotSub(team, i);
      const poolHtml = pools[i]
        .map((c) => `<div class="roster-pool-champ" title="${escapeHtml(c)}">${safeImgHtml(champIconUrl(c), c)}</div>`)
        .join('');
      const subBadge = subbed ? '<span class="pg-sub-pill">SUB</span>' : '';
      const nameHtml = isFeat
        ? side === 'blue'
          ? `${escapeHtml(name)} ★ ${subBadge}`
          : `${subBadge} ★ ${escapeHtml(name)}`
        : side === 'blue'
          ? `${escapeHtml(name)} ${subBadge}`
          : `${subBadge} ${escapeHtml(name)}`;
      const subLabel = isFeat
        ? subbed ? 'SUB · PLAYER TO WATCH' : 'PLAYER TO WATCH'
        : subbed ? `SUBSTITUTE · ${ROLE_SHORT[i]}` : ROLE_SHORT[i];
      rows.push(`
        <div class="roster-row ${isFeat ? 'featured' : ''}" style="--row-i:${i};">
          <span class="roster-role-ico" title="${ROLE_SHORT[i]}">${svgRoleIcon(ROLES[i])}</span>
          <div class="roster-player-wrap">
            <span class="roster-player">${nameHtml}</span>
            <span class="roster-role-sub">${subLabel}</span>
          </div>
          <div class="roster-pool">${poolHtml}</div>
        </div>
      `);
    }
    return `
      <div class="roster-head">
        <span class="eyebrow" style="color:${side === 'blue' ? 'var(--blue-bright)' : 'var(--red-bright)'};">${escapeHtml(team?.name || side)} · CHAMPION POOLS</span>
        <span class="eyebrow">${side.toUpperCase()} SIDE</span>
      </div>
      ${rows.join('')}
    `;
  });
}

function renderMiniRoster(container, team, side, featuredPlayer = '') {
  const roster = Array.isArray(team?.roster) ? team.roster : [];
  const featLow = String(featuredPlayer || '').trim().toLowerCase();
  const pools = [];
  for (let i = 0; i < 5; i += 1) {
    pools.push(resolvePlayerPool(team, roster[i] || `P${i + 1}`, i));
  }
  const sig = JSON.stringify([side, team?.tag, featLow, roster.slice(0, 5), team?.active_subs || {}, pools]);
  setHtmlCached(container, sig, () => {
    let html = '';
    for (let i = 0; i < 5; i += 1) {
      const name = roster[i] || `P${i + 1}`;
      const isFeat = featLow && String(name).toLowerCase().includes(featLow);
      const subbed = isSlotSub(team, i);
      const miniPool = pools[i]
        .map((c) => `<div class="pg-mini-champ" title="${escapeHtml(c)}">${safeImgHtml(champIconUrl(c), c)}</div>`)
        .join('');
      const subBadge = subbed ? '<span class="pg-sub-pill">SUB</span>' : '';
      const miniName = isFeat
        ? side === 'blue'
          ? `${escapeHtml(name)} ★ ${subBadge}`
          : `${subBadge} ★ ${escapeHtml(name)}`
        : side === 'blue'
          ? `${escapeHtml(name)} ${subBadge}`
          : `${subBadge} ${escapeHtml(name)}`;
      html += `
        <div class="row ${isFeat ? 'featured' : ''}">
          <span class="pg-mini-role">${svgRoleIcon(ROLES[i])}</span>
          <span class="pname" ${isFeat ? 'style="color:var(--gold-bright);"' : ''}>${miniName}</span>
          <div class="pg-mini-pool">${miniPool}</div>
        </div>
      `;
    }
    return html;
  });
}

function renderIntelCard(cfg, blue, red, draft) {
  const patch = cfg.patch || '26.22';
  const fmt = cfg.series_format || 'BO3';
  const gNum = cfg.game_number || 1;
  const firstPick = String(cfg.first_pick_side || draft.first_pick_side || 'blue').toLowerCase();
  const fpTag = firstPick === 'red' ? red.tag : blue.tag;
  const fpSideCls = firstPick === 'red' ? 'red' : 'blue';
  const matchLabel = sanitizeBroadcastText(cfg.match_label || `${fmt} · GAME ${gNum}`, { allowWpa: false });
  const featBlue = resolveSideFeatured(cfg, blue, 'blue') || 'Blue Carry';
  const featRed = resolveSideFeatured(cfg, red, 'red') || 'Red Carry';
  const burnedCount = (draft.fearless_burned?.length ? draft.fearless_burned : cfg.fearless_burned || []).length;

  setText(el('pgIntelTitle'), `SERIES MATCHUP · PATCH ${patch}`);
  setText(el('pgIntelBadge'), `${fmt} · GAME ${gNum}`);

  const sig = JSON.stringify([
    matchLabel,
    blue.tag,
    blue.series_score,
    red.tag,
    red.series_score,
    fpTag,
    featBlue,
    featRed,
    patch,
    cfg.hard_fearless,
    burnedCount,
  ]);

  setHtmlCached(el('pgIntelBody'), sig, () => `
    <div class="pg-intel-cell">
      <div class="pg-intel-k">STAGE &amp; DIVISION</div>
      <div class="pg-intel-v">${escapeHtml(matchLabel)}</div>
    </div>
    <div class="pg-intel-cell ${fpSideCls}">
      <div class="pg-intel-k">SERIES &amp; FIRST PICK</div>
      <div class="pg-intel-v tabular">${escapeHtml(blue.tag)} ${blue.series_score || 0}–${red.series_score || 0} ${escapeHtml(red.tag)} · ${escapeHtml(fpTag)} 1ST</div>
    </div>
    <div class="pg-intel-cell">
      <div class="pg-intel-k">PLAYERS TO WATCH</div>
      <div class="pg-intel-v" style="font-size:12px;">
        <span style="color:var(--blue-bright);">${escapeHtml(featBlue)} ★</span>
        <span style="color:var(--text-muted);margin:0 4px;">·</span>
        <span style="color:var(--red-bright);">★ ${escapeHtml(featRed)}</span>
      </div>
    </div>
    <div class="pg-intel-cell">
      <div class="pg-intel-k">PATCH ${escapeHtml(patch)} FORMAT</div>
      <div class="pg-intel-v">${cfg.hard_fearless ? `HARD FEARLESS (${burnedCount} OUT)` : 'STANDARD DRAFT'}</div>
    </div>
  `);
}

function render(state) {
  lastStateCache = state;
  const cfg = state.config || {};
  const blue = cfg.blue_team || { tag: 'BLU', name: 'Blue Team', series_score: 0, roster: [] };
  const red = cfg.red_team || { tag: 'RED', name: 'Red Team', series_score: 0, roster: [] };
  const draft = state.draft || {};
  const slots = state.slots || {};
  const casterSetup = cfg.caster_setup || {};

  // Camera layout count: 0, 1, or 2 (forced 0 if caster_cameras toggle is OFF)
  const camsAllowed = featureOn(cfg, 'caster_cameras');
  const rawCamCount = !camsAllowed ? 0 : forcedCams != null ? Number(forcedCams) : Number(casterSetup.camera_count ?? 1);
  const camCount = Math.max(0, Math.min(2, Number.isNaN(rawCamCount) ? 1 : rawCamCount));
  const canvas = el('pregameCanvas');
  const targetCls = `cams-${camCount}`;
  if (!canvas.classList.contains(targetCls)) {
    canvas.classList.remove('cams-0', 'cams-1', 'cams-2');
    canvas.classList.add(targetCls);
  }

  // Update preview guide coordinate labels accurately for 1-cam vs 2-cam
  setText(
    el('cam1Coords'),
    camCount === 2
      ? '780×438 (X:156 Y:261) · PLACE OBS CAM 1 BEHIND /pregame'
      : '896×504 (X:512 Y:228) · PLACE OBS CAM SOURCE BEHIND /pregame'
  );
  setText(
    el('cam2Coords'),
    '780×438 (X:984 Y:261) · PLACE VDO.NINJA CO-CASTER BEHIND /pregame'
  );

  // Header Logos, Wordmark & Pips (signature cached)
  const need = seriesWinNeed(cfg.series_format);
  setHtmlCached(el('pgBlueCrest'), `${blue.tag}|${blue.logo_url || ''}`, () => renderTeamLogoMarkup(blue, 'blue'));
  setHtmlCached(el('pgRedCrest'), `${red.tag}|${red.logo_url || ''}`, () => renderTeamLogoMarkup(red, 'red'));
  setHtmlCached(
    el('pgCenterBrand'),
    `${cfg.league_name || ''}|${cfg.league_wordmark_url || ''}|${cfg.league_logo_url || ''}`,
    () => renderCenterBrandMarkup(cfg)
  );

  setText(el('pgBlueName'), String(blue.name || 'BLUE').toUpperCase());
  setText(el('pgRedName'), String(red.name || 'RED').toUpperCase());
  renderPips(el('pgBluePips'), blue.series_score || 0, need, 'blue');
  renderPips(el('pgRedPips'), red.series_score || 0, need, 'red');

  setText(el('pgTitle'), `PRE-GAME DESK · GAME ${cfg.game_number || 1}`);
  setText(
    el('pgStatus'),
    `${cfg.hard_fearless ? 'HARD FEARLESS' : 'STANDARD'} · PATCH ${cfg.patch || '26.22'} · UP NEXT: DRAFT`
  );

  // 0-Cam Center Matchup Hero
  setHtmlCached(
    el('pgZeroCrest'),
    `${cfg.league_wordmark_url || ''}|${cfg.league_logo_url || ''}|${cfg.league_name || ''}`,
    () => {
      const src = cfg.league_wordmark_url || cfg.league_logo_url;
      return src
        ? `<img src="${escapeHtml(src)}" alt="${escapeHtml(cfg.league_name || '')}" onerror="this.style.display='none'">`
        : `<span class="eyebrow" style="color:var(--gold-bright);">${escapeHtml(cfg.league_name || 'SHARK GAMING-LIGAEN')}</span>`;
    }
  );
  setHtmlCached(
    el('pgZeroHero'),
    `${blue.tag}|${blue.logo_url || ''}|${red.tag}|${red.logo_url || ''}`,
    () => `
      <div class="pg-zero-logo blue">${renderTeamLogoMarkup(blue, 'blue')}</div>
      <span class="pg-zero-vs-badge">VS</span>
      <div class="pg-zero-logo red">${renderTeamLogoMarkup(red, 'red')}</div>
    `
  );
  setText(el('pgZeroVs'), `${blue.tag} VS ${red.tag}`);
  setText(
    el('pgZeroMeta'),
    `${cfg.match_label || cfg.league_name || 'Shark Gaming-Ligaen'} · ${cfg.series_format || 'BO3'} Game ${cfg.game_number || 1} · Patch ${cfg.patch || '26.22'}`
  );

  // Caster Nameplates
  const casters = Array.isArray(casterSetup.casters) ? casterSetup.casters : [];
  const c1 = casters[0] || { name: 'Caster 1', role: 'Play-by-Play', handle: '' };
  const c2 = casters[1] || { name: 'Co-Caster', role: 'Color Analyst', handle: '' };
  setText(el('cam1Name'), String(c1.name || 'CASTER 1').toUpperCase());
  setText(el('cam1Sub'), [c1.role, c1.handle].filter(Boolean).join(' · ').toUpperCase() || 'CASTING DESK');
  setText(el('cam2Name'), String(c2.name || 'CO-CASTER').toUpperCase());
  setText(el('cam2Sub'), [c2.role, c2.handle].filter(Boolean).join(' · ').toUpperCase() || 'CO-CASTER');

  // Rosters & Smart Third Footer Card (highlight 1 Player to Watch per team)
  const featBlue = resolveSideFeatured(cfg, blue, 'blue');
  const featRed = resolveSideFeatured(cfg, red, 'red');
  renderSideRoster(el('pgBlueRoster'), blue, 'blue', featBlue);
  renderSideRoster(el('pgRedRoster'), red, 'red', featRed);
  renderMiniRoster(el('pgMiniBlue'), blue, 'blue', featBlue);
  renderMiniRoster(el('pgMiniRed'), red, 'red', featRed);
  setText(el('pgSeriesBadge'), `${cfg.series_format || 'BO3'} · GAME ${cfg.game_number || 1}`);
  renderIntelCard(cfg, blue, red, draft);

  // Full-Stage Team Spotlight (Desk <-> Blue Team <-> Red Team)
  const rawSpot = forcedSpotlight != null
    ? String(forcedSpotlight).toLowerCase()
    : String(state.show_flow?.pregame_spotlight || 'desk').toLowerCase();
  const activeSpot = rawSpot === 'blue' || rawSpot === 'red' ? rawSpot : 'desk';
  const spotEl = el('pgTeamSpotlight');
  const isSpotActive = activeSpot === 'blue' || activeSpot === 'red';
  canvas.classList.toggle('spotlight-active', isSpotActive);
  if (spotEl) {
    spotEl.setAttribute('aria-hidden', isSpotActive ? 'false' : 'true');
    if (isSpotActive) {
      const spotTeam = activeSpot === 'blue' ? blue : red;
      const spotFeat = activeSpot === 'blue' ? featBlue : featRed;
      renderTeamSpotlight(spotEl, cfg, spotTeam, activeSpot, spotFeat);
    }
  }

  // Feature toggles for XElo analytics & Hard-Fearless cards
  const showAnalytics = featureOn(cfg, 'draft_analytics');
  const showFearless = featureOn(cfg, 'fearless_draft');
  if (el('pgXeloCard')) el('pgXeloCard').style.display = showAnalytics ? 'flex' : 'none';
  if (el('pgFearlessCard')) el('pgFearlessCard').style.display = showFearless ? 'flex' : 'none';

  // Pre-Game Win Probability (smooth 450ms CSS bar transition)
  const xelo = draft.xelo_preview || {};
  const pBlue = Math.max(0.05, Math.min(0.95, Number(xelo.p_game_blue ?? xelo.p_blue ?? xelo.p_game ?? 0.55)));
  const bPct = Math.round(pBlue * 100);
  const rPct = 100 - bPct;
  const fillEl = el('pgXeloFill');
  if (fillEl && fillEl.style.width !== `${bPct}%`) {
    fillEl.style.width = `${bPct}%`;
  }
  setText(el('pgXeloBlue'), `${blue.tag} ${bPct}%`);
  setText(el('pgXeloRed'), `${rPct}% ${red.tag}`);
  const edgePp = bPct - 50;
  const edgeBadge = Math.abs(edgePp) < 2
    ? 'EVEN MATCHUP'
    : `${edgePp > 0 ? blue.tag : red.tag} +${Math.abs(edgePp)}% EDGE`;
  setText(el('pgXeloGap'), edgeBadge);

  // Hard-Fearless Burned Pool (exact 10-column grid, max 20 champs = 2 rows)
  const burned = draft.fearless_burned?.length ? draft.fearless_burned : cfg.fearless_burned || [];
  setText(el('pgBurnedCount'), `${burned.length} BURNED`);
  setHtmlCached(el('pgBurnedGrid'), JSON.stringify(burned.slice(0, 20)), () => {
    if (!burned.length) {
      return '<div class="pg-burned-empty">CLEAN POOL · GAME 1</div>';
    }
    return burned
      .slice(0, 20)
      .map((c) => `<div class="pg-burned-item" title="${escapeHtml(c)}">${safeImgHtml(champIconUrl(c), c)}</div>`)
      .join('');
  });

  // Dynamic Caster Lower-Third & Sponsor Carousel
  updateLowerThird(el('lowerThird'), state.lower_third);
  updateSponsorBug(el('sponsorBug'), cfg.sponsors, featureOn(cfg, 'sponsor_carousel'));

  // Stinger trigger
  if (typeof slots.stinger_seq === 'number' && slots.stinger_seq !== lastStingerSeq) {
    if (lastStingerSeq !== -1 && featureOn(cfg, 'stinger_transitions')) {
      triggerStinger(el('stingerLayer'), cfg.league_name, slots.stinger_label || 'CHAMPION SELECT');
    }
    lastStingerSeq = slots.stinger_seq;
  }
}

const client = new BroadcastClient({ onState: render });
client.start();
