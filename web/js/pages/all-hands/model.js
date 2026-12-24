// All Hands as data: who is in the room, where everyone sits, and who a live event passes between.
// Pure, so it can be tested without a browser or a GPU.
import { sortAgents } from '../../lib/format.js';

export const YOU = 'you';
export const MAX_AGENTS = 400;

export const DECK = 2.1;           // how far a deck goes beyond its table

const SEAT_GAP = 1.9;              // room per seat along a table's edge
const GOLDEN = Math.PI * (3 - Math.sqrt(5));
const ACTIVE = { running: 0, queued: 1, waiting: 1, error: 2 };

const tableRadius = (n) => Math.max(2.6, (n * SEAT_GAP) / (2 * Math.PI));
const byCreated = (a, b) => String(a.created_at || '').localeCompare(String(b.created_at || '')) || String(a.id).localeCompare(String(b.id));

/** The living agents of every thread that is not archived: the index, overlaid with what the live store knows. */
export function roster(index, storeAgents, threads) {
  const all = new Map();
  for (const a of index || []) all.set(a.id, a);
  for (const a of Object.values(storeAgents || {})) all.set(a.id, { ...all.get(a.id), ...a });
  return Array.from(all.values()).filter((a) => a.status !== 'retired' && a.thread_id
    && threads[a.thread_id] && !threads[a.thread_id].archived);
}

/**
 * Where everyone is. You stand in the middle; each thread is a round table, the oldest nearest you, with its lead at
 * the side facing you and its crew around the rest, mission by mission.
 */
export function buildRoom(agents, threads, missions = {}) {
  let shown = agents;
  if (agents.length > MAX_AGENTS) {
    const rank = (a) => (a.status in ACTIVE ? ACTIVE[a.status] : a.role === 'lead' ? 3 : 4);
    shown = agents.slice().sort((a, b) => rank(a) - rank(b)).slice(0, MAX_AGENTS);
  }
  const groups = new Map();
  for (const a of shown) {
    if (!groups.has(a.thread_id)) groups.set(a.thread_id, []);
    groups.get(a.thread_id).push(a);
  }
  const list = Array.from(groups, ([id, members]) => ({ id, members, thread: threads[id] || { id } }))
    .sort((x, y) => byCreated(x.thread, y.thread));
  const radius = list.map((g) => tableRadius(g.members.length));
  const widest = Math.max(2.6, ...radius);
  const step = (widest + DECK) * 1.5;

  const tables = [];
  const seats = [];
  const latest = new Map();                         // thread -> the mission it is at, or was at last
  for (const m of Object.values(missions)) {
    const have = latest.get(m.thread_id);
    if (!m.parent_mission_id && (!have || byCreated(have, m) < 0)) latest.set(m.thread_id, m);
  }
  list.forEach((g, i) => {
    const far = step * Math.sqrt(i + 1.3);
    const angle = i * GOLDEN + Math.PI / 2;
    const x = Math.cos(angle) * far;
    const z = Math.sin(angle) * far;
    tables.push({ id: g.id, title: g.thread.title || 'Untitled thread', x, z, r: radius[i], lead: g.thread.lead_agent_id || null,
      busy: g.members.some((a) => a.status === 'running'), ...chartOf(latest.get(g.id)) });
    const leads = sortAgents(g.members.filter((a) => a.role === 'lead'));
    const crew = sortAgents(g.members.filter((a) => a.role !== 'lead'))
      .sort((a, b) => String(a.mission_id || '').localeCompare(String(b.mission_id || '')));
    const around = leads.concat(crew);
    around.forEach((agent, n) => {
      const t = angle + Math.PI + (n / around.length) * Math.PI * 2;
      seats.push({ id: agent.id, agent, table: g.id, x: x + Math.cos(t) * (radius[i] + 0.95), z: z + Math.sin(t) * (radius[i] + 0.95), face: Math.atan2(-Math.cos(t), -Math.sin(t)) });
    });
  });
  const extent = list.length ? Math.max(...tables.map((t) => Math.hypot(t.x, t.z) + t.r + DECK)) : 8;
  // what has to be in the picture: every deck, and yours
  const span = (k) => [Math.min(-2, ...tables.map((t) => t[k] - t.r - DECK)), Math.max(2, ...tables.map((t) => t[k] + t.r + DECK))];
  const [[left, right], [back, front]] = [span('x'), span('z')];
  return { tables, seats, extent, hidden: agents.length - shown.length, middle: { x: (left + right) / 2, z: (back + front) / 2 }, across: Math.max(right - left, front - back, 12) / 2 };
}

/** What a table top shows of a mission: a part for each task, the finished ones first, and how many are. */
export function chartOf(mission) {
  const c = (mission && mission.counts) || {};
  const n = (k) => Math.max(0, Number(c[k]) || 0);
  const parts = [['done', n('done')], ['running', n('running')], ['failed', n('failed')], ['waiting', n('tasks') - n('done') - n('running') - n('failed')]]
    .flatMap(([look, count]) => Array(Math.max(0, count)).fill(look));
  return { parts, line: parts.length ? `${n('done')}/${parts.length}` : '' };
}

/** Follow an heir chain, so a message to an agent that has retired reaches whoever holds its seat. */
function living(id, byId, storeAgents) {
  const seen = new Set();
  let cur = id;
  while (cur && !byId.has(cur) && !seen.has(cur)) {
    seen.add(cur);
    cur = storeAgents[cur] ? storeAgents[cur].heir_id : null;
  }
  return cur && byId.has(cur) ? cur : null;
}

/**
 * What one live event looks like in the room: {id, kind, from, to: [ids], text, threadId}, or null when nothing
 * passes between anyone. `kind` is message | talk (you and a lead) | work (assigned or handed in).
 * @param ctx  {agents: roster, storeAgents, threads, missions, prevTasks: Map(task id → task) updated here}
 */
export function passing(env, ctx) {
  const d = (env && env.data) || {};
  const { agents, storeAgents, threads, missions, prevTasks } = ctx;
  const byId = new Map(agents.map((a) => [a.id, a]));
  const alive = (id) => living(id, byId, storeAgents);
  const leadOf = (tid) => alive((threads[tid] || {}).lead_agent_id) || (agents.find((a) => a.thread_id === tid && a.role === 'lead') || {}).id || null;
  const directorOf = (mid) => {
    const m = missions[mid];
    return (m && alive(m.director_agent_id)) || (agents.find((a) => mid && a.mission_id === mid && a.role === 'director') || {}).id || null;
  };
  const out = (id, kind, from, to, text, threadId) => {
    const ids = Array.from(new Set(to)).filter((x) => x && x !== from);
    return from && ids.length ? { id, kind, from, to: ids, text: String(text || ''), threadId } : null;
  };

  if (env.type === 'bus.message' && d.message) {
    const b = d.message;
    const from = b.from_agent_id ? alive(b.from_agent_id) : YOU;
    const crew = (pred) => agents.filter((a) => b.mission_id && a.mission_id === b.mission_id && pred(a)).map((a) => a.id);
    const to = b.to || 'all';
    const ids = to === 'all' ? crew(() => true)
      : to === 'lead' ? [leadOf(b.thread_id)]
        : to === 'director' ? [directorOf(b.mission_id)]
          : to.startsWith('role:') ? crew((a) => a.role === to.slice(5)) : [alive(to)];
    return out(b.id, 'message', from, ids, b.body, b.thread_id);
  }
  if (env.type === 'message.created' && d.message) {
    const m = d.message;
    if (m.role === 'user') return out(m.id, 'talk', YOU, [leadOf(m.thread_id)], m.content, m.thread_id);
    if (m.role === 'agent') return out(m.id, 'talk', alive(m.agent_id) || leadOf(m.thread_id), [YOU], m.content, m.thread_id);
    return null;
  }
  if ((env.type === 'task.created' || env.type === 'task.updated') && d.task && d.task.mission_id) {
    const t = d.task;
    const before = prevTasks.get(t.id);
    prevTasks.set(t.id, t);
    const boss = directorOf(t.mission_id) || leadOf(t.thread_id);
    const who = alive(t.assignee_agent_id);
    if (!who) return null;
    const what = t.title || 'a task';
    const ready = t.kind === 'acceptance' ? (threads[t.thread_id] || {}).title || 'the result' : '';
    const about = what.replace(/^[^:]{0,60}review of [^:]+: /, '');            // of a review: what is reviewed
    const took = !before || before.assignee_agent_id !== t.assignee_agent_id;
    const handed = (s) => s === 'done' || s === 'review';
    // A task not seen before is only news if it is being started now; a finished one is an old task that changed.
    if (took && t.status === 'running') return out(`${t.id}:start:${t.assignee_agent_id}`, 'work', boss, [who], ready ? `Last check: ${ready}` : t.kind === 'review' ? `Please review: ${about}` : what, t.thread_id);
    if (before && !handed(before.status) && handed(t.status)) return out(`${t.id}:${t.status}:${env.id || env.ts || ''}`, 'work', who, [boss], ready ? `Checked: ${ready}` : t.kind === 'review' ? `Reviewed: ${about}` : `Done: ${what}`, t.thread_id);
  }
  return null;
}
