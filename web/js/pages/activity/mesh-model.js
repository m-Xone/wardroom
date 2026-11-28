// The communication mesh as data: who is drawn, which directed edges join them and why, and where each node
// sits. Pure and deterministic: the same agents, tasks and width always give the same picture, and a message
// arriving changes an edge's weight but never moves a node.
//
// Layout, top to bottom: you; the lead; then each mission as a block (its director, then its specialists in task
// order with reviewers under the work they review). Blocks sit side by side and wrap when they run out of width.
import { clip } from '../../lib/format.js';

export const YOU = 'you';
export const GEOM = { slot: 104, row: 86, r: 17, padX: 16, padTop: 14, label: 20, gap: 0.5 };

// Stable: rows created in the same millisecond keep the order they arrived in, which is the order they were made.
const byCreated = (a, b) => String(a.created_at || '').localeCompare(String(b.created_at || ''));
const centre = (ids, width) => ids.map((id, i) => ({ id, x: (width - ids.length) / 2 + i }));
const taskRef = (t) => (t.key ? `${t.key} “${t.title}”` : `“${t.title}”`);

export function pairKey(a, b) {
  return a < b ? `${a}|${b}` : `${b}|${a}`;
}

/**
 * @param agents, missions, tasks, bus  everything of one thread (tasks without the to-do list)
 * @param leadId      the thread's current lead
 * @param missionId   '' for every mission, or the one to show
 * @param showRetired false hides retired agents; what they said and held then counts for whoever holds the seat now
 * @param focusId     '' for the whole thread, or an agent: only it and its neighbours are drawn (its ego-network)
 * @param maxSlots    how many nodes fit side by side at full size
 */
export function buildMesh({ agents, missions, tasks, bus, leadId, missionId = '', showRetired = true, focusId = '', maxSlots = 10 }) {
  const byId = new Map(agents.map((a) => [a.id, a]));
  const missionById = new Map(missions.map((m) => [m.id, m]));
  const name = (id) => (id === YOU ? 'You' : (byId.get(id) || {}).name || 'An agent');
  if (focusId) showRetired = true;
  maxSlots = Math.max(2, maxSlots);

  // ---- who is drawn
  const drawn = new Set();
  for (const a of agents) {
    if (a.status === 'retired' && !showRetired) continue;
    if (a.role === 'lead' || !missionId || a.mission_id === missionId) drawn.add(a.id);
  }
  /** The node that stands for an agent: itself, or (retired and hidden) whoever holds its seat now. */
  const seat = (id) => {
    let a = byId.get(id);
    const seen = new Set();
    while (a && !drawn.has(a.id) && a.status === 'retired' && a.heir_id && !seen.has(a.id)) {
      seen.add(a.id);
      a = byId.get(a.heir_id);
    }
    return a && drawn.has(a.id) ? a.id : null;
  };
  // A seat changes hands over time. Who a mission reported to, who assigned a task and who "lead" or "director"
  // meant in a message is whoever held the seat at that moment, not whoever holds it now.
  const heldAt = (holders, ts, fallback) => {
    const t = String(ts || '');
    const hit = t ? holders.find((a) => String(a.created_at || '') <= t && (!a.retired_at || a.retired_at > t)) : null;
    return (hit && hit.id) || fallback || null;
  };
  const leads = agents.filter((a) => a.role === 'lead').sort(byCreated);
  const leadAt = (ts) => seat(heldAt(leads, ts, leadId));
  const directorsOf = (m) => agents.filter((a) => a.mission_id === m.id && (a.role === 'director' || a.id === m.director_agent_id)).sort(byCreated);
  const directorAt = (m, ts) => seat(heldAt(directorsOf(m), ts, m.director_agent_id));
  const lead = seat(leadId) || (leads.filter((a) => drawn.has(a.id) && a.status !== 'retired')[0] || {}).id || null;

  // ---- edges
  const edges = new Map();
  const edge = (from, to) => {
    if (!from || !to || from === to) return null;
    const key = `${from}>${to}`;
    let e = edges.get(key);
    if (!e) {
      e = { key, from, to, pair: pairKey(from, to), count: 0, broadcast: 0, last: '', kinds: [], notes: [], msgs: [] };
      edges.set(key, e);
    }
    return e;
  };
  const mark = (e, kind, note) => {
    if (!e) return;
    if (!e.kinds.includes(kind)) e.kinds.push(kind);
    if (note && !e.notes.includes(note)) e.notes.push(note);
  };

  for (const l of leads) {
    const who = seat(l.id);
    if (!who) continue;
    mark(edge(YOU, who), 'you', who === lead ? `You talk with ${name(who)} in the conversation` : `You talked with ${name(who)} in the conversation`);
    mark(edge(who, YOU), 'you');
  }
  for (const a of agents) {
    const heir = a.heir_id ? byId.get(a.heir_id) : null;
    if (heir) mark(edge(seat(a.id), seat(heir.id)), 'succession', `${a.name} handed its seat to ${heir.name}`);
  }
  const holders = new Map();        // task id → agents that hold or held it
  for (const a of agents) if (a.task_id) holders.set(a.task_id, (holders.get(a.task_id) || []).concat(a.id));
  const taskById = new Map(tasks.map((t) => [t.id, t]));
  for (const t of tasks) {
    const m = missionById.get(t.mission_id);
    if (!m || (missionId && m.id !== missionId)) continue;
    const director = directorAt(m, t.created_at);
    const solo = !director && !m.director_agent_id;      // no director: its specialist answers to the lead
    const boss = director || (solo ? leadAt(t.created_at) : null);
    const held = new Set(holders.get(t.id) || []);
    if (t.assignee_agent_id) held.add(t.assignee_agent_id);
    for (const h of held) {
      const who = seat(h);
      const reviewed = t.review_of ? taskById.get(t.review_of) : null;
      if (who && boss) {
        mark(edge(boss, who), 'assignment', reviewed ? `${name(boss)} asked ${name(who)} to review ${taskRef(reviewed)}`
          : `${name(boss)} assigned ${taskRef(t)} to ${name(who)}`);
      }
      if (who && solo && lead) mark(edge(who, lead), 'report', `${name(who)} reports to ${name(lead)} on ${taskRef(t)}`);
    }
    const target = t.review_of ? taskById.get(t.review_of) : null;
    if (target && t.assignee_agent_id && target.assignee_agent_id) {
      const reviewer = seat(t.assignee_agent_id);
      const author = seat(target.assignee_agent_id);
      if (reviewer && author) mark(edge(reviewer, author), 'review', `${name(reviewer)} reviews ${name(author)}'s work on ${taskRef(target)}`);
    }
  }
  for (const m of missions) {
    if (missionId && m.id !== missionId) continue;
    const director = m.director_agent_id ? seat(m.director_agent_id) : null;
    const to = m.finished_at ? leadAt(m.finished_at) : lead;
    if (director && to) mark(edge(director, to), 'report', `${name(director)} ${m.finished_at ? 'reported' : 'reports'} to ${name(to)} on “${m.title}”`);
  }

  const recipients = (b) => {
    const to = b.to || 'all';
    const crew = (pred) => agents.filter((a) => a.mission_id && a.mission_id === b.mission_id && a.status !== 'retired'
      && a.id !== b.from_agent_id && pred(a)).map((a) => a.id);
    if (to === 'all') return { ids: crew(() => true), broadcast: true };
    if (to === 'lead') return { ids: [heldAt(leads, b.created_at, leadId)].filter(Boolean), broadcast: false };
    if (to === 'director') {
      const m = missionById.get(b.mission_id);
      return { ids: m ? [heldAt(directorsOf(m), b.created_at, m.director_agent_id)].filter(Boolean) : [], broadcast: false };
    }
    if (to.startsWith('role:')) return { ids: crew((a) => a.role === to.slice(5)), broadcast: true };
    return { ids: byId.has(to) ? [to] : [], broadcast: false };
  };
  let messages = 0;
  for (const b of bus) {
    if (missionId && b.mission_id && b.mission_id !== missionId) continue;
    const from = b.from_agent_id ? seat(b.from_agent_id) : YOU;
    if (!from) continue;
    const r = recipients(b);
    let counted = false;
    for (const id of r.ids) {
      const e = edge(from, seat(id));
      if (!e || e.msgs[e.msgs.length - 1] === b) continue;      // two recipients that share one seat
      e.count++;
      if (r.broadcast) e.broadcast++;
      e.msgs.push(b);
      if (String(b.created_at || '') > e.last) e.last = b.created_at;
      mark(e, 'conversation');
      counted = true;
    }
    if (counted) messages++;
  }

  // ---- which nodes and edges are kept
  let kept = Array.from(edges.values());
  const nodeIds = new Set(drawn);
  if (focusId) {
    kept = kept.filter((e) => e.from === focusId || e.to === focusId);
    nodeIds.clear();
    if (byId.has(focusId)) nodeIds.add(focusId);
    for (const e of kept) { nodeIds.add(e.from); nodeIds.add(e.to); }
  } else if (kept.some((e) => e.from === YOU || e.to === YOU)) nodeIds.add(YOU);
  const has = (id) => nodeIds.has(id);

  // ---- layout: blocks of lines, each line a list of {id, x in slots from the block's left edge}
  const inBlock = new Set();
  const missionBlock = (m) => {
    const members = agents.filter((a) => has(a.id) && a.role !== 'lead' && a.mission_id === m.id).sort(byCreated);
    if (!members.length) return null;
    const directors = members.filter((a) => a.role === 'director' || a.id === m.director_agent_id);
    const rest = new Set(members.filter((a) => !directors.includes(a)).map((a) => a.id));
    const take = (pred) => {
      const out = [];
      for (const a of members) if (rest.has(a.id) && pred(a)) { rest.delete(a.id); out.push(a.id); }
      return out;
    };
    const mine = tasks.filter((t) => t.mission_id === m.id).sort(byCreated);
    const groups = [];
    for (const t of mine) {
      if (t.review_of) continue;
      const authors = take((a) => a.task_id === t.id || a.id === t.assignee_agent_id);
      const reviewers = [];
      for (const r of mine) if (r.review_of === t.id) reviewers.push(...take((a) => a.task_id === r.id || a.id === r.assignee_agent_id));
      if (authors.length || reviewers.length) groups.push({ authors, reviewers });
    }
    for (const id of take(() => true)) groups.push({ authors: [id], reviewers: [] });
    const bands = [];
    let cur = { groups: [], w: 0 };
    for (const g of groups) {
      const w = Math.max(g.authors.length, g.reviewers.length, 1);
      if (cur.w && cur.w + w > maxSlots) { bands.push(cur); cur = { groups: [], w: 0 }; }
      cur.groups.push({ ...g, w });
      cur.w += w;
    }
    if (cur.groups.length) bands.push(cur);
    const width = Math.max(directors.length, 1, ...bands.map((b) => b.w));
    const lines = [];
    if (directors.length) lines.push(centre(directors.map((a) => a.id), width));
    for (const b of bands) {
      const top = [];
      const bottom = [];
      let x = (width - b.w) / 2;
      for (const g of b.groups) {
        g.authors.forEach((id, i) => top.push({ id, x: x + (g.w - g.authors.length) / 2 + i }));
        g.reviewers.forEach((id, i) => bottom.push({ id, x: x + (g.w - g.reviewers.length) / 2 + i }));
        x += g.w;
      }
      if (top.length) lines.push(top);
      if (bottom.length) lines.push(bottom);
    }
    for (const a of members) inBlock.add(a.id);
    return { title: m.title || '', width, lines };
  };
  const blocks = missions.slice().sort(byCreated).map(missionBlock).filter(Boolean);
  const loose = agents.filter((a) => has(a.id) && a.role !== 'lead' && !inBlock.has(a.id)).sort(byCreated).map((a) => a.id);
  for (let i = 0; i < loose.length; i += maxSlots) {
    const ids = loose.slice(i, i + maxSlots);
    blocks.push({ title: '', width: ids.length, lines: [centre(ids, ids.length)] });
  }
  const shelves = [];
  let shelf = { blocks: [], w: 0 };
  for (const b of blocks) {
    const add = (shelf.blocks.length ? GEOM.gap : 0) + b.width;
    if (shelf.blocks.length && shelf.w + add > maxSlots) { shelves.push(shelf); shelf = { blocks: [], w: 0 }; }
    shelf.w += (shelf.blocks.length ? GEOM.gap : 0) + b.width;
    shelf.blocks.push(b);
  }
  if (shelf.blocks.length) shelves.push(shelf);

  const leadRow = leads.filter((a) => has(a.id)).map((a) => a.id);
  const total = Math.max(1, leadRow.length, ...shelves.map((s) => s.w));
  const pos = new Map();
  const labels = [];
  const labelled = blocks.filter((b) => b.title).length > 1;
  let y = GEOM.padTop + GEOM.r;
  const put = (line, left, at) => { for (const n of line) pos.set(n.id, { x: GEOM.padX + (left + n.x + 0.5) * GEOM.slot, y: at }); };
  if (has(YOU)) { put(centre([YOU], total), 0, y); y += GEOM.row; }
  if (leadRow.length) { put(centre(leadRow, total), 0, y); y += GEOM.row; }
  for (const s of shelves) {
    let left = (total - s.w) / 2;
    const top = y + (labelled ? GEOM.label : 0);
    let bottom = top;
    for (const b of s.blocks) {
      if (labelled && b.title) {
        labels.push({ x: GEOM.padX + (left + b.width / 2) * GEOM.slot, y: top - GEOM.r - 9, text: clip(b.title, Math.max(12, Math.round(b.width * 13))) });
      }
      b.lines.forEach((line, i) => put(line, left, top + i * GEOM.row));
      bottom = Math.max(bottom, top + b.lines.length * GEOM.row);
      left += b.width + GEOM.gap;
    }
    y = bottom;
  }

  const nodes = [];
  for (const id of nodeIds) {
    const p = pos.get(id);
    if (p) nodes.push({ id, user: id === YOU, agent: byId.get(id) || null, name: name(id), x: p.x, y: p.y });
  }
  const outEdges = kept.filter((e) => pos.has(e.from) && pos.has(e.to)).map((e) => ({
    ...e, fromName: name(e.from), toName: name(e.to),
    structural: e.count === 0,                              // nobody has said anything along it yet
    quiet: e.count === 0 || e.broadcast === e.count,        // drawn lighter: structure, or broadcasts only
  })).sort((a, b) => b.count - a.count || a.fromName.localeCompare(b.fromName) || a.toName.localeCompare(b.toName));

  return {
    nodes, edges: outEdges, labels, messages,
    width: GEOM.padX * 2 + total * GEOM.slot,
    height: nodes.length ? y - GEOM.row + GEOM.r + 30 : 0,
    retired: agents.filter((a) => a.status === 'retired' && (a.role === 'lead' || !missionId || a.mission_id === missionId)).length,
  };
}

const KIND_WORDS = { conversation: 'messages', assignment: 'assigns work', review: 'reviews', report: 'reports', you: 'the conversation',
  succession: 'handed over its seat' };

/** What joins two parties along one edge, in words: "messages, assigns work". */
export function edgeWords(e) {
  return e.kinds.map((k) => KIND_WORDS[k] || k).join(', ');
}

/**
 * The curve of an edge and its arrowhead. It bends to the right of travel, so that A→B and B→A never overlap, and
 * bends further (or the other way) when a third node sits on the line. `others` are the nodes to steer clear of.
 */
export function edgePath(a, b, others = []) {
  const dx = b.x - a.x;
  const dy = b.y - a.y;
  const dist = Math.hypot(dx, dy) || 1;
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  const flat = Math.abs(dy) < 1;
  // Two nodes of one row: arc over the row (names sit under the nodes), the way back a little higher.
  const nx = flat ? 0 : -dy / dist;
  const ny = flat ? -1 : dx / dist;
  const base = flat ? clamp(dist * 0.3, 26, 70) + (dx < 0 ? 18 : 0) : clamp(dist * 0.14, 12, 64);
  const mx = (a.x + b.x) / 2;
  const my = (a.y + b.y) / 2;
  const clear = (cx, cy) => {
    for (let i = 1; i < 12; i++) {
      const t = i / 12;
      const u = 1 - t;
      const px = u * u * a.x + 2 * u * t * cx + t * t * b.x;
      const py = u * u * a.y + 2 * u * t * cy + t * t * b.y;
      for (const o of others) if (o !== a && o !== b && Math.hypot(o.x - px, o.y - py) < GEOM.r + 7) return false;
    }
    return true;
  };
  let bend = base;
  for (const k of flat ? [1, 1.5, 2] : [1, 2.2, -1.6, 3.4, -2.8]) {
    bend = base * k;
    if (clear(mx + nx * bend, my + ny * bend)) break;
    bend = base;
  }
  const cx = mx + nx * bend;
  const cy = my + ny * bend;
  const unit = (px, py) => { const l = Math.hypot(px, py) || 1; return [px / l, py / l]; };
  const [ux, uy] = unit(cx - a.x, cy - a.y);
  const [vx, vy] = unit(b.x - cx, b.y - cy);
  const sx = a.x + ux * (GEOM.r + 3);
  const sy = a.y + uy * (GEOM.r + 3);
  const tx = b.x - vx * (GEOM.r + 5);
  const ty = b.y - vy * (GEOM.r + 5);
  const f = (n) => n.toFixed(1);
  // arrowhead: a small triangle whose tip sits where the line ends
  const hx = tx - vx * 7;
  const hy = ty - vy * 7;
  const head = `M${f(tx)} ${f(ty)}L${f(hx - vy * 3.4)} ${f(hy + vx * 3.4)}L${f(hx + vy * 3.4)} ${f(hy - vx * 3.4)}Z`;
  return { line: `M${f(sx)} ${f(sy)}Q${f(cx)} ${f(cy)} ${f(hx)} ${f(hy)}`, head };
}
