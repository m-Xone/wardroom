// Thread side-panel tab: Decisions. What this thread's agents have to work to, and what is no longer in force. The text is shown as it was
// written, not rendered: an agent may have it from somewhere else.
import { html, useState } from '../lib/preact.js';
import { useAsync, useNow } from '../lib/hooks.js';
import { ago, fullTime } from '../lib/time.js';
import { api } from '../api.js';
import { useStore } from '../store.js';
import { Badge, Button, Empty, ErrorBox, Loading, cx } from './ui.js';
import { attempt, confirmDialog, toast } from './overlays.js';

const KIND = { interface: 'Interface', constraint: 'Constraint' };      // any other is just a decision
const LONG = 280;

function Decision({ d, now, onChange }) {
  const inForce = d.status === 'active';
  const long = d.content.length > LONG;
  const [all, setAll] = useState(false);
  return html`<li class=${cx('decision', !inForce && 'is-disabled')}>
    <div class="decision-title">${d.title}</div>
    <div class="decision-text">${long && !all ? `${d.content.slice(0, LONG).trimEnd()}…` : d.content}</div>
    <div class="row-wrap sched-meta">
      <span title=${fullTime(d.created_at)}>${d.author ? `${d.author}, ` : ''}${ago(d.created_at, now)}</span>
      ${KIND[d.kind] ? html`<${Badge}>${KIND[d.kind]}<//>` : null}
      ${inForce ? null : html`<${Badge} tone=${d.status === 'withdrawn' ? 'warn' : null}>${d.status === 'withdrawn' ? 'withdrawn' : 'replaced'}<//>`}
      <span class="decision-actions">
      ${long ? html`<${Button} size="sm" variant="ghost" aria-expanded=${String(all)} onClick=${() => setAll(!all)}>${all ? 'Show less' : 'Show all'}<//>` : null}
      <${Button} size="sm" variant="ghost" onClick=${() => onChange(d, !inForce)}>${inForce ? 'Withdraw' : 'Put back'}<//>
      </span>
    </div>
  </li>`;
}

export function PanelDecisions({ threadId }) {
  const version = useStore((s) => s.decisionVersion[threadId] || 0);
  const epoch = useStore((s) => s.epoch);
  const now = useNow();
  const { data, error, loading, reload } = useAsync(() => api.decisions(threadId), [threadId, version, epoch]);
  const items = data || [];
  const active = items.filter((d) => d.status === 'active');
  const past = items.filter((d) => d.status !== 'active');

  const change = async (d, inForce) => {
    if (!inForce) {
      const ok = await confirmDialog({
        title: 'Withdraw this decision?', danger: true, confirmLabel: 'Withdraw',
        body: html`<p><strong>${d.title}</strong></p><p>Agents will not be shown it any more, and those in this thread are told not to follow it. You can put it back later.</p>`,
      });
      if (!ok) return;
    }
    if (await attempt(() => api.patchDecision(d.id, { in_force: inForce }))) {
      toast(inForce ? 'Decision is in force again' : 'Decision withdrawn', 'ok');
      reload();
    }
  };

  return html`<div class="panel-section">
    ${error && !data ? html`<${ErrorBox} error=${error} onRetry=${reload} compact />` : null}
    ${loading && !data ? html`<${Loading} />` : null}
    ${data && !items.length ? html`<${Empty} icon="list" title="No decisions yet">
      Agents record here what others must build to, such as a file format. You can withdraw what is wrong.<//>` : null}
    ${items.length ? html`<p class="panel-note">Every agent in this thread works to these. Withdraw one that is wrong, and they are told.</p>` : null}
    ${items.length && !active.length ? html`<p class="panel-note">None is in force.</p>` : null}
    <ul class="sched-list" aria-label="In force">${active.map((d) => html`<${Decision} key=${d.id} d=${d} now=${now} onChange=${change} />`)}</ul>
    ${past.length ? html`<details class="todo-closed">
      <summary class="section-title">No longer in force (${past.length})</summary>
      <ul class="sched-list">${past.map((d) => html`<${Decision} key=${d.id} d=${d} now=${now} onChange=${change} />`)}</ul>
    </details>` : null}
  </div>`;
}
