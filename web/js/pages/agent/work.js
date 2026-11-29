// "Work": what this agent is on, in the shape its role gives it. A specialist's task (and its reviews), a
// director's mission, a lead's open missions and open question. Short rows with hairlines, every name a link.
import { html, useEffect } from '../../lib/preact.js';
import { fmtCost, plural, roleLabel, statusLabel, statusTone } from '../../lib/format.js';
import { elapsed } from '../../lib/time.js';
import { actions, useStore } from '../../store.js';
import { links } from '../../router.js';
import { AgentLink, Markdown, cx } from '../../components/ui.js';
import { holdText } from '../../components/mission-hold.js';
import { Clamp } from './data.js';
import { acceptanceWarning, acceptanceWords, checkVerdictWords, isSolo, rejectedInReview } from '../../lib/missions.js';
import { TERMINAL, gist, missionProgress, tasksOf, taskRef, verdictOf, verdictWords } from './words.js';

const NONE = [];
const TASK_WORDS = { blocked: 'waiting for other tasks', ready: 'next up', running: 'in progress', review: 'in review', done: 'done',
  failed: 'failed', cancelled: 'cancelled' };

function State({ status, words }) {
  const tone = statusTone(status);
  return html`<span class=${cx('pill', `tone-${tone}`)}><span class=${cx('pill-dot', tone === 'live' && 'is-pulsing')} aria-hidden="true"></span>${words || statusLabel(status)}</span>`;
}

function Who({ id, role, agentsById }) {
  const a = id ? agentsById[id] : null;
  return a ? html`<${AgentLink} agent=${a} class="role-text" />` : html`<span>${id ? 'an agent that is gone' : `a ${roleLabel(role).toLowerCase()} not yet assigned`}</span>`;
}

/** One task this agent holds or held: what it is, where it stands, what it waits on, who reviews it and what they said. */
function TaskRows({ task: t, agent, tasks, agentsById, threadId, current, mission }) {
  const byId = (id) => tasks.find((x) => x.id === id);
  const target = t.review_of ? byId(t.review_of) : null;
  const deps = (t.depends_on || []).map(byId).filter(Boolean);
  const reviews = tasks.filter((x) => x.review_of === t.id).sort((a, b) => String(a.created_at || '').localeCompare(String(b.created_at || '')));
  const check = t.kind === 'acceptance';
  const verdict = t.review_of || check ? verdictOf(t) : null;
  const review = !!(t.review_of || t.kind === 'review');
  const kind = review ? 'Review' : check ? 'Independent check' : 'Task';
  const mine = t.assignee_agent_id === agent.id;
  // A follow-up meant for this agent that it has not been given yet: it waits until its current task is settled.
  const waiting = !t.assignee_agent_id && t.assign_to === agent.id;
  const checked = check ? mission : null;
  return html`<div class=${cx('wk-task', !current && 'is-past')}>
    <p class="wk-title">
      <a href=${links.threadActivity(threadId, { mission: t.mission_id })} title="Open its mission in mission control">${kind}${review || check ? '' : ` ${t.key || ''}`}</a>
      <span class="wk-name">${review && target ? `of ${taskRef(target)}` : check ? `of ${checked ? `“${checked.title}”` : 'the mission’s report'}` : t.title}</span>
    </p>
    <p class="wk-line wk-facts">
      <${State} status=${t.status} words=${waiting ? 'waiting for this agent to be free' : check && t.status === 'done' ? 'checked' : rejectedInReview(t) ? 'rejected in review' : TASK_WORDS[t.status]} />
      ${t.attempt > 1 ? html`<span>attempt ${t.attempt}</span>` : null}
      ${verdict ? html`<span class=${cx('verdict', `is-${verdict}`)}>${check ? checkVerdictWords(verdict, t.status) : verdictWords(verdict)}</span>` : null}
      ${!mine && t.assignee_agent_id ? html`<span>now held by <${Who} id=${t.assignee_agent_id} agentsById=${agentsById} /></span>` : null}
    </p>
    ${waiting ? html`<p class="wk-line muted">A follow-up to work it did earlier. It starts once what it is on now is settled.</p>` : null}
    ${target ? html`<p class="wk-line">The work is by <${Who} id=${target.assignee_agent_id} role=${target.role} agentsById=${agentsById} />${
      target.attempt > 1 ? `, on attempt ${target.attempt}` : ''}.</p>` : null}
    ${deps.length ? html`<p class="wk-line">Depends on ${deps.map((d, i) => html`${i ? ', ' : ''}<span key=${d.id}>${taskRef(d)} (${TASK_WORDS[d.status] || statusLabel(d.status)})</span>`)}</p>` : null}
    ${reviews.length ? html`<ul class="wk-reviews">
      ${reviews.map((r) => {
        const v = verdictOf(r);
        return html`<li key=${r.id}>
          <${Who} id=${r.assignee_agent_id} role=${r.role} agentsById=${agentsById} />
          ${v ? html`<span class=${cx('verdict', `is-${v}`)}>${verdictWords(v)}</span>`
            : html`<span class="muted">${r.status === 'failed' ? 'could not review' : r.status === 'cancelled' ? 'review cancelled' : TERMINAL.includes(r.status) ? 'reviewed' : 'reviewing'}</span>`}
          ${r.result ? html`<span class="wk-gist truncate">${gist(String(r.result).replace(/verdict:\s*\**\s*\w+\**\s*/i, ''), 90)}</span>` : null}
        </li>`;
      })}
    </ul>` : !t.review_of && (t.reviewers || []).length && !TERMINAL.includes(t.status) ? html`<p class="wk-line muted">
      To be reviewed by ${t.reviewers.map((r) => `a ${roleLabel(r).toLowerCase()}`).join(' and ')}.</p>` : null}
    ${t.result && current ? html`<details class="wk-more"><summary>${review ? 'What it found' : 'What it handed in'}</summary>
      <${Clamp} height=${260}><${Markdown} text=${t.result} class="md-compact" /><//></details>` : null}
  </div>`;
}

function missionLine(m, now, all) {
  const c = missionProgress(m, all);
  const took = m.started_at ? elapsed(m.started_at, m.finished_at, now) : '';
  const tasks = c.total ? `${c.done} of ${plural(c.total, 'task')} done${c.running ? `, ${c.running} under way` : ''}${c.failed ? `, ${c.failed} failed` : ''}` : 'no tasks filed yet';
  if (m.status === 'queued') return isSolo(m) ? 'Queued: its specialist has not started yet.' : 'Queued: waiting for a director to pick it up.';
  if (m.status === 'running') return `${m.hold ? 'Open' : 'Running'}${took ? ` for ${took}` : ''}; ${tasks}.`;
  if (m.status === 'done') return `Done${took ? ` in ${took}` : ''}; ${tasks}.`;
  return `${m.status === 'failed' ? 'Failed' : 'Cancelled'}${took ? ` after ${took}` : ''}; ${tasks}.`;
}

function MissionRows({ mission: m, tasks, now, threadId, agentsById, showDirector }) {
  const open = m.status === 'queued' || m.status === 'running';
  const acceptance = acceptanceWords(m);
  const unchecked = acceptanceWarning(m);
  const budget = m.budget_usd ? `${fmtCost(m.spent_usd)} of a ${fmtCost(m.budget_usd)} budget spent.` : m.spent_usd ? `${fmtCost(m.spent_usd)} spent; no budget set.` : '';
  return html`<div class="wk-task">
    <p class="wk-title">
      <a href=${links.threadActivity(threadId, { mission: m.id })} title="Open it in mission control">${isSolo(m) ? 'Solo order' : 'Mission'}</a>
      <span class="wk-name">${m.title}</span>
    </p>
    <p class="wk-line">${missionLine(m, now, tasks)} ${budget}</p>
    ${showDirector ? html`<p class="wk-line">${m.director_agent_id ? html`Directed by <${Who} id=${m.director_agent_id} agentsById=${agentsById} />.`
      : isSolo(m) ? 'A solo order: one specialist does all of it and reports straight to the lead. No director, no crew.'
      : m.status !== 'queued' ? 'No director.' : 'No director yet.'}</p>` : null}
    ${open && m.hold ? html`<p class="wk-line wk-hold">On hold. ${holdText(m)}</p>` : null}
    ${unchecked ? html`<p class="wk-line wk-hold">${unchecked}</p>` : acceptance ? html`<p class="wk-line">Its report ${open ? 'is' : 'was'} ${acceptance}.</p>` : null}
    ${m.done_when ? html`<p class="wk-line"><span class="muted">Done when:</span> ${gist(m.done_when, 200)}</p>` : null}
  </div>`;
}

function OpenQuestion({ threadId }) {
  const messages = useStore((s) => s.messages[threadId]) || NONE;
  useEffect(() => { actions.loadMessages(threadId).catch(() => {}); }, [threadId]);
  const asked = messages.filter((m) => m.meta && m.meta.kind === 'question' && m.meta.status === 'open');
  return html`<div class="wk-task">
    <p class="wk-title"><a href=${links.thread(threadId)}>${asked.length > 1 ? `${asked.length} questions` : 'A question'} waiting for you</a></p>
    ${asked.map((q) => html`<p class="wk-line" key=${q.id}>“${gist(q.content, 220)}”
      ${(q.meta.options || []).length ? html` <span class="muted">(${q.meta.options.map((o) => o.label).join(' / ')})</span>` : null}</p>`)}
    <p class="wk-line muted">Answer it in the conversation; the lead carries on from your answer.</p>
  </div>`;
}

export function Work({ ctx, now }) {
  const { agent, tasks, missions, mission, thread, threadId, agentsById } = ctx;
  const mine = tasksOf(agent, tasks.slice());
  let body;
  if (agent.role === 'lead') {
    const open = missions.filter((m) => m.status === 'queued' || m.status === 'running');
    const closed = missions.length - open.length;
    body = html`
      ${thread && thread.open_questions > 0 && thread.lead_agent_id === agent.id ? html`<${OpenQuestion} threadId=${threadId} />` : null}
      ${open.map((m) => html`<${MissionRows} key=${m.id} mission=${m} tasks=${tasks} now=${now} threadId=${threadId} agentsById=${agentsById} showDirector />`)}
      ${!open.length ? html`<p class="side-empty">${closed ? `No mission is open. ${plural(closed, 'mission')} finished earlier in this thread.`
        : 'It has not commissioned a mission. When you ask for something substantial it files one, and it shows up here.'}
        ${closed ? html` <a href=${links.threadActivity(threadId)}>Mission control</a>` : null}</p>` : null}`;
  } else if (!mine.length && mission) {
    body = html`<${MissionRows} mission=${mission} tasks=${tasks} now=${now} threadId=${threadId} agentsById=${agentsById} showDirector=${agent.role !== 'director'} />`;
  } else if (mine.length) {
    body = html`
      ${mine.map((t, i) => html`<${TaskRows} key=${t.id} task=${t} agent=${agent} tasks=${tasks} agentsById=${agentsById} threadId=${threadId}
        current=${i === 0} mission=${mission && mission.id === t.mission_id ? mission : null} />`)}
      ${mission ? html`<p class="wk-line wk-foot">Part of <a href=${links.threadActivity(threadId, { mission: mission.id })}>${mission.title}</a>${
        mission.director_agent_id && mission.director_agent_id !== agent.id ? html`, directed by <${Who} id=${mission.director_agent_id} agentsById=${agentsById} />` : ''}.</p>` : null}`;
  } else {
    body = html`<p class="side-empty">It holds no task and no mission right now.</p>`;
  }
  return html`<section class="side-sec" aria-label="Work"><h2 class="part-label">Work</h2>${body}</section>`;
}
