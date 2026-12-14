/* ==========================================================================
   Instant Replay HUD Controller (OBS Scene_Replay Browser Source)
   ========================================================================== */

import {
  BroadcastClient,
  featureOn,
  fmtClock,
  renderLeagueCrestHtml,
  triggerStinger,
} from '/ui/shared.js';

const params = new URLSearchParams(window.location.search);
if (params.get('preview') === '1' || params.get('debug') === 'backdrop') {
  document.body.classList.add('debug-backdrop');
}

const el = (id) => document.getElementById(id);
let lastStingerSeq = -1;

function cleanLeagueLabel(raw) {
  const base = String(raw || 'SHARK GAMING-LIGAEN')
    .replace(/\s*[·|-]\s*(instant\s+)?replay\b/gi, '')
    .trim();
  return base || 'SHARK GAMING-LIGAEN';
}

function render(state) {
  const replay = state.replay || {};
  const frame = state.frame || {};
  const config = state.config || {};
  const slots = state.slots || {};

  el('rbClock').textContent = `@ ${fmtClock(replay.fight_timestamp_s || 0)}`;
  const speed = ((replay.speed_pct || 85) / 100).toFixed(2);
  el('rbSpeed').textContent = `${speed}×`;
  el('rbTitle').textContent = replay.title || 'HIGHLIGHT REPLAY';
  el('pipLiveClock').textContent = fmtClock(frame.t_game_s || 0);

  // Deduplicated league header + Shark Gaming-Ligaen crest
  const crestEl = el('rpCrest');
  const crestSig = `${config.league_logo_url || ''}|${config.league_name || ''}`;
  if (crestEl && crestEl.dataset.sig !== crestSig) {
    crestEl.dataset.sig = crestSig;
    crestEl.innerHTML = renderLeagueCrestHtml(config, 'crest');
  }
  const leagueClean = cleanLeagueLabel(config.league_name);
  const matchBits = config.match_label ? ` · ${config.match_label.split('·')[0].trim()}` : ' · PLAYBACK';
  el('rpLeague').textContent = `${leagueClean}${matchBits}`;

  const elapsedS = (replay.elapsed_ms || 0) / 1000;
  const totalS = Math.max(1, (replay.play_window_ms || 14000) / 1000);
  const pct = Math.max(0, Math.min(100, Number(replay.progress_pct ?? (elapsedS / totalS) * 100)));
  el('rpTime').textContent = `${elapsedS.toFixed(1)}s / ${totalS.toFixed(1)}s`;
  el('rpFill').style.width = `${pct.toFixed(1)}%`;

  const isAborted = replay.status === 'aborted' || Boolean(replay.abort_reason);
  const abortEl = el('abortAlert');
  abortEl.classList.toggle('visible', isAborted);
  if (isAborted && replay.abort_reason) {
    abortEl.textContent = `⚡ ${String(replay.abort_reason).toUpperCase()} — RETURNING TO LIVE`;
  }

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

const client = new BroadcastClient({ onState: render });
client.start();
