// Family-tree layout. A pure function of the agents and of what is folded, so the same family always draws the
// same way. A family is mostly a LINE: each new agent descends from the most recent one that left lessons, and
// most agents (specialists that lived for one task) leave no descendants at all. So the layout is built around
// lines of descent, not around a generic tree:
//
//   across  generations are columns, left to right. A line (an agent, its heir or first descendant, and so on)
//           runs along one row, so a seat's succession chain is one straight stroke. The childless children of
//           each agent on the line hang directly beneath it, one column on. Side branches get rows of their own
//           further down, deepest first, which keeps every connector clear of every other.
//   down    for narrow screens: generations run top to bottom. A line keeps its indentation; an agent's
//           childless children and side branches are indented beneath it, then the line continues.
//
// Childless siblings are what makes a big family unreadable, so beyond the newest few per parent they are folded
// into one "+N more" entry that opens in place.

export const FOLD_AFTER = 4;          // childless siblings shown per parent before the rest are folded

export const METRICS = {
  across: { nodeW: 176, nodeH: 40, colW: 222, rowH: 48, padX: 12, padY: 36 },
  down: { nodeW: 236, nodeH: 40, colW: 22, rowH: 46, padX: 8, padY: 8 },
};

const byBirth = (a, b) => String(a.created_at || '').localeCompare(String(b.created_at || '')) || String(a.id).localeCompare(String(b.id));

/**
 * agents: FamilyDetail.agents (oldest first). opts: {mode: 'across'|'down', open: Set of parent ids (or 'roots')
 * whose folded children are shown, keep: an agent id that must not be folded away (the selected one)}.
 * Returns {nodes, folds, edges, columns, width, height, rows, mode, metrics}:
 *   nodes   [{agent, parent (agent|null), isHeir, row, col, x, y}]
 *   folds   [{key, parentId, count, total, open, row, col, x, y}]   the "+N more" / "show fewer" entries
 *   edges   [{key, kind: 'heir'|'descent'|'fold', x1, y1, x2, y2, straight}]
 *   columns [{generation, x}]   (across only)
 */
export function layoutFamily(agents, { mode = 'across', open = new Set(), keep = null } = {}) {
  const M = METRICS[mode];
  const across = mode === 'across';
  const byId = new Map(agents.map((a) => [a.id, a]));
  const kids = new Map();
  const roots = [];
  for (const a of agents) {
    // A parent can be missing (older than the newest 400, or its thread was deleted): that agent starts a line.
    const p = a.parent_id && a.parent_id !== a.id ? byId.get(a.parent_id) : null;
    if (p) { if (!kids.has(p.id)) kids.set(p.id, []); kids.get(p.id).push(a); } else roots.push(a);
  }
  const hasKids = (a) => kids.has(a.id);
  let minGen = Infinity;
  for (const a of agents) minGen = Math.min(minGen, Number(a.generation) || 1);
  if (!Number.isFinite(minGen)) minGen = 1;

  const folded = new Set();        // agents tucked into a "+N more" entry: accounted for, not drawn

  /** The children of one agent, sorted into: who continues the line, side branches, childless ones shown, the fold. */
  const arrange = (list, parent) => {
    const key = parent ? parent.id : 'roots';
    const heir = parent && parent.heir_id ? list.find((a) => a.id === parent.heir_id) || null : null;
    const rest = list.filter((a) => a !== heir);
    const branches = rest.filter(hasKids).sort(byBirth);
    const leaves = rest.filter((a) => !hasKids(a)).sort(byBirth);
    let shown = leaves;
    let fold = null;
    if (leaves.length > FOLD_AFTER + 1) {                  // never fold a single agent: "+1 more" costs the same row
      const isOpen = open.has(key);
      if (!isOpen) {
        shown = leaves.slice(leaves.length - FOLD_AFTER);   // the newest ones
        const kept = keep ? leaves.find((a) => a.id === keep) : null;
        if (kept && !shown.includes(kept)) shown = [kept].concat(shown);
        for (const a of leaves) if (!shown.includes(a)) folded.add(a.id);
      }
      fold = { key: 'fold:' + key, parentId: parent ? parent.id : null, count: leaves.length - shown.length, total: leaves.length, open: isOpen };
    }
    return { heir, branches, leaves: shown, fold };
  };

  const nodes = [];
  const folds = [];
  const placed = new Map();
  const seen = new Set();          // a cycle in the data must not hang the page: every agent is placed once
  let nextRow = 0;
  let maxCol = 0;

  const make = (agent, parentNode, col) => {
    seen.add(agent.id);
    const node = { agent, parent: parentNode ? parentNode.agent : null, isHeir: !!(parentNode && parentNode.agent.heir_id === agent.id), col, row: 0, x: 0, y: 0 };
    placed.set(agent.id, node);
    nodes.push(node);
    if (col > maxCol) maxCol = col;
    return node;
  };
  const addFold = (fold, col, row) => {
    folds.push({ ...fold, col, row, x: 0, y: 0 });
    if (col > maxCol) maxCol = col;
  };
  const rootCol = (a) => (across ? Math.max(0, (Number(a.generation) || 1) - minGen) : 0);

  /** across: lay out the line that starts at `start`, the childless children under it, then its side branches below. */
  const lineAcross = (start, parentNode) => {
    const line = [];
    let a = start;
    let p = parentNode;
    const row = nextRow;
    while (a && !seen.has(a.id)) {
      const node = make(a, p, p ? p.col + 1 : rootCol(a));
      node.row = row;
      const plan = arrange(kids.get(a.id) || [], a);
      // Who continues along this row: the heir, else the oldest child with descendants, else the oldest shown child.
      let next = plan.heir;
      if (!next && plan.branches.length) next = plan.branches.shift();
      if (!next && plan.leaves.length) next = plan.leaves.shift();
      line.push({ node, plan });
      p = node;
      a = next;
    }
    let bottom = row;
    for (const { node, plan } of line) {
      let r = row;
      for (const leaf of plan.leaves) {
        if (seen.has(leaf.id)) continue;
        make(leaf, node, node.col + 1).row = ++r;
      }
      if (plan.fold) addFold(plan.fold, node.col + 1, ++r);
      if (r > bottom) bottom = r;
    }
    nextRow = bottom + 1;
    // Side branches, deepest agent of the line first: each connector then drops past rows where nothing else
    // of its own column is connected, so no two connectors ever run on top of each other.
    for (let i = line.length - 1; i >= 0; i--) {
      for (const b of line[i].plan.branches) if (!seen.has(b.id)) lineAcross(b, line[i].node);
    }
  };

  /** down: the agent, its childless children and side branches indented beneath it, then the line continues. */
  const lineDown = (start, parentNode, depth) => {
    let a = start;
    let p = parentNode;
    while (a && !seen.has(a.id)) {
      const node = make(a, p, depth);
      node.row = nextRow++;
      const plan = arrange(kids.get(a.id) || [], a);
      let next = plan.heir;
      if (!next && plan.branches.length) next = plan.branches.shift();
      for (const leaf of plan.leaves) {
        if (seen.has(leaf.id)) continue;
        make(leaf, node, depth + 1).row = nextRow++;
      }
      if (plan.fold) addFold(plan.fold, depth + 1, nextRow++);
      for (const b of plan.branches) if (!seen.has(b.id)) lineDown(b, node, depth + 1);
      p = node;
      a = next;
    }
  };

  const top = arrange(roots, null);
  const starts = top.branches.concat(top.leaves);
  for (const r of starts) {
    if (seen.has(r.id)) continue;
    if (across) lineAcross(r, null); else lineDown(r, null, 0);
  }
  if (top.fold) addFold(top.fold, 0, nextRow++);
  // Anything not reached (only possible if the data holds a cycle) still gets drawn, as a line of its own.
  for (const a of agents) {
    if (seen.has(a.id) || folded.has(a.id)) continue;
    if (across) lineAcross(a, null); else lineDown(a, null, 0);
  }

  const pos = (col, row) => ({ x: M.padX + col * M.colW, y: M.padY + row * M.rowH });
  for (const n of nodes) Object.assign(n, pos(n.col, n.row));
  for (const f of folds) Object.assign(f, pos(f.col, f.row));

  const edges = [];
  const link = (key, from, to, kind) => {
    if (across) {
      edges.push({ key, kind, x1: from.x + M.nodeW, y1: from.y + M.nodeH / 2, x2: to.x, y2: to.y + M.nodeH / 2, straight: from.row === to.row });
    } else if (to.col === from.col) {
      edges.push({ key, kind, x1: from.x + 13, y1: from.y + M.nodeH, x2: to.x + 13, y2: to.y, straight: true });
    } else {
      edges.push({ key, kind, x1: from.x + 13, y1: from.y + M.nodeH, x2: to.x, y2: to.y + M.nodeH / 2, straight: false });
    }
  };
  for (const n of nodes) {
    const p = n.parent ? placed.get(n.parent.id) : null;
    if (p) link('e:' + n.agent.id, p, n, n.isHeir ? 'heir' : 'descent');
  }
  for (const f of folds) {
    const p = f.parentId ? placed.get(f.parentId) : null;
    if (p) link('e:' + f.key, p, f, 'fold');
  }

  const columns = [];
  if (across) for (let c = 0; c <= maxCol; c++) columns.push({ generation: minGen + c, x: M.padX + c * M.colW });
  const width = M.padX * 2 + maxCol * M.colW + M.nodeW + (across ? 0 : 60);
  const height = M.padY + Math.max(nextRow, 1) * M.rowH + 6;
  return { nodes, folds, edges, columns, width, height, rows: nextRow, mode, metrics: M };
}

/** SVG path for an edge: straight along a line of descent, otherwise a right-angled elbow with a small radius. */
export function edgePath(e, mode) {
  const r = 6;
  if (mode === 'across') {
    if (e.straight) return `M${e.x1} ${e.y1}H${e.x2}`;
    const mid = e.x1 + 22;
    return `M${e.x1} ${e.y1}H${mid - r}Q${mid} ${e.y1} ${mid} ${e.y1 + r}V${e.y2 - r}Q${mid} ${e.y2} ${mid + r} ${e.y2}H${e.x2}`;
  }
  if (e.straight) return `M${e.x1} ${e.y1}V${e.y2}`;
  return `M${e.x1} ${e.y1}V${e.y2 - r}Q${e.x1} ${e.y2} ${e.x1 + r} ${e.y2}H${e.x2}`;
}
