// The family tree: positioned nodes over one SVG of connecting lines, inside its own scroll area. Only the rows
// near the viewport are in the DOM, so a family of several hundred agents scrolls like a small one.
import { html, useEffect, useLayoutEffect, useMemo, useRef, useState } from '../../lib/preact.js';
import { fmtCost, plural, roleHue } from '../../lib/format.js';
import { elapsed, fullTime } from '../../lib/time.js';
import { links } from '../../router.js';
import { AgentAvatar, cx } from '../../components/ui.js';
import { edgePath, layoutFamily } from './layout.js';

const OVERSCAN = 6;         // rows drawn beyond each edge of the viewport

export function bequestWords(b) {
  const parts = [];
  if (b && b.added) parts.push(`added ${b.added}`);
  if (b && b.kept) parts.push(`kept ${b.kept}`);
  if (b && b.revised) parts.push(`revised ${b.revised}`);
  if (b && b.dropped) parts.push(`dropped ${b.dropped}`);
  return parts.join(', ');
}

/** When an agent lived, in words. */
export function livedWords(a) {
  if (a.retired_at) return `Lived ${fullTime(a.created_at)} to ${fullTime(a.retired_at)} (${elapsed(a.created_at, a.retired_at)})`;
  return `Born ${fullTime(a.created_at)}${a.status === 'retired' ? '' : ', still here'}`;
}

/** Everything the hover card says, as lines of text. Also what a screen reader hears for the node. */
export function agentFacts(a, parent, byId) {
  const lines = [`Generation ${a.generation || 1}${a.thread_title ? ` · in “${a.thread_title}”` : ' · its thread no longer exists'}`];
  lines.push(livedWords(a));
  lines.push(`${plural(a.turns || 0, 'turn')} · ${fmtCost(a.cost_usd)}`);
  const left = bequestWords(a.bequest);
  lines.push(left ? `Bequest: ${left}` : 'Has left no lessons');
  if (parent) lines.push(parent.heir_id === a.id ? `Took over the seat of ${parent.name}` : `Descends from ${parent.name}`);
  else if (a.parent_id) lines.push('Descends from an agent that is no longer listed');
  const heir = a.heir_id ? byId.get(a.heir_id) : null;
  if (a.status === 'retired') lines.push(`${a.has_testament ? 'Left a testament' : 'Left no testament'}${heir ? ` · succeeded by ${heir.name}` : ''}`);
  return lines;
}

function Node({ n, role, selected, M, byId, onSelect, onHover }) {
  const a = n.agent;
  const retired = a.status === 'retired';
  const facts = agentFacts(a, n.parent, byId);
  const hover = (e) => onHover(a.id, e.currentTarget.closest('.lin-node') || e.currentTarget);
  const leave = () => onHover(null);
  return html`<div class=${cx('lin-node', retired && 'is-retired', selected && 'is-selected')} data-agent=${a.id}
    style=${`left:${n.x}px;top:${n.y}px;width:${M.nodeW}px;height:${M.nodeH}px`}
    onClick=${() => onSelect(a.id)} onMouseEnter=${hover} onMouseLeave=${leave}>
    <button type="button" class="lin-node-pick" aria-pressed=${String(selected)}
      aria-label=${`${a.name}${retired ? ', retired' : ''}. ${facts.join('. ')}. Show its testament and bequest`}
      onClick=${(e) => { e.stopPropagation(); onSelect(a.id); }} onFocus=${hover} onBlur=${leave}>
      <${AgentAvatar} agent=${{ name: a.name, role, status: a.status }} size=${26} />
    </button>
    <span class="lin-node-text">
      <a class="lin-node-name" href=${links.agent(a.id)} title=${`Open ${a.name}`} onClick=${(e) => e.stopPropagation()}
        onFocus=${hover} onBlur=${leave}>${a.name}</a>
      <span class="lin-node-thread">${a.thread_title || 'thread deleted'}</span>
    </span>
  </div>`;
}

function HoverCard({ agent, anchor, parent, byId }) {
  const ref = useRef(null);
  const [pos, setPos] = useState(null);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || !anchor || !anchor.getBoundingClientRect) return;
    const r = anchor.getBoundingClientRect();
    const w = el.offsetWidth;
    const h = el.offsetHeight;
    let left = Math.max(8, Math.min(r.left, window.innerWidth - w - 8));
    let top = r.bottom + 6;
    if (top + h > window.innerHeight - 8) top = Math.max(8, r.top - h - 6);
    setPos({ left, top });
  }, [agent.id, anchor]);
  const facts = agentFacts(agent, parent, byId);
  return html`<div class="lin-card" ref=${ref} role="tooltip"
    style=${pos ? `left:${pos.left}px;top:${pos.top}px` : 'left:-9999px;top:0;visibility:hidden'}>
    <div class="lin-card-name">${agent.name}${agent.status === 'retired' ? html` <span class="muted">· retired</span>` : null}</div>
    ${facts.map((line, i) => html`<div key=${i} class="lin-card-line">${line}</div>`)}
  </div>`;
}

/**
 * agents: the family's agents to draw. role: the family. selectedId / onSelect: the agent shown beside the tree.
 * mode: 'across' (generations left to right) or 'down' (an indented outline, for narrow screens).
 */
export function FamilyTree({ agents, role, selectedId, onSelect, mode }) {
  const [open, setOpen] = useState(() => new Set());
  const [view, setView] = useState({ top: 0, height: 640 });
  const [hover, setHover] = useState(null);       // {id, anchor}
  const scroller = useRef(null);
  const frame = useRef(0);

  const lay = useMemo(() => layoutFamily(agents, { mode, open, keep: selectedId }), [agents, mode, open, selectedId]);
  const byId = useMemo(() => new Map(agents.map((a) => [a.id, a])), [agents]);
  const M = lay.metrics;

  const measure = () => {
    const el = scroller.current;
    if (!el) return;
    setView((v) => (v.top === el.scrollTop && v.height === el.clientHeight ? v : { top: el.scrollTop, height: el.clientHeight }));
  };
  const onScroll = () => {
    if (hover) setHover(null);
    if (frame.current) return;
    frame.current = requestAnimationFrame(() => { frame.current = 0; measure(); });
  };
  useLayoutEffect(measure, [lay.height, mode]);
  useEffect(() => {
    window.addEventListener('resize', measure);
    return () => { window.removeEventListener('resize', measure); if (frame.current) cancelAnimationFrame(frame.current); };
  }, []);

  // Bring the selected agent into view when the selection changes from outside the tree (the table, a link).
  useEffect(() => {
    const el = scroller.current;
    const n = selectedId ? lay.nodes.find((x) => x.agent.id === selectedId) : null;
    if (!el || !n) return;
    if (n.y < el.scrollTop + M.padY || n.y + M.nodeH > el.scrollTop + el.clientHeight) el.scrollTop = Math.max(0, n.y - el.clientHeight / 2);
    if (n.x < el.scrollLeft || n.x + M.nodeW > el.scrollLeft + el.clientWidth) el.scrollLeft = Math.max(0, n.x - 40);
  }, [selectedId, mode]);

  const first = Math.floor((view.top - M.padY) / M.rowH) - OVERSCAN;
  const last = Math.ceil((view.top + view.height - M.padY) / M.rowH) + OVERSCAN;
  const inView = (row) => row >= first && row <= last;
  const nodes = lay.nodes.filter((n) => inView(n.row));
  const folds = lay.folds.filter((f) => inView(f.row));
  const edges = lay.edges.filter((e) => e.row1 <= last && e.row2 >= first);

  const toggle = (key) => setOpen((cur) => {
    const next = new Set(cur);
    const id = key.replace(/^fold:/, '');
    if (next.has(id)) next.delete(id); else next.add(id);
    return next;
  });
  const hovered = hover ? lay.nodes.find((n) => n.agent.id === hover.id) : null;

  return html`<div class=${cx('lin-tree', `is-${mode}`)} ref=${scroller} onScroll=${onScroll} role="group"
    aria-label="Family tree" style=${`--rh:${roleHue(role)}`}>
    ${mode === 'across' ? html`<div class="lin-gens" style=${`width:${lay.width}px`} aria-hidden="true">
      ${lay.columns.map((c) => html`<span key=${c.generation} class="lin-gen" style=${`left:${c.x}px`}>Generation ${c.generation}</span>`)}
    </div>` : null}
    <div class="lin-canvas" style=${`width:${lay.width}px;height:${lay.height}px`}>
      <svg class="lin-edges" width=${lay.width} height=${lay.height} aria-hidden="true" focusable="false">
        ${edges.map((e) => html`<path key=${e.key} class=${`lin-edge is-${e.kind}`} d=${edgePath(e, mode)} />`)}
      </svg>
      ${nodes.map((n) => html`<${Node} key=${n.agent.id} n=${n} role=${role} M=${M} byId=${byId} selected=${n.agent.id === selectedId}
        onSelect=${onSelect} onHover=${(id, anchor) => setHover(id ? { id, anchor } : null)} />`)}
      ${folds.map((f) => html`<button type="button" key=${f.key} class="lin-fold" style=${`left:${f.x}px;top:${f.y}px;height:${M.nodeH}px`}
        aria-expanded=${String(f.open)} onClick=${() => toggle(f.key)}
        title=${f.open ? 'Fold the agents that left no descendants' : `${f.total} agents here left no descendants; the newest are shown`}>
        ${f.open ? 'Show fewer' : `+ ${f.count} more with no descendants`}</button>`)}
    </div>
    ${hovered ? html`<${HoverCard} agent=${hovered.agent} anchor=${hover.anchor} parent=${hovered.parent} byId=${byId} />` : null}
  </div>`;
}
