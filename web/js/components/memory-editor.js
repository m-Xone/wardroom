// Create or edit a memory item, at any of the four levels. Shared by the Memory page, the Lineage page and the
// thread panel. It only ever offers combinations the API accepts (pages/memory/levels.js), and names what is
// still missing instead of letting a save fail.
import { html, useEffect, useMemo, useState } from '../lib/preact.js';
import { api } from '../api.js';
import { useAsync } from '../lib/hooks.js';
import { fullTime } from '../lib/time.js';
import { roleLabel } from '../lib/format.js';
import { useStore } from '../store.js';
import { ALLOWED, KIND_LABEL, kindWord, rolePlural, scopeChoice, scopesFor } from '../pages/memory/levels.js';
import { sharedNamespaces } from '../lib/namespaces.js';
import { Button, ErrorBox, Field, Markdown, Segmented, Select, cx } from './ui.js';
import { confirmDialog, toast } from './overlays.js';

export function parseTags(s) {
  const seen = new Set();
  const out = [];
  for (const raw of String(s || '').split(',')) {
    const t = raw.trim().replace(/^#/, '');
    if (t && !seen.has(t.toLowerCase())) { seen.add(t.toLowerCase()); out.push(t); }
  }
  return out;
}

const BLANK = { kind: 'memory', scope: 'global', thread_id: null, mission_id: null, role: null, title: '', content: '',
  tags: [], pinned: false, locked: false, source_ref: '' };

/** Make a kind/scope pair one the API accepts, moving to the nearest level that holds this kind. */
export function settle(form, fixedThread) {
  const f = { ...form };
  if (!ALLOWED[f.scope] || !ALLOWED[f.scope].includes(f.kind)) {
    // A lesson cannot be global or belong to a mission; a memory or note cannot belong to a role family.
    if (f.kind === 'lesson') f.scope = f.scope === 'mission' ? 'thread' : 'family';
    else f.scope = 'global';
  }
  if (f.scope !== 'mission') f.mission_id = null;
  if (fixedThread) {
    f.thread_id = fixedThread;
    if (f.scope === 'global' || f.scope === 'family') f.scope = 'thread';
  }
  return f;
}

/** What is still needed before this can be saved, as sentences. Empty when it is ready. */
export function missing(form) {
  const out = [];
  if (form.kind === 'lesson' && !form.role) out.push('Choose the role this lesson is for.');
  if (form.scope === 'thread' && !form.thread_id) out.push('Choose the thread it belongs to.');
  if (form.scope === 'mission' && !form.thread_id) out.push('Choose the thread, then the mission.');
  else if (form.scope === 'mission' && !form.mission_id) out.push('Choose the mission it belongs to.');
  return out;
}

/** The part of a request body that says where an item lives. Only the keys its scope and kind carry. */
export function shapeOf(form) {
  const body = { kind: form.kind, scope: form.scope };
  if (form.scope === 'thread') body.thread_id = form.thread_id;
  if (form.scope === 'mission') body.mission_id = form.mission_id;
  if (form.kind === 'lesson') body.role = form.role;
  if (form.in_namespace && (form.scope === 'global' || form.scope === 'family')) body.namespace_id = form.in_namespace;
  return body;
}

const sameShape = (a, b) => JSON.stringify(shapeOf(a)) === JSON.stringify(shapeOf(b));

function useThreadOptions() {
  const threads = useStore((s) => s.threads);
  return useMemo(() => Object.values(threads)
    .sort((a, b) => String(b.updated_at || '').localeCompare(String(a.updated_at || '')))
    .map((t) => ({ value: t.id, label: (t.title || 'Untitled thread') + (t.archived ? ' (archived)' : '') })), [threads]);
}

/** In one sentence, who will see the item as the form now stands. */
function audience(form, roles, threadTitle, missionTitle) {
  const where = threadTitle ? `“${threadTitle}”` : 'the chosen thread';
  if (form.kind === 'lesson') {
    const who = form.role ? rolePlural(form.role, roles) : 'agents of the chosen role';
    return form.scope === 'thread' ? `New ${who} in ${where} are shown this when they start.` : `New ${who} are shown this when they start, in every thread.`;
  }
  if (form.scope === 'mission') return `The crew of ${missionTitle ? `“${missionTitle}”` : 'the chosen mission'} and the thread’s lead can read this.`;
  if (form.scope === 'thread') return `Every agent working in ${where} is told this when it starts.`;
  return form.kind === 'note' ? 'Every agent, in every thread, sees this note’s title when it starts and can look it up.'
    : 'Every agent is told this when it starts, in every thread.';
}

/** Where an item lives: the level, then the role, thread and mission that level needs. Used by the editor and the move dialog. */
export function WhereFields({ form, patch, fixedThread }) {
  const roles = useStore((s) => (s.settings && s.settings.roles) || []);
  const shared = useStore(sharedNamespaces);
  const threadOptions = useThreadOptions();
  const scopes = scopesFor(form.kind).filter((s) => !fixedThread || s === 'thread' || s === 'mission');
  const needMissions = form.scope === 'mission' && !!form.thread_id;
  const missions = useAsync(() => (needMissions ? api.threadActivity(form.thread_id).then((a) => a.missions || []) : Promise.resolve(null)),
    [needMissions ? form.thread_id : '']);
  const missionList = (missions.data || []).map((m) => ({ value: m.id, label: m.title || 'Untitled mission' }));
  const threadTitle = (threadOptions.find((t) => t.value === form.thread_id) || {}).label;
  const missionTitle = (missionList.find((m) => m.value === form.mission_id) || {}).label;
  // A value that is not among the choices (an archived thread, a mission still loading, a role from a newer
  // backend) is listed in words, never as a bare id.
  const withCurrent = (options, value, label) => (value && !options.some((o) => o.value === value) ? options.concat({ value, label }) : options);
  const threadChoices = withCurrent(threadOptions, form.thread_id, 'A thread that is archived or no longer exists');
  const missionOptions = withCurrent(missionList, form.mission_id, missions.data ? 'A mission that no longer exists' : 'Loading…');
  // Retired roles (planner, creator) get no new agents, so a new lesson for one would never be read: they are
  // offered only where the lesson being edited already belongs to one.
  const roleOptions = withCurrent(roles.filter((r) => !r.legacy).map((r) => ({ value: r.id, label: r.label || r.id })), form.role,
    (roles.find((r) => r.id === form.role) || {}).label || roleLabel(form.role));

  // A mission belongs to one thread: changing the thread forgets a mission chosen in another.
  const setThread = (thread_id) => patch({ thread_id: thread_id || null, mission_id: null });
  const setScope = (scope) => patch({ scope, mission_id: scope === 'mission' ? form.mission_id : null });

  return html`<div class="mm-where">
    ${form.kind === 'lesson' ? html`<${Field} label="Who it is for">
      <${Select} value=${form.role || ''} onChange=${(role) => patch({ role: role || null })} aria-label="Role this lesson is for"
        options=${[{ value: '', label: 'Choose a role…' }].concat(roleOptions)} />
    <//>` : null}
    ${scopes.length > 1 ? html`<fieldset class="mm-scopes">
      <legend class="field-label">Where it applies</legend>
      ${scopes.map((s) => {
        const c = scopeChoice(s, form.kind);
        return html`<label key=${s} class=${cx('mm-scope', form.scope === s && 'is-on')}>
          <input type="radio" name="mm-scope" value=${s} checked=${form.scope === s} onChange=${() => setScope(s)} />
          <span class="mm-scope-text"><span class="mm-scope-label">${c.label}</span><span class="mm-scope-hint">${c.hint}</span></span>
        </label>`;
      })}
    </fieldset>` : null}
    ${(form.scope === 'thread' || form.scope === 'mission') && !fixedThread ? html`<${Field} label="Thread">
      <${Select} value=${form.thread_id || ''} onChange=${setThread} aria-label="Thread"
        options=${[{ value: '', label: 'Choose a thread…' }].concat(threadChoices)} />
    <//>` : null}
    ${form.scope === 'mission' && form.thread_id ? html`<${Field} label="Mission"
      hint=${missions.data && !missionList.length ? 'This thread has no missions yet. Keep this with the thread instead.' : null}>
      ${missions.error ? html`<${ErrorBox} error=${missions.error} onRetry=${missions.reload} compact />`
        : html`<${Select} value=${form.mission_id || ''} onChange=${(mission_id) => patch({ mission_id: mission_id || null })} aria-label="Mission"
            disabled=${!missions.data}
            options=${[{ value: '', label: missions.data ? 'Choose a mission…' : 'Loading missions…' }].concat(missionOptions)} />`}
    <//>` : null}
    ${!form.id && !fixedThread && shared.length && (form.scope === 'global' || form.scope === 'family') ? html`<${Field} label="Namespace">
      <${Select} value=${form.in_namespace || ''} onChange=${(in_namespace) => patch({ in_namespace })} aria-label="Namespace"
        options=${[{ value: '', label: 'Private, only your own threads' }].concat(shared.map((n) => ({ value: n.id, label: n.name })))} />
    <//>` : null}
    <p class="mm-audience">${audience(form, roles, threadTitle, missionTitle)}</p>
  </div>`;
}

/**
 * item: an existing Memory, or null to create one seeded from `defaults`.
 * fixedThread: a thread id when the editor is opened inside a thread: only that thread's levels are offered.
 */
export function MemoryEditor({ item, defaults, fixedThread, onSaved, onDeleted, onCancel }) {
  const seed = useMemo(() => {
    const base = item ? { ...BLANK, ...item, source_ref: item.source_ref || '' } : { ...BLANK, ...defaults };
    return settle(base, fixedThread);
  }, [item && item.id]);
  // The form is a snapshot taken when it opened. If the item changes underneath (an agent revises it, another
  // window edits it) what was typed here is kept, the user is told, and a save still sends only what they changed.
  const changedUnderneath = !!item && item.updated_at !== seed.updated_at;
  const [form, setForm] = useState(seed);
  const [tagsText, setTagsText] = useState((seed.tags || []).join(', '));
  const [mode, setMode] = useState('write');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);

  useEffect(() => { setForm(seed); setTagsText((seed.tags || []).join(', ')); setError(null); setMode('write'); }, [seed]);

  const patch = (p) => setForm((f) => settle({ ...f, ...p }, fixedThread));
  const tags = parseTags(tagsText);
  const gaps = missing(form);
  const titled = form.title.trim().length > 0;
  const shapeChanged = !item || !sameShape(form, seed);
  const dirty = !item || shapeChanged || form.title !== seed.title || form.content !== seed.content
    || !!form.pinned !== !!seed.pinned || !!form.locked !== !!seed.locked
    || (form.source_ref || '') !== (seed.source_ref || '') || tags.join('\u0001') !== (seed.tags || []).join('\u0001');
  const valid = titled && !gaps.length;

  const save = async (e) => {
    if (e) e.preventDefault();
    if (!valid || busy || !dirty) return;
    setBusy(true);
    setError(null);
    let body;
    if (item) {
      // Send only what changed: a field that is left out stays as it is.
      body = {};
      if (shapeChanged) Object.assign(body, shapeOf(form));
      if (form.title !== seed.title) body.title = form.title.trim();
      if (form.content !== seed.content) body.content = form.content;
      if (tags.join('\u0001') !== (seed.tags || []).join('\u0001')) body.tags = tags;
      if (!!form.pinned !== !!seed.pinned) body.pinned = !!form.pinned;
      if (!!form.locked !== !!seed.locked) body.locked = !!form.locked;
      if ((form.source_ref || '') !== (seed.source_ref || '')) body.source_ref = (form.source_ref || '').trim();
    } else {
      body = { ...shapeOf(form), title: form.title.trim(), content: form.content, tags, pinned: !!form.pinned, locked: !!form.locked };
      if ((form.source_ref || '').trim()) body.source_ref = form.source_ref.trim();
    }
    try {
      const saved = item ? await api.patchMemory(item.id, body) : await api.createMemory(body);
      toast(item ? 'Saved' : `${KIND_LABEL[form.kind] || 'Item'} created`, 'ok');
      if (onSaved) onSaved(saved);
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };

  const remove = async () => {
    if (!(await confirmDelete(item))) return;
    setBusy(true);
    try {
      await api.deleteMemory(item.id);
      toast('Deleted', 'ok');
      if (onDeleted) onDeleted(item);
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };

  const placeholder = form.kind === 'lesson' ? 'The lesson in a few words' : form.kind === 'note' ? 'Note title' : 'What should agents remember?';
  const contentHint = form.kind === 'lesson'
    ? 'Say what a successor might get wrong, and the case that taught this. Agents treat it as advice, not an instruction.'
    : null;

  return html`<form class="mem-editor mm-editor" onSubmit=${save}>
    ${error ? html`<${ErrorBox} error=${error} compact />` : null}
    ${changedUnderneath ? html`<p class="text-warn mm-editor-gaps" role="status">This ${kindWord(item.kind)} was changed by someone else while you
      had it open. Your edits are kept, and saving updates only the fields you changed.</p>` : null}
    <div class="mm-editor-kind">
      <${Segmented} label="Kind" value=${form.kind} onChange=${(kind) => patch({ kind })}
        options=${['memory', 'note', 'lesson'].map((k) => ({ value: k, label: KIND_LABEL[k] }))} />
      <span class="muted">${form.kind === 'lesson' ? 'Advice passed from one generation of a role to the next'
        : form.kind === 'note' ? 'A longer document agents can read' : 'A fact or preference agents should know'}</span>
    </div>
    <${WhereFields} form=${form} patch=${patch} fixedThread=${fixedThread} />
    <${Field} label="Title">
      <input class="input" value=${form.title} data-autofocus placeholder=${placeholder} maxlength="300"
        onInput=${(e) => patch({ title: e.target.value })} />
    <//>
    <div class="mem-editor-content">
      <div class="mem-editor-bar">
        <span class="field-label">Content <span class="muted">· markdown</span></span>
        <${Segmented} size="sm" label="Editor mode" value=${mode} onChange=${setMode}
          options=${[{ value: 'write', label: 'Write' }, { value: 'preview', label: 'Preview' }]} />
      </div>
      ${mode === 'write'
        ? html`<textarea class=${cx('input textarea mem-editor-text')} aria-label="Content" value=${form.content}
            placeholder="Markdown supported" onInput=${(e) => patch({ content: e.target.value })}></textarea>`
        : html`<div class="mem-editor-preview">${form.content.trim()
            ? html`<${Markdown} text=${form.content} />` : html`<span class="muted">Nothing to preview.</span>`}</div>`}
      ${contentHint ? html`<span class="field-hint">${contentHint}</span>` : null}
    </div>
    <div class="field-row">
      <${Field} label="Tags" hint="Comma separated">
        <input class="input" value=${tagsText} placeholder="e.g. preferences, travel" onInput=${(e) => setTagsText(e.target.value)} />
      <//>
      <${Field} label="Source" hint="Optional: where this comes from (a file, a task)">
        <input class="input" value=${form.source_ref || ''} maxlength="300" onInput=${(e) => patch({ source_ref: e.target.value })} />
      <//>
    </div>
    <div class="mm-editor-flags">
      <label class="check"><input type="checkbox" checked=${!!form.pinned} onChange=${(e) => patch({ pinned: e.target.checked })} />
        <span>Pinned <span class="muted">· listed first${form.kind === 'lesson' ? ', and never displaced by a newer lesson' : ''}</span></span></label>
      <label class="check"><input type="checkbox" checked=${!!form.locked} onChange=${(e) => patch({ locked: e.target.checked })} />
        <span>Locked <span class="muted">· agents can endorse it but cannot change or drop it</span></span></label>
    </div>
    <div class="mem-editor-foot">
      ${item ? html`<span class="mem-editor-times muted">Created ${fullTime(item.created_at)} · changed ${fullTime(item.updated_at)}</span>`
        : html`<span class="mem-editor-times muted" role="status">${gaps.concat(titled ? [] : ['Give it a title.']).join(' ')}</span>`}
      <div class="row">
        ${item ? html`<${Button} variant="danger" icon="trash" onClick=${remove} disabled=${busy}>Delete<//>` : null}
        ${onCancel ? html`<${Button} variant="ghost" onClick=${onCancel}>${item ? 'Close' : 'Cancel'}<//>` : null}
        <${Button} variant="primary" type="submit" busy=${busy} disabled=${!valid || !dirty}>${item ? 'Save changes' : `Create ${kindWord(form.kind)}`}<//>
      </div>
    </div>
    ${item && gaps.length ? html`<p class="text-warn mm-editor-gaps" role="status">${gaps.join(' ')}</p>` : null}
  </form>`;
}

export function confirmDelete(item) {
  return confirmDialog({
    title: `Delete this ${kindWord(item.kind)}?`, danger: true, confirmLabel: 'Delete',
    body: html`<p><strong>${item.title || 'Untitled'}</strong> and its history will be removed for good, for you and for every agent that relies on it.
      ${item.kind === 'lesson' && item.status !== 'retired' ? ' To stop agents seeing it but keep the record, retire it instead.' : ''}</p>`,
  });
}

/** Move an item to another level without touching anything else about it. */
export function MoveMemory({ item, onMoved, onCancel }) {
  const seed = useMemo(() => settle({ ...BLANK, ...item }), [item.id, item.scope, item.kind, item.thread_id, item.mission_id, item.role]);
  const [form, setForm] = useState(seed);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  useEffect(() => { setForm(seed); setError(null); }, [seed]);
  const patch = (p) => setForm((f) => settle({ ...f, ...p }));
  const gaps = missing(form);
  const moved = !sameShape(form, seed);
  const roles = useStore((s) => (s.settings && s.settings.roles) || []);

  const save = async (e) => {
    e.preventDefault();
    if (gaps.length || !moved || busy) return;
    setBusy(true);
    setError(null);
    try {
      const saved = await api.patchMemory(item.id, shapeOf(form));
      toast('Moved', 'ok');
      onMoved(saved);
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };

  return html`<form class="mm-editor" onSubmit=${save}>
    ${error ? html`<${ErrorBox} error=${error} compact />` : null}
    <p class="dialog-text"><strong>${item.title || 'Untitled'}</strong>${item.kind === 'lesson' && item.role
      ? ` is a lesson for ${rolePlural(item.role, roles)}. A lesson lives with its role family, or with one thread.`
      : ` is a ${kindWord(item.kind)}. It can live with every thread, one thread, or one mission.`}</p>
    <${WhereFields} form=${form} patch=${patch} />
    <div class="mem-editor-foot">
      <span class="mem-editor-times muted" role="status">${gaps.join(' ') || (moved ? '' : 'This is where it lives now.')}</span>
      <div class="row">
        <${Button} variant="ghost" onClick=${onCancel}>Cancel<//>
        <${Button} variant="primary" type="submit" busy=${busy} disabled=${!!gaps.length || !moved}>Move<//>
      </div>
    </div>
  </form>`;
}
