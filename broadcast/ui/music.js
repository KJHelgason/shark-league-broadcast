/* ==========================================================================
   Crossfading Broadcast Music Engine (OBS Browser Source: /music)
   - Dual-deck HTML5 <audio> engine with smooth 1.5s crossfades & 0.8s fade-outs
   - Automatic bucket switching (break / draft / postgame / silver_scrapes / none)
   - Shuffled non-repeating playback, seamless single-track looping, skip_seq
   - Optional direct-audio or YouTube IFrame fallback URLs when folders are empty
   - Reports clean Now Playing title back to Companion Deck via music_control
   ========================================================================== */

import { BroadcastClient } from '/ui/shared.js';

const params = new URLSearchParams(window.location.search);
if (params.get('debug') === '1' || params.get('preview') === '1') {
  document.body.classList.add('debug-mode');
}

const el = (id) => document.getElementById(id);
const deckA = el('deckA');
const deckB = el('deckB');
const decks = [deckA, deckB];

const CROSSFADE_MS = 1500;
const SKIP_FADE_MS = 450;
const FADEOUT_MS = 800;
const VOL_SMOOTH_MS = 120;

let activeDeckIdx = 0;
let activeBucket = 'none';
let activeTrackUrl = '';
let activeMode = 'none'; // 'none' | 'audio' | 'youtube'
let lastSkipSeq = -1;
let lastReportedTitle = null;
let targetVolume = 0.35;
let isMutedOrOff = true;
let latestMusicState = null;

const deckRamps = new WeakMap();
const shuffleQueues = new Map();
const lastPlayedByBucket = new Map();

// YouTube IFrame API lazy state
let ytApiLoading = false;
let ytApiReady = false;
let ytPlayer = null;
let ytActiveKey = '';
let ytPendingSpec = null;
let ytVolRampId = 0;
let ytCurrentVol = 0;

function updateDebug(bucket, track) {
  if (el('dpBucket')) el('dpBucket').textContent = String(bucket || 'STANDBY').toUpperCase();
  if (el('dpTrack')) el('dpTrack').textContent = track || 'Silent';
}

function clamp01(v) {
  const n = Number(v);
  if (!Number.isFinite(n)) return 0;
  return Math.max(0, Math.min(1, n));
}

function humanizeTrackTitle(url, fallbackBucket = '') {
  if (!url) return '';
  try {
    const clean = decodeURIComponent(String(url).split('?')[0].split('#')[0]);
    const base = clean.split('/').pop() || clean;
    const noExt = base.replace(/\.(mp3|wav|ogg|m4a|flac|aac|opus)$/i, '');
    const spaced = noExt.replace(/[_-]+/g, ' ').replace(/\s+/g, ' ').trim();
    if (!spaced) return fallbackBucket ? `${fallbackBucket} track` : 'Broadcast Track';
    return spaced.replace(/\b\w/g, (ch) => ch.toUpperCase());
  } catch {
    return fallbackBucket ? `${fallbackBucket} track` : 'Broadcast Track';
  }
}

function parseYouTubeUrl(rawUrl) {
  if (!rawUrl || typeof rawUrl !== 'string') return null;
  const s = rawUrl.trim();
  if (!/youtube\.com|youtu\.be/i.test(s)) return null;
  try {
    const u = new URL(s);
    const listId = u.searchParams.get('list') || '';
    let videoId = u.searchParams.get('v') || '';
    if (!videoId && /youtu\.be$/i.test(u.hostname)) {
      videoId = u.pathname.replace(/^\/+/, '').split('/')[0] || '';
    }
    if (!videoId && u.pathname.includes('/embed/')) {
      videoId = u.pathname.split('/embed/')[1]?.split('/')[0] || '';
    }
    if (!videoId && !listId) return null;
    return { videoId, listId, key: `${videoId}|${listId}` };
  } catch {
    return null;
  }
}

function rampAudioDeck(audioEl, toVol, durationMs, { pauseAtZero = false } = {}) {
  if (!audioEl) return;
  const prev = deckRamps.get(audioEl);
  if (prev) window.cancelAnimationFrame(prev);

  const endVol = clamp01(toVol);
  const startVol = clamp01(audioEl.volume);

  if (durationMs <= 16 || Math.abs(endVol - startVol) < 0.004) {
    audioEl.volume = endVol;
    if (pauseAtZero && endVol <= 0.001) {
      try { audioEl.pause(); } catch {}
    }
    deckRamps.delete(audioEl);
    return;
  }

  const startTs = performance.now();
  const step = (now) => {
    const t = Math.min(1, (now - startTs) / durationMs);
    const eased = t < 0.5 ? 2 * t * t : 1 - Math.pow(-2 * t + 2, 2) / 2;
    audioEl.volume = clamp01(startVol + (endVol - startVol) * eased);
    if (t < 1) {
      const id = window.requestAnimationFrame(step);
      deckRamps.set(audioEl, id);
    } else {
      deckRamps.delete(audioEl);
      if (pauseAtZero && endVol <= 0.001) {
        try { audioEl.pause(); } catch {}
      }
    }
  };
  const id = window.requestAnimationFrame(step);
  deckRamps.set(audioEl, id);
}

function rampYouTubeVolume(toVol, durationMs, { pauseAtZero = false } = {}) {
  if (ytVolRampId) {
    window.cancelAnimationFrame(ytVolRampId);
    ytVolRampId = 0;
  }
  if (!ytPlayer || typeof ytPlayer.setVolume !== 'function') return;

  const endPct = Math.round(clamp01(toVol) * 100);
  const startPct = Math.round(clamp01(ytCurrentVol) * 100);

  if (durationMs <= 16 || Math.abs(endPct - startPct) <= 1) {
    ytCurrentVol = endPct / 100;
    try {
      ytPlayer.setVolume(endPct);
      if (endPct > 0 && typeof ytPlayer.unMute === 'function') ytPlayer.unMute();
      if (pauseAtZero && endPct <= 0 && typeof ytPlayer.pauseVideo === 'function') ytPlayer.pauseVideo();
    } catch {}
    return;
  }

  const startTs = performance.now();
  const step = (now) => {
    const t = Math.min(1, (now - startTs) / durationMs);
    const val = startPct + (endPct - startPct) * t;
    ytCurrentVol = val / 100;
    try {
      ytPlayer.setVolume(Math.round(val));
      if (val > 0 && typeof ytPlayer.unMute === 'function') ytPlayer.unMute();
    } catch {}
    if (t < 1) {
      ytVolRampId = window.requestAnimationFrame(step);
    } else {
      ytVolRampId = 0;
      if (pauseAtZero && endPct <= 0) {
        try { ytPlayer.pauseVideo(); } catch {}
      }
    }
  };
  ytVolRampId = window.requestAnimationFrame(step);
}

function ensureYouTubePlayer(spec) {
  ytPendingSpec = spec;
  if (ytApiReady && window.YT && window.YT.Player) {
    applyYouTubeSpec(spec);
    return;
  }
  if (ytApiLoading) return;
  ytApiLoading = true;
  const prevReady = window.onYouTubeIframeAPIReady;
  window.onYouTubeIframeAPIReady = () => {
    ytApiReady = true;
    if (typeof prevReady === 'function') prevReady();
    if (ytPendingSpec) applyYouTubeSpec(ytPendingSpec);
  };
  const tag = document.createElement('script');
  tag.src = 'https://www.youtube.com/iframe_api';
  tag.async = true;
  document.head.appendChild(tag);
}

function applyYouTubeSpec(spec) {
  if (!spec || !window.YT || !window.YT.Player) return;
  const targetVol = isMutedOrOff ? 0 : targetVolume;

  if (!ytPlayer) {
    const playerVars = {
      autoplay: 1,
      controls: 0,
      disablekb: 1,
      enablejsapi: 1,
      loop: 1,
      playsinline: 1,
      rel: 0,
    };
    if (spec.listId) {
      playerVars.listType = 'playlist';
      playerVars.list = spec.listId;
    } else if (spec.videoId) {
      playerVars.playlist = spec.videoId;
    }
    ytActiveKey = spec.key;
    ytPlayer = new window.YT.Player('ytHost', {
      width: '200',
      height: '120',
      videoId: spec.videoId || undefined,
      playerVars,
      events: {
        onReady: (ev) => {
          ytCurrentVol = 0;
          try {
            ev.target.setVolume(0);
            if (!isMutedOrOff && activeMode === 'youtube') {
              ev.target.unMute();
              ev.target.playVideo();
              rampYouTubeVolume(targetVolume, CROSSFADE_MS);
            } else {
              ev.target.pauseVideo();
            }
          } catch {}
        },
        onStateChange: (ev) => {
          if (ev.data === window.YT.PlayerState.ENDED && activeMode === 'youtube' && !isMutedOrOff) {
            try { ev.target.playVideo(); } catch {}
          }
        },
      },
    });
    return;
  }

  if (ytActiveKey !== spec.key) {
    ytActiveKey = spec.key;
    try {
      if (spec.listId) {
        ytPlayer.loadPlaylist({ list: spec.listId, listType: 'playlist' });
      } else if (spec.videoId) {
        ytPlayer.loadVideoById(spec.videoId);
      }
      ytCurrentVol = 0;
      ytPlayer.setVolume(0);
      if (targetVol > 0) {
        ytPlayer.unMute();
        rampYouTubeVolume(targetVol, CROSSFADE_MS);
      }
    } catch {}
  } else if (targetVol > 0) {
    try {
      ytPlayer.playVideo();
      rampYouTubeVolume(targetVol, CROSSFADE_MS);
    } catch {}
  }
}

function stopYouTube(fadeMs = FADEOUT_MS) {
  ytPendingSpec = null;
  if (ytPlayer) {
    rampYouTubeVolume(0, fadeMs, { pauseAtZero: true });
  }
}

function nextShuffledTrack(bucket, list) {
  if (!Array.isArray(list) || !list.length) return '';
  if (list.length === 1) return list[0];

  let q = shuffleQueues.get(bucket);
  const validSet = new Set(list);
  if (!Array.isArray(q)) {
    q = [];
  } else {
    q = q.filter((u) => validSet.has(u));
  }

  if (!q.length) {
    q = [...list];
    for (let i = q.length - 1; i > 0; i -= 1) {
      const j = Math.floor(Math.random() * (i + 1));
      [q[i], q[j]] = [q[j], q[i]];
    }
    const last = lastPlayedByBucket.get(bucket);
    if (last && q.length > 1 && q[0] === last) {
      [q[0], q[q.length - 1]] = [q[q.length - 1], q[0]];
    }
  }

  const pick = q.shift();
  shuffleQueues.set(bucket, q);
  lastPlayedByBucket.set(bucket, pick);
  return pick;
}

function reportTrack(title) {
  const clean = String(title || '').trim();
  if (clean === lastReportedTitle) return;
  lastReportedTitle = clean;
  client.sendCommand('music_control', { report_track: clean }).catch(() => {});
}

function startAudioTrack(url, bucket, { fadeMs = CROSSFADE_MS, singleTrackLoop = false } = {}) {
  stopYouTube(Math.min(fadeMs, FADEOUT_MS));

  const outDeck = decks[activeDeckIdx];
  const nextIdx = activeDeckIdx === 0 ? 1 : 0;
  const inDeck = decks[nextIdx];

  activeDeckIdx = nextIdx;
  activeMode = 'audio';
  activeTrackUrl = url;

  inDeck.loop = Boolean(singleTrackLoop);
  inDeck.volume = 0;
  inDeck.src = url;
  inDeck.currentTime = 0;

  const title = humanizeTrackTitle(url, bucket);
  updateDebug(bucket, title);
  reportTrack(title);

  const playPromise = inDeck.play();
  if (playPromise && typeof playPromise.then === 'function') {
    playPromise
      .then(() => {
        if (activeDeckIdx === nextIdx && activeMode === 'audio' && !isMutedOrOff) {
          rampAudioDeck(inDeck, targetVolume, fadeMs);
        }
      })
      .catch(() => {
        // OBS CEF autoplays cleanly; browser preview may require gesture
      });
  } else if (!isMutedOrOff) {
    rampAudioDeck(inDeck, targetVolume, fadeMs);
  }

  if (outDeck && !outDeck.paused) {
    rampAudioDeck(outDeck, 0, fadeMs, { pauseAtZero: true });
  }
}

function fadeOutAll(fadeMs = FADEOUT_MS) {
  activeMode = 'none';
  activeTrackUrl = '';
  for (const d of decks) {
    if (!d.paused || d.volume > 0) {
      rampAudioDeck(d, 0, fadeMs, { pauseAtZero: true });
    }
  }
  stopYouTube(fadeMs);
  updateDebug('SILENT', 'Faded out');
  reportTrack('');
}

function playBucket(bucket, music, { fadeMs = CROSSFADE_MS, forceNewTrack = false } = {}) {
  if (!bucket || bucket === 'none') {
    fadeOutAll(FADEOUT_MS);
    return;
  }
  const tracksMap = music.tracks || {};
  const fallbacks = music.fallback_urls || {};
  const list = Array.isArray(tracksMap[bucket]) ? tracksMap[bucket].filter(Boolean) : [];

  if (list.length > 0) {
    const trackUrl =
      !forceNewTrack && activeMode === 'audio' && activeTrackUrl && list.includes(activeTrackUrl)
        ? activeTrackUrl
        : nextShuffledTrack(bucket, list);
    if (trackUrl !== activeTrackUrl || activeMode !== 'audio' || decks[activeDeckIdx].paused) {
      startAudioTrack(trackUrl, bucket, { fadeMs, singleTrackLoop: list.length === 1 });
    }
    return;
  }

  const fbUrl = String(fallbacks[bucket] || '').trim();
  if (!fbUrl) {
    fadeOutAll(FADEOUT_MS);
    return;
  }

  const ytSpec = parseYouTubeUrl(fbUrl);
  if (ytSpec) {
    for (const d of decks) {
      if (!d.paused) rampAudioDeck(d, 0, Math.min(fadeMs, FADEOUT_MS), { pauseAtZero: true });
    }
    activeMode = 'youtube';
    activeTrackUrl = fbUrl;
    const ytLabel = `YouTube (${bucket.replace(/_/g, ' ').toUpperCase()})`;
    updateDebug(bucket, ytLabel);
    reportTrack(ytLabel);
    ensureYouTubePlayer(ytSpec);
    return;
  }

  // Direct fallback audio URL (.mp3 / .ogg / .wav / .m4a)
  if (fbUrl !== activeTrackUrl || activeMode !== 'audio' || decks[activeDeckIdx].paused) {
    startAudioTrack(fbUrl, bucket, { fadeMs, singleTrackLoop: true });
  }
}

// Wire auto-advance & error skip on both decks
decks.forEach((d, idx) => {
  d.addEventListener('ended', () => {
    if (idx !== activeDeckIdx || activeMode !== 'audio' || isMutedOrOff || !latestMusicState) return;
    if (d.loop) return;
    playBucket(activeBucket, latestMusicState, { fadeMs: SKIP_FADE_MS, forceNewTrack: true });
  });
  d.addEventListener('error', () => {
    if (idx !== activeDeckIdx || activeMode !== 'audio') return;
    d.volume = 0;
    try { d.pause(); } catch {}
  });
});

function render(state) {
  const music = state.music || {};
  latestMusicState = music;

  const enabled = music.enabled !== false;
  const muted = Boolean(music.muted);
  const nextBucket = enabled ? String(music.active_bucket || 'none') : 'none';
  const nextVol = clamp01(music.volume ?? 0.35);
  const nextSilent = !enabled || muted || nextBucket === 'none';

  const prevVol = targetVolume;
  const prevSilent = isMutedOrOff;
  const prevBucket = activeBucket;

  targetVolume = nextVol;
  isMutedOrOff = nextSilent;
  activeBucket = nextBucket;

  const skipSeq = Number(music.skip_seq || 0);
  const skipTriggered = lastSkipSeq !== -1 && skipSeq !== lastSkipSeq;
  lastSkipSeq = skipSeq;

  if (nextSilent) {
    if (!prevSilent || activeMode !== 'none') {
      fadeOutAll(FADEOUT_MS);
    }
    return;
  }

  // Unmuted / entering an active bucket or bucket switched
  if (prevSilent || nextBucket !== prevBucket || activeMode === 'none') {
    playBucket(nextBucket, music, { fadeMs: CROSSFADE_MS, forceNewTrack: nextBucket !== prevBucket });
    return;
  }

  // Manual Skip button pressed in Companion
  if (skipTriggered) {
    if (activeMode === 'youtube' && ytPlayer && typeof ytPlayer.nextVideo === 'function') {
      try { ytPlayer.nextVideo(); } catch {}
    } else {
      playBucket(nextBucket, music, { fadeMs: SKIP_FADE_MS, forceNewTrack: true });
    }
    return;
  }

  // Real-time volume slider update
  if (Math.abs(nextVol - prevVol) >= 0.005) {
    if (activeMode === 'audio') {
      rampAudioDeck(decks[activeDeckIdx], nextVol, VOL_SMOOTH_MS);
    } else if (activeMode === 'youtube') {
      rampYouTubeVolume(nextVol, VOL_SMOOTH_MS);
    }
  }
}

const client = new BroadcastClient({ onState: render });
client.start();
