/* ==========================================================================
   Studio-Mastered Broadcast Sound Effects Engine (/sfx -> OBS Audio_SFX)
   - Dedicated transparent 320x80 OBS Browser Source (reroute_audio: true)
   - Web Audio API Mastering Chain: GainNode -> DynamicsCompressorNode
     (threshold -8 dB, ratio 8:1, attack 3ms, release 150ms) -> destination
   - Seq-deduped event playback (skips pre-hydration history on page load)
   - Plays cached CommunityDragon VO (/api/vo/pick|ban/<key>) + studio SFX
   ========================================================================== */

import { BroadcastClient, champKey, featureOn } from '/ui/shared.js';

const params = new URLSearchParams(window.location.search);
if (params.get('preview') === '1' || params.get('debug') === 'backdrop') {
  document.body.classList.add('preview-mode');
}

const el = (id) => document.getElementById(id);

let audioCtx = null;
let masterGain = null;
let limiter = null;
let noiseBuffer = null;
let voFallbackAudio = null;

let hydrated = false;
let lastSeq = -1;
let sfxVolume = 0.75;
let sfxMuted = false;
let draftVoEnabled = true;
let draftVoVolume = 0.7;

function ensureMasterChain() {
  if (!audioCtx) {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return null;
    try {
      audioCtx = new Ctx();
      masterGain = audioCtx.createGain();
      limiter = audioCtx.createDynamicsCompressor();
      limiter.threshold.setValueAtTime(-8, audioCtx.currentTime);
      limiter.knee.setValueAtTime(6, audioCtx.currentTime);
      limiter.ratio.setValueAtTime(8, audioCtx.currentTime);
      limiter.attack.setValueAtTime(0.003, audioCtx.currentTime);
      limiter.release.setValueAtTime(0.15, audioCtx.currentTime);

      masterGain.connect(limiter);
      limiter.connect(audioCtx.destination);
      applyMasterGain();
    } catch {
      return null;
    }
  }
  if (audioCtx.state === 'suspended') {
    audioCtx.resume().catch(() => {});
  }
  return audioCtx;
}

function applyMasterGain() {
  if (!audioCtx || !masterGain) return;
  const target = sfxMuted ? 0 : Math.max(0, Math.min(1, Number(sfxVolume ?? 0.75)));
  try {
    masterGain.gain.setTargetAtTime(target, audioCtx.currentTime, 0.02);
  } catch {
    masterGain.gain.value = target;
  }
}

function getNoiseBuffer(ctx) {
  if (noiseBuffer && noiseBuffer.sampleRate === ctx.sampleRate) return noiseBuffer;
  const len = Math.floor(ctx.sampleRate * 1.2);
  const buf = ctx.createBuffer(1, len, ctx.sampleRate);
  const data = buf.getChannelData(0);
  for (let i = 0; i < len; i += 1) {
    data[i] = Math.random() * 2 - 1;
  }
  noiseBuffer = buf;
  return buf;
}

/* ==========================================================================
   SYNTHESIS PRIMITIVES (Warm, Clean, Studio-Balanced — Zero Clipping)
   ========================================================================== */
function tone(ctx, { type = 'sine', freqStart = 440, freqEnd = null, start = 0, dur = 0.25, gain = 0.25, attack = 0.008, filterHz = null }) {
  const t0 = ctx.currentTime + start;
  const osc = ctx.createOscillator();
  const g = ctx.createGain();
  osc.type = type;
  osc.frequency.setValueAtTime(freqStart, t0);
  if (freqEnd != null && freqEnd !== freqStart) {
    osc.frequency.exponentialRampToValueAtTime(Math.max(20, freqEnd), t0 + dur);
  }

  g.gain.setValueAtTime(0.0001, t0);
  g.gain.linearRampToValueAtTime(gain, t0 + Math.min(attack, dur * 0.4));
  g.gain.exponentialRampToValueAtTime(0.0001, t0 + dur);

  if (filterHz) {
    const flt = ctx.createBiquadFilter();
    flt.type = 'lowpass';
    flt.frequency.setValueAtTime(filterHz, t0);
    osc.connect(flt);
    flt.connect(g);
  } else {
    osc.connect(g);
  }
  g.connect(masterGain);
  osc.start(t0);
  osc.stop(t0 + dur + 0.02);
}

function noiseSwoosh(ctx, { fStart = 300, fEnd = 1800, q = 1.6, start = 0, dur = 0.32, gain = 0.22 }) {
  const t0 = ctx.currentTime + start;
  const src = ctx.createBufferSource();
  src.buffer = getNoiseBuffer(ctx);
  const flt = ctx.createBiquadFilter();
  flt.type = 'bandpass';
  flt.Q.setValueAtTime(q, t0);
  flt.frequency.setValueAtTime(fStart, t0);
  flt.frequency.exponentialRampToValueAtTime(Math.max(40, fEnd), t0 + dur);

  const g = ctx.createGain();
  g.gain.setValueAtTime(0.0001, t0);
  g.gain.linearRampToValueAtTime(gain, t0 + dur * 0.35);
  g.gain.exponentialRampToValueAtTime(0.0001, t0 + dur);

  src.connect(flt);
  flt.connect(g);
  g.connect(masterGain);
  src.start(t0);
  src.stop(t0 + dur + 0.03);
}

async function playChampionVo(rawChamp, kind = 'pick') {
  if (sfxMuted || !draftVoEnabled || draftVoVolume <= 0.01) return;
  const key = champKey(rawChamp);
  if (!key) return;
  const url = `/api/vo/${kind === 'ban' ? 'ban' : 'pick'}/${encodeURIComponent(key)}`;
  const ctx = ensureMasterChain();
  const vol = Math.max(0, Math.min(1, Number(draftVoVolume ?? 0.7)));

  if (ctx) {
    try {
      const res = await fetch(url, { cache: 'force-cache' });
      if (!res.ok) return;
      const arr = await res.arrayBuffer();
      const decoded = await ctx.decodeAudioData(arr);
      const src = ctx.createBufferSource();
      const g = ctx.createGain();
      g.gain.setValueAtTime(vol, ctx.currentTime);
      src.buffer = decoded;
      src.connect(g);
      g.connect(limiter);
      src.start();
      return;
    } catch {
      // Fall back to HTML5 Audio element if browser doesn't decode OGG via WebAudio
    }
  }

  try {
    if (!voFallbackAudio) voFallbackAudio = new Audio();
    voFallbackAudio.pause();
    voFallbackAudio.currentTime = 0;
    voFallbackAudio.volume = vol;
    voFallbackAudio.src = url;
    const p = voFallbackAudio.play();
    if (p && typeof p.catch === 'function') p.catch(() => {});
  } catch {
    // Gracefully ignore autoplay/offline failures
  }
}

/* ==========================================================================
   BROADCAST SFX LIBRARY (All 18 Worlds Event Cues)
   ========================================================================== */
function playSfxEvent(ev) {
  const kind = String(ev?.kind || '').toLowerCase();
  if (!kind) return;

  const debugEl = el('sfxLastEvent');
  if (debugEl) {
    debugEl.textContent = `#${ev.seq ?? 0} · ${kind}${ev.champ_key ? ` (${ev.champ_key})` : ev.label ? ` (${ev.label})` : ''}`;
  }

  if (sfxMuted) return;
  const ctx = ensureMasterChain();
  if (!ctx) return;

  switch (kind) {
    case 'draft_pick':
      tone(ctx, { type: 'sine', freqStart: 138, freqEnd: 52, dur: 0.28, gain: 0.34 });
      tone(ctx, { type: 'triangle', freqStart: 523.25, freqEnd: 523.25, start: 0.02, dur: 0.24, gain: 0.16 });
      tone(ctx, { type: 'sine', freqStart: 783.99, freqEnd: 783.99, start: 0.04, dur: 0.30, gain: 0.12 });
      if (ev.champ_key) playChampionVo(ev.champ_key, 'pick');
      break;

    case 'draft_ban':
      tone(ctx, { type: 'triangle', freqStart: 165, freqEnd: 48, dur: 0.24, gain: 0.32 });
      noiseSwoosh(ctx, { fStart: 900, fEnd: 220, q: 2.2, dur: 0.14, gain: 0.18 });
      if (ev.champ_key) playChampionVo(ev.champ_key, 'ban');
      break;

    case 'draft_swap':
      tone(ctx, { type: 'triangle', freqStart: 587.33, dur: 0.15, gain: 0.18 });
      tone(ctx, { type: 'triangle', freqStart: 880, start: 0.11, dur: 0.22, gain: 0.20 });
      break;

    case 'draft_complete':
      [130.81, 196.0, 293.66, 329.63, 392.0].forEach((f, idx) => {
        tone(ctx, { type: idx < 2 ? 'sawtooth' : 'triangle', freqStart: f, start: idx * 0.04, dur: 0.85, attack: 0.08, gain: idx < 2 ? 0.10 : 0.12, filterHz: 1400 });
      });
      break;

    case 'stinger_in':
      noiseSwoosh(ctx, { fStart: 280, fEnd: 1900, q: 1.4, dur: 0.30, gain: 0.26 });
      tone(ctx, { type: 'sine', freqStart: 105, freqEnd: 42, start: 0.12, dur: 0.32, gain: 0.38 });
      break;

    case 'stinger_out':
      noiseSwoosh(ctx, { fStart: 1600, fEnd: 280, q: 1.5, dur: 0.28, gain: 0.22 });
      tone(ctx, { type: 'sine', freqStart: 88, freqEnd: 48, start: 0.06, dur: 0.24, gain: 0.28 });
      break;

    case 'scene_transition':
      noiseSwoosh(ctx, { fStart: 380, fEnd: 920, q: 1.2, dur: 0.22, gain: 0.11 });
      break;

    case 'first_blood':
      tone(ctx, { type: 'sawtooth', freqStart: 110, freqEnd: 98, dur: 0.42, gain: 0.22, filterHz: 680 });
      tone(ctx, { type: 'sawtooth', freqStart: 164.81, freqEnd: 146.83, dur: 0.42, gain: 0.18, filterHz: 920 });
      tone(ctx, { type: 'sine', freqStart: 95, freqEnd: 44, dur: 0.28, gain: 0.34 });
      break;

    case 'multikill': {
      const streak = Math.max(2, Math.min(5, Number(ev.streak || 2)));
      const notes = [523.25, 659.25, 783.99, 1046.5, 1318.51].slice(0, streak);
      notes.forEach((f, idx) => {
        tone(ctx, { type: 'triangle', freqStart: f, start: idx * 0.08, dur: 0.30 + (streak >= 5 ? 0.25 : 0), gain: 0.18 + idx * 0.02 });
      });
      if (streak >= 4) {
        tone(ctx, { type: 'sine', freqStart: 120, freqEnd: 52, start: 0, dur: 0.38, gain: 0.32 });
      }
      if (streak >= 5) {
        [130.81, 196.0, 261.63, 392.0].forEach((f) => {
          tone(ctx, { type: 'sawtooth', freqStart: f, start: 0.34, dur: 0.95, attack: 0.04, gain: 0.12, filterHz: 1800 });
        });
      }
      break;
    }

    case 'objective_steal':
      tone(ctx, { type: 'sawtooth', freqStart: 220, freqEnd: 660, dur: 0.22, gain: 0.16, filterHz: 1400 });
      tone(ctx, { type: 'sine', freqStart: 135, freqEnd: 46, start: 0.20, dur: 0.42, gain: 0.40 });
      tone(ctx, { type: 'triangle', freqStart: 880, start: 0.22, dur: 0.34, gain: 0.20 });
      break;

    case 'baron_secured':
      [73.42, 110.0, 146.83, 220.0].forEach((f) => {
        tone(ctx, { type: 'sawtooth', freqStart: f, dur: 0.90, attack: 0.05, gain: 0.13, filterHz: 750 });
      });
      tone(ctx, { type: 'sine', freqStart: 92, freqEnd: 42, dur: 0.48, gain: 0.36 });
      break;

    case 'elder_secured':
    case 'soul_secured':
      [98.0, 146.83, 196.0, 246.94, 392.0].forEach((f, idx) => {
        tone(ctx, { type: idx < 2 ? 'sawtooth' : 'triangle', freqStart: f, start: idx * 0.03, dur: 0.95, attack: 0.05, gain: 0.12, filterHz: 1600 });
      });
      break;

    case 'ace':
      [130.81, 196.0, 261.63, 329.63, 523.25].forEach((f, idx) => {
        tone(ctx, { type: 'triangle', freqStart: f, start: idx * 0.04, dur: 0.85, attack: 0.03, gain: 0.15 });
      });
      tone(ctx, { type: 'sine', freqStart: 110, freqEnd: 48, dur: 0.42, gain: 0.35 });
      break;

    case 'objective_spawn_alert':
      tone(ctx, { type: 'sine', freqStart: 740, dur: 0.36, gain: 0.16 });
      tone(ctx, { type: 'sine', freqStart: 1108.73, start: 0.06, dur: 0.28, gain: 0.09 });
      break;

    case 'inhib_respawning_soon':
      tone(ctx, { type: 'sine', freqStart: 880, dur: 0.24, gain: 0.14 });
      tone(ctx, { type: 'sine', freqStart: 1318.51, start: 0.09, dur: 0.28, gain: 0.13 });
      break;

    case 'lower_third_in':
      noiseSwoosh(ctx, { fStart: 600, fEnd: 1600, q: 2.0, dur: 0.16, gain: 0.08 });
      break;

    case 'game_victory':
      tone(ctx, { type: 'sine', freqStart: 115, freqEnd: 46, dur: 0.48, gain: 0.36 });
      [146.83, 220.0, 293.66, 369.99, 440.0, 659.25].forEach((f, idx) => {
        tone(ctx, { type: idx < 2 ? 'sawtooth' : 'triangle', freqStart: f, start: 0.05 + idx * 0.03, dur: 1.1, attack: 0.06, gain: 0.11, filterHz: 1900 });
      });
      break;

    case 'break_countdown_10s':
      tone(ctx, { type: 'sine', freqStart: 440, dur: 0.22, gain: 0.14 });
      tone(ctx, { type: 'sine', freqStart: 554.37, start: 0.16, dur: 0.32, gain: 0.15 });
      break;

    default:
      tone(ctx, { type: 'triangle', freqStart: 520, dur: 0.18, gain: 0.14 });
      break;
  }
}

function render(state) {
  const cfg = state.config || {};
  sfxVolume = Number(state.sfx_volume ?? 0.75);
  sfxMuted = Boolean(state.sfx_muted);
  draftVoEnabled = featureOn(cfg, 'draft_voice_lines');
  draftVoVolume = Number(cfg.draft_vo_volume ?? 0.7);
  applyMasterGain();

  const volEl = el('sfxVolBadge');
  if (volEl) {
    volEl.textContent = sfxMuted ? 'MUTED' : `${Math.round(Math.max(0, Math.min(1, sfxVolume)) * 100)}%`;
  }

  const events = Array.isArray(state.sfx_events) ? state.sfx_events : [];
  if (!hydrated) {
    hydrated = true;
    for (const ev of events) {
      const s = Number(ev?.seq ?? -1);
      if (s > lastSeq) lastSeq = s;
    }
    return;
  }

  const pending = events
    .filter((ev) => ev && Number(ev.seq ?? -1) > lastSeq)
    .sort((a, b) => Number(a.seq) - Number(b.seq));

  for (const ev of pending) {
    lastSeq = Number(ev.seq);
    playSfxEvent(ev);
  }
}

const client = new BroadcastClient({ onState: render });
client.start();
