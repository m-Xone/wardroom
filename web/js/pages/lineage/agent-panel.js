// Beside the tree: the agent that is selected. Where it sits in the family, the testament it left when it
// handed its seat on, and its bequest (what it added, kept, revised and dropped). From GET /agents/{id}/lineage.
import { html, useState } from '../../lib/preact.js';
import { useAsync } from '../../lib/hooks.js';
import { fmtCost, plural } from '../../lib/format.js';
import { api } from '../../api.js';
import { useStore } from '../../store.js';
import { links } from '../../router.js';
import { AgentAvatar, AgentLink, ErrorBox, IconButton, Loading, Markdown, cx } from '../../components/ui.js';
import { useThrottled } from '../memory/live.js';
import { livedWords } from './tree.js';

const VERB = { created: 'Added', kept: 'Kept', revised: 'Revised', dropped: 'Dropped', edited: 'Edited', retired: 'Retired',
  restored: 'Restored', displaced: 'Displaced' };
const ORDER = ['created', 'revised', 'kept', 'dropped'];

function Names({ agents, max = 5 }) {
  const shown = agents.slice(0, max);
  return html`${shown.map((a, i) => html`${i ? ', ' : ''}<${AgentLink} agent=${a} />`)}${agents.length > max ? ` and ${agents.length - max} more` : ''}`;
}

function Clamp({ children, lines = 9 }) {
  const [open, setOpen] = useState(false);
  const [long, setLong] = useState(false);
  const px = lines * 21;
  const measure = (el) => { if (el && !open) { const is = el.scrollHeight > px + 30; if (is !== long) setLong(is); } };
  return html`<div class=${cx('clamp', long && !open && 'is-clamped')}>
    <div class="clamp-body" ref=${measure} style=${long && !open ? `max-height:${px}px` : null}>${children}</div>
    ${long ? html`<button type="button" class="link-btn" aria-expanded=${String(open)} onClick=${() => setOpen(!open)}>${open ? 'Show less' : 'Read all of it'}</button>` : null}
  </div>`;
}

export function AgentPanel({ agentId, summary, onClose }) {
  const lineageVersion = useStore((s) => s.lineageVersion);
  const memoryVersion = useStore((s) => s.memoryVersion);
  const epoch = useStore((s) => s.epoch);
  const version = useThrottled(`${lineageVersion}:${memoryVersion}`, 500);
  const { data, error, loading, reload } = useAsync(() => api.agentLineage(agentId), [agentId, version, epoch]);
  const fresh = data && data.agent && data.agent.id === agentId ? data : null;
  const a = fresh ? fresh.agent : null;
  const name = (a && a.name) || (summary && summary.name) || 'Agent';
  const retired = a ? a.status === 'retired' : summary && summary.status === 'retired';

  let body = null;
  if (error && !fresh) body = html`<${ErrorBox} error=${error} onRetry=${reload} compact />`;
  else if (!fresh) body = loading ? html`<${Loading} />` : null;
  else {
    const heir = a.heir_id ? fresh.descendants.find((d) => d.id === a.heir_id) : null;
    const others = fresh.descendants.filter((d) => d.id !== a.heir_id);
    const groups = new Map();
    for (const e of fresh.bequest || []) { if (!groups.has(e.op)) groups.set(e.op, []); groups.get(e.op).push(e); }
    const ops = ORDER.filter((op) => groups.has(op)).concat(Array.from(groups.keys()).filter((op) => !ORDER.includes(op)));
    const thread = summary && summary.thread_title;
    body = html`
      <p class="lin-panel-line">Generation ${a.generation || 1}${thread ? html` · in <a href=${links.thread(a.thread_id)}>${thread}</a>` : null}</p>
      <p class="lin-panel-line muted">${livedWords({ ...a, retired_at: a.retired_at })} · ${plural(a.turns || 0, 'turn')} · ${fmtCost((a.usage || {}).cost_usd)}</p>
      ${fresh.ancestors.length ? html`<p class="lin-panel-line">${fresh.ancestors[0].heir_id === a.id ? 'Took over the seat of ' : 'Descends from '}
        <${AgentLink} agent=${fresh.ancestors[0]} />${fresh.ancestors.length > 1
          ? html`<span class="muted">, and before that <${Names} agents=${fresh.ancestors.slice(1)} max=${3} /></span>` : null}</p>`
        : a.parent_id ? html`<p class="lin-panel-line muted">Its parent is no longer on record.</p>` : html`<p class="lin-panel-line muted">The first of its line.</p>`}
      ${heir ? html`<p class="lin-panel-line">Handed its seat to <${AgentLink} agent=${heir} /></p>` : null}
      ${others.length ? html`<p class="lin-panel-line">${plural(others.length, 'direct descendant')}: <${Names} agents=${others} /></p>` : null}

      <h3 class="part-label">Testament</h3>
      ${fresh.testament ? html`<${Clamp}><${Markdown} text=${fresh.testament} class="md-compact" /><//>`
        : html`<p class="muted lin-panel-line">${retired ? 'It was succeeded without leaving a testament. Its heir started from the records alone.'
          : 'None. An agent writes a testament only when it hands its seat to a successor.'}</p>`}

      <h3 class="part-label">Bequest</h3>
      ${ops.length ? html`<ul class="lin-bequest">
        ${ops.map((op) => groups.get(op).map((e, i) => html`<li key=${op + i} class=${`lin-bq is-${op}`}>
          <span class="lin-bq-verb">${VERB[op] || op}</span>
          <span class="lin-bq-text"><span class="lin-bq-title">${e.title || 'a lesson that has since been deleted'}</span>
            ${e.note && !/^changed:/.test(e.note) && e.note !== 'dropped by successors' ? html`<span class="lin-bq-note"> — ${e.note}</span>` : null}</span>
        </li>`))}
      </ul>` : html`<p class="muted lin-panel-line">${retired ? 'It left no lessons of its own, and passed no verdict on the ones it was given.'
        : 'Nothing yet. An agent is asked what it would pass on when its work has settled.'}</p>`}

      ${fresh.estate.length ? html`<details class="lin-estate">
        <summary>It was given ${plural(fresh.estate.length, 'lesson')} at birth</summary>
        <ul>${fresh.estate.map((m) => html`<li key=${m.id}>${m.title}${m.status === 'retired' ? html` <span class="muted">· since retired</span>` : null}</li>`)}</ul>
      </details>` : null}`;
  }

  return html`<aside class="lin-panel" aria-label=${`${name}: testament and bequest`}>
    <header class="lin-panel-head">
      <${AgentAvatar} agent=${{ name, role: a ? a.role : summary && summary.role, status: retired ? 'retired' : 'idle' }} size=${30} />
      <h2 class="lin-panel-name"><${AgentLink} id=${agentId} name=${name} />${retired ? html` <span class="lin-panel-state">retired</span>` : null}</h2>
      <${IconButton} icon="x" label="Close" onClick=${onClose} />
    </header>
    <div class="lin-panel-body">${body}</div>
  </aside>`;
}
