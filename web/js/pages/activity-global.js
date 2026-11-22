// Global activity: every active agent across threads, open missions, today's usage.
import { html, useEffect, useMemo, useState } from '../lib/preact.js';
import { useNow } from '../lib/hooks.js';
import { ACTIVE_AGENT_STATUSES, fmtCost, fmtTokens, plural, sortAgents } from '../lib/format.js';
import { elapsed } from '../lib/time.js';
import { actions, useStore } from '../store.js';
import { links } from '../router.js';
import { ErrorBox, IconButton, Loading, RoleChip, cx } from '../components/ui.js';

function AgentRow({ agent: a }) {
  const task = useStore((s) => (a.task_id ? s.tasks[a.task_id] : null));
  const state = a.status === 'queued' ? 'queued' : a.status === 'waiting' ? 'waiting' : '';
  return html`<li>
    <a class="grow-row" href=${links.threadActivity(a.thread_id, { agent: a.id })}>
      <span class=${cx('crew-dot', a.status === 'running' && 'is-running is-pulsing', a.status === 'queued' && 'is-queued')} aria-hidden="true"></span>
      <${RoleChip} role=${a.role} label=${a.name || a.id} plain />
      ${state ? html`<span class="muted">${state}</span>` : null}
      <span class="grow-activity truncate">${a.activity || (task ? task.title : '')}</span>
      <span class="grow-cost">${fmtCost((a.usage || {}).cost_usd)}</span>
    </a>
  </li>`;
}

export function ActivityGlobalPage() {
  const epoch = useStore((s) => s.epoch);
  const agentsMap = useStore((s) => s.agents);
  const missionsMap = useStore((s) => s.missions);
  const threads = useStore((s) => s.threads);
  const global = useStore((s) => s.global);
  const now = useNow(15000);
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(true);

  const load = () => {
    setLoading(true);
    actions.loadGlobalActivity().then(() => { setError(null); setLoading(false); }, (e) => { setError(e); setLoading(false); });
  };
  useEffect(load, [epoch]);
  // Usage and queue depth have no live event, so they are polled lightly.
  useEffect(() => {
    const t = setInterval(() => { if (document.visibilityState === 'visible') actions.loadGlobalActivity().catch(() => {}); }, 15000);
    return () => clearInterval(t);
  }, []);

  const titles = useMemo(() => {
    const out = {};
    for (const t of (global && global.threads) || []) out[t.id] = t.title;
    for (const t of Object.values(threads)) out[t.id] = t.title;
    return out;
  }, [global, threads]);

  const active = useMemo(() => Object.values(agentsMap).filter((a) => ACTIVE_AGENT_STATUSES.includes(a.status)), [agentsMap]);
  const missions = useMemo(() => Object.values(missionsMap).filter((m) => m.status === 'queued' || m.status === 'running')
    .sort((a, b) => String(a.created_at || '').localeCompare(String(b.created_at || ''))), [missionsMap]);
  const groups = useMemo(() => {
    const by = {};
    for (const a of active) (by[a.thread_id] = by[a.thread_id] || []).push(a);
    return Object.entries(by).map(([threadId, list]) => ({ threadId, list: sortAgents(list) }))
      .sort((a, b) => b.list.length - a.list.length || String(titles[a.threadId] || '').localeCompare(String(titles[b.threadId] || '')));
  }, [active, titles]);

  const usage = (global && global.usage_today) || {};
  const running = active.filter((a) => a.status === 'running').length;
  const queued = active.filter((a) => a.status === 'queued').length;
  const waiting = active.filter((a) => a.status === 'waiting').length;

  const prompt = (usage.input_tokens || 0) + (usage.cache_read_tokens || 0) + (usage.cache_write_tokens || 0);
  const cached = prompt ? Math.round((100 * (usage.cache_read_tokens || 0)) / prompt) : 0;
  const busy = active.length > 0 || missions.length > 0;
  const now_ = [running ? `${plural(running, 'agent')} working` : '', queued ? `${queued} queued` : '',
    waiting ? `${waiting} waiting on others` : '', missions.length ? `${plural(missions.length, 'mission')} open` : '']
    .filter(Boolean).join(', ');

  return html`<div class="page">
    <header class="page-head">
      <h1 class="page-title">Activity</h1>
      <div class="page-actions"><${IconButton} icon="refresh" label="Refresh" onClick=${load} /></div>
    </header>
    <div class="page-body">
      ${error && !global ? html`<${ErrorBox} error=${error} onRetry=${load} />` : null}
      ${loading && !global && !error ? html`<${Loading} label="Loading…" />` : null}
      ${global ? html`<div class="gact page-narrow">
        <p class="glead">${busy ? `${now_}${groups.length ? ` across ${plural(groups.length, 'thread')}` : ''}.`
          : 'Nothing is running.'}</p>
        <p class="gtoday">
          ${!busy ? 'Agents wake when you write in a thread, when a crew reports back, or when a follow-up they scheduled comes due. ' : null}
          ${usage.requests ? html`Today: <strong>${fmtCost(usage.cost_usd)}</strong> across ${plural(usage.requests, 'model call')}.
            ${' '}${fmtTokens(prompt)} tokens read, ${cached}% of them from cache; ${fmtTokens(usage.output_tokens)} written.` : 'No model calls yet today.'}
          ${global.queue_depth ? ` ${plural(global.queue_depth, 'item')} waiting in work queues.` : null}
        </p>

        ${missions.length ? html`<section class="gsection">
          <h2 class="part-label">Missions in progress</h2>
          <ul class="grows">
            ${missions.map((m) => {
              const c = m.counts || {};
              return html`<li key=${m.id}><a class="grow-row" href=${links.threadActivity(m.thread_id, { mission: m.id })}>
                <span class=${cx('crew-dot', m.status === 'running' ? 'is-running is-pulsing' : 'is-queued')} aria-hidden="true"></span>
                <span class="grow-name truncate">${m.title || m.id}</span>
                <span class="muted truncate">in ${titles[m.thread_id] || 'a thread'}</span>
                <span class="grow-activity truncate">${m.status === 'queued' ? 'queued for a director'
                  : `${c.done || 0} of ${c.tasks || 0} tasks done${c.failed ? `, ${c.failed} failed` : ''}${m.started_at ? ` · ${elapsed(m.started_at, null, now)}` : ''}`}</span>
              </a></li>`;
            })}
          </ul>
        </section>` : null}

        ${groups.map((g) => html`<section class="gsection" key=${g.threadId}>
          <h2 class="part-label"><a href=${links.threadActivity(g.threadId)}>${titles[g.threadId] || g.threadId}</a></h2>
          <ul class="grows">${g.list.map((a) => html`<${AgentRow} key=${a.id} agent=${a} />`)}</ul>
        </section>`)}
      </div>` : null}
    </div>
  </div>`;
}
