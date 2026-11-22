// Modal, Drawer, and the root-level host for confirm/prompt dialogs, popup menus and toasts.
import { html, useEffect, useLayoutEffect, useReducer, useRef, useState } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { Button, IconButton, cx } from './ui.js';

const FOCUSABLE = 'a[href],button:not([disabled]),textarea:not([disabled]),input:not([disabled]),select:not([disabled]),[tabindex]:not([tabindex="-1"])';

/** Focus the dialog on open, trap Tab inside, close on Escape, restore focus on close. */
function useDialog(onClose) {
  const ref = useRef(null);
  const closeRef = useRef(onClose);
  closeRef.current = onClose;
  useEffect(() => {
    const el = ref.current;
    if (!el) return undefined;
    const prev = document.activeElement;
    const list = () => Array.from(el.querySelectorAll(FOCUSABLE)).filter((n) => n.getClientRects().length > 0);
    const first = el.querySelector('[data-autofocus]') || list()[0] || el;
    try { first.focus({ preventScroll: true }); } catch (e) { /* ignore */ }
    const onKey = (e) => {
      if (e.key === 'Escape') {
        e.stopPropagation();
        e.preventDefault();
        if (closeRef.current) closeRef.current();
      } else if (e.key === 'Tab') {
        const items = list();
        if (!items.length) { e.preventDefault(); return; }
        const a = items[0];
        const z = items[items.length - 1];
        if (e.shiftKey && (document.activeElement === a || document.activeElement === el)) { e.preventDefault(); z.focus(); }
        else if (!e.shiftKey && document.activeElement === z) { e.preventDefault(); a.focus(); }
      }
    };
    el.addEventListener('keydown', onKey);
    return () => {
      el.removeEventListener('keydown', onKey);
      if (prev && prev.focus && document.contains(prev)) {
        try { prev.focus({ preventScroll: true }); } catch (e) { /* ignore */ }
      }
    };
  }, []);
  return ref;
}

export function Modal({ title, onClose, children, footer, size = 'md', class: cls }) {
  const ref = useDialog(onClose);
  return html`<div class="overlay" onMouseDown=${(e) => { if (e.target === e.currentTarget) onClose(); }}>
    <div class=${cx('modal', `modal-${size}`, cls)} role="dialog" aria-modal="true" aria-label=${title} tabindex="-1" ref=${ref}>
      <header class="modal-head">
        <h2 class="modal-title">${title}</h2>
        <${IconButton} icon="x" label="Close" onClick=${onClose} />
      </header>
      <div class="modal-body">${children}</div>
      ${footer ? html`<footer class="modal-foot">${footer}</footer>` : null}
    </div>
  </div>`;
}

export function Drawer({ title, header, onClose, children, footer, side = 'right', size = 'md', class: cls, label }) {
  const ref = useDialog(onClose);
  return html`<div class="overlay overlay-drawer" onMouseDown=${(e) => { if (e.target === e.currentTarget) onClose(); }}>
    <div class=${cx('drawer', `drawer-${side}`, `drawer-${size}`, cls)} role="dialog" aria-modal="true"
      aria-label=${label || title} tabindex="-1" ref=${ref}>
      <header class="drawer-head">
        ${header || html`<h2 class="modal-title">${title}</h2>`}
        <${IconButton} icon="x" label="Close" onClick=${onClose} class="drawer-close" />
      </header>
      <div class="drawer-body">${children}</div>
      ${footer ? html`<footer class="drawer-foot">${footer}</footer>` : null}
    </div>
  </div>`;
}

// ---- root-level host ------------------------------------------------------
const host = { dialogs: [], menu: null, toasts: [], update: null };
let uid = 0;
const bump = () => { if (host.update) host.update(); };

/** Ask a yes/no question. Resolves true when confirmed. `requireText` forces typing a phrase first. */
export function confirmDialog(opts) {
  return new Promise((resolve) => {
    host.dialogs = host.dialogs.concat({ id: ++uid, type: 'confirm', opts, resolve });
    bump();
  });
}

/** Ask for a line (or block) of text. Resolves the string, or null when cancelled. */
export function promptDialog(opts) {
  return new Promise((resolve) => {
    host.dialogs = host.dialogs.concat({ id: ++uid, type: 'prompt', opts, resolve });
    bump();
  });
}

/** Popup menu anchored to an element. items: [{label, icon, danger, disabled, onSelect}] or 'sep'. */
export function openMenu(anchor, items, { align = 'end' } = {}) {
  host.menu = { id: ++uid, anchor, items, align };
  bump();
}

export function toast(message, kind = 'info') {
  const t = { id: ++uid, message: String(message), kind };
  host.toasts = host.toasts.concat(t).slice(-4);
  bump();
  setTimeout(() => {
    host.toasts = host.toasts.filter((x) => x.id !== t.id);
    bump();
  }, kind === 'error' ? 7000 : 3500);
}

/** Run an async action and surface failures as a toast. Returns the result or undefined. */
export async function attempt(fn, okMessage) {
  try {
    const r = await fn();
    if (okMessage) toast(okMessage, 'ok');
    return r === undefined ? true : r;
  } catch (e) {
    toast(e && e.message ? e.message : 'Something went wrong', 'error');
    return undefined;
  }
}

function closeDialog(d, result) {
  host.dialogs = host.dialogs.filter((x) => x.id !== d.id);
  bump();
  d.resolve(result);
}

function ConfirmDialog({ d }) {
  const o = d.opts;
  const [typed, setTyped] = useState('');
  const need = o.requireText || '';
  const ok = !need || typed.trim() === need;
  const submit = (e) => { e.preventDefault(); if (ok) closeDialog(d, true); };
  return html`<${Modal} title=${o.title || 'Are you sure?'} size="sm" onClose=${() => closeDialog(d, false)}>
    <form onSubmit=${submit} class="dialog-form">
      ${o.body ? html`<div class="dialog-text">${o.body}</div>` : null}
      ${need ? html`<label class="field">
        <span class="field-label">${o.requireLabel || html`Type <strong class="mono">${need}</strong> to confirm`}</span>
        <input class="input" data-autofocus autocomplete="off" spellcheck="false" value=${typed}
          onInput=${(e) => setTyped(e.target.value)} />
      </label>` : null}
      <div class="dialog-actions">
        <${Button} variant="ghost" onClick=${() => closeDialog(d, false)} data-autofocus=${need ? null : (o.danger ? '' : null)}>
          ${o.cancelLabel || 'Cancel'}<//>
        <${Button} variant=${o.danger ? 'danger' : 'primary'} type="submit" disabled=${!ok}
          data-autofocus=${!need && !o.danger ? '' : null}>${o.confirmLabel || 'Confirm'}<//>
      </div>
    </form>
  <//>`;
}

function PromptDialog({ d }) {
  const o = d.opts;
  const [value, setValue] = useState(o.value || '');
  const valid = o.allowEmpty || value.trim().length > 0;
  const submit = (e) => { e.preventDefault(); if (valid) closeDialog(d, value); };
  return html`<${Modal} title=${o.title || 'Enter a value'} size="sm" onClose=${() => closeDialog(d, null)}>
    <form onSubmit=${submit} class="dialog-form">
      <label class="field">
        <span class="field-label">${o.label || 'Value'}</span>
        ${o.multiline
          ? html`<textarea class="input textarea" rows="5" data-autofocus value=${value} placeholder=${o.placeholder || ''}
              onInput=${(e) => setValue(e.target.value)}></textarea>`
          : html`<input class="input" data-autofocus value=${value} placeholder=${o.placeholder || ''}
              onInput=${(e) => setValue(e.target.value)} onFocus=${(e) => e.target.select()} />`}
      </label>
      <div class="dialog-actions">
        <${Button} variant="ghost" onClick=${() => closeDialog(d, null)}>Cancel<//>
        <${Button} variant="primary" type="submit" disabled=${!valid}>${o.confirmLabel || 'Save'}<//>
      </div>
    </form>
  <//>`;
}

function MenuPopup({ menu, onClose }) {
  const ref = useRef(null);
  const [pos, setPos] = useState(null);

  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || !menu.anchor || !menu.anchor.getBoundingClientRect) return;
    const a = menu.anchor.getBoundingClientRect();
    const w = el.offsetWidth;
    const hgt = el.offsetHeight;
    let left = menu.align === 'start' ? a.left : a.right - w;
    left = Math.max(8, Math.min(left, window.innerWidth - w - 8));
    let top = a.bottom + 4;
    if (top + hgt > window.innerHeight - 8) top = Math.max(8, a.top - hgt - 4);
    setPos({ left, top });
    const first = el.querySelector('[role="menuitem"]:not([disabled])');
    if (first) first.focus({ preventScroll: true });
  }, [menu.id]);

  useEffect(() => {
    const down = (e) => { if (ref.current && !ref.current.contains(e.target)) onClose(false); };
    const away = () => onClose(false);
    document.addEventListener('mousedown', down, true);
    window.addEventListener('resize', away);
    window.addEventListener('hashchange', away);
    return () => {
      document.removeEventListener('mousedown', down, true);
      window.removeEventListener('resize', away);
      window.removeEventListener('hashchange', away);
    };
  }, [menu.id]);

  const onKey = (e) => {
    const items = Array.from(ref.current.querySelectorAll('[role="menuitem"]:not([disabled])'));
    const i = items.indexOf(document.activeElement);
    if (e.key === 'Escape' || e.key === 'Tab') { e.preventDefault(); e.stopPropagation(); onClose(true); }
    else if (e.key === 'ArrowDown') { e.preventDefault(); (items[(i + 1) % items.length] || items[0]).focus(); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); (items[(i - 1 + items.length) % items.length] || items[0]).focus(); }
    else if (e.key === 'Home') { e.preventDefault(); if (items[0]) items[0].focus(); }
    else if (e.key === 'End') { e.preventDefault(); if (items.length) items[items.length - 1].focus(); }
  };

  return html`<div class="menu" role="menu" ref=${ref} onKeyDown=${onKey}
    style=${pos ? `left:${pos.left}px;top:${pos.top}px` : 'left:-9999px;top:0;visibility:hidden'}>
    ${menu.items.map((it, i) => it === 'sep'
      ? html`<div class="menu-sep" role="separator" key=${'s' + i}></div>`
      : html`<button type="button" role="menuitem" key=${i} class=${cx('menu-item', it.danger && 'is-danger')}
          disabled=${!!it.disabled} onClick=${() => { onClose(true); if (it.onSelect) it.onSelect(); }}>
          ${it.icon ? html`<${Icon} name=${it.icon} size=${15} />` : html`<span class="menu-icon-gap"></span>`}
          <span>${it.label}</span>
          ${it.checked ? html`<${Icon} name="check" size=${14} class="menu-check" />` : null}
        </button>`)}
  </div>`;
}

export function OverlayHost() {
  const [, force] = useReducer((x) => x + 1, 0);
  useEffect(() => {
    host.update = force;
    return () => { host.update = null; };
  }, []);
  const closeMenu = (refocus) => {
    const m = host.menu;
    host.menu = null;
    bump();
    if (refocus && m && m.anchor && m.anchor.focus && document.contains(m.anchor)) m.anchor.focus();
  };
  return html`<div class="overlay-host">
    ${host.dialogs.map((d) => d.type === 'confirm'
      ? html`<${ConfirmDialog} key=${d.id} d=${d} />`
      : html`<${PromptDialog} key=${d.id} d=${d} />`)}
    ${host.menu ? html`<${MenuPopup} key=${host.menu.id} menu=${host.menu} onClose=${closeMenu} />` : null}
    <div class="toasts" aria-live="polite">
      ${host.toasts.map((t) => html`<div key=${t.id} class=${`toast toast-${t.kind}`} role=${t.kind === 'error' ? 'alert' : 'status'}>
        <${Icon} name=${t.kind === 'error' ? 'alert' : t.kind === 'ok' ? 'check' : 'info'} size=${15} />
        <span>${t.message}</span>
      </div>`)}
    </div>
  </div>`;
}
