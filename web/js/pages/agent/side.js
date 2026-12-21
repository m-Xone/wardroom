// The side column of the agent page: who it is talking to, what it is working on, where it comes from, what it
// has cost. Four short sections of rows and hairlines; none of them boxed.
import { html, useEffect, useState } from '../../lib/preact.js';
import { fmtCost, fmtTokens, plural, statusLabel } from '../../lib/format.js';
import { ago, fullTime } from '../../lib/time.js';
import { api } from '../../api.js';
import { useStore } from '../../store.js';
import { links } from '../../router.js';
import { AgentLink, ErrorBox, Markdown, cx } from '../../components/ui.js';
import { Mesh } from '../activity/mesh.js';
import { Clamp } from './data.js';
import { gist, kindWords, systemName } from './words.js';
import { Work } from './work.js';

const NONE = [];

function Peer({ peer, agentsById }) {
  if (peer.kind === 'user') return html`<strong>you</strong>`;
  if (peer.kind === 'agent' && peer.agent_id) {
    return html`<${AgentLink} agent=${agentsById[peer.agent_id]} id=${peer.agent_id} name=${peer.name} class="role-text" />`;
  }
  return html`<span class="tr-sys">${peer.kind === 'system' ? systemName(peer.name) : peer.name}</span>`;
}

function TrafficRow({ item: i, agentsById, now }) {
  const [open, setOpen] = useState(false);
  const words = kindWords(i.kind, i.peer.kind, i.direction);
  const incoming = i.direction === 'in';
  const line = gist(i.body, 120);
  const named = !(i.peer.kind === 'user' && / you$/.test(words)) && !(i.peer.kind === 'system' && i.peer.name === 'system');
  return html`<li class=${cx('tr', incoming ? 'is-in' : 'is-out', open && 'is-open')}>
    <div class="tr-top">
      <span class="tr-dir" role="img" aria-label=${incoming ? 'Received' : 'Sent'}>${incoming ? '←' : '→'}</span>
      ${named ? html`<span class="tr-peer">${incoming ? '' : 'to '}<${Peer} peer=${i.peer} agentsById=${agentsById} /></span>` : null}
      <span class="tr-kind">${words}</span>
      ${incoming && !i.delivered_at ? html`<span class="text-warn">waiting in its queue</span>` : null}
      <time class="time" datetime=${i.ts} title=${fullTime(i.ts)}>${ago(i.ts, now)}</time>
    </div>
    ${i.body ? html`<button type="button" class="tr-gist" aria-expanded=${String(open)} onClick=${() => setOpen(!open)}
      title=${open ? 'Hide the message' : 'Read the whole message'}>${open ? 'Hide' : (line || 'Read the message')}</button>` : null}
    ${open ? html`<div class="tr-body"><${Clamp} height=${320}><${Markdown} text=${i.body} class="md-compact" /><//>
      ${i.truncated ? html`<p class="muted">Showing the first 4,000 characters. The full text is in the stream.</p>` : null}</div>` : null}
  </li>`;
}

function TalkingTo({ ctx, traffic, now }) {
  const { agent, threadId, agents, missions, tasks, thread, agentsById } = ctx;
  const bus = useStore((s) => (threadId ? s.bus[threadId] : null)) || NONE;
  const items = traffic.items;
  return html`<section class="side-sec" aria-label="Talking to">
    <h2 class="part-label">Talking to</h2>
    <${Mesh} threadId=${threadId} agents=${agents} missions=${missions} tasks=${tasks} bus=${bus} agentsById=${agentsById}
      leadId=${thread ? thread.lead_agent_id : null} focusId=${agent.id} />
    <h3 class="side-sub">Recent traffic</h3>
    ${traffic.error && !items.length ? html`<${ErrorBox} error=${traffic.error} compact onRetry=${traffic.reload} />` : null}
    ${items.length ? html`<ul class="tr-list">
      ${items.map((i) => html`<${TrafficRow} key=${i.id} item=${i} agentsById=${agentsById} now=${now} />`)}
    </ul>` : traffic.loading ? html`<p class="side-empty">Loading…</p>`
      : traffic.error ? null : html`<p class="side-empty">Nothing sent or received yet.</p>`}
    ${traffic.hasMore ? html`<button type="button" class="link-btn side-more" disabled=${traffic.more} onClick=${traffic.loadMore}>
      ${traffic.more ? 'Loading…' : 'Show earlier traffic'}</button>` : null}
  </section>`;
}

function familyLine(a, agent, threads) {
  const where = a.thread_id !== agent.thread_id ? ` · in ${(threads[a.thread_id] || {}).title ? `“${threads[a.thread_id].title}”` : 'another thread'}` : '';
  return `generation ${a.generation || 1}${a.status === 'retired' ? ' · retired' : ''}${where}`;
}

const OPS = { created: 'added', kept: 'kept', revised: 'revised', dropped: 'dropped', displaced: 'displaced', retired: 'retired', restored: 'restored', edited: 'edited' };

function Lesson({ item: m }) {
  const s = m.stats || {};
  const record = s.kept || s.revised || s.dropped
    ? [s.kept ? `kept ${s.kept}×` : '', s.revised ? `revised ${s.revised}×` : '', s.dropped ? `dropped ${s.dropped}×` : ''].filter(Boolean).join(', ')
    : 'not yet judged by an heir';
  return html`<li>
    <details class="ln-lesson">
      <summary><span class="ln-title">${m.title}</span>
        <span class="ln-record">${record}${m.status === 'retired' ? ' · since retired' : ''}</span></summary>
      ${m.content ? html`<${Markdown} text=${m.content} class="md-compact" />` : html`<p class="muted">No content.</p>`}
    </details>
  </li>`;
}

function Lineage({ ctx, lineage }) {
  const { agent } = ctx;
  const threads = useStore((s) => s.threads);
  const data = lineage.data;
  const family = html`<a href=${links.lineage(agent.role)}>The ${statusLabel(agent.role)} family</a>`;
  if (!data) {
    return html`<section class="side-sec" aria-label="Lineage"><h2 class="part-label">Lineage</h2>
      ${lineage.error ? html`<${ErrorBox} error=${lineage.error} compact />` : html`<p class="side-empty">Loading…</p>`}</section>`;
  }
  const heir = (data.descendants || []).find((d) => d.id === agent.heir_id) || null;
  const children = (data.descendants || []).filter((d) => d.id !== agent.heir_id);
  const ancestors = data.ancestors || [];
  const estate = data.estate || [];
  const bequest = data.bequest || [];
  const nothing = !ancestors.length && !heir && !children.length && !estate.length && !bequest.length;
  return html`<section class="side-sec" aria-label="Lineage">
    <h2 class="part-label">Lineage</h2>
    ${nothing ? html`<p class="side-empty">Generation ${agent.generation || 1}: the first of its line. It has not passed anything on yet.</p>` : null}
    ${ancestors.length || heir || children.length ? html`<ul class="ln-chain">
      ${heir ? html`<li><span class="ln-rel">succeeded by</span><${AgentLink} agent=${heir} class="role-text" />
        <span class="ln-gen">${familyLine(heir, agent, threads)}</span></li>` : null}
      <li class="is-self"><span class="ln-rel">this agent</span><strong>${agent.name}</strong><span class="ln-gen">generation ${agent.generation || 1}</span></li>
      ${ancestors.map((a, i) => html`<li key=${a.id}><span class="ln-rel">${i === 0 ? (a.heir_id === agent.id ? 'heir of' : 'descended from') : 'and before it'}</span>
        <${AgentLink} agent=${a} class="role-text" /><span class="ln-gen">${familyLine(a, agent, threads)}</span></li>`)}
      ${!ancestors.length && agent.parent_id ? html`<li><span class="ln-rel">descended from</span><span class="muted">an agent whose thread was deleted</span></li>` : null}
    </ul>` : null}
    ${children.length ? html`<p class="ln-line">Parent of ${children.map((c, i) => html`${i ? ', ' : ''}<${AgentLink} key=${c.id} agent=${c} class="role-text" />`)}.</p>` : null}
    ${estate.length ? html`<h3 class="side-sub">What it inherited</h3>
      <ul class="ln-list">${estate.map((m) => html`<${Lesson} key=${m.id} item=${m} />`)}</ul>` : null}
    ${bequest.length ? html`<h3 class="side-sub">What it has passed on</h3>
      <ul class="ln-list">${bequest.map((b, i) => html`<li key=${i} class="ln-bequest">
        <span class="ln-op">${OPS[b.op] || statusLabel(b.op)}</span>
        <span class="ln-title">${b.title || 'an item since deleted'}</span>
        ${b.note ? html`<span class="ln-note">${b.note}</span>` : null}
      </li>`)}</ul>` : null}
    <p class="ln-line">${family}: every agent in this role, and what they have learned.</p>
  </section>`;
}

function Usage({ ctx }) {
  const { agent, threadId } = ctx;
  const epoch = useStore((s) => s.epoch);
  const [calls, setCalls] = useState(null);
  const [payers, setPayers] = useState('');          // whose credential paid, by name; only said where people sign in
  const running = agent.status === 'running';
  useEffect(() => {
    if (!threadId) return undefined;
    let dead = false;
    const load = () => api.usageRequests(threadId, 5000).then((rows) => {
      if (dead) return;
      const mine = (rows || []).filter((r) => r.agent_id === agent.id);
      setCalls(mine.length);
      setPayers([...new Set(mine.filter((r) => 'paid_by' in r).map((r) => (r.paid_by ? `${r.paid_by}’s API key` : 'the organization’s credential')))].join(' and '));
    }, () => {});
    const first = setTimeout(load, 400);
    const timer = running ? setInterval(load, 12000) : null;
    return () => { dead = true; clearTimeout(first); if (timer) clearInterval(timer); };
  }, [agent.id, threadId, agent.turns, agent.status, epoch]);

  const u = agent.usage || {};
  const prompt = (u.input_tokens || 0) + (u.cache_read_tokens || 0) + (u.cache_write_tokens || 0);
  const cached = prompt ? Math.round((100 * (u.cache_read_tokens || 0)) / prompt) : 0;
  return html`<section class="side-sec" aria-label="Usage">
    <h2 class="part-label">Usage</h2>
    ${prompt || u.output_tokens ? html`<p class="us-line">
      ${calls ? html`<strong>${plural(calls, 'model call')}</strong> over ${plural(agent.turns || 0, 'turn')}, costing <strong>${fmtCost(u.cost_usd)}</strong>.`
        : html`<strong>${fmtCost(u.cost_usd)}</strong> spent over ${plural(agent.turns || 0, 'turn')}.`}
      ${' '}It has read ${fmtTokens(prompt)} tokens, ${cached}% of them from cache, and written ${fmtTokens(u.output_tokens)}.
      ${payers ? ` Paid for with ${payers}.` : ''}</p>`
      : html`<p class="side-empty">No model calls yet.</p>`}
  </section>`;
}

export function AgentSide({ ctx, traffic, lineage, now }) {
  return html`<aside class="agp-side" aria-label="About this agent">
    <${TalkingTo} ctx=${ctx} traffic=${traffic} now=${now} />
    <${Work} ctx=${ctx} now=${now} />
    <${Lineage} ctx=${ctx} lineage=${lineage} />
    <${Usage} ctx=${ctx} />
  </aside>`;
}
