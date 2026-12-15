// What the desktop window's right-click menu offers. Electron's `context-menu` params go in and menu
// items come out. It needs no Electron, so node can test it: core/tests/test_context_menu.py.
'use strict';

// The text boxes where every edit may be offered. Anything else editable gets Paste only, so a field
// type Chromium might name differently one day can't start offering Copy on a password.
const TEXT_BOXES = new Set(['input-text', 'input-search', 'input-email', 'input-url', 'input-telephone', 'input-number', 'text-area']);
const LINK = /^(https?:|mailto:)/i;
const SEPARATOR = { separator: true };

/** What to offer here: [{action, label, enabled, accelerator?} | {separator: true}]. Empty means no
 *  menu. clipboardHasText is whether a paste would put anything in the box; the params can't say. */
function menuItems(params, clipboardHasText) {
  const p = params || {};
  const can = p.editFlags || {};
  const item = (action, label, enabled, accelerator) => ({ action, label, enabled: !!enabled, accelerator });
  const paste = item('paste', 'Paste', can.canPaste && clipboardHasText, 'CmdOrCtrl+V');
  if (p.formControlType === 'input-password') return p.isEditable ? [paste] : [];
  if (p.isEditable) {
    if (!TEXT_BOXES.has(p.formControlType)) return [paste];
    return [
      item('cut', 'Cut', can.canCut, 'CmdOrCtrl+X'),
      item('copy', 'Copy', can.canCopy, 'CmdOrCtrl+C'),
      paste,
      SEPARATOR,
      item('selectAll', 'Select all', can.canSelectAll, 'CmdOrCtrl+A'),
    ];
  }
  const out = [];
  // canCopy as well as the text: a selection left in a password field never counts
  if (can.canCopy && String(p.selectionText || '').trim()) out.push(item('copy', 'Copy', true, 'CmdOrCtrl+C'));
  if (LINK.test(String(p.linkURL || ''))) out.push(item('copyLink', 'Copy link', true));
  if (p.mediaType === 'image' && p.hasImageContents) out.push(item('copyImage', 'Copy image', true));
  return out;
}

/** The items as a Menu template. wc is the window's webContents; writeText puts a link on the clipboard. */
function menuTemplate(params, clipboardHasText, wc, writeText) {
  const run = {
    cut: () => wc.cut(),
    copy: () => wc.copy(),
    paste: () => wc.paste(),
    selectAll: () => wc.selectAll(),
    copyLink: () => writeText(params.linkURL),
    copyImage: () => wc.copyImageAt(params.x, params.y),
  };
  return menuItems(params, clipboardHasText).map(it => (it.separator ? { type: 'separator' } : {
    label: it.label,
    enabled: it.enabled,
    click: () => run[it.action](),
    // shown beside the label only: the keys themselves stay with Chromium
    ...(it.accelerator ? { accelerator: it.accelerator, registerAccelerator: false } : {}),
  }));
}

module.exports = { menuItems, menuTemplate };
