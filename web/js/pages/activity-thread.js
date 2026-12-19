// Mission control for one thread. One overview answers the supervising questions without clicking
// (what is the mission, where does it stand, what came out, who is working, what has it cost);
// Mesh shows who is talking to whom; Messages, Sandboxes and Files are the places to dig further.
// An agent's name anywhere leads to its page; the drawer (?agent=) is the quick look that keeps you here.
import { html, useEffect, useMemo } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { useMediaQuery, useNow } from '../lib/hooks.js';
import { plural, sumUsage } from '../lib/format.js';
import { api } from '../api.js';
import { actions, useStore } from '../store.js';
import { links, navigate, setQuery } from '../router.js';
import { Button, Empty, ErrorBox, Loading, Tabs, cx } from '../components/ui.js';
import { attempt, confirmDialog } from '../components/overlays.js';
import { CrewPanel, MissionSection } from './activity/overview.js';
import { AgentDrawer } from './activity/agent-drawer.js';
import { BusView } from './activity/bus.js';
import { Mesh } from './activity/mesh.js';
import { SandboxesView } from './activity/sandboxes.js';
import { FilesView } from './activity/files.js';
import { RequestsSection } from './activity/requests.js';

const NONE = [];
const VIEWS = ['overview', 'mesh', 'messages', 'sandboxes', 'files'];

async function cancelMission(mission) {
  const ok = await confirmDialog({
    title: 'Cancel this mission?', danger: true, confirmLabel: 'Cancel mission', cancelLabel: 'Keep running',
    body: html`<p><strong>${mission.title}</strong> will stop: running agents are interrupted and unfinished tasks are cancelled.
      Work already written to the workspace is kept.</p>`,
  });
  if (!ok) return;
  const m = await attempt(() => api.cancelMission(mission.id), 'Mission cancelled');
  if (m && m.id) actions.upsertMission(m);
}

export function ActivityThreadPage({ threadId, query }) {
  const thread = useStore((s) => s.threads[threadId]);
  const loaded = useStore((s) => s.activityLoaded[threadId]);
  const epoch = useStore((s) => s.epoch);
  const allAgents = useStore((s) => s.agents);
  const allMissions = useStore((s) => s.missions);
  const allTasks = useStore((s) => s.tasks);
  const allSandboxes = useStore((s) => s.sandboxes);
  const bus = useStore((s) => s.bus[threadId]) || NONE;
  const fetchedUsage = useStore((s) => s.usage[threadId]);
  const allRequests = useStore((s) => s.requests);
  const requests = useMemo(() => Object.values(allRequests).filter((r) => r.from.thread_id === threadId || r.to.thread_id === threadId), [allRequests, threadId]);
  const wide = useMediaQuery('(min-width: 1100px)');
  // Tick every second while a crew is working so "Running for …" keeps pace with the timeline.
  const now = useNow(thread && thread.state === 'working' ? 1000 : 15000);

  useEffect(() => { actions.loadActivity(threadId); }, [threadId, epoch]);

  const missions = useMemo(() => Object.values(allMissions).filter((m) => m.thread_id === threadId)
    .sort((a, b) => String(b.created_at || '').localeCompare(String(a.created_at || ''))), [allMissions, threadId]);
  const only = query.mission && allMissions[query.mission] ? query.mission : '';
  const shown = only ? missions.filter((m) => m.id === only) : missions;
  const agents = useMemo(() => Object.values(allAgents).filter((a) => a.thread_id === threadId), [allAgents, threadId]);
  const agentsById = useMemo(() => Object.fromEntries(agents.map((a) => [a.id, a])), [agents]);
  const tasks = useMemo(() => Object.values(allTasks).filter((t) => t.thread_id === threadId && t.kind !== 'todo'), [allTasks, threadId]);
  const sandboxes = useMemo(() => Object.values(allSandboxes).filter((s) => s.thread_id === threadId && s.status !== 'destroyed'),
    [allSandboxes, threadId]);
  // Cost and tokens update live from the agents; the number of model calls only comes with a fetch.
  const usage = useMemo(() => ({ ...sumUsage(agents.map((a) => a.usage)), requests: fetchedUsage && fetchedUsage.requests }),
    [agents, fetchedUsage]);
  const working = agents.filter((a) => a.status === 'running' || a.status === 'queued').length;

  const view = VIEWS.includes(query.view) ? query.view : 'overview';
  const openAgent = (id) => setQuery({ agent: id }, { replace: false });
  const tabs = [
    { id: 'overview', label: 'Overview' },
    { id: 'mesh', label: 'Mesh' },
    { id: 'messages', label: 'Messages', count: bus.length },
    { id: 'sandboxes', label: 'Sandboxes', count: sandboxes.length },
    { id: 'files', label: 'Files' },
  ];

  if (loaded && loaded.error && !thread) {
    return html`<div class="page"><${Empty} icon="activity" title=${loaded.status === 404 ? 'Thread not found' : 'Could not load activity'}
      action=${html`<${Button} onClick=${() => navigate(links.activity())}>All activity<//>`}>${loaded.error}<//></div>`;
  }

  let body;
  if (!loaded) body = html`<${Loading} label="Loading…" />`;
  else if (view === 'overview') {
    body = html`<div class=${cx('mc', wide && 'is-split')}>
      <div class="mc-main">
        ${only ? null : html`<${RequestsSection} requests=${requests} threadId=${threadId} now=${now} />`}
        ${only && missions.length > 1 ? html`<p class="mc-filter">Showing one mission.
          <button type="button" class="link-btn" onClick=${() => setQuery({ mission: null })}>Show all ${missions.length}</button></p>` : null}
        ${shown.map((m, i) => html`<${MissionSection} key=${m.id} mission=${m} agents=${agentsById} now=${now}
          tasks=${tasks.filter((t) => t.mission_id === m.id)} onOpenAgent=${openAgent} onCancel=${cancelMission}
          startCollapsed=${i > 0 && m.status !== 'running' && m.status !== 'queued'} />`)}
        ${!shown.length ? html`<section class="mission">
          <h2 class="mission-title">No missions in this thread</h2>
          <p class="muted">The lead has handled everything itself so far. Larger jobs show their plan and progress here.</p>
        </section>` : null}
      </div>
      <${CrewPanel} agents=${agents} tasks=${tasks} usage=${usage} bus=${bus} onOpenAgent=${openAgent} selectedId=${query.agent}
        onOpenMessages=${() => setQuery({ view: 'messages' })} />
    </div>`;
  } else if (view === 'mesh') {
    body = html`<${Mesh} threadId=${threadId} agents=${agents} missions=${missions} tasks=${tasks} bus=${bus} agentsById=${allAgents}
      leadId=${thread ? thread.lead_agent_id : null} missionId=${only} onMission=${(id) => setQuery({ mission: id || null })} />`;
  } else if (view === 'messages') body = html`<${BusView} messages=${bus} agents=${agents} />`;
  else if (view === 'sandboxes') body = html`<${SandboxesView} sandboxes=${sandboxes} />`;
  else body = html`<${FilesView} threadId=${threadId} />`;

  return html`<div class="page act">
    <header class="act-head">
      <div class="act-title-row">
        <a class="icon-btn" href=${links.thread(threadId)} aria-label="Back to the conversation" title="Back to the conversation">
          <${Icon} name="arrow-left" size=${17} /></a>
        <h1 class="page-title truncate">${thread ? (thread.title || 'Untitled thread') : 'Thread'}</h1>
        ${working ? html`<span class="act-working"><span class="crew-dot is-pulsing" aria-hidden="true"></span> ${plural(working, 'agent')} working</span>` : null}
        <span class="grow"></span>
        <a class="btn btn-ghost" href=${links.feed(threadId, only ? { mission: only } : null)} aria-label="This thread in the feed"
          title="What its agents say to each other, as a timeline"><${Icon} name="feed" size=${15} /><span class="btn-label">Feed</span></a>
        <a class="btn btn-default" href=${links.thread(threadId)} aria-label="Conversation"><${Icon} name="threads" size=${15} /><span class="btn-label">Conversation</span></a>
      </div>
      ${loaded && loaded.error ? html`<${ErrorBox} error=${loaded.error} compact onRetry=${() => actions.loadActivity(threadId)} />` : null}
      <${Tabs} tabs=${tabs} value=${view} onChange=${(v) => setQuery({ view: v === 'overview' ? null : v })} label="Mission control views" />
    </header>
    <div class=${cx('act-body', `view-${view}`)} role="tabpanel">${body}</div>
    ${query.agent ? html`<${AgentDrawer} key=${query.agent} agentId=${query.agent} onClose=${() => setQuery({ agent: null })} />` : null}
  </div>`;
}
