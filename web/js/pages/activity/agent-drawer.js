// Agent drawer: the quick look from mission control. The same header, live stream and composer as the agent
// page (shared components, not copies), without the side column; "Open full view" leads to the page.
import { html, useState } from '../../lib/preact.js';
import { links } from '../../router.js';
import { Empty, Loading } from '../../components/ui.js';
import { Drawer } from '../../components/overlays.js';
import { useAgentContext, useLineage, useTraffic, useTrafficSignal } from '../agent/data.js';
import { AgentHeader } from '../agent/header.js';
import { AgentStream } from '../agent/stream.js';
import { Steering } from '../agent/steering.js';

export function AgentDrawer({ agentId, onClose }) {
  // Mission control keeps the thread's activity loaded; the drawer only adds what is the agent's own.
  const ctx = useAgentContext(agentId, { loadThread: false });
  const { agent, missing } = ctx;
  const [view, setView] = useState('all');
  const traffic = useTraffic(agentId, useTrafficSignal(agent, ctx.threadId), 12);
  const lineage = useLineage(agentId, agent ? `${agent.status}:${agent.heir_id || ''}` : '');
  const name = agent ? (agent.name || 'Agent') : 'Agent';

  const header = agent ? html`<${AgentHeader} ctx=${ctx} lineage=${lineage.data} compact>
    <a class="adrawer-full" href=${links.agent(agentId)}>Open full view</a>
  <//>` : html`<h2 class="modal-title">Agent</h2>`;

  return html`<${Drawer} size="lg" label=${`${name}: quick look`} header=${header} onClose=${onClose} class="adrawer"
    footer=${agent ? html`<${Steering} ctx=${ctx} traffic=${traffic} compact />` : null}>
    ${agent ? html`<${AgentStream} key=${agentId} agent=${agent} who=${ctx.who} heir=${ctx.heir} view=${view} onView=${setView}
        testament=${lineage.data ? lineage.data.testament : null} testamentKnown=${!!lineage.data} />`
      : missing ? html`<${Empty} icon="agents" title="Agent not found">${missing.message}<//>`
      : html`<${Loading} />`}
  <//>`;
}
