// Family-tree layout. A pure function of the agents and of what is folded, so the same family always draws the
// same way. Two shapes:
//   across  generations are columns, left to right; a parent sits on the row of its first child, and the heir is
//           always the first child, so a seat's succession chain is one straight line
//   down    an indented outline, generations top to bottom, one agent per row (narrow screens)
// A family can hold hundreds of agents, most of them specialists that lived for one task and left no
// descendants. Those leaves are what makes a tree unreadable, so beyond the newest few per parent they are
// folded into one "+N more" entry that opens in place.

export const FOLD_AFTER = 4;          // childless siblings shown per parent before the rest are folded

export const METRICS = {
  across: { nodeW: 176, nodeH: 40, colW: 222, rowH: 50, padX: 12, padY: 34 },
  down: { nodeW: 232, nodeH: 40, indent: 22, rowH: 46, padX: 8, padY: 8 },
};

const byBirth = (a, b) => String(a.created_at || '').localeCompare(String(b.created_at || '')) || String(a.id).localeCompare(String(b.id));

/**
 * agents: FamilyDetail.agents (oldest first). opts: {mode: 'across'|'down', open: Set of parent ids (or 'roots')
 * whose folded leaves are shown, keep: an agent id that must not be folded away (the selected one)}.
 * Returns {nodes, folds, edges, width, height, columns, rows}:
 *   nodes   [{agent, x, y, row, col, parent (agent|null), isHeir}]
 *   folds   [{key, x, y, row, col, count, open, parentId}]   the "+N more" / "show fewer" entries
 *   edges   [{key, x1, y1, x2, y2, row1, row2, kind: 'heir'|'descent'|'fold'}]
 *   columns [{generation, x}]   (across only)
 */
export function layoutFamily(agents, { mode = 'across', open = new Set(), keep = null } = {}) {
  const M = METRICS[mode];
  const byId = new Map(agents.map((a) => [a.id, a]));
  const kids = new Map();
  const roots = [];
  for (const a of agents) {
    // A parent can be missing (older than the newest 400, or its thread was deleted): that agent starts a tree.
    const p = a.parent_id && a.parent_id !== a.id ? byId.get(a.parent_id) : null;
    if (p) { if (!kids.has(p.id)) kids.set(p.id, []); kids.get(p.id).push(a); } else roots.push(a);
  }
  const hasKids = (a) => kids.has(a.id);
  let minGen = Infinity;
  for (const a of agents) minGen = Math.min(minGen, Number(a.generation) || 1);
  if (!Number.isFinite(minGen)) minGen = 1;

  // Which children of a parent are drawn, in order: the heir, then those with descendants, then leaves.
  const arrange = (list, parent) => {
    const heirId = parent ? parent.heir_id : null;
    const heir = list.filter((a) => a.id === heirId);
    const branches = list.filter((a) => a.id !== heirId && hasKids(a)).sort(byBirth);
    const leaves = list.filter((a) => a.id !== heirId && !hasKids(a)).sort(byBirth);
    const key = parent ? parent.id : 'roots';
    let shown = leaves;
    let fold = null;
    if (leaves.length > FOLD_AFTER + 1) {                 // never fold a single agent: "+1 more" costs the same row
      const isOpen = open.has(key);
      if (!isOpen) {
        shown = leaves.slice(leaves.length - FOLD_AFTER);  // the newest ones
        const kept = keep ? leaves.find((a) => a.id === keep) : null;
        if (kept && !shown.includes(kept)) shown = [kept].concat(shown);
      }
      fold = { key: 'fold:' + key, parentId: parent ? parent.id : null, count: leaves.length - shown.length, open: isOpen, total: leaves.length };
    }
    return { order: heir.concat(branches, shown), fold };
  };

  const nodes = [];
  const folds = [];
  const edges = [];
  const placed = new Map();
  let row = 0;
  let maxCol = 0;
  const seen = new Set();

  // Depth-first, iteratively (a line of heirs can be hundreds long; recursion would not survive it).
  const walk = (start, startParent) => {
    const stack = [{ agent: start, parent: startParent, depth: 0, stage: 0, plan: null, i: 0, node: null }];
    while (stack.length) {
      const f = stack[stack.length - 1];
      if (f.stage === 0) {
        if (seen.has(f.agent.id)) { stack.pop(); continue; }      // a cycle in the data must not hang the page
        seen.add(f.agent.id);
        const gen = Number(f.agent.generation) || 1;
        const parentNode = f.parent ? placed.get(f.parent.id) : null;
        const col = mode === 'across' ? Math.max(gen - minGen, parentNode ? parentNode.col + 1 : 0) : f.depth;
        f.node = { agent: f.agent, parent: f.parent || null, isHeir: !!(f.parent && f.parent.heir_id === f.agent.id), col, row: -1, x: 0, y: 0 };
        placed.set(f.agent.id, f.node);
        nodes.push(f.node);
        maxCol = Math.max(maxCol, col);
        f.plan = arrange(kids.get(f.agent.id) || [], f.agent);
        if (mode === 'down' || (!f.plan.order.length && !f.plan.fold)) f.node.row = row++;
        f.stage = 1;
      } else if (f.i < f.plan.order.length) {
        const child = f.plan.order[f.i++];
        stack.push({ agent: child, parent: f.agent, depth: f.depth + 1, stage: 0, plan: null, i: 0, node: null });
      } else {
        let foldRow = -1;
        if (f.plan.fold) {
          const fold = { ...f.plan.fold, col: f.node.col + 1, row: row++ };
          foldRow = fold.row;
          folds.push(fold);
          maxCol = Math.max(maxCol, fold.col);
        }
        if (f.node.row === -1) {
          // across: sit on the row of the first thing drawn under this agent
          const first = f.plan.order.length ? placed.get(f.plan.order[0].id) : null;
          const under = first && first !== f.node && first.row !== -1 ? first.row : foldRow;
          f.node.row = under !== -1 ? under : row++;
        }
        stack.pop();
      }
    }
  };

  const top = arrange(roots, null);
  for (const r of top.order) walk(r, null);
  if (top.fold) folds.push({ ...top.fold, col: 0, row: row++ });
  // Anything not reached (only possible if the data holds a cycle) still gets drawn, as a tree of its own.
  for (const a of agents) if (!seen.has(a.id)) walk(a, null);

  const pos = (col, r) => (mode === 'across'
    ? { x: M.padX + col * M.colW, y: M.padY + r * M.rowH }
    : { x: M.padX + col * M.indent, y: M.padY + r * M.rowH });
  for (const n of nodes) Object.assign(n, pos(n.col, n.row));
  for (const f of folds) Object.assign(f, pos(f.col, f.row));

  const link = (key, from, to, toRow, kind) => {
    if (mode === 'across') {
      edges.push({ key, kind, row1: Math.min(from.row, toRow), row2: Math.max(from.row, toRow),
        x1: from.x + M.nodeW, y1: from.y + M.nodeH / 2, x2: to.x, y2: to.y + M.nodeH / 2 });
    } else {
      edges.push({ key, kind, row1: Math.min(from.row, toRow), row2: Math.max(from.row, toRow),
        x1: from.x + 13, y1: from.y + M.nodeH, x2: to.x, y2: to.y + M.nodeH / 2 });
    }
  };
  for (const n of nodes) {
    const p = n.parent ? placed.get(n.parent.id) : null;
    if (p) link('e:' + n.agent.id, p, n, n.row, n.isHeir ? 'heir' : 'descent');
  }
  for (const f of folds) {
    const p = f.parentId ? placed.get(f.parentId) : null;
    if (p) link('e:' + f.key, p, f, f.row, 'fold');
  }

  const columns = [];
  if (mode === 'across') for (let c = 0; c <= maxCol; c++) columns.push({ generation: minGen + c, x: M.padX + c * M.colW });
  const width = mode === 'across' ? M.padX * 2 + maxCol * M.colW + M.nodeW : M.padX * 2 + maxCol * M.indent + M.nodeW;
  const height = M.padY + Math.max(row, 1) * M.rowH + 6;
  return { nodes, folds, edges, columns, width, height, rows: row, mode, metrics: M };
}

/** SVG path for an edge: straight along a row, otherwise a right-angled elbow with a small radius. */
export function edgePath(e, mode) {
  const r = 6;
  if (mode === 'across') {
    if (Math.abs(e.y1 - e.y2) < 0.5) return `M${e.x1} ${e.y1}H${e.x2}`;
    const mid = e.x1 + Math.min(22, (e.x2 - e.x1) / 2);
    const dir = e.y2 > e.y1 ? 1 : -1;
    return `M${e.x1} ${e.y1}H${mid - r}Q${mid} ${e.y1} ${mid} ${e.y1 + dir * r}V${e.y2 - dir * r}Q${mid} ${e.y2} ${mid + r} ${e.y2}H${e.x2}`;
  }
  return `M${e.x1} ${e.y1}V${e.y2 - r}Q${e.x1} ${e.y2} ${e.x1 + r} ${e.y2}H${e.x2}`;
}
