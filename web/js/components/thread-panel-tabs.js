// Thread side-panel tabs: Memory, Settings, Schedule.
import { html, useEffect, useState } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { useAsync, useNow } from '../lib/hooks.js';
import { duration, fullTime, inTime } from '../lib/time.js';
import { api } from '../api.js';
import { actions, useStore } from '../store.js';
import { links } from '../router.js';
import { Badge, Button, Empty, ErrorBox, Field, IconButton, Loading, RoleChip, Select, cx } from './ui.js';
import { Modal, attempt, confirmDialog, toast } from './overlays.js';
import { MemoryEditor } from './memory-editor.js';
import { MemoryRows } from '../pages/memory/row.js';
import { memoryLink } from '../pages/memory/levels.js';
import { useThrottled } from '../pages/memory/live.js';
import { HostList } from '../pages/settings/network.js';
import { allowHostForThread, removeHostForThread } from '../pages/settings/egress-lib.js';

const NO_ROLES = [];

/** What this thread's agents know: the thread's own items, then each mission's working notes. Same rows as the Memory page. */
export function PanelMemory({ threadId }) {
  const version = useThrottled(useStore((s) => s.memoryVersion), 350);
  const epoch = useStore((s) => s.epoch);
  const roles = useStore((s) => (s.settings && s.settings.roles) || NO_ROLES);
  const missions = useStore((s) => s.missions);
  const now = useNow();
  const { data, error, loading, reload } = useAsync(() => api.memory({ thread_id: threadId }), [threadId, version, epoch]);
  const [creating, setCreating] = useState(null);     // kind | null
  const items = (data || []).filter((m) => m.thread_id === threadId);
  const own = items.filter((m) => m.scope !== 'mission');
  const byMission = new Map();
  for (const m of items) if (m.scope === 'mission') { if (!byMission.has(m.mission_id)) byMission.set(m.mission_id, []); byMission.get(m.mission_id).push(m); }
  const missionTitle = (id) => (missions[id] ? missions[id].title : null);
  const ctx = { roles, now, threadTitle: () => null, missionTitle, hideThread: true, fixedThread: threadId };
  const close = () => setCreating(null);

  return html`<div class="panel-section">
    <div class="row panel-actions">
      <${Button} size="sm" icon="plus" onClick=${() => setCreating('memory')}>Memory<//>
      <${Button} size="sm" icon="plus" onClick=${() => setCreating('note')}>Note<//>
      <${Button} size="sm" icon="plus" onClick=${() => setCreating('lesson')}>Lesson<//>
      <span class="grow"></span>
      <a class="panel-count" href=${memoryLink({ level: 'thread', thread: threadId })} title="Open this thread in Memory">All memory</a>
    </div>
    ${error && !data ? html`<${ErrorBox} error=${error} onRetry=${reload} compact />` : null}
    ${loading && !data ? html`<${Loading} />` : null}
    ${data && !items.length ? html`<${Empty} icon="memory" title="No thread memory yet">
      What agents learn that only matters in this thread.<//>` : null}
    ${own.length ? html`<section class="mm-group" aria-label="This thread">
      ${byMission.size ? html`<h3 class="mm-group-title"><span>This thread</span><span class="mm-group-count">${own.length}</span></h3>` : null}
      <${MemoryRows} items=${own} ctx=${ctx} onChanged=${reload} label="Memory of this thread" />
    </section>` : null}
    ${Array.from(byMission, ([id, list]) => html`<section key=${id} class="mm-group" aria-label=${missionTitle(id) || 'Mission'}>
      <h3 class="mm-group-title"><span>Mission: ${missionTitle(id) || 'untitled'}</span><span class="mm-group-count">${list.length}</span></h3>
      <${MemoryRows} items=${list} ctx=${{ ...ctx, hideMission: true }} onChanged=${reload} label="Memory of this mission" />
    </section>`)}
    ${creating ? html`<${Modal} size="lg" title=${`New ${creating} in this thread`} onClose=${close}>
      <${MemoryEditor} key=${creating} item=${null} fixedThread=${threadId}
        defaults=${{ kind: creating, scope: 'thread', thread_id: threadId }}
        onSaved=${() => { close(); reload(); }} onCancel=${close} />
    <//>` : null}
  </div>`;
}

/** The extra sites this thread's sandboxes may reach, on top of the global list (Settings). One request per change. */
function ThreadNetwork({ thread }) {
  const egress = useStore((s) => (s.settings ? s.settings.egress : null));
  const mine = useStore((s) => !s.settings || !s.settings.user || s.settings.user.role === 'admin');
  if (!egress) return null;
  const hosts = (thread.settings && thread.settings.egress_allow) || [];
  const idle = egress.mode === 'public';
  return html`<div class="panel-net">
    <h3 class="net-title">Sites this thread’s sandboxes may also reach <span class="net-count">${hosts.length}</span></h3>
    <p class="panel-note">Added to <a href=${links.settings('network')}>your global list</a> for code run in this thread only. No agent can change it.
      ${idle ? ' Not in use right now: sandboxes can reach the public internet.' : ''}</p>
    ${!mine ? html`<p class="panel-note">${hosts.length ? hosts.join(', ') : 'None.'} An administrator changes this.</p>` : html`<${HostList} hosts=${hosts} label="this thread’s extra sites" emptyText="None. This thread’s sandboxes reach what the global list allows."
      addedText=${(h) => `${h} allowed for this thread`}
      onAdd=${(h) => allowHostForThread(thread.id, h)} onRemove=${(h) => removeHostForThread(thread.id, h)} />`}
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
  const keys = ['model', 'effort', 'verbosity', 'tone', 'instructions'];
  // Reset the form when one of ITS fields changes on the server, not when another part of the thread's settings
  // does (adding a site below must not throw away what is being typed here).
  useEffect(() => { setForm(thread.settings || {}); }, [thread.id, JSON.stringify(keys.map((k) => base[k] || ''))]);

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

  return html`<div class="panel-section panel-settings">
  <form class="panel-form" onSubmit=${save}>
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
  </form>
  <${ThreadNetwork} thread=${thread} />
  </div>`;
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
      Ask the lead to check back at a certain time.<//>` : null}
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
