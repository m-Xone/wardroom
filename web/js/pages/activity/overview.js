// Mission control overview. Organised around the work, not the roster:
//   left  - each mission: where it stands, what came out (the report), and the plan as an ordered outline
//           with reviews folded into the task they gate; a task opens in place to show its result.
//   right - the crew: who is working right now and what they are producing, then everyone else as plain rows.
// Nothing here needs a click to answer "what is happening, what is done, what did it produce, what did it cost".
// Every agent's name is a link to its page; the quick look (the drawer) is one click beside it.
import { html, useMemo, useState } from '../../lib/preact.js';
import { fmtCost, fmtTokens, plural, roleHue, roleLabel, sortAgents, statusLabel } from '../../lib/format.js';
import { elapsed } from '../../lib/time.js';
import { plainSnippet } from '../../lib/markdown.js';
import { useStore } from '../../store.js';
import { AgentLink, IconButton, Markdown, Progress, cx } from '../../components/ui.js';
import { RaiseBudget, holdText, holdTone } from '../../components/mission-hold.js';
import { acceptanceOf, acceptanceWarning, checkVerdictWords, isSolo, rejectedInReview, workersWords } from '../../lib/missions.js';
import { Clamp } from '../agent/data.js';
import { verdictOf } from '../agent/words.js';
import { Timeline } from './timeline.js';

const TERMINAL = ['done', 'failed', 'cancelled'];
const MARKS = { done: '✓', failed: '×', cancelled: '–' };

/** A quiet status glyph: a tick, a cross, a filled dot while something is happening, a ring while it waits. */
function Mark({ status }) {
  return html`<span class=${cx('mark', `mark-${status}`)} role="img" aria-label=${statusLabel(status)}>${MARKS[status] || ''}</span>`;
}

/** The one-line account of a task that you would otherwise have to open it to learn. */
/** The reviewers of some review tasks, each once, as links; a role's label where nobody holds the review yet. */
function people(reviews, agents) {
  const seen = new Set();
  const out = [];
  for (const r of reviews) {
    const a = agents[r.assignee_agent_id];
    const key = a ? a.id : `role:${r.role}`;
    if (seen.has(key)) continue;
    seen.add(key);
    if (out.length) out.push(', ');
    out.push(a ? html`<${AgentLink} agent=${a} />` : roleLabel(r.role));
  }
  return out;
}

/** Returns the parts of the line (text and links), already separated; empty when there is nothing to say. */
function taskLine(t, { agents, byId, reviews }) {
  const assignee = t.assignee_agent_id ? agents[t.assignee_agent_id] : null;
  const again = t.attempt > 1 ? `attempt ${t.attempt}` : '';
  const join = (...parts) => {
    const out = [];
    for (const p of parts) {
      if (!p || (Array.isArray(p) && !p.length)) continue;
      if (out.length) out.push(' · ');
      out.push(p);
    }
    return out;
  };
  if (t.status === 'running') {
    const doing = assignee && assignee.status === 'running' ? (assignee.activity || 'working')
      : assignee && assignee.status === 'error' ? 'stopped on an error'
      : assignee && assignee.status === 'queued' ? 'queued to run'
      : assignee && assignee.status === 'waiting' && assignee.activity ? assignee.activity : 'waiting on someone';
    return join(doing, again);
  }
  if (t.status === 'review') {
    const open = reviews.filter((r) => !TERMINAL.includes(r.status));
    return join(open.length ? ['being reviewed by ', ...people(open, agents)] : 'in review', again);
  }
  if (t.status === 'blocked') {
    const deps = (t.depends_on || []).map((id) => byId[id]).filter((d) => d && d.status !== 'done');
    return join(deps.length ? `waits for: ${deps.map((d) => d.title).join('; ')}` : 'waiting');
  }
  if (t.status === 'ready') {
    // Follow-up work goes to the agent that did the original: it waits until that agent has settled what it is on.
    const meant = t.assign_to && !t.assignee_agent_id ? agents[t.assign_to] : null;
    return join(meant ? ['waiting for ', html`<${AgentLink} agent=${meant} />`, ' to be free'] : 'next up');
  }
  if (t.status === 'failed') {
    if (rejectedInReview(t)) {
      const by = reviews.filter((r) => verdictOf(r) === 'reject');
      return join(by.length ? ['rejected in review by ', ...people(by, agents)] : 'rejected in review', again);
    }
    return join(gist(t.result) || 'failed', again);
  }
  if (t.status === 'cancelled') return join('cancelled');
  if (t.status === 'done') {
    const current = reviews.filter((r) => r.status === 'done');
    const approved = current.filter((r) => verdictOf(r) === 'approve');
    const tries = t.attempt > 1 ? `${t.attempt} attempts` : '';
    return join(gist(t.result), approved.length ? ['approved by ', ...people(approved, agents)] : '', tries);
  }
  return [];
}

/** The first real sentence of a hand-off, so a finished task says what it produced without being opened. */
function gist(result) {
  const line = String(result || '').split('\n').map((l) => l.trim())
    .find((l) => l && !/^(#{1,6}\s|[-*_]{3,}$|```|\|)/.test(l) && l.replace(/[*_`#>\-\s]/g, '').length > 12);
  if (!line) return '';
  // drop emphasis marks, but keep underscores that are part of a path or identifier
  const text = line.replace(/^[-*>\d.\s]+/, '').replace(/\[([^\]]+)\]\([^)]*\)/g, '$1').replace(/[*`]/g, '')
    .replace(/(^|\s)_+(?=\S)|(?<=\S)_+(?=\s|$)/g, '$1');
  return text.length > 150 ? text.slice(0, 149).replace(/\s+\S*$/, '') + '…' : text;
}

/** Whether somebody can make something of this. What tools say to agents ({"note": …}) and the word for having nothing to say are not for people. */
const telling = (src) => {
  const text = String((src && src.text) || '').trim();
  if (!text || '[[silent]]'.startsWith(text)) return false;
  return !(src.kind.startsWith('tool') && (/^[[{]/.test(text) || /^wrote \d/i.test(text)));
};

function LiveLines({ agentId, lines = 3 }) {
  const live = useStore((s) => s.live[agentId]);
  const last = useStore((s) => s.tail[agentId]);
  const blocks = (live && live.blocks) || [];
  const src = [...blocks].reverse().find(telling) || (telling(last) ? last : null);
  if (!src) return null;
  const label = src.kind === 'thinking' ? 'thinking' : src.kind === 'tool_input' ? (src.name || 'tool')
    : src.kind === 'tool_result' ? 'result' : src.kind === 'tool_error' ? 'tool error' : '';
  const text = src.text.length > 360 ? '…' + src.text.slice(-360) : src.text;
  return html`<div class=${cx('live-lines', `is-${src.kind}`, blocks.length && 'is-streaming')} style=${`--lines:${lines}`}>
    <span class="live-lines-inner">${label ? html`<span class="live-lines-label">${label}</span> ` : null}${text}</span>
  </div>`;
}

function PlanRow({ task: t, ctx, open, onToggle, onOpenAgent }) {
  const { agents, reviewsOf } = ctx;
  const assignee = t.assignee_agent_id ? agents[t.assignee_agent_id] : null;
  const meant = !assignee && t.assign_to ? agents[t.assign_to] : null;
  const all = reviewsOf[t.id] || [];
  const rounds = new Set(all.map((r) => (/\.r(\d+)\./.exec(r.key || '') || [])[1])).size;
  // Review tasks are keyed "<task>.r<attempt>.<role>"; the one-line summary only counts the current attempt's.
  const attemptOf = (r) => { const m = /\.r(\d+)\./.exec(r.key || ''); return m ? Number(m[1]) : null; };
  const reviews = all.filter((r) => attemptOf(r) == null || attemptOf(r) === t.attempt);
  const line = taskLine(t, { agents, byId: ctx.byId, reviews });
  return html`<li class=${cx('plan-row', `is-${t.status}`, open && 'is-open')}>
    <div class="plan-head">
      <div class="plan-what">
        <button type="button" class="plan-main" aria-expanded=${String(open)} onClick=${onToggle}>
          <${Mark} status=${t.status} />
          <span class="plan-title">${t.title}</span>
        </button>
        ${line.length ? html`<p class="plan-line">${line}</p>` : null}
      </div>
      ${assignee || meant ? html`<${AgentLink} agent=${assignee || meant} class="plan-who" />`
        : html`<span class="plan-who" style=${`--rh:${roleHue(t.role)}`}>${roleLabel(t.role)}</span>`}
    </div>
    ${open ? html`<div class="plan-detail">
      ${t.result ? html`<${Clamp} height=${300}><${Markdown} text=${t.result} class="md-compact" /><//>`
        : assignee && !TERMINAL.includes(t.status) ? html`<${LiveLines} agentId=${assignee.id} lines=${6} />`
        : html`<p class="muted">No result yet.</p>`}
      ${all.map((r) => {
        const reviewer = agents[r.assignee_agent_id];
        const verdict = verdictOf(r);
        // One reviewer may review several rounds: say which round each verdict belongs to when there is more than one.
        const round = rounds > 1 ? (/\.r(\d+)\./.exec(r.key || '') || [])[1] : null;
        return html`<details class="plan-review" key=${r.id}>
          <summary>${reviewer ? html`<${AgentLink} agent=${reviewer} class="role-text" />`
            : html`<span class="role-text" style=${`--rh:${roleHue(r.role)}`}>${roleLabel(r.role)}</span>`}
            ${round ? html` <span class="muted">round ${round}</span>` : null}
            ${verdict ? html` <span class=${cx('verdict', `is-${verdict}`)}>${verdict === 'approve' ? 'approved' : verdict === 'revise' ? 'asked for changes' : 'rejected'}</span>`
              : html` <span class="muted">${r.status === 'failed' ? 'could not review' : 'reviewing'}</span>`}</summary>
          ${r.result ? html`<${Markdown} text=${r.result} class="md-compact" />` : html`<${LiveLines} agentId=${r.assignee_agent_id} lines=${4} />`}
        </details>`;
      })}
      ${t.description ? html`<details class="plan-review"><summary>The task as it was assigned</summary>
        <${Markdown} text=${t.description} class="md-compact" /></details>` : null}
      ${assignee ? html`<button type="button" class="link-btn" onClick=${() => onOpenAgent(assignee.id)}>Quick look at what ${assignee.name} did</button>` : null}
    </div>` : null}
  </li>`;
}

/** Where a mission stands, as the parts of one line. `who` is the specialist of a solo order, when known. */
function missionSummary(m, work, now, who) {
  const done = work.filter((t) => t.status === 'done').length;
  const review = work.filter((t) => t.status === 'review').length;
  const failed = work.filter((t) => t.status === 'failed').length;
  const took = m.started_at ? elapsed(m.started_at, m.finished_at, now) : '';
  const solo = isSolo(m);
  const cost = m.spent_usd ? fmtCost(m.spent_usd) : '';
  const spend = cost && m.budget_usd ? `${cost} of a ${fmtCost(m.budget_usd)} budget` : cost ? `${cost} spent` : '';
  const check = acceptanceOf(m);
  const alone = solo ? [' by ', who ? html`<${AgentLink} agent=${who} />` : workersWords(m), ', working alone'] : [];
  const tail = (...parts) => parts.filter(Boolean).map((p) => ` · ${p}`);
  if (m.status === 'queued') return [solo ? 'Solo order, queued: its specialist has not started yet' : 'Queued: waiting for a director to pick it up'];
  if (m.status === 'running') {
    if (solo) return [`${m.hold ? 'Open' : 'Running'} for ${took}`, ...(who ? [': ', html`<${AgentLink} agent=${who} />`, ' is doing it alone'] : [': one specialist is doing it alone']), ...tail(spend)];
    const of = work.length ? `${done} of ${plural(work.length, 'task')} done` : 'planning';
    return [`${m.hold ? 'Open' : 'Running'} for ${took}`, ...tail(of, review ? `${review} in review` : '', failed ? `${failed} failed` : '', check ? check.words : '', spend)];
  }
  if (m.status === 'done') {
    if (solo) return [`Done in ${took}`, ...alone, ...tail(cost)];
    return [`Done in ${took}`, ...tail(work.length ? plural(work.length, 'task') : 'no tasks delegated', failed ? `${failed} failed` : '',
      check && !check.attention ? check.words : '', cost)];
  }
  return [`${m.status === 'failed' ? 'Failed' : 'Cancelled'} after ${took}`, ...alone, ...tail(cost)];
}

/**
 * The independent check of a crew mission's report: each check an inspector ran, oldest first, with what it
 * found. Shown apart from the plan because it is not work the director planned; it is what was done to the result.
 */
function Checks({ mission: m, checks, agents }) {
  const state = acceptanceOf(m);
  if (!checks.length && !state) return null;
  const warning = state && state.attention;       // said in full under the mission's title; not repeated here
  return html`<div class="mission-part">
    <h3 class="part-label">Independent check</h3>
    ${checks.length ? html`<ol class="checks">
      ${checks.map((c, i) => {
        const inspector = agents[c.assignee_agent_id];
        const verdict = verdictOf(c);
        const words = checkVerdictWords(verdict, c.status);
        const findings = String(c.result || '').replace(/^\s*\**verdict:?\**:?\s*\**\w+\**\s*/i, '').trim();
        return html`<li key=${c.id} class="check-row">
          <p class="check-line">
            <${Mark} status=${verdict === 'approve' ? 'done' : verdict ? 'failed' : TERMINAL.includes(c.status) ? c.status : 'running'} />
            <span>${checks.length > 1 ? `${i === 0 ? 'First' : i === 1 ? 'Second' : `Check ${i + 1}`}: ` : ''}${inspector ? html`<${AgentLink} agent=${inspector} />` : 'an inspector'}
              ${' '}<span class=${cx('verdict', verdict && `is-${verdict}`)}>${words}</span></span>
          </p>
          ${findings ? html`<${Clamp} height=${120}><${Markdown} text=${findings} class="md-compact check-findings" /><//>` : null}
        </li>`;
      })}
    </ol>` : state && !warning ? html`<p class="muted">The report is ${state.words}.</p>` : null}
    ${!checks.length && state && state.findings ? html`<${Clamp} height=${120}><${Markdown} text=${state.findings} class="md-compact check-findings" /><//>` : null}
  </div>`;
}

export function MissionSection({ mission: m, tasks, agents, now, onOpenAgent, onCancel, startCollapsed }) {
  const [openId, setOpenId] = useState(null);
  const [collapsed, setCollapsed] = useState(!!startCollapsed);
  const ctx = useMemo(() => {
    const byId = {};
    const reviewsOf = {};
    for (const t of tasks) byId[t.id] = t;
    for (const t of tasks) if (t.review_of) (reviewsOf[t.review_of] = reviewsOf[t.review_of] || []).push(t);
    return { byId, reviewsOf, agents };
  }, [tasks, agents]);
  // Plan order is the order the director filed the tasks in; reviews are folded into the task they gate, and the
  // independent check of the finished report is not part of the plan at all: it has its own section.
  const byCreated = (a, b) => String(a.created_at || '').localeCompare(String(b.created_at || ''));
  const work = useMemo(() => tasks.filter((t) => t.kind !== 'review' && t.kind !== 'acceptance' && !t.review_of).sort(byCreated), [tasks]);
  const checks = useMemo(() => tasks.filter((t) => t.kind === 'acceptance').sort(byCreated), [tasks]);
  const done = work.filter((t) => t.status === 'done').length;
  const open = m.status === 'queued' || m.status === 'running';
  const solo = isSolo(m);
  const crew = Object.values(agents).filter((a) => a.mission_id === m.id);
  const specialist = solo ? (crew.find((a) => a.status !== 'retired') || crew[0] || null) : null;
  const check = acceptanceOf(m);
  const head = html`<header class="mission-head">
    <div class="mission-head-row">
      <h2 class="mission-title">${startCollapsed
        ? html`<button type="button" class="mission-toggle" aria-expanded=${String(!collapsed)} onClick=${() => setCollapsed(!collapsed)}>${m.title}</button>`
        : m.title}</h2>
      ${open && onCancel ? html`<button type="button" class="link-btn text-err" onClick=${() => onCancel(m)}>${solo ? 'Cancel order' : 'Cancel mission'}</button>` : null}
    </div>
    <p class="mission-state"><${Mark} status=${m.status === 'queued' || (open && m.hold) ? 'ready' : m.status} /> <span>${missionSummary(m, work, now, specialist)}</span></p>
    ${!open && check && check.attention ? html`<p class="mission-hold is-warn" role="status">${acceptanceWarning(m)}</p>` : null}
    ${open && m.hold ? html`<p class=${cx('mission-hold', holdTone(m) && `is-${holdTone(m)}`)} role="status">${holdText(m)}</p>
      <${RaiseBudget} mission=${m} />` : null}
    ${open && work.length && !solo ? html`<${Progress} value=${done} max=${work.length} label="Tasks done" />` : null}
  </header>`;
  if (collapsed) return html`<section class=${cx('mission is-collapsed', `is-${m.status}`)} aria-label=${m.title}>${head}</section>`;
  // Changes whenever anyone on the crew starts or ends a turn, so the timeline refetches at once.
  const liveKey = crew.map((a) => `${a.id}:${a.status}:${a.turns}`).join('|');
  // A finished solo order is one task whose result IS the report: listing it again under the report adds nothing.
  const showWork = !(solo && !open && m.report && work.length <= 1);
  // The report of a mission that passed its first check already ends with what the inspector found (the server
  // writes that section). The checks get a section of their own when there is more to say than that: a check
  // still running, one that sent the mission back, or a report that was delivered without passing.
  const showChecks = open || checks.length > 1 || (check && check.state !== 'accepted') || (!m.report && checks.length > 0);
  return html`<section class=${cx('mission', `is-${m.status}`)} aria-label=${m.title}>
    ${head}
    ${m.status !== 'queued' ? html`<${Timeline} mission=${m} liveKey=${liveKey} onOpenAgent=${onOpenAgent} />` : null}
    ${m.report ? html`<div class="mission-part">
      <h3 class="part-label">${m.status === 'done' ? 'Outcome' : 'Report'}</h3>
      <${Clamp} height=${260}><${Markdown} text=${m.report} /><//>
    </div>` : null}
    ${solo || !showChecks ? null : html`<${Checks} mission=${m} checks=${checks} agents=${agents} />`}
    ${showWork ? html`<div class="mission-part">
      <h3 class="part-label">${solo ? 'The work' : 'Plan'}</h3>
      ${work.length ? html`<ol class="plan">
        ${work.map((t) => html`<${PlanRow} key=${t.id} task=${t} ctx=${ctx} open=${openId === t.id}
          onToggle=${() => setOpenId(openId === t.id ? null : t.id)} onOpenAgent=${onOpenAgent} />`)}
      </ol>` : html`<p class="muted">${open ? (solo ? 'Its one task appears here when the specialist starts.'
          : m.director_agent_id ? 'The director is still planning; tasks appear here as they are created.' : 'Tasks appear here as they are created.')
        : 'This was handled without delegating any tasks.'}</p>`}
    </div>` : null}
    ${m.done_when && !solo ? html`<div class="mission-part mission-donewhen">
      <h3 class="part-label">Done when</h3>
      <${Clamp} height=${96}><${Markdown} text=${m.done_when} class="md-compact" /><//>
    </div>` : null}
    ${m.brief || (m.done_when && solo) ? html`<details class="mission-brief">
      <summary>${solo ? `The order ${workersWords(m)} was given` : 'The brief the director was given'}</summary>
      ${m.brief ? html`<${Markdown} text=${m.brief} class="md-compact" />` : null}
      ${m.done_when && solo ? html`<p class="part-label">Done when</p><${Markdown} text=${m.done_when} class="md-compact" />` : null}
    </details>` : null}
  </section>`;
}

function CrewRow({ agent: a, task, onOpen, selected }) {
  const active = a.status === 'running' || a.status === 'queued';
  const state = a.status === 'error' ? 'stopped: needs attention' : a.status === 'queued' ? 'queued'
    : a.status === 'waiting' ? 'waiting' : a.status === 'retired' ? 'retired' : '';
  const busy = a.activity && a.activity !== 'thinking' ? a.activity : (task && !TERMINAL.includes(task.status) ? task.title : a.activity) || 'working';
  const what = a.status === 'running' ? busy
    : (task && !TERMINAL.includes(task.status) && a.status !== 'retired' ? task.title : '');
  const more = what || (a.status === 'error' && a.error) || a.status === 'running';
  return html`<li class=${cx('crew-row', `is-${a.status}`, selected && 'is-selected')}>
    <div class="crew-top">
      <span class=${cx('crew-dot', active && 'is-pulsing')} aria-hidden="true"></span>
      <${AgentLink} agent=${a} class="crew-name" />
      ${state ? html`<span class=${cx('crew-state', a.status === 'error' && 'text-err')}>${state}</span>` : null}
      <span class="crew-cost">${fmtCost((a.usage || {}).cost_usd)}</span>
      <${IconButton} icon="panel" size=${15} label=${`Quick look at ${a.name}`} class="crew-peek" onClick=${() => onOpen(a.id)} />
    </div>
    ${more ? html`<button type="button" class="crew-doing" onClick=${() => onOpen(a.id)} aria-label=${`Quick look at what ${a.name} is doing`}>
      ${what ? html`<span class="crew-what truncate">${what}</span>` : null}
      ${a.status === 'error' && a.error ? html`<span class="crew-what text-err">${a.error}</span>` : null}
      ${a.status === 'running' ? html`<${LiveLines} agentId=${a.id} />` : null}
    </button>` : null}
  </li>`;
}

export function CrewPanel({ agents, tasks, usage, bus, onOpenAgent, onOpenMessages, selectedId }) {
  const threads = useStore((x) => x.threads);
  const byTask = useMemo(() => Object.fromEntries(tasks.map((t) => [t.id, t])), [tasks]);
  // Whoever is working floats to the top; within that, a stable role order so rows do not shuffle.
  const sorted = useMemo(() => {
    const rank = (a) => (a.status === 'running' ? 0 : a.status === 'error' ? 1 : a.status === 'queued' ? 2 : a.status === 'waiting' ? 3 : 4);
    return sortAgents(agents).sort((a, b) => rank(a) - rank(b));
  }, [agents]);
  const running = agents.filter((a) => a.status === 'running').length;
  const u = usage || {};
  const prompt = (u.input_tokens || 0) + (u.cache_read_tokens || 0) + (u.cache_write_tokens || 0);
  const cached = prompt ? Math.round((100 * (u.cache_read_tokens || 0)) / prompt) : 0;
  const recent = bus.slice(-3);
  const byAgent = useMemo(() => Object.fromEntries(agents.map((a) => [a.id, a])), [agents]);
  return html`<aside class="crew" aria-label="Crew">
    <h3 class="part-label">${running ? `${running} of ${plural(agents.length, 'agent')} working` : plural(agents.length, 'agent')}</h3>
    <ul class="crew-list">
      ${sorted.map((a) => html`<${CrewRow} key=${a.id} agent=${a} task=${a.task_id ? byTask[a.task_id] : null}
        onOpen=${onOpenAgent} selected=${a.id === selectedId} />`)}
    </ul>
    ${prompt ? html`<p class="crew-totals">
      <strong>${fmtCost(u.cost_usd)}</strong> so far${u.requests ? html` across ${plural(u.requests, 'model call')}` : null}.
      ${' '}${fmtTokens(prompt)} tokens read, ${cached}% of them from cache; ${fmtTokens(u.output_tokens)} written.
    </p>` : null}
    ${recent.length ? html`<div class="crew-msgs">
      <h3 class="part-label">Latest between agents</h3>
      ${recent.map((b) => html`<p class="crew-msg" key=${b.id}><${AgentLink} id=${b.from_agent_id} name=${b.from_name} agent=${byAgent[b.from_agent_id]} />${' '}to ${
        byAgent[b.to] ? html`<${AgentLink} agent=${byAgent[b.to]} />` : b.to_name}${b.other_thread_id
          ? html` <span class="muted">in ${(threads[b.other_thread_id] || {}).title || 'another thread'}</span>` : null}: ${plainSnippet(b.body, 180)}</p>`)}
      ${bus.length > recent.length ? html`<button type="button" class="link-btn" onClick=${onOpenMessages}>All ${bus.length} messages</button>` : null}
    </div>` : null}
  </aside>`;
}
