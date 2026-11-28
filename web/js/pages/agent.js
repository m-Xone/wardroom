// The agent page. In reading order: who this is and what state it is in (header, always visible); what it is
// doing right now (the live stream, with steering docked under it); who it is talking to, what it is working on,
// where it comes from and what it has cost (side column, which stacks under the stream on narrow screens).
import { html, useEffect } from '../lib/preact.js';
import { useMediaQuery, useNow } from '../lib/hooks.js';
import { links, setQuery } from '../router.js';
import { Empty, Loading, cx } from '../components/ui.js';
import { STREAM_VIEWS } from './activity/transcript.js';
import { useAgentContext, useLineage, useTraffic, useTrafficSignal } from './agent/data.js';
import { AgentHeader } from './agent/header.js';
import { AgentStream } from './agent/stream.js';
import { Steering } from './agent/steering.js';
import { AgentSide } from './agent/side.js';

function AgentView({ ctx, query }) {
  const { agent, threadId, heir, who } = ctx;
  const wide = useMediaQuery('(min-width: 1100px)');
  const now = useNow(30000);
  const lineage = useLineage(agent.id, `${agent.status}:${agent.heir_id || ''}:${agent.elder ? 1 : 0}`);
  const traffic = useTraffic(agent.id, useTrafficSignal(agent, threadId));
  const view = STREAM_VIEWS.some((v) => v.value === query.tab) ? query.tab : 'all';

  useEffect(() => {
    // after the shell has set the generic title for this route
    const t = setTimeout(() => { document.title = `${agent.name || 'Agent'} · Wardroom`; }, 0);
    return () => clearTimeout(t);
  }, [agent.name]);

  return html`<div class="page agp">
    <${AgentHeader} ctx=${ctx} lineage=${lineage.data} />
    <div class=${cx('agp-body', wide && 'is-wide')}>
      <div class="agp-main">
        <${AgentStream} agent=${agent} who=${who} heir=${heir} view=${view} onView=${(v) => setQuery({ tab: v === 'all' ? null : v })}
          testament=${lineage.data ? lineage.data.testament : null} testamentKnown=${!!lineage.data} />
        <${Steering} ctx=${ctx} traffic=${traffic} />
      </div>
      <${AgentSide} ctx=${ctx} traffic=${traffic} lineage=${lineage} now=${now} />
    </div>
  </div>`;
}

export function AgentPage({ agentId, query }) {
  const ctx = useAgentContext(agentId);
  const known = !!ctx.agent;
  useEffect(() => { if (!known) document.title = 'Agent · Wardroom'; }, [agentId, known]);
  if (!ctx.agent) {
    return html`<div class="page">${ctx.missing
      ? html`<${Empty} icon="agents" title=${ctx.missing.status === 404 ? 'No such agent' : 'Could not load this agent'}
          action=${html`<a class="btn btn-default" href=${links.activity()}>See what is running</a>`}>
          ${ctx.missing.status === 404 ? 'It may have belonged to a thread that was deleted.' : ctx.missing.message}<//>`
      : html`<${Loading} label="Loading…" />`}</div>`;
  }
  return html`<${AgentView} ctx=${ctx} query=${query || {}} />`;
}
