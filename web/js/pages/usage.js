// Usage: what the whole install spends, and how well the prompt cache works. For administrators; numbers only.
import { html, useEffect, useRef, useState } from '../lib/preact.js';
import { fmtCost, fmtTokens, plural } from '../lib/format.js';
import { useAsync, useStored } from '../lib/hooks.js';
import { api } from '../api.js';
import { Empty, ErrorBox, Loading, Segmented, cx } from '../components/ui.js';

const RANGES = [{ value: 7, label: '7 days' }, { value: 30, label: '30 days' }, { value: 90, label: '90 days' }];
const H = 190;
const PAD = { top: 12, right: 8, bottom: 24, left: 46 };

const dayName = (d) => new Date(`${d}T12:00:00`).toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' });
const shortDay = (d) => new Date(`${d}T12:00:00`).toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
const pct = (v) => (v == null ? '–' : `${Math.round(v)}%`);
const saved = (u) => u.uncached_cost_usd - u.cost_usd;
const money = (v) => (v < 0 ? `−${fmtCost(-v)}` : fmtCost(v));

/** A round number at or above `v`, and the steps up to it. */
function ticks(v) {
  if (!(v > 0)) return [0, 1];
  const p = 10 ** Math.floor(Math.log10(v / 4));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * p).find((s) => s * 4 >= v);
  return [0, 1, 2, 3, 4].map((i) => i * step);
}

function useWidth() {
  const ref = useRef(null);
  const [w, setW] = useState(0);
  useEffect(() => {
    if (!ref.current) return undefined;
    const ro = new ResizeObserver(([e]) => setW(Math.floor(e.contentRect.width)));
    ro.observe(ref.current);
    return () => ro.disconnect();
  }, []);
  return [ref, w];
}

/** One value for each day, as columns or as a line. A day without a value (null) is a gap. */
function DayChart({ title, note, days, value, format, max, axis, line, tip }) {
  const [ref, w] = useWidth();
  const [at, setAt] = useState(null);
  const vals = days.map(value);
  const steps = max ? [0, max / 4, max / 2, (max * 3) / 4, max] : ticks(Math.max(0, ...vals.map((v) => v || 0)));
  const top = steps[steps.length - 1];
  const band = Math.max(0, w - PAD.left - PAD.right) / days.length;
  const x = (i) => PAD.left + band * (i + 0.5);
  const y = (v) => PAD.top + (H - PAD.top - PAD.bottom) * (1 - v / top);
  const bar = Math.max(1, Math.min(24, band - 2));
  const every = Math.max(1, Math.ceil(days.length / Math.max(2, Math.floor((w - PAD.left) / 76))));
  const move = (e) => {
    const box = e.currentTarget.getBoundingClientRect();
    setAt(Math.max(0, Math.min(days.length - 1, Math.floor((e.clientX - box.left - PAD.left) / band))));
  };
  const key = (e) => {
    const step = { ArrowLeft: -1, ArrowRight: 1, Home: -days.length, End: days.length }[e.key];
    if (!step) return;
    e.preventDefault();
    setAt((i) => Math.max(0, Math.min(days.length - 1, (i == null ? days.length - 1 : i) + step)));
  };
  const parts = [];             // stretches of days that have a value
  vals.forEach((v, i) => { if (v == null) return; if (i && vals[i - 1] != null && parts.length) parts[parts.length - 1].push(i); else parts.push([i]); });
  const d = at == null ? null : days[at];
  return html`<figure class="use-fig">
    <figcaption><h2 class="use-title">${title}</h2><p class="use-note">${note}</p></figcaption>
    <div class="use-plot" ref=${ref}>
      ${w ? html`<svg width=${w} height=${H} role="img" tabindex="0" aria-label=${`${title}, by day. The arrow keys move from day to day; the same numbers are in the table below.`}
        onPointerMove=${move} onPointerLeave=${() => setAt(null)} onKeyDown=${key} onFocus=${() => setAt((i) => (i == null ? days.length - 1 : i))} onBlur=${() => setAt(null)}>
        ${steps.map((s) => html`<line key=${s} class="use-grid" x1=${PAD.left} x2=${w - PAD.right} y1=${y(s)} y2=${y(s)} />
          <text class="use-axis" x=${PAD.left - 8} y=${y(s) + 4} text-anchor="end">${axis(s)}</text>`)}
        ${days.map((e, i) => (i % every === Math.floor((every - 1) / 2) ? html`<text key=${e.day} class="use-axis" x=${x(i)} y=${H - 6} text-anchor="middle">${shortDay(e.day)}</text>` : null))}
        ${line ? html`
          ${at != null ? html`<line class="use-hair" x1=${x(at)} x2=${x(at)} y1=${PAD.top} y2=${H - PAD.bottom} />` : null}
          ${parts.map((p) => html`<path class="use-area" d=${`M${x(p[0])} ${y(0)}${p.map((i) => `L${x(i)} ${y(vals[i])}`).join('')}L${x(p[p.length - 1])} ${y(0)}Z`} />
            <path class="use-line" d=${p.map((i, n) => `${n ? 'L' : 'M'}${x(i)} ${y(vals[i])}`).join('')} />
            ${p.length === 1 ? html`<circle class="use-dot" cx=${x(p[0])} cy=${y(vals[p[0]])} r="4" />` : null}`)}
          ${at != null && vals[at] != null ? html`<circle class="use-dot" cx=${x(at)} cy=${y(vals[at])} r="4.5" />` : null}`
        : vals.map((v, i) => {
          const h = y(0) - y(v || 0);
          const r = Math.min(4, h, bar / 2);
          return v ? html`<path key=${i} class=${cx('use-bar', at === i && 'is-at')}
            d=${`M${x(i) - bar / 2} ${y(0)}V${y(v) + r}q0 ${-r} ${r} ${-r}h${bar - 2 * r}q${r} 0 ${r} ${r}V${y(0)}Z`} />` : null;
        })}
      </svg>` : null}
      ${d ? html`<div class="use-tip" role="status" style=${`left:${Math.min(Math.max(x(at), 92), Math.max(92, w - 92))}px`}>
        <strong>${vals[at] == null ? 'Nothing read' : format(vals[at])}</strong><span>${dayName(d.day)}</span>${tip(d).map((t) => html`<span>${t}</span>`)}</div>` : null}
    </div>
  </figure>`;
}

function Tile({ label, value, was, title }) {
  return html`<div class="use-tile" title=${title}><span class="use-k">${label}</span><span class="use-v">${value}</span>${was ? html`<span class="use-was">${was}</span>` : null}</div>`;
}

function Table({ head, rows, label, empty }) {
  if (!rows.length) return html`<p class="muted">${empty}</p>`;
  return html`<div class="use-scroll"><table class="use-table" aria-label=${label}>
    <thead><tr><th scope="col">${head}</th><th scope="col">Spent</th><th scope="col">Read</th><th scope="col">From cache</th><th scope="col">Written</th><th scope="col">Saved</th><th scope="col">Calls</th></tr></thead>
    <tbody>${rows.map((r) => html`<tr key=${r.key}><th scope="row">${r.name}${r.sub ? html`<span class="use-sub">${r.sub}</span>` : null}</th>
      <td>${fmtCost(r.cost_usd)}</td><td>${fmtTokens(r.prompt_tokens)}</td><td>${pct(r.cached_pct)}</td><td>${fmtTokens(r.output_tokens)}</td><td>${money(saved(r))}</td><td>${r.requests.toLocaleString()}</td></tr>`)}</tbody>
  </table></div>`;
}

export function UsagePage() {
  const [days, setDays] = useStored('usage.days', 30);
  const { data, error, loading, reload } = useAsync(() => api.fleetUsage(days), [days]);
  useEffect(() => {
    const t = setInterval(() => { if (document.visibilityState === 'visible') reload(); }, 60000);
    return () => clearInterval(t);
  }, []);
  const t = data && data.total;
  const b = data && data.before;
  const n = data && data.now;
  const than = data ? `the ${data.days} days before` : '';
  return html`<div class="page">
    <header class="page-head"><h1 class="page-title">Usage</h1>
      ${n ? html`<span class="page-sub" role="status">${`${plural(n.running_agents, 'agent')} running${n.queued_agents ? `, ${n.queued_agents} waiting for a place` : ''} · ${plural(n.running_missions, 'mission')} under way${n.queued_missions ? `, ${n.queued_missions} queued` : ''}`}</span>` : null}
    </header>
    <div class="page-body"><div class="use">
      <${Segmented} label="Period" value=${days} onChange=${setDays} options=${RANGES} />
      ${error ? html`<${ErrorBox} error=${error} onRetry=${reload} compact=${!!data} />` : null}
      ${!data && !error ? html`<${Loading} label="Adding it up…" />` : null}
      ${data ? html`<div class=${cx('use-all', loading && data.days !== days && 'is-stale')}>
        <div class="use-tiles">
          <${Tile} label="Spent" value=${fmtCost(t.cost_usd)} was=${`${fmtCost(b.cost_usd)} in ${than}`} title="At list prices" />
          <${Tile} label="Read from cache" value=${pct(t.cached_pct)} was=${b.cached_pct == null ? null : `${pct(b.cached_pct)} in ${than}`} title="The share of all tokens read that came from the prompt cache" />
          <${Tile} label="Saved by the cache" value=${money(saved(t))} was=${t.uncached_cost_usd > 0 ? `${fmtCost(t.uncached_cost_usd)} without it` : null} title="The difference to the same tokens at full price" />
          <${Tile} label="Tokens read" value=${fmtTokens(t.prompt_tokens)} was=${`${fmtTokens(t.output_tokens)} written`} />
        </div>
        ${t.requests ? html`
          <${DayChart} title="Spent each day" note="At list prices." days=${data.by_day} value=${(d) => d.cost_usd} format=${fmtCost} axis=${(v) => (v === 0 ? '$0' : v < 1 ? `$${+v.toFixed(3)}` : `$${v.toLocaleString()}`)}
            tip=${(d) => [`${plural(d.requests, 'model call')}`, `${fmtTokens(d.prompt_tokens)} read, ${fmtTokens(d.output_tokens)} written`]} />
          <${DayChart} title="Read from cache" note="Of all tokens read. Agents reread their whole history on every step, so a drop here soon shows in the cost." line max=${100}
            days=${data.by_day} value=${(d) => d.cached_pct} format=${(v) => `${v.toFixed(1)}%`} axis=${(v) => `${v}%`} tip=${(d) => (d.prompt_tokens ? [`${fmtTokens(d.cache_read_tokens)} of ${fmtTokens(d.prompt_tokens)}`] : [])} />
          <section><h2 class="use-title">By person</h2>
            <${Table} label="Usage by person" head="Person" rows=${data.people.map((p) => ({ ...p, key: p.id, name: p.name || p.email || 'Somebody who has left', sub: p.watch ? 'looks at what agents do; counts against nobody’s limit' : p.name && p.email }))} /></section>
          ${data.by_credential ? html`<section><h2 class="use-title">By whose credential paid</h2>
            <${Table} label="Usage by whose credential paid" head="Credential of" rows=${data.by_credential.map((c, i) => ({ ...c, key: i, name: c.name || 'Somebody who has left', sub: c.organization ? null : 'own API key' }))} /></section>` : null}
          <section><h2 class="use-title">By model</h2>
            <${Table} label="Usage by model" head="Model" rows=${data.by_model.map((m) => ({ ...m, key: m.model, name: m.label }))} /></section>
          <details class="use-days"><summary>By day</summary>
            <${Table} label="Usage by day" head="Day" rows=${data.by_day.slice().reverse().filter((d) => d.requests).map((d) => ({ ...d, key: d.day, name: dayName(d.day) }))} /></details>`
        : html`<${Empty} title="No model calls in this period">Numbers appear with the first one.<//>`}
      </div>` : null}
    </div></div>
  </div>`;
}
