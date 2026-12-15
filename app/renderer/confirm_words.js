// Words of a soft confirmation (confirm.request auto_approve: true): it goes ahead by itself when
// the countdown ends unless the user cancels. Sends keep the words the Discord image send always had;
// every other kind says it goes ahead. Shared by the chat tab and the VR panel.
const SEND_KINDS = new Set(['discord', 'discord_image']);

export function softWords(kind) {
  return SEND_KINDS.has(String(kind || ''))
    ? { caption: 'Auto-send', badge: 'send', going: 'sending', now: 'Send now', stamp: 'AUTO-SENT' }
    : { caption: 'Goes ahead', badge: 'go', going: 'going ahead', now: 'Go now', stamp: 'WENT AHEAD' };
}
