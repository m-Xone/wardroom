// Crew timeline: one lane per agent on a shared time axis, from the mission's start to now (or its end).
// A filled bar is time spent with the model (thinking, writing); an outlined bar is time spent running tools.
// The two are told apart by shape, not colour, and every lane carries its agent's name, so nothing depends on
// colour vision. Hovering a bar says what it was; the name leads to the agent's page and the track opens its quick look.
import { html, useEffect, useMemo, useState } from '../../lib/preact.js';
import { useNow } from '../../lib/hooks.js';
import { api } from '../../api.js';
import { roleHue } from '../../lib/format.js';
import { AgentLink, cx } from '../../components/ui.js';

const MANY_LANES = 16;
const STEPS = [5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 21600, 43200, 86400];

function span(seconds) {
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s}s`;
  if (s < 3600) return s % 60 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${s / 60}m`;
  const m = Math.round((s % 3600) / 60);
  return m ? `${Math.floor(s / 3600)}h ${m}m` : `${Math.floor(s / 3600)}h`;
}

function Lane({ lane, t0, total, now, onOpen }) {
  const pct = (t) => ((t - t0) / total) * 100;
  let busy = 0;
  const bars = lane.spans.map((s, i) => {
    const a = Date.parse(s.start);
    const b = s.end ? Date.parse(s.end) : now;
    const secs = Math.max(0, (b - a) / 1000);
    busy += secs;
    const what = s.kind === 'tool' ? (s.label || 'running tools') : (s.end ? 'thinking and writing' : (s.label || 'thinking'));
    return html`<span key=${i} class=${cx('tl-bar', `is-${s.kind}`, !s.end && 'is-open')}
      style=${`left:${pct(a)}%;width:max(3px, calc(${pct(b) - pct(a)}% - 2px))`}
      data-tip=${`${what} · ${span(secs)}${s.end ? '' : ' so far'} · at +${span((a - t0) / 1000)}`}></span>`;
  });
  const tools = lane.spans.filter((s) => s.kind === 'tool').length;
  // One agent may hold several tasks in a row (follow-up work goes back to whoever did the original): name them all.
  const held = (lane.tasks || []).map((t) => t.title).filter(Boolean);
  const summary = lane.spans.length
    ? `${lane.name}: active ${span(busy)}, ${tools} tool ${tools === 1 ? 'run' : 'runs'}${lane.status === 'running' ? ', working now' : ''}${held.length > 1 ? `, ${held.length} tasks in a row` : ''}`
    : `${lane.name}: has not started`;
  const what = held.length > 1 ? `${held.length} tasks in a row: ${held.join(', then ')}` : (held[0] || lane.task || null);
  return html`<div class=${cx('tl-lane', lane.status === 'running' && 'is-working')} style=${`--rh:${roleHue(lane.role)}`} title=${what}>
    <${AgentLink} id=${lane.agent_id} name=${lane.name} agent=${{ id: lane.agent_id, name: lane.name, role: lane.role }} class="tl-name truncate" />
    <button type="button" class="tl-track" onClick=${() => onOpen(lane.agent_id)} aria-label=${`${summary}. Quick look.`}>${bars}</button>
    <span class="tl-busy">${lane.spans.length ? span(busy) : ''}</span>
  </div>`;
}

export function Timeline({ mission, liveKey, onOpenAgent }) {
  const [data, setData] = useState(null);
  const [showAll, setShowAll] = useState(false);
  const open = mission.status === 'running' || mission.status === 'queued';
  const now = useNow(open ? 1000 : 60000);

  useEffect(() => {
    let dead = false;
    const load = () => api.missionTimeline(mission.id).then((d) => { if (!dead) setData(d); }, () => {});
    load();
    const timer = open ? setInterval(load, 4000) : null;
    return () => { dead = true; if (timer) clearInterval(timer); };
  }, [mission.id, mission.status, liveKey]);

  const frame = useMemo(() => {
    if (!data) return null;
    const t0 = Date.parse(data.start);
    let t1 = data.end ? Date.parse(data.end) : now;
    for (const l of data.lanes) for (const s of l.spans) t1 = Math.max(t1, s.end ? Date.parse(s.end) : now);
    const total = Math.max(t1 - t0, 10000);
    const step = (STEPS.find((s) => total / 1000 / s <= 6) || STEPS[STEPS.length - 1]) * 1000;
    const ticks = [];
    for (let t = 0; t <= total; t += step) ticks.push(t);
    return { t0, total, ticks };
  }, [data, open ? now : 0]);

  if (!data || !frame || !data.lanes.length) return null;
  // A very large crew would push the outcome and the plan off the screen: show whoever is working and the first
  // lanes, and let the rest be asked for.
  const many = data.lanes.length > MANY_LANES;
  const lanes = many && !showAll
    ? data.lanes.filter((l) => l.status === 'running').concat(data.lanes.filter((l) => l.status !== 'running')).slice(0, MANY_LANES - 2)
    : data.lanes;
  return html`<div class="mission-part">
    <h3 class="part-label">${mission.mode === 'solo' ? 'Timeline' : 'Crew timeline'}</h3>
    <div class="tl" style=${`--ticks:${frame.ticks.length}`}>
      <div class="tl-axis" aria-hidden="true">
        <span></span>
        <span class="tl-ticks">
          ${frame.ticks.map((t) => html`<span key=${t} class="tl-tick" style=${`left:${(t / frame.total) * 100}%`}>${t === 0 ? 'start' : span(t / 1000)}</span>`)}
        </span>
        <span></span>
      </div>
      <div class="tl-lanes">
        <span class="tl-grid" aria-hidden="true">
          ${frame.ticks.map((t) => html`<i key=${t} style=${`left:${(t / frame.total) * 100}%`}></i>`)}
          ${open ? html`<i class="tl-now" style=${`left:${Math.min(100, ((now - frame.t0) / frame.total) * 100)}%`}></i>` : null}
        </span>
        ${lanes.map((l) => html`<${Lane} key=${l.agent_id} lane=${l} t0=${frame.t0} total=${frame.total} now=${now} onOpen=${onOpenAgent} />`)}
      </div>
      ${many ? html`<button type="button" class="link-btn tl-more" aria-expanded=${String(showAll)} onClick=${() => setShowAll(!showAll)}>
        ${showAll ? 'Show fewer' : `Show all ${data.lanes.length} agents`}</button>` : null}
      <p class="tl-legend"><span class="tl-key is-model"></span> thinking and writing
        <span class="tl-key is-tool"></span> running tools
        <span class="tl-legend-note">Times on the right are how long each agent was active.</span></p>
    </div>
  </div>`;
}
