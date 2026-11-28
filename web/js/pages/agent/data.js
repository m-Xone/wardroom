// Data for the agent views: everything the store knows around one agent, gathered once, plus the two
// things only the server knows (its traffic and its lineage), refetched when the live stream says they moved.
import { Component, h, html, useEffect, useLayoutEffect, useMemo, useRef, useState } from '../../lib/preact.js';
import { api } from '../../api.js';
import { actions, useStore } from '../../store.js';
import { cx } from '../../components/ui.js';

const NONE = [];

/** Re-render only when a prop changes (shallow). Keeps long lists still while a turn streams beside them. */
export function memo(C) {
  return class Memo extends Component {
    shouldComponentUpdate(next) {
      const prev = this.props;
      const keys = Object.keys(next);
      if (keys.length !== Object.keys(prev).length) return true;
      return keys.some((k) => !Object.is(prev[k], next[k]));
    }

    render() { return h(C, this.props); }
  };
}

/** Content that starts clamped to `height` px when it is taller, with one control to show all of it. */
export function Clamp({ children, height = 220, class: cls }) {
  const [open, setOpen] = useState(false);
  const [long, setLong] = useState(false);
  const body = useRef(null);
  // Measured after the commit, when the content is in the document and has a height (a ref callback runs too early).
  useLayoutEffect(() => {
    const el = body.current;
    if (!el || open) return;
    const is = el.scrollHeight > height + 36;
    if (is !== long) setLong(is);
  });
  return html`<div class=${cx('clamp', long && !open && 'is-clamped', cls)}>
    <div class="clamp-body" ref=${body} style=${long && !open ? `max-height:${height}px` : null}>${children}</div>
    ${long ? html`<button type="button" class="link-btn clamp-toggle" aria-expanded=${String(open)} onClick=${() => setOpen(!open)}>
      ${open ? 'Show less' : 'Show all'}</button>` : null}
  </div>`;
}

/**
 * The agent and what surrounds it. Loads the agent if the store has not met it, and (unless the caller already
 * keeps the thread's activity loaded) the thread it belongs to. Everything returned updates live.
 */
export function useAgentContext(agentId, { loadThread = true } = {}) {
  const agent = useStore((s) => s.agents[agentId]);
  const epoch = useStore((s) => s.epoch);
  const allAgents = useStore((s) => s.agents);
  const allTasks = useStore((s) => s.tasks);
  const allMissions = useStore((s) => s.missions);
  const [missing, setMissing] = useState(null);
  const threadId = agent ? agent.thread_id : null;
  const thread = useStore((s) => (threadId ? s.threads[threadId] : null));
  const loaded = useStore((s) => (threadId ? s.activityLoaded[threadId] : null));

  useEffect(() => {
    if (agent) return undefined;
    let dead = false;
    setMissing(null);
    api.agent(agentId).then((a) => { if (!dead) actions.upsertAgent(a); }, (e) => { if (!dead) setMissing(e); });
    return () => { dead = true; };
  }, [agentId, !!agent, epoch]);

  useEffect(() => { if (threadId && loadThread) actions.loadActivity(threadId); }, [threadId, epoch, loadThread]);

  const agents = useMemo(() => (threadId ? Object.values(allAgents).filter((a) => a.thread_id === threadId) : NONE), [allAgents, threadId]);
  const tasks = useMemo(() => (threadId ? Object.values(allTasks).filter((t) => t.thread_id === threadId && t.kind !== 'todo') : NONE),
    [allTasks, threadId]);
  const missions = useMemo(() => (threadId ? Object.values(allMissions).filter((m) => m.thread_id === threadId)
    .sort((a, b) => String(a.created_at || '').localeCompare(String(b.created_at || ''))) : NONE), [allMissions, threadId]);

  const task = agent && agent.task_id ? allTasks[agent.task_id] || null : null;
  const mission = agent && agent.mission_id ? allMissions[agent.mission_id] || null : null;
  const heir = agent && agent.heir_id ? allAgents[agent.heir_id] || null : null;
  const parent = agent && agent.parent_id ? allAgents[agent.parent_id] || null : null;
  // Who the names kept with queue items refer to: stable while the roster is, so lists that take it stay still.
  const leadId = thread ? thread.lead_agent_id : null;
  const directorId = mission ? mission.director_agent_id : null;
  const who = useMemo(() => ({ agents, leadId, directorId }), [agents, leadId, directorId]);

  return { agent, missing, thread, threadId, loaded, agents, agentsById: allAgents, tasks, missions, task, mission, heir, parent, who };
}

/**
 * An agent's traffic, newest first, kept fresh: refetched (quietly, debounced) whenever `signal` changes, which
 * the caller builds from what the live stream moves when a message is queued, read or sent.
 */
export function useTraffic(agentId, signal, pageSize = 30) {
  const [st, setSt] = useState({ items: NONE, hasMore: false, loading: true, error: null, more: false });
  const want = useRef(pageSize);      // how many the user has asked to see so far
  const seq = useRef(0);

  const load = () => {
    const my = ++seq.current;
    api.agentTraffic(agentId, { limit: want.current }).then((res) => {
      if (seq.current !== my) return;
      setSt({ items: (res && res.items) || NONE, hasMore: !!(res && res.has_more), loading: false, error: null, more: false });
    }, (e) => {
      if (seq.current !== my) return;
      setSt((s) => ({ ...s, loading: false, more: false, error: e }));
    });
  };

  useEffect(() => {
    const t = setTimeout(load, 180);
    return () => clearTimeout(t);
  }, [agentId, signal]);
  useEffect(() => () => { seq.current++; }, []);

  const loadMore = () => {
    want.current = Math.min(want.current + pageSize, 500);
    setSt((s) => ({ ...s, more: true }));
    load();
  };
  return { ...st, loadMore, reload: load };
}

/** Changes whenever something may have been queued for, read by or sent by the agent: the cue to refetch its traffic. */
export function useTrafficSignal(agent, threadId) {
  const epoch = useStore((s) => s.epoch);
  const busCount = useStore((s) => ((threadId && s.bus[threadId]) || NONE).length);
  const lastSaid = useStore((s) => { const t = threadId ? s.threads[threadId] : null; return t && t.last_message ? t.last_message.created_at : ''; });
  if (!agent) return `none:${epoch}`;
  return `${agent.pending_inbox}:${agent.turns}:${agent.status}:${busCount}:${agent.role === 'lead' ? lastSaid : ''}:${epoch}`;
}

/** The agent's place in its family (GET /agents/{id}/lineage), refetched when a seat changes hands or a bequest lands. */
export function useLineage(agentId, statusKey) {
  const version = useStore((s) => s.lineageVersion);
  const memoryVersion = useStore((s) => s.memoryVersion);
  const epoch = useStore((s) => s.epoch);
  const [st, setSt] = useState({ data: null, error: null });
  useEffect(() => {
    let dead = false;
    const t = setTimeout(() => {
      api.agentLineage(agentId).then((data) => { if (!dead) setSt({ data, error: null }); },
        (error) => { if (!dead) setSt((s) => ({ data: s.data, error })); });
    }, 120);
    return () => { dead = true; clearTimeout(t); };
  }, [agentId, version, memoryVersion, epoch, statusKey]);
  return st;
}
