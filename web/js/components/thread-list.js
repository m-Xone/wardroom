// Left column of the Threads page: searchable thread list with per-thread actions.
import { html, useEffect, useMemo, useState } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { useNow, useStored } from '../lib/hooks.js';
import { plural, statusLabel } from '../lib/format.js';
import { plainSnippet } from '../lib/markdown.js';
import { api } from '../api.js';
import { actions, useStore } from '../store.js';
import { links, navigate } from '../router.js';
import { Button, Empty, ErrorBox, IconButton, Loading, StatusDot, Time, cx } from './ui.js';
import { attempt, confirmDialog, openMenu, promptDialog } from './overlays.js';

export async function renameThread(thread) {
  const title = await promptDialog({ title: 'Rename thread', label: 'Title', value: thread.title || '', confirmLabel: 'Rename' });
  if (title == null || title.trim() === (thread.title || '')) return;
  const t = await attempt(() => api.patchThread(thread.id, { title: title.trim() }));
  if (t && t.id) actions.upsertThread(t);
}

export async function setThreadArchived(thread, archived) {
  const t = await attempt(() => api.patchThread(thread.id, { archived }), archived ? 'Thread archived' : 'Thread restored');
  if (t && t.id) actions.upsertThread(t);
}

export async function deleteThread(thread, { isOpen } = {}) {
  const title = (thread.title || '').trim();
  const phrase = title && title.length <= 40 ? title : 'delete';
  const ok = await confirmDialog({
    title: 'Delete thread permanently?',
    danger: true,
    confirmLabel: 'Delete thread',
    requireText: phrase,
    body: html`<p><strong>${title || 'This thread'}</strong> will be deleted together with its conversation, every agent
      working in it, their sandboxes and the workspace files. This cannot be undone.</p>`,
  });
  if (!ok) return;
  const done = await attempt(() => api.deleteThread(thread.id), 'Thread deleted');
  if (done) {
    actions.removeThread(thread.id);
    if (isOpen) navigate(links.home());
  }
}

export function threadMenuItems(thread, opts) {
  return [
    { label: 'Rename', icon: 'edit', onSelect: () => renameThread(thread) },
    thread.archived
      ? { label: 'Unarchive', icon: 'archive', onSelect: () => setThreadArchived(thread, false) }
      : { label: 'Archive', icon: 'archive', onSelect: () => setThreadArchived(thread, true) },
    'sep',
    { label: 'Delete…', icon: 'trash', danger: true, onSelect: () => deleteThread(thread, opts) },
  ];
}

function stateLine(t) {
  const parts = [];
  if (t.open_questions > 0) parts.push(t.open_questions === 1 ? 'question for you' : `${t.open_questions} questions for you`);
  if (t.state && t.state !== 'idle') parts.push(statusLabel(t.state));
  if (t.active_agents > 0) parts.push(plural(t.active_agents, 'agent'));
  if (t.open_missions > 0) parts.push(plural(t.open_missions, 'mission'));
  return parts.join(' · ');
}

function ThreadItem({ thread: t, active, now, onPick }) {
  const lm = t.last_message;
  const preview = lm ? (lm.role === 'user' ? 'You: ' : '') + plainSnippet(lm.preview || '', 160) : 'No messages yet';
  const line = stateLine(t);
  return html`<li class=${cx('thread-item', active && 'is-active', t.unread > 0 && 'is-unread', t.archived && 'is-archived')}>
    <a class="thread-link" href=${links.thread(t.id)} aria-current=${active ? 'page' : null} onClick=${onPick}>
      <span class="thread-row">
        <${StatusDot} status=${t.state || 'idle'} label=${'Thread is ' + statusLabel(t.state || 'idle')} />
        <span class="thread-title truncate">${t.title || 'Untitled thread'}</span>
        <${Time} value=${(lm && lm.created_at) || t.updated_at} now=${now} />
      </span>
      <span class="thread-preview truncate">${preview}</span>
      ${line || t.archived || t.unread > 0 ? html`<span class="thread-row thread-meta">
        <span class=${cx('thread-state truncate', t.state === 'working' && 'is-working', (t.state === 'waiting' || t.open_questions > 0) && 'is-waiting')}>
          ${line || (t.archived ? 'Archived' : '')}
        </span>
        ${t.unread > 0 ? html`<span class="count-badge" aria-label=${`${t.unread} unread`}>${t.unread > 99 ? '99+' : t.unread}</span>` : null}
      </span>` : null}
    </a>
    <${IconButton} icon="more" label=${`Actions for ${t.title || 'thread'}`} class="thread-more"
      onClick=${(e) => openMenu(e.currentTarget, threadMenuItems(t, { isOpen: active }))} />
  </li>`;
}

export function ThreadList({ activeId, onPick }) {
  const threads = useStore((s) => s.threads);
  const loaded = useStore((s) => s.threadsLoaded);
  const error = useStore((s) => s.threadsError);
  const epoch = useStore((s) => s.epoch);
  const [q, setQ] = useState('');
  const [showArchived, setShowArchived] = useStored('threads.showArchived', false);
  const now = useNow();

  useEffect(() => {
    if (showArchived) actions.loadThreads(true);
  }, [showArchived, epoch]);

  const { open, archived, total } = useMemo(() => {
    const needle = q.trim().toLowerCase();
    const all = Object.values(threads);
    const match = (t) => !needle
      || (t.title || '').toLowerCase().includes(needle)
      || ((t.last_message && t.last_message.preview) || '').toLowerCase().includes(needle);
    const byRecent = (a, b) => String(b.updated_at || '').localeCompare(String(a.updated_at || ''));
    return {
      open: all.filter((t) => !t.archived && match(t)).sort(byRecent),
      archived: showArchived ? all.filter((t) => t.archived && match(t)).sort(byRecent) : [],
      total: all.filter((t) => !t.archived).length,
    };
  }, [threads, q, showArchived]);

  let body;
  if (!loaded) body = html`<${Loading} label="Loading threads…" />`;
  else if (error && !total) body = html`<${ErrorBox} error=${error} onRetry=${() => actions.loadThreads(showArchived)} />`;
  else if (!open.length && !archived.length) {
    body = q.trim()
      ? html`<${Empty} icon="search" title="No matches">Nothing matches “${q.trim()}”.<//>`
      : html`<${Empty} icon="threads" title="No threads yet">Start one to brief your lead agent.<//>`;
  } else {
    body = html`
      <ul class="thread-items">
        ${open.map((t) => html`<${ThreadItem} key=${t.id} thread=${t} active=${t.id === activeId} now=${now} onPick=${onPick} />`)}
      </ul>
      ${archived.length ? html`<div class="thread-section section-title">Archived</div>
        <ul class="thread-items">
          ${archived.map((t) => html`<${ThreadItem} key=${t.id} thread=${t} active=${t.id === activeId} now=${now} onPick=${onPick} />`)}
        </ul>` : null}`;
  }

  return html`<div class="thread-list">
    <div class="thread-list-head">
      <h1 class="thread-list-title">Threads</h1>
      <${Button} variant="primary" size="sm" icon="plus" onClick=${() => { navigate(links.newThread()); if (onPick) onPick(); }}>New thread<//>
    </div>
    <div class="thread-list-tools">
      <div class="search grow">
        <${Icon} name="search" size=${14} />
        <input class="input" type="search" placeholder="Search threads" aria-label="Search threads" value=${q}
          onInput=${(e) => setQ(e.target.value)} />
      </div>
      <${IconButton} icon="archive" label=${showArchived ? 'Hide archived threads' : 'Show archived threads'}
        active=${showArchived} onClick=${() => setShowArchived(!showArchived)} />
    </div>
    <div class="thread-list-body">${body}</div>
  </div>`;
}
