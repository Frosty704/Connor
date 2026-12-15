// Offscreen card page: draws one card with the real renderer for app/main/cardshot.js. A PNG shows
// what the card says, so buttons and other live controls are left out (opts.compact).
import { renderCard } from '../renderer/cards.js';
import { clear } from '../renderer/dom.js';
import { syncUserModules } from '../renderer/modules/index.js';
import { applyTheme } from '../renderer/theme.js';

const host = document.getElementById('shot');
const IMAGE_WAIT_MS = 6000;

const loaded = img => (img.complete ? Promise.resolve()
  : new Promise(resolve => {
    img.addEventListener('load', resolve, { once: true });
    img.addEventListener('error', resolve, { once: true });
  }));

/** Every image loaded and decoded, or given up on after IMAGE_WAIT_MS. */
async function imagesReady() {
  // a lazy image below the fold would never load in a window nobody scrolls
  const imgs = [...host.querySelectorAll('img')];
  for (const img of imgs) img.loading = 'eager';
  const all = Promise.all(imgs.map(async img => {
    await loaded(img);
    if (img.isConnected && img.naturalWidth) await img.decode().catch(() => {});
  }));
  await Promise.race([all, new Promise(resolve => setTimeout(resolve, IMAGE_WAIT_MS))]);
}

window.__renderCard = async ({ card, width, maxHeight, modules, theme }) => {
  applyTheme(theme);
  if (modules) {
    await syncUserModules(modules.modules, { conn: { port: modules.port, token: modules.token, request: () => Promise.reject(new Error('not connected')), on: () => () => {} }, store: null, toast: null });
  }
  document.documentElement.style.setProperty('--shot-w', `${width}px`);
  clear(host).append(renderCard(card, { compact: true }));
  await Promise.all([document.fonts.load('8px Silkscreen'), document.fonts.ready]);
  await imagesReady();
  await new Promise(requestAnimationFrame);
  return { height: Math.min(maxHeight, Math.ceil(host.getBoundingClientRect().height)) };
};
