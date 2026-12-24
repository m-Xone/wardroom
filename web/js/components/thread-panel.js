// Right panel of a thread: Tasks (to-dos), Memory, Decisions, Settings, Schedule.
import { html, useEffect, useMemo, useState } from '../lib/preact.js';
import { useStored } from '../lib/hooks.js';
import { plainSnippet } from '../lib/markdown.js';
import { api } from '../api.js';
import { actions, useStore } from '../store.js';
import { Badge, Button, Empty, ErrorBox, IconButton, Loading, Tabs, cx } from './ui.js';
import { attempt, confirmDialog, openMenu } from './overlays.js';
import { PanelDecisions } from './thread-decisions.js';
import { PanelMemory, PanelSchedule, PanelSettings } from './thread-panel-tabs.js';

const TABS = [
  { id: 'tasks', label: 'Tasks' },
  { id: 'memory', label: 'Memory' },
  { id: 'decisions', label: 'Decisions' },
  { id: 'settings', label: 'Settings' },
  { id: 'schedule', label: 'Schedule' },
];

const TODO_STATUS = [
  { value: 'ready', label: 'Open' },
  { value: 'running', label: 'In progress' },
  { value: 'done', label: 'Done' },
  { value: 'cancelled', label: 'Cancelled' },
];

function TodoRow({ todo }) {
  const [editing, setEditing] = useState(false);
  const [title, setTitle] = useState(todo.title);
  const [description, setDescription] = useState(todo.description || '');
  const [busy, setBusy] = useState(false);
  const closed = todo.status === 'done' || todo.status === 'cancelled';

  const patch = async (body) => {
    setBusy(true);
    const t = await attempt(() => api.patchTask(todo.id, body));
    setBusy(false);
    if (t && t.id) actions.upsertTask(t);
    return t;
  };
  const remove = async () => {
    const ok = await confirmDialog({ title: 'Delete this to-do?', danger: true, confirmLabel: 'Delete', body: html`<p><strong>${todo.title}</strong></p>` });
    if (!ok) return;
    if (await attempt(() => api.deleteTask(todo.id))) actions.removeTask(todo.id);
  };
  const startEdit = () => { setTitle(todo.title); setDescription(todo.description || ''); setEditing(true); };
  const save = async (e) => {
    e.preventDefault();
    if (!title.trim()) return;
    if (await patch({ title: title.trim(), description })) setEditing(false);
  };
  const menu = (e) => openMenu(e.currentTarget, [
    ...TODO_STATUS.map((s) => ({ label: s.label, checked: todo.status === s.value, onSelect: () => patch({ status: s.value }) })),
    'sep',
    { label: 'Edit', icon: 'edit', onSelect: startEdit },
    { label: 'Delete', icon: 'trash', danger: true, onSelect: remove },
  ]);

  if (editing) {
    return html`<li class="todo is-editing">
      <form class="todo-form" onSubmit=${save} onKeyDown=${(e) => { if (e.key === 'Escape') { e.stopPropagation(); setEditing(false); } }}>
        <input class="input" aria-label="To-do title" value=${title} onInput=${(e) => setTitle(e.target.value)}
          ref=${(el) => { if (el && !el.dataset.f) { el.dataset.f = '1'; el.focus(); } }} />
        <textarea class="input textarea" rows="3" aria-label="Details" placeholder="Details (optional, markdown)" value=${description}
          onInput=${(e) => setDescription(e.target.value)}></textarea>
        <div class="row">
          <${Button} size="sm" variant="primary" type="submit" busy=${busy} disabled=${!title.trim()}>Save<//>
          <${Button} size="sm" variant="ghost" onClick=${() => setEditing(false)}>Cancel<//>
        </div>
      </form>
    </li>`;
  }
  return html`<li class=${cx('todo', closed && 'is-closed', todo.status === 'cancelled' && 'is-cancelled')}>
    <input type="checkbox" class="todo-check" checked=${todo.status === 'done'} disabled=${busy}
      aria-label=${`Mark “${todo.title}” ${todo.status === 'done' ? 'open' : 'done'}`}
      onChange=${(e) => patch({ status: e.target.checked ? 'done' : 'ready' })} />
    <button type="button" class="todo-main" onClick=${startEdit} title="Edit">
      <span class="todo-title">${todo.title}</span>
      ${todo.description ? html`<span class="todo-desc">${plainSnippet(todo.description, 200)}</span>` : null}
    </button>
    ${todo.status === 'running' ? html`<${Badge} tone="live">in progress<//>` : null}
    ${todo.status === 'cancelled' ? html`<${Badge}>cancelled<//>` : null}
    ${todo.created_by && todo.created_by !== 'user' ? html`<${Badge} tone="review" title="Added by an agent">agent<//>` : null}
    <${IconButton} icon="more" label="To-do actions" class="todo-more" onClick=${menu} />
  </li>`;
}

function PanelTodos({ threadId }) {
  const epoch = useStore((s) => s.epoch);
  const tasks = useStore((s) => s.tasks);
  const [state, setState] = useState({ loading: true, error: null });
  const [title, setTitle] = useState('');
  const [adding, setAdding] = useState(false);

  const load = () => {
    setState((s) => ({ ...s, loading: true }));
    actions.loadTodos(threadId).then(() => setState({ loading: false, error: null }), (e) => setState({ loading: false, error: e }));
  };
  useEffect(load, [threadId, epoch]);

  const todos = useMemo(() => Object.values(tasks)
    .filter((t) => t.thread_id === threadId && t.kind === 'todo')
    .sort((a, b) => String(a.created_at || '').localeCompare(String(b.created_at || ''))), [tasks, threadId]);
  const open = todos.filter((t) => t.status !== 'done' && t.status !== 'cancelled');
  const closed = todos.filter((t) => t.status === 'done' || t.status === 'cancelled');

  const add = async (e) => {
    e.preventDefault();
    if (!title.trim() || adding) return;
    setAdding(true);
    const t = await attempt(() => api.createTodo(threadId, { title: title.trim() }));
    setAdding(false);
    if (t && t.id) { actions.upsertTask(t); setTitle(''); }
  };

  return html`<div class="panel-section">
    <form class="todo-add" onSubmit=${add}>
      <input class="input" placeholder="Add a to-do for this thread" aria-label="New to-do" value=${title} onInput=${(e) => setTitle(e.target.value)} />
      <${Button} type="submit" icon="plus" busy=${adding} disabled=${!title.trim()} aria-label="Add to-do">Add<//>
    </form>
    ${state.error && !todos.length ? html`<${ErrorBox} error=${state.error} onRetry=${load} compact />` : null}
    ${state.loading && !todos.length ? html`<${Loading} />` : null}
    ${!state.loading && !state.error && !todos.length ? html`<${Empty} icon="list" title="Nothing on the list">
      This thread’s agents can add and check off to-dos too.<//>` : null}
    ${open.length ? html`<ul class="todos">${open.map((t) => html`<${TodoRow} key=${t.id} todo=${t} />`)}</ul>` : null}
    ${closed.length ? html`<details class="todo-closed" open=${open.length === 0}>
      <summary class="section-title">Completed · ${closed.length}</summary>
      <ul class="todos">${closed.map((t) => html`<${TodoRow} key=${t.id} todo=${t} />`)}</ul>
    </details>` : null}
  </div>`;
}

export function ThreadPanel({ thread, onClose }) {
  const [tab, setTab] = useStored('thread.panelTab', 'tasks');
  const active = TABS.some((t) => t.id === tab) ? tab : 'tasks';
  return html`<aside class="tpanel" aria-label="Thread details">
    <div class="tpanel-head">
      <${Tabs} tabs=${TABS} value=${active} onChange=${setTab} label="Thread details" />
      <${IconButton} icon="x" label="Close panel" onClick=${onClose} class="tpanel-close" />
    </div>
    <div class="tpanel-body" role="tabpanel">
      ${active === 'tasks' ? html`<${PanelTodos} threadId=${thread.id} />` : null}
      ${active === 'memory' ? html`<${PanelMemory} threadId=${thread.id} />` : null}
      ${active === 'decisions' ? html`<${PanelDecisions} threadId=${thread.id} />` : null}
      ${active === 'settings' ? html`<${PanelSettings} thread=${thread} />` : null}
      ${active === 'schedule' ? html`<${PanelSchedule} threadId=${thread.id} />` : null}
    </div>
  </aside>`;
}
