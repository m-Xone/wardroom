// Create/edit form for a memory item or note, with a markdown preview. Shared by the
// Memory page and the thread side panel.
import { html, useEffect, useMemo, useState } from '../lib/preact.js';
import { api } from '../api.js';
import { fullTime } from '../lib/time.js';
import { useStore } from '../store.js';
import { Badge, Button, ErrorBox, Field, Markdown, Segmented, Select, cx } from './ui.js';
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

function blank(defaults) {
  return { kind: 'memory', scope: 'global', thread_id: null, title: '', content: '', tags: [], pinned: false, ...defaults };
}

/**
 * item: existing Memory, or null to create (seeded from `defaults`).
 * lockScope: hide scope controls (thread panel always writes thread scope).
 */
export function MemoryEditor({ item, defaults, lockScope, onSaved, onDeleted, onCancel }) {
  const threads = useStore((s) => s.threads);
  const seed = useMemo(() => (item ? { ...blank(), ...item } : blank(defaults)), [item && item.id, item && item.updated_at]);
  const [form, setForm] = useState(seed);
  const [tagsText, setTagsText] = useState((seed.tags || []).join(', '));
  const [mode, setMode] = useState('write');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);

  useEffect(() => { setForm(seed); setTagsText((seed.tags || []).join(', ')); setError(null); setMode('write'); }, [seed]);

  const patch = (p) => setForm((f) => ({ ...f, ...p }));
  const tags = parseTags(tagsText);
  const dirty = !item || form.title !== seed.title || form.content !== seed.content || form.kind !== seed.kind
    || form.scope !== seed.scope || (form.thread_id || null) !== (seed.thread_id || null) || !!form.pinned !== !!seed.pinned
    || tags.join('\u0001') !== (seed.tags || []).join('\u0001');
  const scopeOk = form.scope !== 'thread' || !!form.thread_id;
  const valid = form.title.trim().length > 0 && scopeOk;

  const threadOptions = Object.values(threads)
    .sort((a, b) => String(a.title || '').localeCompare(String(b.title || '')))
    .map((t) => ({ value: t.id, label: t.title || t.id }));

  const save = async (e) => {
    if (e) e.preventDefault();
    if (!valid || busy) return;
    setBusy(true);
    setError(null);
    const body = {
      kind: form.kind, scope: form.scope, thread_id: form.scope === 'thread' ? form.thread_id : null,
      title: form.title.trim(), content: form.content, tags, pinned: !!form.pinned,
    };
    try {
      const saved = item ? await api.patchMemory(item.id, body) : await api.createMemory(body);
      toast(item ? 'Saved' : form.kind === 'note' ? 'Note created' : 'Memory created', 'ok');
      if (onSaved) onSaved(saved);
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };

  const remove = async () => {
    const ok = await confirmDialog({
      title: `Delete this ${item.kind === 'note' ? 'note' : 'memory'}?`, danger: true, confirmLabel: 'Delete',
      body: html`<p><strong>${item.title || 'Untitled'}</strong> will be removed for you and for every agent that relies on it.</p>`,
    });
    if (!ok) return;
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

  return html`<form class="mem-editor" onSubmit=${save}>
    ${error ? html`<${ErrorBox} error=${error} compact />` : null}
    <div class="mem-editor-top">
      <${Segmented} label="Kind" value=${form.kind} onChange=${(kind) => patch({ kind })}
        options=${[{ value: 'memory', label: 'Memory' }, { value: 'note', label: 'Note' }]} />
      <label class="check"><input type="checkbox" checked=${!!form.pinned} onChange=${(e) => patch({ pinned: e.target.checked })} /> Pinned</label>
      ${item ? html`<${Badge} tone=${item.source === 'agent' ? 'review' : 'info'} title="Who wrote this entry">${item.source === 'agent' ? 'by agent' : 'by you'}<//>` : null}
    </div>
    <${Field} label="Title">
      <input class="input" value=${form.title} data-autofocus placeholder=${form.kind === 'note' ? 'Note title' : 'What should agents remember?'}
        onInput=${(e) => patch({ title: e.target.value })} />
    <//>
    ${lockScope ? null : html`<div class="field-row">
      <${Field} label="Scope">
        <${Select} value=${form.scope} onChange=${(scope) => patch({ scope })}
          options=${[{ value: 'global', label: 'Global (all threads)' }, { value: 'thread', label: 'One thread' }]} />
      <//>
      ${form.scope === 'thread' ? html`<${Field} label="Thread">
        <${Select} value=${form.thread_id || ''} onChange=${(thread_id) => patch({ thread_id })}
          options=${[{ value: '', label: 'Choose a thread…' }].concat(threadOptions)} />
      <//>` : html`<span></span>`}
    </div>`}
    <${Field} label="Tags" hint="Comma separated">
      <input class="input" value=${tagsText} placeholder="e.g. preferences, travel" onInput=${(e) => setTagsText(e.target.value)} />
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
    </div>
    <div class="mem-editor-foot">
      ${item ? html`<span class="mem-editor-times muted">Created ${fullTime(item.created_at)} · updated ${fullTime(item.updated_at)}</span>` : html`<span></span>`}
      <div class="row">
        ${item ? html`<${Button} variant="danger" icon="trash" onClick=${remove} disabled=${busy}>Delete<//>` : null}
        ${onCancel ? html`<${Button} variant="ghost" onClick=${onCancel}>${item ? 'Close' : 'Cancel'}<//>` : null}
        <${Button} variant="primary" type="submit" busy=${busy} disabled=${!valid || !dirty}>${item ? 'Save changes' : 'Create'}<//>
      </div>
    </div>
  </form>`;
}
