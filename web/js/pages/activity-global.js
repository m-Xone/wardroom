// Global activity: what is happening right now across every thread. The state in one sentence, today's spend
// against the daily limit in another, then rows: missions on hold and why, who is working (on what, in which
// thread, for how long), who is queued or waiting, and the missions in progress. Everything updates live.
import { html, useEffect, useMemo, useState } from '../lib/preact.js';
import { useNow } from '../lib/hooks.js';
import { ACTIVE_AGENT_STATUSES, fmtCost, fmtTokens, plural, sortAgents } from '../lib/format.js';
import { elapsed } from '../lib/time.js';
import { actions, useStore } from '../store.js';
import { links } from '../router.js';
import { AgentAvatar, AgentLink, ErrorBox, Loading, cx } from '../components/ui.js';
import { RaiseBudget, holdText, holdTone } from '../components/mission-hold.js';
import { acceptanceWords, isSolo } from '../lib/missions.js';

function ThreadLink({ id, titles }) {
  return html`<a class="ga-thread truncate" href=${links.threadActivity(id)} title="Open this thread's mission control">${titles[id] || 'a thread'}</a>`;
}

function AgentRow({ agent: a, titles, now }) {
  const task = useStore((s) => (a.task_id ? s.tasks[a.task_id] : null));
  const started = useStore((s) => s.turnStart[a.id]);
  const running = a.status === 'running';
  const doing = running ? (a.activity || (task ? task.title : 'working'))
    : a.status === 'queued' ? (a.pending_inbox > 0 ? `queued with ${plural(a.pending_inbox, 'item')} to read` : 'queued to run')
    : a.activity || (task ? `waiting, with “${task.title}” still open` : 'waiting on others');
  const since = running ? (started || a.last_active_at) : a.last_active_at;
  return html`<li class=${cx('ga-row', `is-${a.status}`)}>
    <span class="ga-who"><${AgentAvatar} agent=${a} size=${24} /><${AgentLink} agent=${a} class="role-text" /></span>
    <${ThreadLink} id=${a.thread_id} titles=${titles} />
    <span class="ga-doing">${doing}</span>
    <span class="ga-for" title=${running ? 'How long the turn it is in has run' : 'How long it has been like this'}>${since ? `for ${elapsed(since, null, now)}` : ''}</span>
  </li>`;
}

function missionLine(m, now) {
  const c = m.counts || {};
  if (m.status === 'queued') return isSolo(m) ? 'solo order, queued' : 'queued, not started yet';
  // the server's counts include reviews, and other threads' task lists are not loaded here: say so
  const parts = [isSolo(m) ? 'one specialist working alone' : c.tasks ? `${c.done || 0} of ${c.tasks} tasks and reviews done` : 'planning'];
  if (c.failed) parts.push(`${c.failed} failed`);
  const acceptance = acceptanceWords(m);
  if (acceptance) parts.push(acceptance);
  if (m.spent_usd) parts.push(m.budget_usd ? `${fmtCost(m.spent_usd)} of a ${fmtCost(m.budget_usd)} budget` : `${fmtCost(m.spent_usd)} spent`);
  return parts.join(' · ');
}

export function ActivityGlobalPage() {
  const epoch = useStore((s) => s.epoch);
  const agentsMap = useStore((s) => s.agents);
  const missionsMap = useStore((s) => s.missions);
  const threads = useStore((s) => s.threads);
  const global = useStore((s) => s.global);
  const settings = useStore((s) => s.settings);
  const [error, setError] = useState(null);

  // One thread's agents stay together; within a thread, the usual role order.
  const active = useMemo(() => sortAgents(Object.values(agentsMap).filter((a) => ACTIVE_AGENT_STATUSES.includes(a.status)))
    .sort((a, b) => String(a.thread_id).localeCompare(String(b.thread_id))), [agentsMap]);
  const running = active.filter((a) => a.status === 'running');
  const others = active.filter((a) => a.status !== 'running');
  const now = useNow(running.length ? 1000 : 15000);

  const load = () => {
    actions.loadGlobalActivity().then(() => setError(null), (e) => setError(e));
    actions.loadTurnStarts().catch(() => {});
  };
  useEffect(load, [epoch]);
  // Today's usage has no live event, so it is refreshed quietly; everything else arrives over the stream.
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

  const missions = useMemo(() => Object.values(missionsMap).filter((m) => m.status === 'queued' || m.status === 'running')
    .sort((a, b) => String(a.created_at || '').localeCompare(String(b.created_at || ''))), [missionsMap]);
  const held = missions.filter((m) => m.hold);
  const inThreads = new Set(running.map((a) => a.thread_id)).size;

  const lead = running.length
    ? `${plural(running.length, 'agent')} ${running.length === 1 ? 'is' : 'are'} working${inThreads > 1 ? ` across ${inThreads} threads` : ''}${held.length ? `, and ${plural(held.length, 'mission')} ${held.length === 1 ? 'is' : 'are'} on hold` : ''}.`
    : held.length ? `Nothing is running, and ${plural(held.length, 'mission')} ${held.length === 1 ? 'is' : 'are'} on hold.`
    : missions.length || others.length ? `Nothing is running right now; ${missions.length ? `${plural(missions.length, 'mission')} ${missions.length === 1 ? 'is' : 'are'} open` : `${plural(others.length, 'agent')} ${others.length === 1 ? 'is' : 'are'} waiting`}.`
    : 'Nothing is running.';

  const usage = (global && global.usage_today) || {};
  const limit = settings && settings.limits ? Number(settings.limits.daily_budget_usd) || 0 : 0;
  const prompt = (usage.input_tokens || 0) + (usage.cache_read_tokens || 0) + (usage.cache_write_tokens || 0);
  const cached = prompt ? Math.round((100 * (usage.cache_read_tokens || 0)) / prompt) : 0;
  const over = limit > 0 && (usage.cost_usd || 0) >= limit;
  const quiet = !active.length && !missions.length;

  return html`<div class="page">
    <header class="page-head">
      <h1 class="page-title">Activity</h1>
      ${global ? html`<span class="page-sub" role="status">${lead}</span>` : null}
    </header>
    <div class="page-body">
      ${error && !global ? html`<${ErrorBox} error=${error} onRetry=${load} />` : null}
      ${!global && !error ? html`<${Loading} label="Loading…" />` : null}
      ${global ? html`<div class="ga">
        <p class=${cx('ga-today', over && 'is-over')}>
          ${usage.requests ? html`Today: <strong>${fmtCost(usage.cost_usd)}</strong>${limit ? ` of a ${fmtCost(limit)} daily limit` : ' spent, with no daily limit set'},
            across ${plural(usage.requests, 'model call')}.${over ? ' The limit is reached: agents wait until tomorrow or until you raise it in Settings.' : ''}
            ${' '}${fmtTokens(prompt)} tokens read, ${cached}% of them from cache; ${fmtTokens(usage.output_tokens)} written.`
            : `No model calls yet today${limit ? `; the daily limit is ${fmtCost(limit)}` : ''}.`}
          ${global.queue_depth ? ` ${plural(global.queue_depth, 'item')} ${global.queue_depth === 1 ? 'is' : 'are'} waiting in work queues.` : null}
        </p>
        ${quiet ? html`<p class="ga-quiet">Agents wake when you write in a thread, when a mission reports back, or when a follow-up they scheduled
          comes due. Whoever is working will be listed here, with what they are doing and for how long.</p>` : null}

        ${held.length ? html`<section class="ga-sec" aria-label="Missions on hold">
          <h2 class="part-label">On hold</h2>
          <ul class="ga-rows">
            ${held.map((m) => html`<li key=${m.id} class="ga-hold">
              <div class="ga-hold-top">
                <a class="ga-mission" href=${links.threadActivity(m.thread_id, { mission: m.id })}>${m.title || 'Untitled mission'}</a>
                <${ThreadLink} id=${m.thread_id} titles=${titles} />
                <span class="ga-for">${m.hold.since ? `for ${elapsed(m.hold.since, null, now)}` : ''}</span>
              </div>
              <p class=${cx('ga-why', holdTone(m) && `is-${holdTone(m)}`)}>${holdText(m)}</p>
              <${RaiseBudget} mission=${m} />
            </li>`)}
          </ul>
        </section>` : null}

        ${running.length ? html`<section class="ga-sec" aria-label="Working now">
          <h2 class="part-label">Working now</h2>
          <ul class="ga-rows">${running.map((a) => html`<${AgentRow} key=${a.id} agent=${a} titles=${titles} now=${now} />`)}</ul>
        </section>` : null}

        ${others.length ? html`<section class="ga-sec" aria-label="Queued and waiting">
          <h2 class="part-label">Queued and waiting</h2>
          <ul class="ga-rows">${others.map((a) => html`<${AgentRow} key=${a.id} agent=${a} titles=${titles} now=${now} />`)}</ul>
        </section>` : null}

        ${missions.length ? html`<section class="ga-sec" aria-label="Missions in progress">
          <h2 class="part-label">Missions in progress</h2>
          <ul class="ga-rows">
            ${missions.map((m) => html`<li key=${m.id} class="ga-row is-mission">
              <a class="ga-mission truncate" href=${links.threadActivity(m.thread_id, { mission: m.id })}>${m.title || 'Untitled mission'}</a>
              <${ThreadLink} id=${m.thread_id} titles=${titles} />
              <span class="ga-doing">${missionLine(m, now)}${m.hold ? ' · on hold' : ''}</span>
              <span class="ga-for">${m.started_at ? `for ${elapsed(m.started_at, null, now)}` : ''}</span>
            </li>`)}
          </ul>
        </section>` : null}
      </div>` : null}
    </div>
  </div>`;
}
