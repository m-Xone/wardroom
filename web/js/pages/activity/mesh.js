// The communication mesh: who is talking to whom in a thread, live. One component serves mission control's
// Mesh tab (the whole thread, with a mission filter) and the agent page (one agent and its neighbours).
// The same connections are available as a table, and selecting one lists what passed along it.
import { html, useLayoutEffect, useMemo, useRef, useState } from '../../lib/preact.js';
import { useNow, useStored } from '../../lib/hooks.js';
import { plural } from '../../lib/format.js';
import { ago, clockSec, fullTime } from '../../lib/time.js';
import { links } from '../../router.js';
import { AgentLink, IconButton, Markdown, Segmented, Select, cx } from '../../components/ui.js';
import { Clamp } from '../agent/data.js';
import { GEOM, YOU, buildMesh, edgeWords } from './mesh-model.js';
import { MeshGraph } from './mesh-graph.js';

/** How many nodes fit side by side at full size in the element `ref` points at. */
function useSlots(ref, fallback) {
  const [slots, setSlots] = useState(fallback);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return undefined;
    const measure = () => {
      const w = el.clientWidth;
      if (w > 0) setSlots(Math.max(2, Math.min(14, Math.floor((w - GEOM.padX * 2) / GEOM.slot))));
    };
    measure();
    if (typeof ResizeObserver === 'undefined') {
      window.addEventListener('resize', measure);
      return () => window.removeEventListener('resize', measure);
    }
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return slots;
}

function Party({ id, name, agentsById }) {
  if (id === YOU) return html`<strong>${name === 'You' ? 'You' : name}</strong>`;
  const agent = agentsById[id];
  return agent ? html`<${AgentLink} agent=${agent} class="role-text" />` : html`<strong>${name}</strong>`;
}

/** Everything between two parties: why they are joined, and the messages that passed, oldest first. */
function Between({ model, pair, agentsById, threadId, onClose }) {
  const edges = model.edges.filter((e) => e.pair === pair);
  if (!edges.length) return null;
  const [a, b] = [edges[0].from, edges[0].to];
  const names = { [a]: edges[0].fromName, [b]: edges[0].toName };
  const seen = new Set();
  const msgs = [];
  for (const e of edges) for (const m of e.msgs) if (!seen.has(m.id)) { seen.add(m.id); msgs.push({ m, from: e.from, to: e.to }); }
  msgs.sort((x, y) => String(x.m.created_at || '').localeCompare(String(y.m.created_at || '')));
  const shown = msgs.slice(-40);
  const notes = edges.flatMap((e) => e.notes);
  const withYou = a === YOU || b === YOU;
  return html`<section class="mesh-between" aria-label=${`Between ${names[a]} and ${names[b]}`}>
    <div class="mesh-between-head">
      <h3 class="mesh-between-title">Between <${Party} id=${a} name=${names[a]} agentsById=${agentsById} /> and
        ${' '}<${Party} id=${b} name=${names[b]} agentsById=${agentsById} /></h3>
      <${IconButton} icon="x" label="Close this connection" onClick=${onClose} />
    </div>
    ${notes.length ? html`<p class="mesh-between-why">${notes.join('. ')}.</p>` : null}
    ${shown.length ? html`<ol class="mesh-msgs">
      ${msgs.length > shown.length ? html`<li class="muted">The latest ${shown.length} of ${msgs.length} messages.</li>` : null}
      ${shown.map(({ m, from, to }) => html`<li key=${`${m.id}:${to}`}>
        <div class="mesh-msg-head">
          <${Party} id=${from} name=${names[from]} agentsById=${agentsById} />
          <span class="muted" aria-label="to">→</span>
          <span>${m.to === 'all' || String(m.to || '').startsWith('role:') ? `${m.to_name || 'everyone'}, ${names[to]} among them` : names[to]}</span>
          <time class="time" title=${fullTime(m.created_at)}>${clockSec(m.created_at)}</time>
        </div>
        <${Clamp} height=${130}><${Markdown} text=${m.body} class="md-compact" /><//>
      </li>`)}
    </ol>` : html`<p class="muted">${withYou && threadId
      ? html`What you and the lead say to each other is the thread's conversation. <a href=${links.thread(threadId)}>Open the conversation</a>`
      : 'Neither has sent the other a message yet. Messages between them will be listed here as they pass.'}</p>`}
  </section>`;
}

function Connections({ model, agentsById, selected, onSelect, now }) {
  if (!model.edges.length) return html`<p class="muted">No connections yet.</p>`;
  return html`<div class="mesh-table-wrap"><table class="mesh-table">
    <caption class="mesh-caption">Connections<span class="sr-only">: who sends to whom, why, how many messages, and when the last one passed</span></caption>
    <thead><tr><th scope="col">From</th><th scope="col">To</th><th scope="col">What joins them</th>
      <th scope="col" class="num">Messages</th><th scope="col" class="num">Last</th><th scope="col"><span class="sr-only">Read</span></th></tr></thead>
    <tbody>
      ${model.edges.map((e) => html`<tr key=${e.key} class=${cx(selected === e.pair && 'is-selected')}>
        <td><${Party} id=${e.from} name=${e.fromName} agentsById=${agentsById} /></td>
        <td><${Party} id=${e.to} name=${e.toName} agentsById=${agentsById} /></td>
        <td>${edgeWords(e)}</td>
        <td class="num">${e.count || '–'}</td>
        <td class="num">${e.last ? html`<time title=${fullTime(e.last)}>${ago(e.last, now)}</time>` : '–'}</td>
        <td class="num"><button type="button" class="link-btn" aria-pressed=${String(selected === e.pair)}
          onClick=${() => onSelect(selected === e.pair ? null : e.pair)}>${selected === e.pair ? 'Close' : 'Read'}</button></td>
      </tr>`)}
    </tbody>
  </table></div>`;
}

function Legend({ model, compact }) {
  const anyRunning = model.nodes.some((n) => n.agent && n.agent.status === 'running');
  const anyRetired = model.nodes.some((n) => n.agent && n.agent.status === 'retired');
  return html`<p class=${cx('mesh-legend', compact && 'is-compact')}>
    <span><svg width="26" height="8" aria-hidden="true"><path class="mesh-key-talk" d="M1 4H25" /></svg> messages, thicker for more</span>
    <span><svg width="26" height="8" aria-hidden="true"><path class="mesh-key-quiet" d="M1 4H25" /></svg> who assigns, reviews, reports</span>
    ${anyRunning ? html`<span><svg width="14" height="14" aria-hidden="true"><circle class="mesh-key-ring" cx="7" cy="7" r="5.5" /></svg> working now</span>` : null}
    ${anyRetired ? html`<span><svg width="14" height="14" aria-hidden="true"><circle class="mesh-key-retired" cx="7" cy="7" r="5.5" /></svg> retired</span>` : null}
    ${compact ? null : html`<span class="mesh-legend-note">Colour is the sender's role. Select a line to read what passed along it.</span>`}
  </p>`;
}

/**
 * @param focusId  an agent id for its ego-network (compact, no filters); omit for the whole thread
 * @param missionId, onMission  the mission filter of the whole-thread view
 */
export function Mesh({ threadId, agents, missions, tasks, bus, leadId, agentsById, focusId = '', missionId = '', onMission }) {
  const compact = !!focusId;
  const box = useRef(null);
  const slots = useSlots(box, compact ? 3 : 8);
  const [showRetired, setShowRetired] = useStored('mesh.retired', true);
  const [mode, setMode] = useStored('mesh.mode', 'picture');
  const [selected, setSelected] = useState(null);
  const now = useNow(30000);
  const model = useMemo(() => buildMesh({ agents, missions, tasks, bus, leadId, missionId, showRetired, focusId, maxSlots: slots }),
    [agents, missions, tasks, bus, leadId, missionId, showRetired, focusId, slots]);
  const table = !compact && mode === 'table';
  const live = selected && model.edges.some((e) => e.pair === selected) ? selected : null;
  const agentCount = model.nodes.filter((n) => n.agent).length;
  const links_ = model.edges.filter((e) => e.count > 0).length;
  const label = compact ? 'Who this agent is talking to' : 'Communication mesh of this thread';

  const summary = !agentCount ? '' : model.messages
    ? `${plural(agentCount, 'agent')}, ${plural(model.messages, 'message')} along ${plural(links_, 'line')}${bus.length >= 300 ? ' (the latest messages only)' : ''}.`
    : `${plural(agentCount, 'agent')}. Nobody has messaged anybody yet; the lines show who works for whom.`;

  return html`<section class=${cx('mesh', compact && 'is-compact')} aria-label=${label}>
    ${compact ? null : html`<div class="mesh-bar">
      <p class="mesh-summary" role="status">${summary}</p>
      <div class="mesh-controls">
        ${missions.length > 1 && onMission ? html`<${Select} value=${missionId} onChange=${onMission} aria-label="Show one mission"
          options=${[{ value: '', label: 'All missions' }].concat(missions.map((m) => ({ value: m.id, label: m.title || 'Untitled mission' })))} />` : null}
        ${model.retired ? html`<label class="check"><input type="checkbox" checked=${showRetired}
          onChange=${(e) => setShowRetired(e.target.checked)} /> Show retired (${model.retired})</label>` : null}
        <${Segmented} size="sm" label="Show the mesh as" value=${table ? 'table' : 'picture'} onChange=${setMode}
          options=${[{ value: 'picture', label: 'Picture' }, { value: 'table', label: 'Table' }]} />
      </div>
    </div>`}
    <div class="mesh-body" ref=${box}>
      ${!model.nodes.length ? html`<p class="muted">${compact ? 'It has not been connected to anyone yet. Lines appear when it is given work or exchanges a message.'
          : 'No agents to draw yet. They appear here as the lead commissions a crew.'}</p>`
        : table ? html`<${Connections} model=${model} agentsById=${agentsById} selected=${live} onSelect=${setSelected} now=${now} />`
        : html`<${MeshGraph} model=${model} bus=${bus} selected=${live} onSelect=${setSelected} label=${label} />
          <${Legend} model=${model} compact=${compact} />`}
    </div>
    ${live ? html`<${Between} model=${model} pair=${live} agentsById=${agentsById} threadId=${threadId} onClose=${() => setSelected(null)} />` : null}
  </section>`;
}
