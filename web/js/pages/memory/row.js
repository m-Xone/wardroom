// One memory item as a row: title, the content clamped to three lines (opens in place), and one quiet line that
// says what it is, who wrote it and how it has fared. Used by the Memory page, the Lineage page and the thread
// panel, so an item looks and behaves the same wherever it is met.
import { html, useState } from '../../lib/preact.js';
import { Icon } from '../../lib/icons.js';
import { ago, fullTime } from '../../lib/time.js';
import { plainSnippet } from '../../lib/markdown.js';
import { useSharedNamespace } from '../../lib/namespaces.js';
import { api } from '../../api.js';
import { links } from '../../router.js';
import { AgentLink, IconButton, Markdown, cx } from '../../components/ui.js';
import { Modal, attempt, openMenu, toast } from '../../components/overlays.js';
import { MemoryEditor, MoveMemory, confirmDelete } from '../../components/memory-editor.js';
import { LOCK_EXPLAINED, kindWord, retiredWhy, rolePlural, scopesFor, trackRecord } from './levels.js';
import { MemoryHistory } from './history.js';

/** What the item is and where it lives, leaving out whatever the surrounding list already says. */
function whereText(m, ctx) {
  const thread = m.thread_id ? (ctx.threadTitle ? ctx.threadTitle(m.thread_id) : null) : null;
  const mission = m.mission_id ? (ctx.missionTitle ? ctx.missionTitle(m.mission_id) : null) : null;
  const inThread = ctx.hideThread ? '' : thread ? ` in “${thread}”` : m.thread_id ? ' in a thread that no longer exists' : '';
  if (m.kind === 'lesson') {
    const who = m.role ? rolePlural(m.role, ctx.roles) : 'a role';
    if (m.scope === 'thread') return `Lesson for ${who}${ctx.hideThread ? ' in this thread' : inThread}`;
    return ctx.hideRole ? '' : `Lesson for ${who}`;
  }
  if (m.scope === 'mission') {
    const what = m.kind === 'note' ? 'Mission note' : 'Mission memory';
    return ctx.hideMission ? what : `${what}${mission ? ` for “${mission}”` : ''}${inThread}`;
  }
  if (m.scope === 'thread') return `${m.kind === 'note' ? 'Thread note' : 'Thread memory'}${inThread}`;
  if (!ctx.mixed) return '';
  return m.kind === 'note' ? 'Note for every thread' : 'About you';
}

function Provenance({ m, ctx, historyOpen, onHistory }) {
  const parts = [];
  const where = whereText(m, ctx);
  if (m.status === 'retired') parts.push(html`<strong class="mm-retired">Retired: ${retiredWhy(m)}</strong>`);
  if (where) {
    parts.push(m.thread_id && !ctx.hideThread && ctx.threadTitle && ctx.threadTitle(m.thread_id)
      ? html`<a class="mm-quiet-link" href=${links.thread(m.thread_id)} title="Open the thread">${where}</a>` : where);
  }
  // From a lesson to the family it belongs to (not where the surrounding list is that family already).
  if (m.kind === 'lesson' && m.role && !ctx.hideRole) {
    parts.push(html`<a class="mm-quiet-link" href=${links.lineage(m.role)} title="Everyone of this role, and what they have learned">the family</a>`);
  }
  const a = m.author;
  if (a && a.agent_id) {
    parts.push(html`${m.kind === 'lesson' ? 'from ' : 'saved by '}<${AgentLink} id=${a.agent_id} name=${a.name || 'an agent that no longer exists'} />${a.generation
      ? `, generation ${a.generation}` : ''}`);
  } else if (m.source === 'agent') {
    parts.push('saved by an agent');
  } else {
    parts.push('You added this');
  }
  if (m.kind === 'lesson') {
    parts.push(html`<button type="button" class="link-btn mm-record" aria-expanded=${String(!!historyOpen)} onClick=${onHistory}
      title=${historyOpen ? 'Hide the history' : 'Show who kept, revised or dropped it'}>${trackRecord(m)}</button>`);
  }
  const changed = m.updated_at && m.created_at && (Date.parse(m.updated_at) - Date.parse(m.created_at) > 60000);
  parts.push(html`<time datetime=${m.created_at} title=${`Added ${fullTime(m.created_at)}${changed ? ` · changed ${fullTime(m.updated_at)}` : ''}`}>${ago(m.created_at, ctx.now)}${changed
    ? `, changed ${ago(m.updated_at, ctx.now)}` : ''}</time>`);
  return html`<p class="mm-prov">${parts.map((p, i) => html`${i ? html`<span class="mm-sep" aria-hidden="true"> · </span>` : null}<span>${p}</span>`)}</p>`;
}

/**
 * item: a Memory. ctx: {roles, now, threadTitle(id), missionTitle(id), hideThread, hideMission, hideRole, mixed, fixedThread}.
 * onChanged(saved | null): called after any change made from this row, so the list can refetch at once.
 */
export function MemoryRow({ item: m, ctx, onChanged }) {
  const ns = useSharedNamespace(m.namespace_id);
  const [open, setOpen] = useState(false);
  const [history, setHistory] = useState(false);
  const [dialog, setDialog] = useState(null);     // 'edit' | 'move' | null
  const [busy, setBusy] = useState(false);
  const changed = (saved) => { if (onChanged) onChanged(saved); };

  const patch = async (body, ok) => {
    setBusy(true);
    const saved = await attempt(() => api.patchMemory(m.id, body));
    setBusy(false);
    if (saved && saved.id) { if (ok) toast(ok, 'ok'); changed(saved); }
  };
  const remove = async () => {
    if (!(await confirmDelete(m))) return;
    setBusy(true);
    const ok = await attempt(() => api.deleteMemory(m.id), 'Deleted');
    setBusy(false);
    if (ok) changed(null);
  };

  const retired = m.status === 'retired';
  const canMove = scopesFor(m.kind).length > 1 && !ctx.fixedThread;
  const menu = (e) => openMenu(e.currentTarget, [
    { label: 'Edit', icon: 'edit', onSelect: () => setDialog('edit') },
    { label: m.pinned ? 'Unpin' : 'Pin', icon: 'pin',
      onSelect: () => patch({ pinned: !m.pinned }, m.pinned ? 'Unpinned' : 'Pinned: it is listed first') },
    { label: m.locked ? 'Unlock' : 'Lock', icon: 'lock',
      onSelect: () => patch({ locked: !m.locked }, m.locked ? 'Unlocked: agents can revise or drop it again'
        : 'Locked: agents can endorse it, but cannot change or drop it') },
    { label: history ? 'Hide history' : 'History', icon: 'clock', onSelect: () => setHistory(!history) },
    ...(canMove ? [{ label: 'Move to another level…', icon: 'arrow-right', onSelect: () => setDialog('move') }] : []),
    'sep',
    retired
      ? { label: 'Restore', icon: 'undo', onSelect: () => patch({ status: 'active' }, 'Restored: agents see it again') }
      : { label: 'Retire', icon: 'archive', onSelect: () => patch({ status: 'retired' }, 'Retired: agents no longer see it. It is kept under Retired') },
    { label: 'Delete', icon: 'trash', danger: true, onSelect: remove },
  ]);

  const snippet = plainSnippet(m.content, 420);
  const title = m.title || 'Untitled';
  return html`<li class=${cx('mm-row', open && 'is-open', retired && 'is-retired', busy && 'is-busy')}>
    <div class="mm-row-head">
      <button type="button" class="mm-row-main" aria-expanded=${String(open)} onClick=${() => setOpen(!open)}
        title=${open ? 'Show less' : 'Show all of it'}>
        <span class="mm-row-title">
          <span class="mm-row-name">${title}</span>
          ${m.pinned ? html`<span class="mm-mark" title="Pinned: listed first, and never displaced by a newer lesson"><${Icon} name="pin" size=${13} label="Pinned" /></span>` : null}
          ${m.locked ? html`<span class="mm-mark" title=${LOCK_EXPLAINED}><${Icon} name="lock" size=${13} label="Locked" /></span>` : null}
        </span>
        ${open ? null : html`<span class=${cx('mm-row-text', !snippet && 'is-empty')}>${snippet || 'No content'}</span>`}
      </button>
      <${IconButton} icon="more" label=${`Actions for “${title}”`} class="mm-row-more" onClick=${menu} />
    </div>
    ${open ? html`<div class="mm-row-full">
      ${m.content && m.content.trim() ? html`<${Markdown} text=${m.content} class="md-compact" />` : html`<p class="muted">No content.</p>`}
      ${ns || (m.tags || []).length || m.source_ref || m.locked ? html`<p class="mm-row-extra">
        ${ns ? html`<span>Namespace: ${ns.name}</span>` : null}
        ${(m.tags || []).length ? html`<span>Tags: ${m.tags.join(', ')}</span>` : null}
        ${m.source_ref ? html`<span>Source: ${m.source_ref}</span>` : null}
        ${m.locked ? html`<span>${LOCK_EXPLAINED}</span>` : null}
      </p>` : null}
      ${m.kind === 'lesson' ? null : html`<button type="button" class="link-btn mm-row-histlink" aria-expanded=${String(history)}
        onClick=${() => setHistory(!history)}>${history ? 'Hide history' : 'History'}</button>`}
    </div>` : null}
    <${Provenance} m=${m} ctx=${ctx} historyOpen=${history} onHistory=${() => setHistory(!history)} />
    ${history ? html`<${MemoryHistory} id=${m.id} now=${ctx.now} />` : null}
    ${dialog === 'edit' ? html`<${Modal} size="lg" title=${`Edit ${kindWord(m.kind)}`} onClose=${() => setDialog(null)}>
      <${MemoryEditor} item=${m} fixedThread=${ctx.fixedThread}
        onSaved=${(saved) => { setDialog(null); changed(saved); }}
        onDeleted=${() => { setDialog(null); changed(null); }} onCancel=${() => setDialog(null)} />
    <//>` : null}
    ${dialog === 'move' ? html`<${Modal} title="Move to another level" onClose=${() => setDialog(null)}>
      <${MoveMemory} item=${m} onMoved=${(saved) => { setDialog(null); changed(saved); }} onCancel=${() => setDialog(null)} />
    <//>` : null}
  </li>`;
}

/** A plain list of rows. `items` in the order to show them. */
export function MemoryRows({ items, ctx, onChanged, label }) {
  return html`<ul class="mm-rows" aria-label=${label || null}>
    ${items.map((m) => html`<${MemoryRow} key=${m.id} item=${m} ctx=${ctx} onChanged=${onChanged} />`)}
  </ul>`;
}
