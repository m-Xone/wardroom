// Left column of the Threads page: searchable thread list with per-thread actions.
import { html, useEffect, useMemo, useState } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { useNow, useStored } from '../lib/hooks.js';
import { plural, statusLabel } from '../lib/format.js';
import { plainSnippet } from '../lib/markdown.js';
import { threadAttention, threadAttentionLine } from '../lib/attention.js';
import { arrowNav } from './shortcuts.js';
import { useSharedNamespace } from '../lib/namespaces.js';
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
    body: html`<p><strong>${title || 'This thread'}</strong> will be deleted, along with its conversation, agents, sandboxes and workspace files. This cannot be undone. Apps it deployed stay, on the Apps page.</p>`,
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

/** What is going on in a thread, in a few words: agents at work, missions open. Empty when it is at rest. */
function stateLine(t) {
  const parts = [];
  if (t.active_agents > 0) parts.push(`${plural(t.active_agents, 'agent')} working`);
  if (t.open_missions > 0) parts.push(`${plural(t.open_missions, 'mission')} open`);
  return parts.join(' · ');
}

function ThreadItem({ thread: t, active, now, onPick, needs, attentionKnown }) {
  const lm = t.last_message;
  const preview = lm ? (lm.role === 'user' ? 'You: ' : '') + plainSnippet(lm.preview || '', 160) : 'No messages yet';
  const ns = useSharedNamespace(t.namespace_id);
  const line = [ns ? ns.name : '', stateLine(t)].filter(Boolean).join(' · ');
  // Where you are needed in this thread: the same words and the same amber dot as everywhere else (lib/attention.js).
  // Until the list of what needs you has loaded, an open question is still known from the thread itself.
  const need = needs.length ? threadAttentionLine(needs)
    : !attentionKnown && t.open_questions > 0 ? (t.open_questions === 1 ? 'question for you' : `${t.open_questions} questions for you`) : '';
  return html`<li class=${cx('thread-item', active && 'is-active', t.unread > 0 && 'is-unread', t.archived && 'is-archived')}>
    <a class="thread-link" href=${links.thread(t.id)} aria-current=${active ? 'page' : null} onClick=${onPick}>
      <span class="thread-row">
        <${StatusDot} status=${t.state || 'idle'} label=${'Thread is ' + statusLabel(t.state || 'idle')} />
        <span class="thread-title truncate">${t.title || 'Untitled thread'}</span>
        <${Time} value=${(lm && lm.created_at) || t.updated_at} now=${now} />
      </span>
      <span class="thread-preview truncate">${preview}</span>
      ${need || line || t.archived || t.unread > 0 ? html`<span class="thread-row thread-meta">
        ${need ? html`<span class="need truncate"><span class="need-dot" aria-hidden="true"></span><span class="sr-only">Needs you: </span>${need}</span>` : null}
        <span class=${cx('thread-state truncate', t.state === 'working' && 'is-working')}>
          ${need && line ? `· ${line}` : line || (!need && t.archived ? 'Archived' : '')}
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
  const attention = useStore((s) => s.attention);
  const now = useNow();
  const item = (t) => html`<${ThreadItem} key=${t.id} thread=${t} active=${t.id === activeId} now=${now} onPick=${onPick}
    needs=${threadAttention(attention, t.id)} attentionKnown=${!!attention} />`;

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
      : html`<${Empty} icon="threads" title="No threads yet">Start one to put an agent to work.<//>`;
  } else {
    body = html`
      <ul class="thread-items">${open.map(item)}</ul>
      ${archived.length ? html`<h2 class="thread-section section-title">Archived</h2>
        <ul class="thread-items">${archived.map(item)}</ul>` : null}`;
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
    <div class="thread-list-body" onKeyDown=${arrowNav('a.thread-link')}>${body}</div>
  </div>`;
}
