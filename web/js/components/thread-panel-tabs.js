// Thread side-panel tabs: Memory, Settings, Schedule.
import { html, useEffect, useState } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { useAsync, useNow } from '../lib/hooks.js';
import { duration, fullTime, inTime } from '../lib/time.js';
import { plainSnippet } from '../lib/markdown.js';
import { api } from '../api.js';
import { actions, useStore } from '../store.js';
import { Badge, Button, Empty, ErrorBox, Field, IconButton, Loading, RoleChip, Select, cx } from './ui.js';
import { Modal, attempt, confirmDialog, toast } from './overlays.js';
import { MemoryEditor } from './memory-editor.js';

export function PanelMemory({ threadId }) {
  const version = useStore((s) => s.memoryVersion);
  const epoch = useStore((s) => s.epoch);
  const { data, error, loading, reload } = useAsync(() => api.memory({ scope: 'thread', thread_id: threadId }), [threadId, version, epoch]);
  const [editing, setEditing] = useState(null); // Memory | {new: kind} | null
  const items = data || [];
  const close = () => setEditing(null);
  const done = () => { close(); reload(); };

  return html`<div class="panel-section">
    <div class="row panel-actions">
      <${Button} size="sm" icon="plus" onClick=${() => setEditing({ isNew: true, kind: 'memory' })}>Memory<//>
      <${Button} size="sm" icon="plus" onClick=${() => setEditing({ isNew: true, kind: 'note' })}>Note<//>
      <span class="grow"></span>
      <span class="muted panel-count">${items.length ? `${items.length} in this thread` : ''}</span>
    </div>
    ${error && !items.length ? html`<${ErrorBox} error=${error} onRetry=${reload} compact />` : null}
    ${loading && !data ? html`<${Loading} />` : null}
    ${data && !items.length ? html`<${Empty} icon="memory" title="No thread memory yet">
      Facts and notes that only matter inside this thread. Agents here read and maintain them.<//>` : null}
    <ul class="pmem-list">
      ${items.map((m) => html`<li key=${m.id}>
        <button type="button" class="pmem" onClick=${() => setEditing(m)}>
          <span class="row">
            ${m.pinned ? html`<${Icon} name="pin" size=${13} class="pmem-pin" label="Pinned" />` : null}
            <span class="pmem-title truncate">${m.title || 'Untitled'}</span>
            <${Badge} tone=${m.kind === 'note' ? 'info' : 'neutral'}>${m.kind}<//>
          </span>
          <span class="pmem-snippet">${plainSnippet(m.content, 150) || 'No content'}</span>
        </button>
      </li>`)}
    </ul>
    ${editing ? html`<${Modal} size="lg" title=${editing.isNew ? `New thread ${editing.kind}` : 'Edit thread memory'} onClose=${close}>
      <${MemoryEditor} item=${editing.isNew ? null : editing} lockScope
        defaults=${{ kind: editing.kind || 'memory', scope: 'thread', thread_id: threadId }}
        onSaved=${done} onDeleted=${done} onCancel=${close} />
    <//>` : null}
  </div>`;
}

const VERBOSITY = [
  { value: 'terse', label: 'Terse' }, { value: 'normal', label: 'Normal' }, { value: 'detailed', label: 'Detailed' },
];

export function PanelSettings({ thread }) {
  const settings = useStore((s) => s.settings);
  const base = thread.settings || {};
  const [form, setForm] = useState(base);
  const [busy, setBusy] = useState(false);
  useEffect(() => { setForm(thread.settings || {}); }, [thread.id, JSON.stringify(thread.settings || {})]);

  const keys = ['model', 'effort', 'verbosity', 'tone', 'instructions'];
  const changed = {};
  for (const k of keys) if ((form[k] || '') !== (base[k] || '')) changed[k] = form[k] || '';
  const dirty = Object.keys(changed).length > 0;
  const patch = (p) => setForm((f) => ({ ...f, ...p }));

  const save = async (e) => {
    e.preventDefault();
    if (!dirty) return;
    setBusy(true);
    const t = await attempt(() => api.patchThread(thread.id, { settings: changed }), 'Thread settings saved');
    setBusy(false);
    if (t && t.id) actions.upsertThread(t);
  };

  const models = ((settings && settings.models) || []).map((m) => ({ value: m.id, label: m.label || m.id }));
  const efforts = ((settings && settings.efforts) || ['low', 'medium', 'high']).map((x) => ({ value: x, label: x }));

  return html`<form class="panel-section panel-form" onSubmit=${save}>
    <p class="panel-note">Applies to this thread's lead agent from its next turn. Empty fields fall back to your global profile.</p>
    <${Field} label="Model"><${Select} value=${form.model || ''} onChange=${(model) => patch({ model })} options=${models} /><//>
    <div class="field-row">
      <${Field} label="Effort"><${Select} value=${form.effort || ''} onChange=${(effort) => patch({ effort })} options=${efforts} /><//>
      <${Field} label="Verbosity"><${Select} value=${form.verbosity || 'normal'} onChange=${(verbosity) => patch({ verbosity })} options=${VERBOSITY} /><//>
    </div>
    <${Field} label="Tone" hint="For example: direct, warm, formal">
      <input class="input" value=${form.tone || ''} placeholder="Use global default" onInput=${(e) => patch({ tone: e.target.value })} />
    <//>
    <${Field} label="Custom instructions">
      <textarea class="input textarea" rows="6" value=${form.instructions || ''} placeholder="Anything agents in this thread should always keep in mind"
        onInput=${(e) => patch({ instructions: e.target.value })}></textarea>
    <//>
    <div class="row">
      <${Button} variant="primary" type="submit" busy=${busy} disabled=${!dirty}>Save<//>
      <${Button} variant="ghost" disabled=${!dirty || busy} onClick=${() => setForm(base)}>Reset<//>
    </div>
  </form>`;
}

export function PanelSchedule({ threadId }) {
  const version = useStore((s) => s.schedVersion[threadId] || 0);
  const epoch = useStore((s) => s.epoch);
  const agents = useStore((s) => s.agents);
  const now = useNow(20000);
  const { data, error, loading, reload, setData } = useAsync(() => api.schedules(threadId), [threadId, version, epoch]);
  const items = (data || []).slice().sort((a, b) => String(a.next_run_at || '').localeCompare(String(b.next_run_at || '')));

  const remove = async (sc) => {
    const ok = await confirmDialog({
      title: 'Delete this wake-up?', danger: true, confirmLabel: 'Delete',
      body: html`<p>${sc.note || 'Scheduled wake-up'}${sc.every_seconds ? ' (recurring)' : ''} will no longer run.</p>`,
    });
    if (!ok) return;
    if (await attempt(() => api.deleteSchedule(sc.id))) {
      setData((d) => (d || []).filter((x) => x.id !== sc.id));
      toast('Wake-up deleted', 'ok');
    }
  };

  return html`<div class="panel-section">
    ${error && !items.length ? html`<${ErrorBox} error=${error} onRetry=${reload} compact />` : null}
    ${loading && !data ? html`<${Loading} />` : null}
    ${data && !items.length ? html`<${Empty} icon="clock" title="No scheduled wake-ups">
      Agents can schedule themselves to wake later or on a recurring basis. Ask the lead to check back at a time and it will appear here.<//>` : null}
    <ul class="sched-list">
      ${items.map((sc) => {
        const agent = agents[sc.agent_id];
        return html`<li key=${sc.id} class=${cx('sched', sc.enabled === false && 'is-disabled')}>
          <div class="sched-main">
            <div class="sched-note">${sc.note || 'Wake-up'}</div>
            <div class="row-wrap sched-meta">
              ${agent ? html`<${RoleChip} role=${agent.role} label=${agent.name} />` : html`<span class="muted mono">${sc.agent_id}</span>`}
              <span title=${fullTime(sc.next_run_at)}><${Icon} name="clock" size=${12} class="inline-icon" /> ${inTime(sc.next_run_at, now)}</span>
              ${sc.every_seconds ? html`<${Badge} tone="info">every ${duration(sc.every_seconds)}<//>` : html`<${Badge}>once<//>`}
              ${sc.enabled === false ? html`<${Badge} tone="warn">paused<//>` : null}
            </div>
            <div class="muted sched-when">${fullTime(sc.next_run_at)}</div>
          </div>
          <${IconButton} icon="trash" label="Delete wake-up" class="is-danger" onClick=${() => remove(sc)} />
        </li>`;
      })}
    </ul>
  </div>`;
}
