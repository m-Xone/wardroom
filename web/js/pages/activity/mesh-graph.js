// The mesh drawn: an inline SVG of nodes (you and the agents) and directed edges, sized by its own geometry and
// scaled down only when its container is narrower. Nodes link to their agent's page; hovering or focusing one
// lights its edges; an edge can be selected to read what passed along it.
import { html, useEffect, useMemo, useRef, useState } from '../../lib/preact.js';
import { agentMonogram, clip, roleHue, roleLabel, statusLabel } from '../../lib/format.js';
import { links } from '../../router.js';
import { cx } from '../../components/ui.js';
import { GEOM, YOU, edgePath, edgeWords } from './mesh-model.js';

function stateWords(a) {
  if (!a) return '';
  if (a.status === 'running') return a.activity ? `working: ${a.activity}` : 'working';
  if (a.status === 'error') return a.error ? `stopped on an error: ${clip(a.error, 120)}` : 'stopped on an error';
  if (a.status === 'idle') return 'idle';
  return a.activity ? `${statusLabel(a.status)}: ${a.activity}` : statusLabel(a.status);
}

function edgeLabel(e) {
  const other = edgeWords({ kinds: e.kinds.filter((k) => k !== 'conversation') });
  const said = e.count ? `${e.count} ${e.count === 1 ? 'message' : 'messages'}` : '';
  return `${e.fromName} to ${e.toName}: ${[said, other].filter(Boolean).join('; ') || 'no messages yet'}`;
}

/** Edges that a message has just travelled along, each for one beat. */
function usePulses(bus, edges) {
  const seen = useRef(null);
  const timers = useRef(new Set());
  const [pulses, setPulses] = useState({});
  useEffect(() => () => { for (const t of timers.current) clearTimeout(t); }, []);
  useEffect(() => {
    const ids = new Set(bus.map((b) => b.id));
    const before = seen.current;
    seen.current = ids;
    if (!before) return;
    const fresh = bus.filter((b) => !before.has(b.id));
    if (!fresh.length || fresh.length > 6) return;        // a batch that size is a (re)load, not traffic
    const hit = {};
    for (const e of edges) if (e.msgs.some((m) => fresh.includes(m))) hit[e.key] = `${Date.now()}-${fresh[fresh.length - 1].id}`;
    if (!Object.keys(hit).length) return;
    setPulses((p) => ({ ...p, ...hit }));
    const t = setTimeout(() => {
      timers.current.delete(t);
      setPulses((p) => {
        const next = { ...p };
        for (const k of Object.keys(hit)) if (next[k] === hit[k]) delete next[k];
        return next;
      });
    }, 1500);
    timers.current.add(t);
  }, [bus, edges]);
  return pulses;
}

export function MeshGraph({ model, bus, selected, onSelect, label }) {
  const [hover, setHover] = useState(null);
  const pulses = usePulses(bus, model.edges);
  const at = useMemo(() => new Map(model.nodes.map((n) => [n.id, n])), [model.nodes]);
  const paths = useMemo(() => new Map(model.edges.map((e) => [e.key, edgePath(at.get(e.from), at.get(e.to), model.nodes)])), [model.edges, model.nodes, at]);
  const maxCount = useMemo(() => model.edges.reduce((m, e) => Math.max(m, e.count), 0), [model.edges]);

  // What is lit: the hovered node's edges, else the selected pair. Everything else steps back.
  const lit = hover ? (e) => e.from === hover || e.to === hover : selected ? (e) => e.pair === selected : null;
  const litNodes = new Set();
  if (lit) for (const e of model.edges) if (lit(e)) { litNodes.add(e.from); litNodes.add(e.to); }
  if (hover) litNodes.add(hover);
  const tip = hover ? at.get(hover) : null;
  const weight = (e) => (e.count ? 1.4 + 2.6 * (Math.log(1 + e.count) / Math.log(1 + Math.max(maxCount, 2))) : 1);
  const pick = (e) => onSelect(selected === e.pair ? null : e.pair);
  const onEdgeKey = (ev, e) => {
    if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); pick(e); }
    else if (ev.key === 'Escape' && selected) onSelect(null);
  };
  const enter = (id) => () => setHover(id);
  const leave = (id) => () => setHover((h) => (h === id ? null : h));

  const drawEdge = (e) => {
    const p = paths.get(e.key);
    const from = at.get(e.from);
    const hue = from && from.agent ? roleHue(from.agent.role) : null;
    return html`<g key=${e.key} class=${cx('mesh-edge', e.quiet ? 'is-quiet' : 'is-talk', hue == null && 'is-user', lit && (lit(e) ? 'is-lit' : 'is-dim'),
        selected === e.pair && 'is-selected')} style=${`${hue == null ? '' : `--rh:${hue};`}--w:${weight(e).toFixed(2)}px`}
      tabindex="0" role="button" aria-pressed=${String(selected === e.pair)} aria-label=${edgeLabel(e)}
      onClick=${() => pick(e)} onKeyDown=${(ev) => onEdgeKey(ev, e)}>
      <title>${edgeLabel(e)}</title>
      <path class="mesh-hit" d=${p.line} />
      <path class="mesh-line" d=${p.line} />
      <path class="mesh-head" d=${p.head} />
      ${e.quiet ? null : html`<path class="mesh-flow" d=${p.line} />`}
      ${pulses[e.key] ? html`<path class="mesh-pulse" key=${pulses[e.key]} d=${p.line} />` : null}
    </g>`;
  };

  const drawNode = (n) => {
    const a = n.agent;
    const cls = cx('mesh-node', n.user && 'is-user', a && `is-${a.status}`, lit && (litNodes.has(n.id) ? 'is-lit' : 'is-dim'));
    const body = html`
      ${a && a.status === 'running' ? html`<circle class="mesh-ring" r=${GEOM.r + 4} />` : null}
      <circle class="mesh-disc" r=${GEOM.r} />
      <text class="mesh-mono" text-anchor="middle" dy="0.36em">${n.user ? 'You' : agentMonogram(a && a.name, a && a.role)}</text>
      ${a && (a.status === 'error' || a.status === 'queued') ? html`<circle class=${cx('mesh-flag', `is-${a.status}`)} cx=${GEOM.r - 4} cy=${4 - GEOM.r} r="4.5" />` : null}
      <text class="mesh-name" text-anchor="middle" y=${GEOM.r + 15}>${clip(n.name, 16)}</text>`;
    const common = { class: cls, transform: `translate(${n.x.toFixed(1)} ${n.y.toFixed(1)})`,
      onMouseEnter: enter(n.id), onMouseLeave: leave(n.id), onFocus: enter(n.id), onBlur: leave(n.id) };
    if (n.user || !a) {
      return html`<g key=${n.id} ...${common} tabindex="0" role="img" aria-label=${n.user ? 'You' : n.name}>${body}</g>`;
    }
    return html`<a key=${n.id} ...${common} href=${links.agent(a.id)} style=${`--rh:${roleHue(a.role)}`}
      aria-label=${`${n.name}, ${roleLabel(a.role)}, ${stateWords(a)}. Open its page.`}>${body}</a>`;
  };

  const quiet = model.edges.filter((e) => e.quiet);
  const talk = model.edges.filter((e) => !e.quiet);
  const side = tip ? (tip.x / model.width < 0.22 ? 'is-left' : tip.x / model.width > 0.78 ? 'is-right' : '') : '';
  return html`<div class=${cx('mesh-pic', lit && 'has-lit')} style=${`max-width:${model.width}px`}>
    <svg class="mesh-svg" viewBox=${`0 0 ${model.width} ${model.height}`} role="group" aria-label=${label}>
      ${model.labels.map((l, i) => html`<text key=${i} class="mesh-label" text-anchor="middle" x=${l.x} y=${l.y}>${l.text}</text>`)}
      <g>${quiet.map(drawEdge)}</g>
      <g>${talk.map(drawEdge)}</g>
      <g>${model.nodes.map(drawNode)}</g>
    </svg>
    ${tip ? html`<div class=${cx('mesh-tip', side)} role="tooltip"
      style=${`left:${(tip.x / model.width) * 100}%;top:${((tip.y + GEOM.r + 22) / model.height) * 100}%`}>
      <strong>${tip.name}</strong>
      ${tip.user ? html`<span>You talk with the lead, and can message any agent from its page.</span>`
        : tip.agent ? html`<span>${roleLabel(tip.agent.role)} · ${stateWords(tip.agent)}</span>` : null}
    </div>` : null}
  </div>`;
}
