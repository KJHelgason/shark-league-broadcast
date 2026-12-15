/* ==========================================================================
   Shared Broadcast Client, Offline Asset Resolver, SVG Icons & Motion Utils
   Speaks canonical BroadcastState / CasterCommand (broadcast/schema.py)
   ========================================================================== */

const ASSET_BASE = '/assets/16.22.1';
const SPLASH_BASE = '/assets/splash';
const OBJECTIVE_BASE = '/assets/objectives';
const DEFAULT_LEAGUE_CREST = '/assets/teams/shark_crest.png';
const DEFAULT_LEAGUE_WORDMARK = '/assets/teams/shark_ligaen_white.png';

const SPECIAL_CHAMP_KEYS = {
  "bel'veth": 'Belveth',
  "cho'gath": 'Chogath',
  'dr. mundo': 'DrMundo',
  'dr mundo': 'DrMundo',
  "kai'sa": 'Kaisa',
  "kha'zix": 'Khazix',
  "kog'maw": 'KogMaw',
  "k'sante": 'KSante',
  'leblanc': 'Leblanc',
  'wukong': 'MonkeyKing',
  'nunu & willump': 'Nunu',
  'nunu': 'Nunu',
  "rek'sai": 'RekSai',
  'renata glasc': 'Renata',
  'renata': 'Renata',
  "vel'koz": 'Velkoz',
  'aurelion sol': 'AurelionSol',
  'jarvan iv': 'JarvanIV',
  'lee sin': 'LeeSin',
  'master yi': 'MasterYi',
  'miss fortune': 'MissFortune',
  'tahm kench': 'TahmKench',
  'twisted fate': 'TwistedFate',
  'xin zhao': 'XinZhao',
  'ambessa': 'Ambessa',
  'aurora': 'Aurora',
  'mel': 'Mel',
  'smolder': 'Smolder',
  'yunara': 'Yunara',
};

const SPELL_KEY_MAP = {
  flash: 'SummonerFlash',
  teleport: 'SummonerTeleport',
  tp: 'SummonerTeleport',
  smite: 'SummonerSmite',
  ignite: 'SummonerDot',
  dot: 'SummonerDot',
  heal: 'SummonerHeal',
  barrier: 'SummonerBarrier',
  exhaust: 'SummonerExhaust',
  cleanse: 'SummonerBoost',
  boost: 'SummonerBoost',
  ghost: 'SummonerHaste',
  haste: 'SummonerHaste',
  clarity: 'SummonerMana',
};

const DISPLAY_CHAMP_NAMES = {
  monkeyking: 'Wukong',
  ksante: "K'Sante",
  kaisa: "Kai'Sa",
  khazix: "Kha'Zix",
  reksai: "Rek'Sai",
  chogath: "Cho'Gath",
  belveth: "Bel'Veth",
  kogmaw: "Kog'Maw",
  velkoz: "Vel'Koz",
  drmundo: 'Dr. Mundo',
  jarvaniv: 'Jarvan IV',
  leesin: 'Lee Sin',
  masteryi: 'Master Yi',
  missfortune: 'Miss Fortune',
  tahmkench: 'Tahm Kench',
  twistedfate: 'Twisted Fate',
  xinzhao: 'Xin Zhao',
  aurelionsol: 'Aurelion Sol',
  renata: 'Renata Glasc',
  leblanc: 'LeBlanc',
};

export function champDisplayName(name) {
  if (!name) return '';
  const s = String(name).trim();
  const compact = s.toLowerCase().replace(/[^a-z0-9]/g, '');
  return DISPLAY_CHAMP_NAMES[compact] || s;
}

export function champKey(name, explicitKey = null) {
  if (explicitKey && typeof explicitKey === 'string' && explicitKey.trim()) {
    return explicitKey.trim();
  }
  if (!name) return '';
  const low = String(name).trim().toLowerCase();
  if (SPECIAL_CHAMP_KEYS[low]) return SPECIAL_CHAMP_KEYS[low];
  return String(name).replace(/[^A-Za-z0-9]/g, '');
}

export function champIconUrl(name, explicitKey = null) {
  const k = champKey(name, explicitKey);
  return k ? `${ASSET_BASE}/champion/${encodeURIComponent(k)}.png` : '';
}

export function champSplashUrl(name, explicitKey = null) {
  const k = champKey(name, explicitKey);
  return k ? `${SPLASH_BASE}/${encodeURIComponent(k)}.jpg` : '';
}

export function ultIconUrl(name, explicitKey = null) {
  const k = champKey(name, explicitKey);
  return k ? `${ASSET_BASE}/ult/${encodeURIComponent(k)}.png` : '';
}

export function itemIconUrl(itemId) {
  if (!itemId || Number(itemId) <= 0) return '';
  return `${ASSET_BASE}/item/${encodeURIComponent(String(itemId))}.png`;
}

export function spellIconUrl(name, iconKey = null) {
  if (iconKey && typeof iconKey === 'string' && iconKey.trim()) {
    // Strip retro/mode suffixes (e.g. SummonerBarrier_Jade -> SummonerBarrier)
    // so modern 2026 Summoner's Rift icons are ALWAYS rendered.
    const clean = iconKey
      .trim()
      .replace(/\.png$/i, '')
      .replace(/_(Jade|Arena|UltBook|Cherry|Strawberry|Brawl)$/i, '');
    return `${ASSET_BASE}/spell/${encodeURIComponent(clean)}.png`;
  }
  if (!name) return '';
  const low = String(name).trim().toLowerCase();
  if (low.startsWith('summoner')) {
    return `${ASSET_BASE}/spell/${encodeURIComponent(String(name).replace(/\.png$/i, ''))}.png`;
  }
  const mapped = SPELL_KEY_MAP[low] || 'SummonerFlash';
  return `${ASSET_BASE}/spell/${mapped}.png`;
}

const STATIC_RUNE_ICONS = {
  precision: 'https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/7201_Precision.png',
  domination: 'https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/7200_Domination.png',
  sorcery: 'https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/7202_Sorcery.png',
  resolve: 'https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/7204_Resolve.png',
  inspiration: 'https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/7203_Whimsy.png',
  whimsy: 'https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/7203_Whimsy.png',
  conqueror: 'https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/Precision/Conqueror/Conqueror.png',
  'lethal tempo': 'https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/Precision/LethalTempo/LethalTempoTemp.png',
  'press the attack': 'https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/Precision/PressTheAttack/PressTheAttack.png',
  'fleet footwork': 'https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/Precision/FleetFootwork/FleetFootwork.png',
  electrocute: 'https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/Domination/Electrocute/Electrocute.png',
  'dark harvest': 'https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/Domination/DarkHarvest/DarkHarvest.png',
  'hail of blades': 'https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/Domination/HailOfBlades/HailOfBlades.png',
  'arcane comet': 'https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/Sorcery/ArcaneComet/ArcaneComet.png',
  'summon aery': 'https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/Sorcery/SummonAery/SummonAery.png',
  'phase rush': 'https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/Sorcery/PhaseRush/PhaseRush.png',
  'grasp of the undying': 'https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/Resolve/GraspOfTheUndying/GraspOfTheUndying.png',
  aftershock: 'https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/Resolve/VeteranAftershock/VeteranAftershock.png',
  guardian: 'https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/Resolve/Guardian/Guardian.png',
  'glacial augment': 'https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/Inspiration/GlacialAugment/GlacialAugment.png',
  'first strike': 'https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/Inspiration/FirstStrike/FirstStrike.png',
  'unsealed spellbook': 'https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/Inspiration/UnsealedSpellbook/UnsealedSpellbook.png',
};

let runtimeRunesMap = { ...STATIC_RUNE_ICONS };
let runesFetchStarted = false;

export async function ensureRunesMapLoaded() {
  if (runesFetchStarted) return runtimeRunesMap;
  runesFetchStarted = true;
  try {
    const res = await fetch('/api/runes', { cache: 'force-cache' });
    if (res.ok) {
      const data = await res.json();
      const map = data && typeof data.runes === 'object' ? data.runes : data;
      if (map && typeof map === 'object') {
        runtimeRunesMap = { ...STATIC_RUNE_ICONS, ...map };
      }
    }
  } catch {
    // Offline or endpoint warming up — static fallback remains active
  }
  return runtimeRunesMap;
}

export function runeIconUrl(name, explicitUrl = null) {
  if (explicitUrl && typeof explicitUrl === 'string' && /^(\/|https?:\/\/)/i.test(explicitUrl.trim())) {
    return explicitUrl.trim();
  }
  if (!name) return '';
  const low = String(name).trim().toLowerCase();
  return runtimeRunesMap[low] || STATIC_RUNE_ICONS[low] || '';
}

/**
 * Renders the animated Worlds Caster Lower-Third banner (Live, Pre-Game, Break).
 */
export function updateLowerThird(node, lowerThird) {
  if (!node) return;
  const lt = lowerThird || {};
  const nowS = Date.now() / 1000;
  const expired = lt.expires_at_wall > 0 && nowS > Number(lt.expires_at_wall);
  const active = Boolean(lt.active && !expired && (lt.title || lt.subtitle));
  const accent = lt.accent === 'blue' || lt.accent === 'red' ? lt.accent : 'gold';

  node.classList.toggle('visible', active);
  node.classList.remove('accent-gold', 'accent-blue', 'accent-red');
  node.classList.add(`accent-${accent}`);
  if (!active) return;

  const title = sanitizeBroadcastText(lt.title || '', { allowWpa: false });
  const sub = sanitizeBroadcastText(lt.subtitle || '', { allowWpa: false });
  const sig = `${accent}|${title}|${sub}`;
  if (node.dataset.sig === sig) return;
  node.dataset.sig = sig;
  node.innerHTML = `
    <div class="lt-accent-bar"></div>
    <div class="lt-content">
      <div class="lt-eyebrow">LIVE BROADCAST</div>
      <div class="lt-title">${escapeHtml(title)}</div>
      ${sub ? `<div class="lt-sub">${escapeHtml(sub)}</div>` : ''}
    </div>
  `;
}

/**
 * Renders a subtle 12-second rotating Sponsor Carousel corner bug.
 */
export function updateSponsorBug(node, sponsors, enabled = true) {
  if (!node) return;
  const list = Array.isArray(sponsors)
    ? sponsors.filter((s) => s && (String(s.name || '').trim() || String(s.logo_url || '').trim()))
    : [];
  if (!enabled || !list.length) {
    node.classList.remove('visible');
    return;
  }
  node.classList.add('visible');
  const idx = Math.floor(Date.now() / 12000) % list.length;
  const item = list[idx];
  const name = sanitizeBroadcastText(item.name || '', { allowWpa: false });
  const tag = sanitizeBroadcastText(item.tagline || '', { allowWpa: false });
  const logo = String(item.logo_url || '').trim();
  const sig = `${idx}|${name}|${tag}|${logo}|${list.length}`;
  if (node.dataset.sig === sig) return;
  node.dataset.sig = sig;
  node.classList.remove('sponsor-swap');
  void node.offsetWidth;
  node.classList.add('sponsor-swap');
  const logoHtml = logo
    ? `<img class="sp-logo" src="${escapeHtml(logo)}" alt="${escapeHtml(name)}" onerror="this.style.display='none'">`
    : '';
  node.innerHTML = `
    <span class="sp-eyebrow">PARTNER</span>
    ${logoHtml}
    <div class="sp-copy">
      <div class="sp-name">${escapeHtml(name)}</div>
      ${tag ? `<div class="sp-tag">${escapeHtml(tag)}</div>` : ''}
    </div>
  `;
}

export function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

const DEFAULT_OFF_FEATURES = new Set(['discord_comms', 'funny_moments', 'objective_setup_card']);

export function featureOn(config, key) {
  const f = config && config.features;
  if (f && typeof f === 'object' && key in f) {
    return Boolean(f[key]);
  }
  return !DEFAULT_OFF_FEATURES.has(key);
}

export function initials(label, maxLen = 3) {
  const clean = String(label || '?').replace(/[^A-Za-z0-9 ]/g, '').trim();
  if (!clean) return '?';
  const parts = clean.split(/\s+/);
  if (parts.length > 1) {
    return parts.map((p) => p[0]).join('').slice(0, maxLen).toUpperCase();
  }
  return clean.slice(0, maxLen).toUpperCase();
}

/**
 * Renders an <img> that degrades cleanly into a stylized .icon-fallback badge
 * on load error so zero broken-image icons ever appear in OBS.
 */
export function safeImgHtml(src, alt, fallbackText = null, extraClass = '') {
  const fb = escapeHtml(fallbackText || initials(alt, 2));
  const safeAlt = escapeHtml(alt || '');
  if (!src) {
    return `<span class="icon-fallback ${extraClass}" style="width:100%;height:100%;">${fb}</span>`;
  }
  return `<img class="${extraClass}" src="${escapeHtml(src)}" alt="${safeAlt}" loading="eager" onerror="this.outerHTML='<span class=\\'icon-fallback ${extraClass}\\' style=\\'width:100%;height:100%;\\'>${fb}</span>'">`;
}

/**
 * Renders a high-res champion splash <img> that seamlessly falls back to
 * champIconUrl on error, and then to a subtle dark surface if both fail.
 */
export function safeSplashImgHtml(name, explicitKey = null, extraClass = '') {
  const splash = champSplashUrl(name, explicitKey);
  const icon = champIconUrl(name, explicitKey);
  const safeAlt = escapeHtml(name || '');
  if (!splash && !icon) return '';
  const fbUrl = escapeHtml(icon || '');
  return `<img class="${extraClass}" src="${escapeHtml(splash || icon)}" data-fb="${fbUrl}" alt="${safeAlt}" loading="eager" onerror="if(this.dataset.fb&&this.src!==this.dataset.fb){const f=this.dataset.fb;this.dataset.fb='';this.src=f;}else{this.style.opacity='0';}">`;
}

/**
 * Updates an existing <img> element to load the high-res splash with automatic
 * fallback to champIconUrl on error. Avoids redundant reloads via dataset.ckey.
 */
export function setSplashImg(imgEl, name, explicitKey = null) {
  if (!imgEl) return;
  const k = champKey(name, explicitKey);
  if (!k) {
    if (imgEl.dataset.ckey) {
      imgEl.dataset.ckey = '';
      imgEl.removeAttribute('src');
      imgEl.style.opacity = '0';
    }
    return;
  }
  if (imgEl.dataset.ckey === k) return;
  imgEl.dataset.ckey = k;
  const splash = champSplashUrl(name, explicitKey);
  const icon = champIconUrl(name, explicitKey);
  imgEl.alt = name || k;
  imgEl.style.opacity = '';
  imgEl.onerror = () => {
    if (icon && imgEl.dataset.usedFallback !== '1') {
      imgEl.dataset.usedFallback = '1';
      imgEl.src = icon;
    } else {
      imgEl.style.opacity = '0';
    }
  };
  imgEl.dataset.usedFallback = '0';
  imgEl.src = splash || icon;
}

/**
 * Builds a layered angled SVG heraldic shield with team tag.
 */
function teamShieldSvgHtml(tag, side = 'blue') {
  const safeTag = escapeHtml(String(tag || (side === 'red' ? 'RED' : 'BLU')).slice(0, 4).toUpperCase());
  const isRed = side === 'red';
  const cTop = isRed ? '#ee3e54' : '#2b7fff';
  const cBot = isRed ? '#571222' : '#0f2854';
  const cRim = isRed ? '#ff7c8c' : '#6cb0ff';
  const fontSize = safeTag.length >= 4 ? 13 : 16;
  return `
    <svg class="team-shield-svg" viewBox="0 0 48 48" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
      <polygon points="8,4 40,4 44,14 40,34 24,45 8,34 4,14" fill="${cBot}" stroke="${cRim}" stroke-width="2"/>
      <polygon points="10,7 38,7 41,15 38,32 24,41 10,32 7,15" fill="${cTop}" fill-opacity="0.72"/>
      <polygon points="10,7 38,7 41,15 24,22 7,15" fill="#ffffff" fill-opacity="0.16"/>
      <text x="24" y="29" text-anchor="middle" fill="#ffffff" font-family="Antonio, Impact, sans-serif" font-weight="700" font-size="${fontSize}" letter-spacing="0.04em">${safeTag}</text>
    </svg>
  `.trim();
}

/**
 * Renders a real team logo <img> when team.logo_url is set (e.g. /assets/teams/whsk.png),
 * or falls back cleanly to a crisp layered SVG angled heraldic shield with the team tag.
 */
export function renderTeamLogoHtml(team, side = 'blue', sizeClass = '') {
  const obj = typeof team === 'object' && team !== null ? team : { tag: String(team || '') };
  const tag = obj.tag || (side === 'red' ? 'RED' : 'BLU');
  const logoUrl = obj.logo_url || '';
  const shield = teamShieldSvgHtml(tag, side);
  const cls = ['team-logo-wrap', side, sizeClass].filter(Boolean).join(' ');
  if (logoUrl) {
    return `
      <span class="${cls}">
        <img class="team-logo-img" src="${escapeHtml(logoUrl)}" alt="${escapeHtml(tag)}" loading="eager" onerror="this.style.display='none';if(this.nextElementSibling)this.nextElementSibling.style.display='inline-flex';">
        <span class="team-logo-fallback" style="display:none;width:100%;height:100%;align-items:center;justify-content:center;">${shield}</span>
      </span>
    `.trim();
  }
  return `<span class="${cls}">${shield}</span>`;
}

/**
 * Renders the league crest (/assets/teams/shark_crest.png) or wordmark
 * (/assets/teams/shark_ligaen_white.png) with graceful fallback.
 */
export function renderLeagueCrestHtml(config, variant = 'crest') {
  const cfg = config || {};
  const isWordmark = variant === 'wordmark';
  const url = isWordmark
    ? cfg.league_wordmark_url || DEFAULT_LEAGUE_WORDMARK
    : cfg.league_logo_url || DEFAULT_LEAGUE_CREST;
  const fallbackTxt = escapeHtml(
    String(cfg.league_name || 'SHARK LIGAEN').split('·')[0].trim().slice(0, 18)
  );
  return `
    <img class="league-crest-img ${isWordmark ? 'wordmark' : 'crest'}" src="${escapeHtml(url)}" alt="${fallbackTxt}" loading="eager" onerror="this.outerHTML='<span class=\\'league-crest-fb\\'>${fallbackTxt}</span>'">
  `.trim();
}

/* ==========================================================================
   OFFICIAL RIOT OBJECTIVE & BROADCAST ICON LIBRARY
   ========================================================================== */

export function objectiveIconUrl(name) {
  const key = String(name || 'dragon').toLowerCase().replace(/[^a-z0-9_-]/g, '');
  return `${OBJECTIVE_BASE}/${key}.png`;
}

function officialObjectiveImg(fileKey, alt, sizePx = 18, className = '') {
  const cls = ['bcast-obj-img', className].filter(Boolean).join(' ');
  const safeAlt = escapeHtml(alt || fileKey);
  return `<img class="${cls}" src="${objectiveIconUrl(fileKey)}" alt="${safeAlt}" width="${sizePx}" height="${sizePx}" loading="eager" draggable="false">`;
}

export function svgTurretIcon(className = '') {
  return officialObjectiveImg('tower', 'Towers', 16, `obj-tower ${className}`.trim());
}

export function svgGrubIcon(className = '') {
  return officialObjectiveImg('grub', 'Voidgrubs', 17, `obj-grub ${className}`.trim());
}

export function svgHeraldIcon(className = '') {
  return officialObjectiveImg('herald', 'Rift Herald', 18, `obj-herald ${className}`.trim());
}

export function svgBaronIcon(className = '') {
  return officialObjectiveImg('baron', 'Baron Nashor', 18, `obj-baron ${className}`.trim());
}

export function svgGoldCoinIcon(className = '') {
  return `<svg class="bcast-svg gold-coin-svg ${className}" width="19" height="19" viewBox="0 0 24 24" fill="none" aria-hidden="true"><ellipse cx="12" cy="7.2" rx="7.6" ry="3.4" fill="#e2c278"/><path d="M4.4 7.2v4.3c0 1.88 3.4 3.4 7.6 3.4s7.6-1.52 7.6-3.4V7.2c0 1.88-3.4 3.4-7.6 3.4s-7.6-1.52-7.6-3.4z" fill="#c79e4e"/><path d="M4.4 12.2v4.3c0 1.88 3.4 3.4 7.6 3.4s7.6-1.52 7.6-3.4v-4.3c0 1.88-3.4 3.4-7.6 3.4s-7.6-1.52-7.6-3.4z" fill="#a27c34"/></svg>`;
}

export function svgDrakeIcon(type = 'infernal', className = '') {
  const cls = drakeCssClass(type);
  return officialObjectiveImg(cls, drakeFullName(type), 19, `drake-img ${cls} ${className}`.trim());
}

export function svgRoleIcon(role = 'TOP', className = '') {
  const r = String(role || 'TOP').toUpperCase();
  let paths = '';
  if (r === 'TOP' || r === 'T') {
    paths = `<path d="M4 4h14l-3 3H7v8l-3 3V4z" fill="currentColor"/><path d="M20 20H9l3-3h5v-5l3-3v11z" fill="currentColor" opacity="0.32"/><rect x="10" y="10" width="4" height="4" fill="currentColor" opacity="0.55"/>`;
  } else if (r === 'JUNGLE' || r === 'JG' || r === 'J') {
    paths = `<path d="M12 3c-2.2 3.4-2.8 6.8-1.4 10.6C8.8 11.4 6.5 9.8 4 9.2c1.6 3.8 3.6 7.1 6.5 11.3l1.5-2.5 1.5 2.5c2.9-4.2 4.9-7.5 6.5-11.3-2.5.6-4.8 2.2-6.6 4.4C14.8 9.8 14.2 6.4 12 3z" fill="currentColor"/>`;
  } else if (r === 'MIDDLE' || r === 'MID' || r === 'M') {
    paths = `<path d="M18.5 3.5L20.5 5.5L5.5 20.5L3.5 18.5L18.5 3.5Z" fill="currentColor"/><path d="M4 4h9l-3 3H7v3L4 13V4z" fill="currentColor" opacity="0.32"/><path d="M20 20h-9l3-3h3v-3l3-3v9z" fill="currentColor" opacity="0.32"/>`;
  } else if (r === 'BOTTOM' || r === 'BOT' || r === 'ADC' || r === 'B') {
    paths = `<path d="M20 20H6l3-3h8V9l3-3v14z" fill="currentColor"/><path d="M4 4h11l-3 3H7v5l-3 3V4z" fill="currentColor" opacity="0.32"/><rect x="10" y="10" width="4" height="4" fill="currentColor" opacity="0.55"/>`;
  } else {
    // UTILITY / SUPPORT
    paths = `<path d="M12 4l2.8 3.8L21 7l-3.8 5.2L15 11l-3 9-3-9-2.2 1.2L3 7l6.2.8L12 4z" fill="currentColor"/>`;
  }
  return `<svg class="bcast-svg role-svg ${className}" width="13" height="13" viewBox="0 0 24 24" fill="none" aria-hidden="true">${paths}</svg>`;
}

/* ==========================================================================
   SMOOTH MOTION & FORMATTING UTILITIES
   ========================================================================== */

const _animState = new WeakMap();

/**
 * Smoothly rolls a numeric display element toward targetVal via rAF cubic easing.
 * Zero DOM churn when targetVal is unchanged; sets immediately on first paint.
 */
export function animateNumber(el, targetVal, formatter = (v) => String(Math.round(v)), durationMs = 320) {
  if (!el) return;
  const target = Number(targetVal);
  if (!Number.isFinite(target)) return;

  let st = _animState.get(el);
  if (!st) {
    st = { current: target, target, rafId: 0 };
    _animState.set(el, st);
    el.textContent = formatter(target);
    return;
  }

  if (Math.abs(st.target - target) < 1e-6) {
    return;
  }

  if (st.rafId) {
    window.cancelAnimationFrame(st.rafId);
    st.rafId = 0;
  }

  const startVal = st.current;
  const delta = target - startVal;
  st.target = target;

  if (durationMs <= 0 || Math.abs(delta) < 1e-6) {
    st.current = target;
    el.textContent = formatter(target);
    return;
  }

  const startTime = performance.now();
  const step = (now) => {
    const t = Math.min(1, (now - startTime) / durationMs);
    const eased = 1 - Math.pow(1 - t, 3);
    const val = startVal + delta * eased;
    st.current = val;
    el.textContent = formatter(val);
    if (t < 1) {
      st.rafId = window.requestAnimationFrame(step);
    } else {
      st.current = target;
      st.rafId = 0;
      el.textContent = formatter(target);
    }
  };
  st.rafId = window.requestAnimationFrame(step);
}

export function fmtClock(sec) {
  const s = Math.max(0, Math.floor(Number(sec) || 0));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}`;
}

export function fmtCdShort(sec) {
  const s = Math.max(0, Math.ceil(Number(sec) || 0));
  if (s <= 0) return '';
  if (s < 60) return `${s}`;
  const m = Math.floor(s / 60);
  const r = s % 60;
  if (s >= 180 || r === 0) return `${Math.round(s / 60)}m`;
  return `${m}:${String(r).padStart(2, '0')}`;
}

export function fmtGold(g) {
  const n = Number(g) || 0;
  if (Math.abs(n) >= 1000) {
    return `${(n / 1000).toFixed(1)}K`;
  }
  return `${Math.round(n)}`;
}

export function fmtSignedGold(g) {
  const n = Math.round(Number(g) || 0);
  const sign = n > 0 ? '+' : n < 0 ? '-' : '';
  const abs = Math.abs(n);
  if (abs >= 1000) {
    return `${sign}${(abs / 1000).toFixed(1)}K`;
  }
  return `${sign}${abs}`;
}

/**
 * Clean gold delta formatter: returns '+1.5K' / '-2.1K' / '+450g' / '+0g'.
 * Guarantees callers never emit '+1.5KG'.
 */
export function fmtGoldDelta(g) {
  const n = Math.round(Number(g) || 0);
  const sign = n > 0 ? '+' : n < 0 ? '-' : '+';
  const abs = Math.abs(n);
  if (abs >= 1000) {
    return `${sign}${(abs / 1000).toFixed(1)}K`;
  }
  return `${sign}${abs}g`;
}

export function fmtInt(n) {
  return Math.round(Number(n) || 0).toLocaleString('en-US');
}

export function roleShort(role) {
  const map = {
    TOP: 'TOP',
    JUNGLE: 'JG',
    MIDDLE: 'MID',
    BOTTOM: 'BOT',
    UTILITY: 'SUP',
  };
  return map[String(role || '').toUpperCase()] || String(role || '').slice(0, 3).toUpperCase();
}

export function roleLetter(role) {
  const map = {
    TOP: 'T',
    JUNGLE: 'J',
    MIDDLE: 'M',
    BOTTOM: 'B',
    UTILITY: 'S',
  };
  return map[String(role || '').toUpperCase()] || '?';
}

export function seriesWinNeed(format) {
  const f = String(format || 'BO3').toUpperCase();
  if (f === 'BO5') return 3;
  if (f === 'BO1') return 1;
  return 2;
}

export function drakeCssClass(drakeName) {
  const low = String(drakeName || '').toLowerCase();
  if (low.includes('elder')) return 'elder';
  if (low.includes('infernal') || low.includes('fire')) return 'infernal';
  if (low.includes('mountain') || low.includes('earth')) return 'mountain';
  if (low.includes('ocean') || low.includes('water')) return 'ocean';
  if (low.includes('cloud') || low.includes('air')) return 'cloud';
  if (low.includes('hex')) return 'hextech';
  if (low.includes('chem')) return 'chemtech';
  return 'infernal';
}

export function drakeShortName(drakeName) {
  const low = String(drakeName || '').toLowerCase();
  if (low.includes('elder')) return 'ELDER';
  if (low.includes('mountain') || low.includes('earth')) return 'MTN';
  if (low.includes('infernal') || low.includes('fire')) return 'INF';
  if (low.includes('ocean') || low.includes('water')) return 'OCN';
  if (low.includes('cloud') || low.includes('air')) return 'CLD';
  if (low.includes('hex')) return 'HEX';
  if (low.includes('chem')) return 'CHEM';
  return String(drakeName || 'DRAKE').slice(0, 5).toUpperCase();
}

export function drakeFullName(drakeName) {
  const low = String(drakeName || '').toLowerCase();
  if (low.includes('elder')) return 'ELDER DRAGON';
  if (low.includes('mountain') || low.includes('earth')) return 'MOUNTAIN DRAGON';
  if (low.includes('infernal') || low.includes('fire')) return 'INFERNAL DRAGON';
  if (low.includes('ocean') || low.includes('water')) return 'OCEAN DRAGON';
  if (low.includes('cloud') || low.includes('air')) return 'CLOUD DRAGON';
  if (low.includes('hex')) return 'HEXTECH DRAGON';
  if (low.includes('chem')) return 'CHEMTECH DRAGON';
  const clean = String(drakeName || 'DRAGON').trim().toUpperCase();
  return clean.endsWith('DRAGON') ? clean : `${clean} DRAGON`;
}

/**
 * Strips internal model/brand terms ("Demon", "XElo", "Coachless", and optionally "WPA")
 * from viewer-facing broadcast copy.
 */
export function sanitizeBroadcastText(text, { allowWpa = false } = {}) {
  let s = String(text ?? '');
  s = s.replace(/\bDemon[_\s-]?Drafter\b/gi, '').replace(/\bDemon[_\s-]?Broadcast\b/gi, '').replace(/\bDemon\s+V2\b/gi, '').replace(/\bDemon\b/gi, '');
  s = s.replace(/\bCoachless\s+WPA\b/gi, allowWpa ? 'WPA' : 'Win Prob');
  s = s.replace(/\bCoachless\b/gi, '');
  s = s.replace(/\bXElo\b/gi, 'Rating');
  if (!allowWpa) {
    s = s.replace(/\bWPA\b/gi, 'Win Prob');
  }
  return s.replace(/\s*·\s*·\s*/g, ' · ').replace(/^[\s·\-–]+|[\s·\-–]+$/g, '').replace(/\s{2,}/g, ' ').trim();
}

/**
 * Triggers the 3-blade Worlds Metallic Stinger Wipe (760ms GPU-composited).
 * Auto-upgrades legacy single-.stinger-panel markup on first trigger.
 */
export function triggerStinger(
  layerEl,
  leagueText = 'SHARK GAMING-LIGAEN',
  subText = 'INSTANT REPLAY',
  logoUrl = DEFAULT_LEAGUE_CREST
) {
  if (!layerEl) return;

  if (!layerEl.querySelector('.stinger-blade-core')) {
    layerEl.innerHTML = `
      <div class="stinger-blade stinger-blade-lead"></div>
      <div class="stinger-blade stinger-blade-core">
        <div class="stinger-crest">
          <div class="stinger-crest-emblem">
            <img src="${escapeHtml(logoUrl || DEFAULT_LEAGUE_CREST)}" alt="" onerror="this.style.display='none'">
          </div>
          <div class="stinger-league"></div>
          <div class="stinger-sub"></div>
        </div>
      </div>
      <div class="stinger-blade stinger-blade-trail"></div>
    `;
  }

  const leagueEl = layerEl.querySelector('.stinger-league');
  const subEl = layerEl.querySelector('.stinger-sub');
  const emblemImg = layerEl.querySelector('.stinger-crest-emblem img');
  if (leagueEl) leagueEl.textContent = leagueText || 'SHARK GAMING-LIGAEN';
  if (subEl) subEl.textContent = subText || 'BROADCAST';
  if (emblemImg && logoUrl) emblemImg.src = logoUrl;

  layerEl.classList.remove('active');
  void layerEl.offsetWidth;
  layerEl.classList.add('active');
  window.setTimeout(() => {
    layerEl.classList.remove('active');
  }, 780);
}

/**
 * Resilient WebSocket + REST broadcast client with 2s anti-flicker stale hold.
 */
export class BroadcastClient {
  constructor({ onState, onConnectionChange = null, staleHoldMs = 2000 } = {}) {
    this.onState = onState;
    this.onConnectionChange = onConnectionChange;
    this.staleHoldMs = staleHoldMs;
    this.ws = null;
    this.connected = false;
    this.retryMs = 400;
    this.lastGoodState = null;
    this.lastGoodTs = 0;
    this._closed = false;
  }

  start() {
    this._fetchInitialState();
    this._connect();
  }

  stop() {
    this._closed = true;
    if (this.ws) this.ws.close();
  }

  async _fetchInitialState() {
    try {
      const res = await fetch('/api/state', { cache: 'no-store' });
      if (res.ok) {
        const state = await res.json();
        this._acceptState(state);
      }
    } catch {
      // Server may still be warming up; WS retry will pick up immediately.
    }
  }

  _connect() {
    if (this._closed) return;
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const wsUrl = `${proto}//${window.location.host}/ws/broadcast`;

    try {
      const ws = new WebSocket(wsUrl);
      this.ws = ws;

      ws.addEventListener('open', () => {
        this.connected = true;
        this.retryMs = 400;
        if (this.onConnectionChange) this.onConnectionChange(true);
      });

      ws.addEventListener('message', (ev) => {
        let msg = null;
        try {
          msg = JSON.parse(ev.data);
        } catch (err) {
          console.error('[BroadcastClient] invalid JSON message:', err);
          return;
        }
        if (msg && typeof msg === 'object' && ('frame' in msg || 'draft' in msg || 'slots' in msg)) {
          this._acceptState(msg);
        }
      });

      ws.addEventListener('close', () => {
        this.connected = false;
        if (this.onConnectionChange) this.onConnectionChange(false);
        this._scheduleReconnect();
      });

      ws.addEventListener('error', () => {
        ws.close();
      });
    } catch {
      this._scheduleReconnect();
    }
  }

  _scheduleReconnect() {
    if (this._closed) return;
    const delay = this.retryMs;
    this.retryMs = Math.min(3000, Math.round(this.retryMs * 1.5));
    window.setTimeout(() => this._connect(), delay);
  }

  _acceptState(state) {
    const now = performance.now();
    // Anti-flicker guard: if state lacks players/config transiently while within hold window, merge with last good state
    if (this.lastGoodState && now - this.lastGoodTs < this.staleHoldMs) {
      if (!state.config && this.lastGoodState.config) state.config = this.lastGoodState.config;
      if (!state.frame && this.lastGoodState.frame) state.frame = this.lastGoodState.frame;
    }
    this.lastGoodState = state;
    this.lastGoodTs = now;
    if (this.onState) {
      try {
        this.onState(state);
      } catch (err) {
        console.error('[BroadcastClient] onState render error:', err);
      }
    }
  }

  async sendCommand(action, payload = {}) {
    const body = { action, payload };
    try {
      const res = await fetch('/api/command', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (res.ok) {
        return await res.json();
      }
    } catch {
      // Fallback to WS if open
      if (this.ws && this.ws.readyState === WebSocket.OPEN) {
        this.ws.send(JSON.stringify(body));
        return { ok: true, transport: 'ws' };
      }
    }
    return { ok: false };
  }
}
