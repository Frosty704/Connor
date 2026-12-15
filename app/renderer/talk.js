// Shared Talk-button logic (desktop + VR panel).
// Uses talk.press / talk.release (the core applies hotkeys.talk_mode: hold | toggle | continuous | wake).
// Older cores without those commands fall back to ptt.start/stop/toggle.

export const TALK_HINT = { hold: 'hold to talk', toggle: 'click to toggle', continuous: 'hands-free', wake: 'or say the wake word' };

export function talkMode(settings) {
  return (settings && settings.hotkeys && settings.hotkeys.talk_mode) || 'hold';
}

/** Label + hint for the button given settings and hub state. */
export function talkLabel(settings, state = {}) {
  const mode = talkMode(settings);
  if (mode === 'continuous' && state.continuous) return { label: 'Listening', hint: 'hands-free · click to stop', latched: true };
  if (mode === 'toggle' && state.listening) return { label: 'Listening', hint: 'click to stop', latched: true };
  if (mode === 'wake' && state.wake === 'active') return { label: 'Listening', hint: 'say your request', latched: true };
  return { label: 'Talk', hint: TALK_HINT[mode] || TALK_HINT.hold, latched: false };
}

export function talkController(conn, getSettings) {
  let legacy = false;
  let chain = Promise.resolve();
  const isUnknown = e => /unknown command/i.test((e && e.message) || '');

  async function doPress() {
    if (!legacy) {
      try { await conn.request('talk.press'); return; }
      catch (e) { if (!isUnknown(e)) return; legacy = true; }
    }
    if (talkMode(getSettings()) === 'hold') conn.send('ptt.start'); else conn.send('ptt.toggle');
  }

  async function doRelease() {
    if (!legacy) { await conn.request('talk.release').catch(() => {}); return; }
    if (talkMode(getSettings()) === 'hold') conn.send('ptt.stop');
  }

  // release always runs after its press resolved, so fallback detection can't race
  return {
    press() { chain = chain.then(doPress, doPress); return chain; },
    release() { chain = chain.then(doRelease, doRelease); return chain; },
  };
}
