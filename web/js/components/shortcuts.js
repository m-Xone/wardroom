// Keyboard: the global shortcuts, the overlay that lists them ("?"), and arrow-key movement inside lists.
// Single letters only act when nothing is being typed and no dialog is open; Ctrl/Cmd+K works everywhere.
import { html, useEffect, useRef } from '../lib/preact.js';
import { state } from '../store.js';
import { links, navigate, parseHash } from '../router.js';
import { Modal } from './overlays.js';

const MOD = /Mac|iPhone|iPad/.test((typeof navigator !== 'undefined' && navigator.platform) || '') ? '⌘' : 'Ctrl';

const GO = { t: links.home(), g: links.goals(), a: links.activity(), f: links.feed(), h: links.allHands(), m: links.memory(), l: links.lineage(), p: links.apps(), s: links.settings() };

// Each row is [keys, what it does, 'or' when the keys are alternatives rather than a chord or a sequence].
export const SHORTCUTS = [
  ['Anywhere', [
    [[MOD, 'K'], 'Jump to a thread, an agent, a page or a setting'],
    [['/'], 'Jump, when you are not typing'],
    [['?'], 'This list'],
    [['N'], 'New thread'],
    [['Esc'], 'Close the open dialog, menu or drawer'],
  ]],
  ['Go to', [
    [['G', 'T'], 'Threads'], [['G', 'G'], 'Goals'], [['G', 'A'], 'Activity'], [['G', 'F'], 'Feed'], [['G', 'M'], 'Memory'],
    [['G', 'L'], 'Lineage'], [['G', 'P'], 'Apps'], [['G', 'S'], 'Settings'], [['G', 'H'], 'All Hands'],
  ]],
  ['In a thread', [
    [['M'], 'Mission control, and back to the conversation'],
    [['J'], 'Next thread in the list'], [['K'], 'Previous thread'],
    [['Enter'], 'Send the message'], [['Shift', 'Enter'], 'A new line in the message'],
    [['Esc'], 'Leave the message box, so single-key shortcuts work'],
  ]],
  ['In lists, menus and tabs', [
    [['↑', '↓'], 'Move through a list or menu', 'or'],
    [['←', '→'], 'Move between tabs', 'or'],
    [['Home', 'End'], 'First and last', 'or'],
  ]],
];

export function ShortcutsHelp({ onClose }) {
  return html`<${Modal} title="Keyboard shortcuts" size="lg" onClose=${onClose}>
    <div class="keys">
      ${SHORTCUTS.map(([group, rows]) => html`<section key=${group} class="keys-group" aria-label=${group}>
        <h3 class="part-label">${group}</h3>
        <dl class="keys-list">
          ${rows.map(([keys, what, how], i) => html`<div class="keys-row" key=${i}>
            <dt>${keys.map((k, n) => html`${n && how !== 'or' ? html`<span class="keys-then" aria-hidden="true">${keys[0] === 'G' ? 'then' : '+'}</span>` : null}<kbd class="kbd">${k}</kbd>`)}</dt>
            <dd>${what}</dd>
          </div>`)}
        </dl>
      </section>`)}
    </div>
  <//>`;
}

function isTyping(target) {
  if (!target || !target.tagName) return false;
  const tag = target.tagName;
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable;
}

const dialogOpen = () => !!document.querySelector('[role="dialog"][aria-modal="true"], [role="menu"]');

/** The thread after (+1) or before (-1) the open one, in the order the list shows them. */
function neighbourThread(threadId, step) {
  const open = Object.values(state.threads).filter((t) => !t.archived)
    .sort((a, b) => String(b.updated_at || '').localeCompare(String(a.updated_at || '')));
  if (!open.length) return null;
  const i = open.findIndex((t) => t.id === threadId);
  if (i === -1) return open[step > 0 ? 0 : open.length - 1];
  return open[Math.max(0, Math.min(open.length - 1, i + step))];
}

/** Install the global shortcuts. `onPalette(toggle)` and `onHelp()` open the two overlays the shell owns. */
export function useGlobalKeys({ onPalette, onHelp }) {
  const handlers = useRef({ onPalette, onHelp });
  handlers.current = { onPalette, onHelp };
  useEffect(() => {
    let pendingG = 0;
    const onKey = (e) => {
      if (e.defaultPrevented || e.isComposing) return;
      const key = e.key;
      if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && (key === 'k' || key === 'K')) {
        e.preventDefault();
        // not on top of a confirmation or an editor that is open: that dialog has the floor
        if (!document.querySelector('[role="dialog"][aria-modal="true"]:not(.palette)')) handlers.current.onPalette(true);
        return;
      }
      if (e.ctrlKey || e.metaKey || e.altKey || isTyping(e.target) || dialogOpen()) return;
      const route = parseHash(location.hash);
      if (pendingG && Date.now() - pendingG < 1500) {
        pendingG = 0;
        const dest = GO[key.toLowerCase()];
        if (dest) { e.preventDefault(); navigate(dest); }
        return;
      }
      pendingG = 0;
      if (key === '/') { e.preventDefault(); handlers.current.onPalette(false); }
      else if (key === '?') { e.preventDefault(); handlers.current.onHelp(); }
      else if (key === 'g' || key === 'G') pendingG = Date.now();
      else if (key === 'n' || key === 'N') { e.preventDefault(); navigate(links.newThread()); }
      else if ((key === 'm' || key === 'M') && route.threadId && (route.page === 'threads' || route.page === 'activity')) {
        e.preventDefault();
        navigate(route.page === 'threads' ? links.threadActivity(route.threadId) : links.thread(route.threadId));
      } else if ((key === 'j' || key === 'k' || key === 'J' || key === 'K') && route.page === 'threads') {
        const next = neighbourThread(route.threadId, key.toLowerCase() === 'j' ? 1 : -1);
        if (next && next.id !== route.threadId) { e.preventDefault(); navigate(links.thread(next.id)); }
      }
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, []);
}

/**
 * Arrow keys inside a list of links or buttons: `onKeyDown=${arrowNav('a.thread-link')}` on the container moves
 * focus between the elements the selector matches (Up/Down, Home/End) while one of them has it.
 */
export function arrowNav(selector) {
  return (e) => {
    if (e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return;
    if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(e.key)) return;
    const from = e.target && e.target.closest ? e.target.closest(selector) : null;
    if (!from || !e.currentTarget.contains(from)) return;
    const items = Array.from(e.currentTarget.querySelectorAll(selector)).filter((el) => el.getClientRects().length > 0);
    const i = items.indexOf(from);
    if (i === -1) return;
    const next = e.key === 'Home' ? items[0] : e.key === 'End' ? items[items.length - 1]
      : items[Math.max(0, Math.min(items.length - 1, i + (e.key === 'ArrowDown' ? 1 : -1)))];
    if (next && next !== from) { e.preventDefault(); next.focus(); }
    else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') e.preventDefault();
  };
}
