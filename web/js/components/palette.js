// The command palette (Ctrl/Cmd+K, or "/" when not typing): jump to any thread, living agent, role family, page
// or settings section by typing a few letters, and run a handful of actions. With nothing typed it opens on what
// needs you, then the actions, the pages and the most recent threads, so it doubles as "where was I".
import { html, useEffect, useLayoutEffect, useMemo, useRef, useState } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { attentionWords } from '../lib/attention.js';
import { roleHue, roleLabel, statusLabel } from '../lib/format.js';
import { useTheme } from '../lib/theme.js';
import { api } from '../api.js';
import { useStore } from '../store.js';
import { links, navigate, parseHash } from '../router.js';
import { sectionsFor } from '../pages/settings.js';
import { cx } from './ui.js';

const PAGES = [
  ['Threads', links.home(), 'threads', 'conversations home'],
  ['Activity', links.activity(), 'activity', 'running agents missions spend today'],
  ['Feed', links.feed(), 'feed', 'posts channels timeline'],
  ['All Hands', links.allHands(), 'orbit', '3d room live agents messages'],
  ['Memory', links.memory(), 'memory', 'notes lessons about you'],
  ['Goals', links.goals(), 'goal', 'projects ambitious parts plan board'],
  ['Lineage', links.lineage(), 'lineage', 'families generations heirs'],
  ['Apps', links.apps(), 'apps', 'deployed web apps stoa'],
  ['Usage', links.usage(), 'usage', 'tokens cost cache spending fleet'],
  ['Watch', links.watch(), 'target', 'security escape paused suspicious agents monitor'],
  ['Settings', links.settings(), 'settings', 'preferences configuration'],
];
const KIND_WORD = { need: 'needs you', action: 'action', page: 'page', thread: 'thread', agent: 'agent', family: 'family', setting: 'settings' };
const MAX_RESULTS = 40;
const NONE = [];

// Living agents of every thread, in brief. Fetched when the palette opens and kept for a few seconds, so that
// opening it twice in a row does not ask twice.
let agentCache = { at: 0, rows: null };
// Set when the palette closes because something was opened: focus then belongs to the page, not to where it was called from.
let jumped = false;

function useAgentIndex() {
  const [rows, setRows] = useState(agentCache.rows);
  useEffect(() => {
    if (agentCache.rows && Date.now() - agentCache.at < 8000) return undefined;
    let dead = false;
    api.agentsIndex().then((list) => {
      agentCache = { at: Date.now(), rows: list || [] };
      if (!dead) setRows(agentCache.rows);
    }, () => {});
    return () => { dead = true; };
  }, []);
  return rows;
}

function escapeRe(s) {
  return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

/** How well an item answers the typed words; -1 when one of them is nowhere in it. Matches in the name count most. */
function score(item, tokens) {
  const label = item.label.toLowerCase();
  const rest = `${item.hint || ''} ${item.keywords || ''}`.toLowerCase();
  let total = 0;
  for (const t of tokens) {
    if (label.startsWith(t)) total += 40;
    else if (new RegExp(`(^|[^a-z0-9])${escapeRe(t)}`).test(label)) total += 28;
    else if (label.includes(t)) total += 16;
    else if (rest.includes(t)) total += 4;
    else return -1;
  }
  return total + (item.boost || 0);
}

function useItems(route, onHelp) {
  const threads = useStore((s) => s.threads);
  const storeAgents = useStore((s) => s.agents);
  const attention = useStore((s) => s.attention);
  const noApps = useStore((s) => !!(s.settings && s.settings.sign_in));       // nothing is hosted on a shared install yet
  const admin = useStore((s) => !!(s.settings && s.settings.user && s.settings.user.role === 'admin'));
  const settings = useStore((s) => s.settings);
  const roles = useStore((s) => (s.settings && s.settings.roles) || NONE);
  const theme = useTheme();
  const index = useAgentIndex();

  return useMemo(() => {
    const out = [];
    for (const item of (attention ? attention.items : NONE)) {
      const w = attentionWords(item);
      out.push({ id: `need:${item.id}`, kind: 'need', label: w.text, hint: item.thread_title || '', href: w.href, boost: 6,
        keywords: `${w.label} ${item.kind} needs attention` });
    }

    const threadId = route.threadId;
    const here = threadId && threads[threadId] ? threads[threadId] : null;
    out.push({ id: 'act:new', kind: 'action', label: 'New thread', hint: 'Start a conversation with a new lead', icon: 'plus', href: links.newThread(), keywords: 'create start', keys: 'N' });
    if (here && route.page === 'threads') {
      out.push({ id: 'act:mc', kind: 'action', label: 'Open mission control for this thread', hint: here.title, icon: 'activity', href: links.threadActivity(threadId), keywords: 'activity plan crew timeline' });
    }
    if (here && route.page !== 'threads') {
      out.push({ id: 'act:conv', kind: 'action', label: 'Open the conversation of this thread', hint: here.title, icon: 'threads', href: links.thread(threadId), keywords: 'chat messages' });
    }
    if (here) out.push({ id: 'act:feed', kind: 'action', label: 'Open this thread’s feed channel', hint: here.title, icon: 'feed', href: links.feed(threadId), keywords: 'posts' });
    out.push({ id: 'act:theme', kind: 'action', label: theme.resolved === 'dark' ? 'Switch to the light theme' : 'Switch to the dark theme', icon: theme.resolved === 'dark' ? 'sun' : 'moon',
      run: () => theme.setPref(theme.resolved === 'dark' ? 'light' : 'dark'), keywords: 'appearance colour color mode' });
    out.push({ id: 'act:keys', kind: 'action', label: 'Keyboard shortcuts', icon: 'info', run: onHelp, keywords: 'help keys hotkeys', keys: '?' });

    for (const [label, href, icon, keywords] of PAGES) if ((label !== 'Apps' || !noApps) && (label !== 'Usage' || admin)) out.push({ id: `page:${label}`, kind: 'page', label, href, icon, keywords });

    const recent = Object.values(threads).sort((a, b) => String(b.updated_at || '').localeCompare(String(a.updated_at || '')));
    for (const t of recent) {
      const state = t.archived ? 'archived' : t.state && t.state !== 'idle' ? statusLabel(t.state) : '';
      out.push({ id: `thread:${t.id}`, kind: 'thread', label: t.title || 'Untitled thread', hint: state, href: links.thread(t.id), boost: t.archived ? -4 : 3,
        keywords: (t.last_message && t.last_message.preview) || '' });
    }

    // Living agents: the server's brief list of every thread, with the store's live copy where it has one.
    const seen = new Set();
    const agents = [];
    for (const a of (index || NONE)) { seen.add(a.id); agents.push(storeAgents[a.id] ? { ...a, ...storeAgents[a.id], thread_title: a.thread_title } : a); }
    for (const a of Object.values(storeAgents)) if (!seen.has(a.id)) agents.push({ ...a, thread_title: (threads[a.thread_id] || {}).title });
    for (const a of agents) {
      if (a.status === 'retired') continue;
      out.push({ id: `agent:${a.id}`, kind: 'agent', label: a.name || roleLabel(a.role), role: a.role, href: links.agent(a.id),
        hint: [a.thread_title ? `in ${a.thread_title}` : '', a.status && a.status !== 'idle' ? statusLabel(a.status) : ''].filter(Boolean).join(' · '),
        keywords: `${roleLabel(a.role)} ${a.status || ''}`, boost: a.status === 'running' ? 2 : 0 });
    }

    for (const r of roles) {
      if (r.legacy) continue;
      out.push({ id: `family:${r.id}`, kind: 'family', label: `${r.label || roleLabel(r.id)} family`, role: r.id, href: links.lineage(r.id),
        hint: 'Its agents, generations and lessons', keywords: `lineage ${r.id} lessons` });
    }
    for (const [id, label, keywords] of sectionsFor(settings)) {
      out.push({ id: `set:${id}`, kind: 'setting', label: `Settings: ${label}`, icon: 'settings', href: links.settings(id), keywords });
    }
    return out;
  }, [threads, storeAgents, attention, settings, roles, index, theme.resolved, route.threadId, route.page]);
}

/** What to show for the typed text: ranked matches, or the opening view when nothing is typed. */
function results(items, query) {
  const tokens = query.toLowerCase().split(/\s+/).filter(Boolean);
  if (!tokens.length) {
    const pick = (kind, n) => items.filter((i) => i.kind === kind).slice(0, n);
    return [
      ...pick('need', 8).map((i, n) => ({ ...i, group: n === 0 ? 'Needs you' : null })),
      ...pick('action', 8).map((i, n) => ({ ...i, group: n === 0 ? 'Actions' : null })),
      ...pick('page', 8).map((i, n) => ({ ...i, group: n === 0 ? 'Go to' : null })),
      ...items.filter((i) => i.kind === 'thread' && i.hint !== 'archived').slice(0, 6).map((i, n) => ({ ...i, group: n === 0 ? 'Recent threads' : null })),
    ];
  }
  const ranked = [];
  for (const item of items) {
    const s = score(item, tokens);
    if (s >= 0) ranked.push({ item, s });
  }
  ranked.sort((a, b) => b.s - a.s);
  return ranked.slice(0, MAX_RESULTS).map((r) => r.item);
}

export function CommandPalette({ onClose, onHelp }) {
  const route = parseHash(location.hash);
  const items = useItems(route, onHelp);
  const [query, setQuery] = useState('');
  const [active, setActive] = useState(0);
  const input = useRef(null);
  const list = useRef(null);
  const restore = useRef(null);
  const shown = useMemo(() => results(items, query), [items, query]);
  const current = Math.min(active, Math.max(0, shown.length - 1));

  useEffect(() => {
    restore.current = document.activeElement;
    if (input.current) input.current.focus();
    return () => {
      const el = restore.current;
      // After a jump the page has changed and puts focus where it wants it; only a plain close goes back.
      if (el && el.focus && document.contains(el) && !jumped) { try { el.focus({ preventScroll: true }); } catch (e) { /* ignore */ } }
      jumped = false;
    };
  }, []);

  useLayoutEffect(() => {
    const el = list.current && list.current.querySelector('[aria-selected="true"]');
    if (el && el.scrollIntoView) el.scrollIntoView({ block: 'nearest' });
  }, [current, shown]);

  const choose = (item) => {
    if (!item) return;
    jumped = !!item.href;
    onClose();
    if (item.href) {
      navigate(item.href);
      // Hand focus to the page, so the next key goes to what was just opened and not back to where the palette was called from.
      setTimeout(() => { const main = document.getElementById('main'); if (main && !main.contains(document.activeElement)) main.focus({ preventScroll: true }); }, 0);
    } else if (item.run) item.run();
  };

  const onKey = (e) => {
    if (e.key === 'ArrowDown') { e.preventDefault(); setActive(shown.length ? (current + 1) % shown.length : 0); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); setActive(shown.length ? (current - 1 + shown.length) % shown.length : 0); }
    else if (e.key === 'Home' && shown.length) { e.preventDefault(); setActive(0); }
    else if (e.key === 'End' && shown.length) { e.preventDefault(); setActive(shown.length - 1); }
    else if (e.key === 'PageDown') { e.preventDefault(); setActive(Math.min(shown.length - 1, current + 8)); }
    else if (e.key === 'PageUp') { e.preventDefault(); setActive(Math.max(0, current - 8)); }
    else if (e.key === 'Enter') { e.preventDefault(); choose(shown[current]); }
    else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); onClose(); }
    else if (e.key === 'Tab') e.preventDefault();          // the field is the only stop: the list is driven with the arrows
  };

  return html`<div class="overlay palette-overlay" onMouseDown=${(e) => { if (e.target === e.currentTarget) onClose(); }}>
    <div class="palette" role="dialog" aria-modal="true" aria-label="Jump to anything" onKeyDown=${onKey}>
      <div class="palette-field">
        <${Icon} name="search" size=${16} />
        <input ref=${input} class="palette-input" type="text" role="combobox" aria-expanded="true" aria-controls="palette-list"
          aria-activedescendant=${shown[current] ? `pal-${current}` : null} aria-autocomplete="list" autocomplete="off" spellcheck="false"
          placeholder="Jump to a thread, an agent, a page, a setting…" aria-label="Jump to a thread, an agent, a page or a setting"
          value=${query} onInput=${(e) => { setQuery(e.target.value); setActive(0); }} />
        <kbd class="kbd">Esc</kbd>
      </div>
      <ul class="palette-list" id="palette-list" role="listbox" aria-label="Results" ref=${list}>
        ${shown.map((item, i) => html`
          ${item.group ? html`<li class="palette-group" role="presentation" key=${`g:${item.group}`}>${item.group}</li>` : null}
          <li key=${item.id} id=${`pal-${i}`} role="option" aria-selected=${String(i === current)}
            class=${cx('palette-item', i === current && 'is-active', `is-${item.kind}`)}
            onMouseMove=${() => { if (i !== current) setActive(i); }} onClick=${() => choose(item)}>
            ${item.kind === 'need' ? html`<span class="need-dot" aria-hidden="true"></span>`
              : item.role ? html`<span class="role-dot palette-role" style=${`--rh:${roleHue(item.role)}`} aria-hidden="true"></span>`
              : html`<${Icon} name=${item.icon || (item.kind === 'thread' ? 'threads' : 'arrow-right')} size=${15} class="palette-icon" />`}
            <span class="palette-text">
              <span class="palette-label">${item.label}</span>
              ${item.hint ? html`<span class="palette-hint">${item.hint}</span>` : null}
            </span>
            ${item.keys ? html`<kbd class="kbd">${item.keys}</kbd>` : query ? html`<span class="palette-kind">${KIND_WORD[item.kind]}</span>` : null}
          </li>`)}
        ${!shown.length ? html`<li class="palette-empty" role="presentation">Nothing matches “${query.trim()}”.</li>` : null}
      </ul>
      <p class="palette-foot" aria-hidden="true"><span><kbd class="kbd">↑</kbd><kbd class="kbd">↓</kbd> to move</span><span><kbd class="kbd">Enter</kbd> to open</span>
        <span class="palette-count">${query.trim() ? `${shown.length}${shown.length >= MAX_RESULTS ? '+' : ''} of ${items.length}` : ''}</span></p>
    </div>
  </div>`;
}
