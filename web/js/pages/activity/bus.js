// Bus: the inter-agent message stream of a thread.
import { html, useMemo, useState } from '../../lib/preact.js';
import { Icon } from '../../lib/icons.js';
import { useStickyScroll } from '../../lib/hooks.js';
import { roleHue, roleLabel } from '../../lib/format.js';
import { clockSec, fullTime } from '../../lib/time.js';
import { useStore } from '../../store.js';
import { links } from '../../router.js';
import { AgentLink, Empty, Markdown, Select } from '../../components/ui.js';
import { sortAgents } from '../../lib/format.js';

const RENDER_MAX = 300;

function toLabel(m, agents) {
  if (m.to_name) return m.to_name;
  const to = m.to || 'all';
  if (to === 'all') return 'everyone';
  if (to.startsWith('role:')) return roleLabel(to.slice(5)) + 's';
  if (agents[to]) return agents[to].name;
  return to;
}

function toHue(m, agents) {
  const to = m.to || '';
  if (to.startsWith('role:')) return roleHue(to.slice(5));
  if (to === 'lead' || to === 'director') return roleHue(to);
  if (agents[to]) return roleHue(agents[to].role);
  return null;
}

function involves(m, agent) {
  if (!agent) return true;
  if (m.from_agent_id === agent.id) return true;
  const to = m.to || '';
  return to === agent.id || to === 'all' || to === `role:${agent.role}` || to === agent.role;
}

export function BusView({ messages, agents: agentList }) {
  const agents = useStore((s) => s.agents);
  const threads = useStore((s) => s.threads);
  const [filter, setFilter] = useState('');
  const [onlyDirect, setOnlyDirect] = useState(false);
  const filterAgent = filter ? agents[filter] : null;

  const shown = useMemo(() => {
    let list = messages;
    if (filterAgent) {
      list = list.filter((m) => (onlyDirect
        ? m.from_agent_id === filterAgent.id || m.to === filterAgent.id
        : involves(m, filterAgent)));
    }
    return list.length > RENDER_MAX ? list.slice(list.length - RENDER_MAX) : list;
  }, [messages, filter, onlyDirect, filterAgent && filterAgent.role]);

  const last = shown.length ? shown[shown.length - 1].id : '';
  const { ref, onScroll, atBottom, toBottom } = useStickyScroll(`${last}:${shown.length}`, filter);
  const options = [{ value: '', label: 'All agents' }].concat(sortAgents(agentList).map((a) => ({ value: a.id, label: a.name || a.id })));

  return html`<section class="bus" aria-label="Messages between agents">
    <div class="view-bar">
      <h2 class="section-title">${messages.length === 1 ? '1 message' : `${messages.length} messages`} between agents</h2>
      <div class="row">
        ${filter ? html`<label class="check"><input type="checkbox" checked=${onlyDirect} onChange=${(e) => setOnlyDirect(e.target.checked)} /> Direct only</label>` : null}
        <${Icon} name="filter" size=${14} class="muted" />
        <${Select} value=${filter} onChange=${setFilter} options=${options} aria-label="Filter by agent" style="width:180px" />
      </div>
    </div>
    <div class="bus-wrap">
      <div class="bus-scroll" ref=${ref} onScroll=${onScroll} role="log" aria-label="Messages" tabindex="0">
        ${!shown.length ? html`<${Empty} icon="bus" title=${messages.length ? 'No messages for this agent' : 'No messages yet'}>
            ${messages.length ? 'Try another agent or clear the filter.' : 'Messages between agents appear here.'}<//>`
          : html`<ol class="bus-list">
            ${messages.length > shown.length && !filter ? html`<li class="bus-trim muted">Showing the latest ${shown.length} messages</li>` : null}
            ${shown.map((m) => {
              const from = agents[m.from_agent_id];
              const hue = toHue(m, agents);
              return html`<li class="bus-msg" key=${m.id} style=${`--rh:${roleHue(from ? from.role : 'agent')}`}>
                <div class="bus-head">
                  ${m.from_agent_id ? html`<${AgentLink} id=${m.from_agent_id} name=${m.from_name} agent=${from} class="bus-from role-text" />`
                    : html`<strong class="bus-from">${m.from_name || 'You'}</strong>`}
                  <${Icon} name="arrow-right" size=${12} class="muted" />
                  ${agents[m.to] ? html`<${AgentLink} agent=${agents[m.to]} class="bus-to role-text" />`
                    : html`<span class=${hue == null ? 'bus-to' : 'bus-to role-text'} style=${hue == null ? null : `--rh:${hue}`}>${toLabel(m, agents)}</span>`}
                  ${m.other_thread_id ? html`<span class="muted">in <a href=${links.threadActivity(m.other_thread_id, { view: 'messages' })}>${(threads[m.other_thread_id] || {}).title || 'another thread'}</a></span>` : null}
                  <time class="time" title=${fullTime(m.created_at)}>${clockSec(m.created_at)}</time>
                </div>
                <${Markdown} text=${m.body} class="md-compact bus-body" />
              </li>`;
            })}
          </ol>`}
      </div>
      ${!atBottom ? html`<button type="button" class="jump-pill bus-jump" onClick=${() => toBottom(true)}>
        <${Icon} name="arrow-down" size=${13} /> Jump to latest</button>` : null}
    </div>
  </section>`;
}
