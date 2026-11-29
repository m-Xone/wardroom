// Plain words for the agent views: an agent's state as one sentence, what a queue item is called, who a
// name refers to. No rendering decisions beyond the sentence itself; the components decide where it goes.
import { html } from '../../lib/preact.js';
import { plural, roleLabel, statusLabel } from '../../lib/format.js';
import { ago } from '../../lib/time.js';
import { acceptanceWords, checkVerdictWords, isSolo } from '../../lib/missions.js';
import { AgentLink } from '../../components/ui.js';

export const TERMINAL = ['done', 'failed', 'cancelled'];
/** Tool calls that are the agent speaking to someone, not doing something. */
export const MESSAGE_TOOLS = ['send_message', 'send_user_message', 'ask_user'];

const KINDS = {
  user_message: 'message from you', message: 'message', mission_kickoff: 'mission brief', task_assignment: 'assignment',
  task_update: 'task update', review_feedback: 'review feedback', mission_report: 'mission report',
  mission_hold: 'mission on hold', wakeup: 'scheduled wake-up', nudge: 'nudge', notice: 'notice',
  context: 'what it was told at the start', legacy: 'asked what to pass on', succession: 'asked to hand over',
  inheritance: 'handover from its predecessor', question_reminder: 'reminder of an open question',
  review_request: 'a revision to review again', acceptance_feedback: 'sent back by the inspector',
  task_changed: 'its task changed', decision: 'a decision', mission_note: 'a note for the crew', job_finished: 'a background job ended',
  merge_conflict: 'a merge conflict',
  reply: 'reply to you', question: 'question to you',
};

/** What a queue item or a sent message is, in words. `peerKind` is 'user' | 'agent' | 'group' | 'system'. */
export function kindWords(kind, peerKind, direction) {
  if (kind === 'message' && peerKind === 'user' && direction !== 'out') return 'steering from you';
  return KINDS[kind] || statusLabel(kind || 'item');
}

const SYSTEM_NAMES = {
  system: 'Wardroom', 'task queue': 'the task board', 'mission control': 'mission control', schedule: 'a schedule it set',
  lineage: 'Wardroom', reviewers: 'its reviewers',
};

/** A sender that is not an agent or the user, as it should read in a sentence. */
export function systemName(name) {
  const raw = String(name || 'system');
  return SYSTEM_NAMES[raw.toLowerCase()] || raw;
}

/**
 * Who a name kept with a queue item refers to. `who` = {agents: Agent[] of the thread, leadId, directorId}.
 * Returns {kind: 'user'} | {kind: 'agent', agent} | {kind: 'system', name}. A name two agents share is not guessed at.
 * The system writes the seats as lower-case "lead" and "director"; "Lead" and "Director" are agents' names, and
 * after a hand-over they are not the same agent. Pass `address` for an address an agent typed, where any case
 * means the seat.
 */
export function whoIs(name, who, address) {
  const raw = String(name || 'system');
  const low = raw.toLowerCase();
  if (low === 'user' || low === 'you') return { kind: 'user', name: 'you' };
  const agents = (who && who.agents) || [];
  const byId = (id) => (id ? agents.find((a) => a.id === id) : null);
  const key = address ? low : raw;
  let agent = key === 'lead' ? byId(who && who.leadId) : key === 'director' ? byId(who && who.directorId) : null;
  if (!agent) {
    const bare = raw.replace(/ \([^)]*\)$/, '').toLowerCase();      // "Engineer 2 (engineer)"
    const matches = agents.filter((a) => String(a.name || '').toLowerCase() === bare);
    if (matches.length === 1) agent = matches[0];
  }
  return agent ? { kind: 'agent', agent, name: agent.name } : { kind: 'system', name: systemName(raw) };
}

/** The first real line of a markdown-ish text, without its marks: enough to decide whether to open it. */
export function gist(text, max = 150) {
  const line = String(text || '').split('\n').map((l) => l.trim())
    .find((l) => l && !/^(#{1,6}\s*$|[-*_]{3,}$|```|<\/?item\b)/.test(l) && l.replace(/[*_`#>\-\s|]/g, '').length > 2);
  if (!line) return '';
  const out = line.replace(/^(#{1,6}\s+|[-*>]\s+|\d+\.\s+)+/, '').replace(/\[([^\]]+)\]\([^)]*\)/g, '$1').replace(/[*`]/g, '')
    .replace(/\s+/g, ' ');
  return out.length > max ? out.slice(0, max - 1).replace(/\s+\S*$/, '') + '…' : out;
}

export function verdictOf(review) {
  const m = /verdict:\s*\**\s*(approve|revise|reject)/i.exec((review && review.result) || '');
  return m ? m[1].toLowerCase() : null;
}

export function verdictWords(verdict) {
  return verdict === 'approve' ? 'approved' : verdict === 'revise' ? 'asked for changes' : verdict === 'reject' ? 'rejected' : '';
}

export function taskRef(task) {
  if (!task) return '';
  return task.key ? `${task.key} “${task.title}”` : `“${task.title}”`;
}

/** Every task this agent holds or held, the one it is on now first. One agent may work several in a row. */
export function tasksOf(agent, tasks) {
  // `assign_to` names it while a follow-up waits for it to settle what it is on: that is its work too, just not yet.
  const mine = tasks.filter((t) => t.assignee_agent_id === agent.id || t.id === agent.task_id || (t.assign_to === agent.id && !t.assignee_agent_id));
  const rank = (t) => (t.id === agent.task_id ? 0 : TERMINAL.includes(t.status) ? 2 : 1);
  return mine.sort((a, b) => rank(a) - rank(b) || String(b.created_at || '').localeCompare(String(a.created_at || '')));
}

/**
 * How far a mission's plan is: its work tasks, with reviews folded into the task they gate (as mission control
 * counts them). `tasks` is the thread's task list; without it the server's counts are all there is, and those
 * include reviews, so `mixed` says to call them "tasks and reviews".
 */
export function missionProgress(mission, tasks) {
  const work = (tasks || []).filter((t) => t.mission_id === mission.id && !t.review_of && t.kind !== 'review' && t.kind !== 'acceptance');
  if (work.length) {
    const n = (...statuses) => work.filter((t) => statuses.includes(t.status)).length;
    return { total: work.length, done: n('done'), failed: n('failed'), running: n('running', 'review'), mixed: false };
  }
  const c = mission.counts || {};
  return { total: c.tasks || 0, done: c.done || 0, failed: c.failed || 0, running: c.running || 0, mixed: true };
}

// A mission's independent check in words lives with the rest of the mission vocabulary (lib/missions.js).
export { acceptanceWords };

/**
 * The agent's state in one sentence. `c` = {task, mission, tasks, agentsById, thread, heir, now}.
 * Returns an array of strings and links, ready to drop into a template.
 */
export function stateSentence(agent, c) {
  const { task, mission, thread, heir, now } = c;
  const tasks = c.tasks || [];
  const out = [];
  const role = agent.role;
  const reviewing = task && (task.kind === 'review' || task.review_of);
  const checking = task && task.kind === 'acceptance';
  const target = reviewing ? tasks.find((t) => t.id === task.review_of) : null;
  const open = task && !TERMINAL.includes(task.status);
  const doing = agent.activity ? ` · ${agent.activity}` : '';

  if (agent.status === 'retired') {
    out.push(`Retired${agent.retired_at ? ' ' + ago(agent.retired_at, now) : ''}`);
    if (heir) out.push('; succeeded by ', html`<${AgentLink} agent=${heir} />`);
    else if (agent.heir_id) out.push('; its successor is no longer here');
    return out;
  }
  if (agent.status === 'error') {
    out.push(open ? `Stopped on an error while working on ${taskRef(task)}` : 'Stopped on an error');
  } else if (agent.status === 'running') {
    // A task that is settled is no longer what it is working on (it may be reflecting on what to pass on).
    if (checking && open) out.push(`Checking ${mission ? `“${mission.title}”` : 'its mission'} independently before the report is delivered${doing}`);
    else if (reviewing && open) out.push(`Reviewing ${target ? taskRef(target) : taskRef(task)}${doing}`);
    else if (open) out.push(`Working on ${taskRef(task)}${doing}`);
    else if (role === 'director' && mission && !TERMINAL.includes(mission.status)) out.push(`Directing “${mission.title}”${doing}`);
    else out.push(`Working${doing}`);
  } else if (agent.status === 'queued') {
    out.push(agent.pending_inbox > 0 ? `Queued to run, with ${plural(agent.pending_inbox, 'item')} waiting in its queue` : 'Queued to run');
  } else if (agent.status === 'waiting') {
    if (/spending limit/i.test(agent.activity || '')) out.push('Paused at a spending limit');
    else if (task && task.status === 'review') {
      const reviewers = tasks.filter((t) => t.review_of === task.id && !TERMINAL.includes(t.status))
        .map((t) => (c.agentsById[t.assignee_agent_id] || {}).name || roleLabel(t.role));
      out.push(`Waiting for a review of ${taskRef(task)}${reviewers.length ? ` by ${reviewers.join(', ')}` : ''}`);
    } else if (open) out.push(`Waiting on someone, with ${taskRef(task)} still open`);
    else if (mission && isSolo(mission) && !TERMINAL.includes(mission.status)) out.push(agent.activity ? `Waiting · ${agent.activity}` : 'Waiting, with its order still open');
    else if (role === 'director' && mission) {
      const n = missionProgress(mission, tasks);
      out.push(n.total ? `Waiting on its crew: ${n.done} of ${plural(n.total, 'task')} done` : 'Waiting on its crew');
    } else out.push(agent.activity ? `Waiting · ${agent.activity}` : 'Waiting');
  } else if (agent.status === 'idle') {
    if (role === 'lead' && thread && thread.open_questions > 0) out.push('Idle, waiting for your answer to a question');
    else if (role === 'lead' && thread && thread.open_missions > 0) out.push(`Idle while ${plural(thread.open_missions, 'mission')} ${thread.open_missions === 1 ? 'runs' : 'run'}`);
    else if (checking && TERMINAL.includes(task.status)) {
      out.push(`Idle. Checked ${mission ? `“${mission.title}”` : 'its mission'} independently and ${checkVerdictWords(verdictOf(task), task.status)}`);
    } else if (reviewing && TERMINAL.includes(task.status)) {
      // a review task's own key and title are plumbing; what matters is whose work it reviewed and what it said
      const verdict = verdictWords(verdictOf(task));
      const what = target ? taskRef(target) : 'the work it was given';
      out.push(task.status === 'done' ? `Idle. Reviewed ${what}${verdict ? ` and ${verdict === 'approved' ? 'approved it' : verdict}` : ''}`
        : `Idle. Its review of ${what} ${task.status === 'failed' ? 'failed' : 'was cancelled'}`);
    } else if (task && task.status === 'done') out.push(`Idle. Finished ${taskRef(task)}`);
    else if (task && task.status === 'failed') out.push(`Idle. ${taskRef(task)} failed`);
    else if (task && task.status === 'cancelled') out.push(`Idle. ${taskRef(task)} was cancelled`);
    else if (role === 'director' && mission && TERMINAL.includes(mission.status)) out.push(`Idle. Its mission ${mission.status === 'done' ? 'is done' : mission.status === 'failed' ? 'failed' : 'was cancelled'}`);
    else out.push('Idle');
  } else {
    const s = statusLabel(agent.status);
    out.push(s.charAt(0).toUpperCase() + s.slice(1));
  }
  if (agent.elder) out.push(' · asked to hand over to a successor');
  return out;
}

/** Whether "hand over to a successor" would be accepted, and if not, why (mirrors the server's rule). */
export function handOver(agent, { task, mission, thread }) {
  if (agent.status === 'retired') return { ok: false, why: 'it has retired' };
  if (agent.elder) return { ok: false, why: 'already asked' };
  let seat = false;
  if (agent.role === 'lead') seat = !thread || thread.lead_agent_id === agent.id;
  else if (agent.role === 'director') seat = !!mission && mission.status === 'running' && mission.director_agent_id === agent.id;
  else seat = !!task && (task.status === 'running' || task.status === 'review') && task.assignee_agent_id === agent.id;
  return seat ? { ok: true, why: '' } : { ok: false, why: 'no open work' };
}

/** What happens to a message sent to this agent right now, truthfully. */
export function deliveryWords(agent) {
  const name = agent.name || 'It';
  if (agent.role === 'lead') {
    return agent.status === 'running'
      ? `${name} is mid-turn. Your message goes into the conversation, and it will read it at its next step.`
      : `Goes into the conversation as a message from you, and wakes ${name}.`;
  }
  if (agent.status === 'running') return `${name} is mid-turn and will read your message at its next step.`;
  if (agent.status === 'queued') return `${name} is queued and will read this when its turn starts.`;
  if (agent.status === 'error') return `${name} stopped on an error. Send a message to have it try again.`;
  return `${name} is asleep. A message wakes it.`;
}
