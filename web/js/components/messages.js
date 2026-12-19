// Conversation rows: user / agent messages, notice cards, and the lead's live bubble.
import { html, useState } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { clock, elapsed, fullTime } from '../lib/time.js';
import { fmtTokens, roleHue, roleLabel, statusLabel } from '../lib/format.js';
import { acceptanceOf, acceptanceWarning, isOpenMission, isSolo } from '../lib/missions.js';
import { useStore } from '../store.js';
import { useMe, writerName } from '../lib/namespaces.js';
import { links } from '../router.js';
import { Markdown, Progress, cx } from './ui.js';
import { RaiseBudget, holdText, holdTone } from './mission-hold.js';
import { Question } from './question.js';
import { gist, missionProgress } from '../pages/agent/words.js';

const NO_TASKS = {};

/**
 * A mission in the conversation: what was started and where it stands, in one line, live. A crew mission and a
 * solo order (one specialist reporting to the lead, no director) are worded differently; the independent check of
 * a crew's report is said in words, and a report that reached you without passing it is said plainly.
 */
function MissionNotice({ message }) {
  const meta = message.meta || {};
  const mission = useStore((s) => s.missions[meta.mission_id]);
  const allTasks = useStore((s) => (mission && isOpenMission(mission) ? s.tasks : NO_TASKS));
  const specialist = useStore((s) => {
    if (!mission || !isSolo(mission)) return null;
    for (const a of Object.values(s.agents)) if (a.mission_id === mission.id && a.status !== 'retired') return a;
    return null;
  });
  const [open, setOpen] = useState(false);
  const finished = meta.kind === 'mission_finished';
  if (finished && mission) return null;
  const status = (mission && mission.status) || meta.status || (finished ? 'done' : 'running');
  const title = (mission && mission.title) || message.content || 'Mission';
  const href = links.threadActivity(message.thread_id, { mission: meta.mission_id });
  const running = status === 'running' || status === 'queued';
  const held = running ? holdText(mission) : '';
  const tone = held ? holdTone(mission) : '';
  const took = mission && mission.started_at ? elapsed(mission.started_at, mission.finished_at) : '';
  const solo = mission ? isSolo(mission) : meta.mode === 'solo';
  const progress = mission && running ? missionProgress(mission, Object.values(allTasks)) : null;
  const tasksDone = progress && progress.total ? `${progress.done} of ${progress.total} ${progress.mixed ? 'tasks and reviews' : progress.total === 1 ? 'task' : 'tasks'} done` : '';
  const check = acceptanceOf(mission);
  const sentBack = check && check.state === 'sent_back' && check.findings ? `${check.words}: ${gist(check.findings, 140)}` : check ? check.words : '';
  const who = solo ? (specialist ? specialist.name : mission && mission.role ? `The ${roleLabel(mission.role).toLowerCase()}` : 'The specialist') : 'Crew';
  // The specialist of a solo order is named, and the name is a link like every other agent's name.
  const whoEl = solo && specialist ? html`<${NameLink} agent=${specialist} />` : who;
  const dots = (...parts) => parts.filter(Boolean).map((p) => ` · ${p}`).join('');
  let state;
  if (held) state = held;
  else if (status === 'queued') state = solo ? 'Queued: its specialist has not started yet' : 'Queued: waiting for a director to pick it up';
  else if (status === 'running') state = solo ? html`${whoEl} is working on it alone${dots(took, sentBack)}` : `Crew working${dots(tasksDone, took, sentBack)}`;
  else if (status === 'done') state = solo ? html`${whoEl} finished it, working alone${took ? `, in ${took}` : ''}` : `Crew finished${took ? ` in ${took}` : ''}${dots(check && !check.attention ? check.words : '')}`;
  else if (status === 'failed') state = solo ? 'The order failed' : 'Mission failed';
  else state = solo ? 'The order was cancelled' : 'Mission cancelled';
  const warning = !running ? acceptanceWarning(mission) : '';
  return html`<div class=${cx('notice notice-mission', `is-${status}`, warning && 'is-unchecked')}>
    <div class="notice-line">
      <span class=${cx('crew-dot', running && !held && 'is-pulsing', `is-${status}`)} aria-hidden="true"></span>
      <span class="notice-title">${title}</span>
      <time class="time" title=${fullTime(message.created_at)}>${clock(message.created_at)}</time>
    </div>
    <div class="notice-sub">
      <span class="notice-kind">${solo ? 'Solo order' : 'Crew mission'}</span>
      <span class=${status === 'failed' || tone === 'err' ? 'text-err' : tone === 'warn' ? 'text-warn' : null}>${state}</span>
      <a href=${href}>${running ? 'Watch it in mission control' : 'What was done'}</a>
      ${!running && mission && mission.report ? html`<button type="button" class="link-btn" aria-expanded=${String(open)}
        onClick=${() => setOpen(!open)}>${open ? 'Hide the report' : 'Read the report'}</button>` : null}
    </div>
    ${warning ? html`<p class="notice-warning text-warn" role="status">${warning}</p>` : null}
    ${running && !held && progress && progress.total && !solo ? html`<${Progress} value=${progress.done} max=${progress.total} label="Mission progress" />` : null}
    ${open && mission && mission.report ? html`<div class="notice-report"><${Markdown} text=${mission.report} class="md-compact" /></div>` : null}
  </div>`;
}

/** The pause notice: says what happened where the user is reading, and carries the one thing they can do about it. */
function HoldNotice({ message }) {
  const meta = message.meta || {};
  const mission = useStore((s) => s.missions[meta.mission_id]);
  // Only the notice for the pause that is still in force offers the action; older ones are history.
  const current = mission && mission.hold && mission.hold.reason === 'budget' && mission.budget_usd === meta.budget_usd;
  return html`<div class=${cx('notice', current ? 'notice-hold' : 'notice-inline')}>
    <div class="notice-line">
      ${current ? null : html`<${Icon} name="info" size=${13} />`}
      ${current ? html`<span class="notice-title">${mission.title}</span>` : html`<span>${message.content}</span>`}
      <time class="time" title=${fullTime(message.created_at)}>${clock(message.created_at)}</time>
    </div>
    ${current ? html`<span class="text-warn">${holdText(mission)}</span><${RaiseBudget} mission=${mission} />` : null}
  </div>`;
}

function describeChanges(changes) {
  if (!changes || typeof changes !== 'object') return '';
  return Object.entries(changes).map(([k, v]) => {
    const val = typeof v === 'string' ? (v || 'cleared') : JSON.stringify(v);
    return `${k.replace(/_/g, ' ')} → ${val.length > 60 ? val.slice(0, 59) + '…' : val}`;
  }).join(' · ');
}

function Notice({ message }) {
  const meta = message.meta || {};
  if (meta.kind === 'mission_started' || meta.kind === 'mission_finished') return html`<${MissionNotice} message=${message} />`;
  if (meta.kind === 'mission_hold') return html`<${HoldNotice} message=${message} />`;
  if (meta.kind === 'succession') return html`<${SuccessionNotice} message=${message} />`;
  if (meta.kind === 'error') {
    return html`<div class="notice notice-error" role="alert">
      <div class="notice-icon"><${Icon} name="alert" size=${16} /></div>
      <div class="notice-main">
        <div class="notice-line"><span class="notice-kicker">Error</span>
          <time class="time" title=${fullTime(message.created_at)}>${clock(message.created_at)}</time></div>
        ${message.content ? html`<${Markdown} text=${message.content} class="md-compact" />` : null}
        ${meta.detail ? html`<pre class="pre notice-detail">${meta.detail}</pre>` : null}
      </div>
    </div>`;
  }
  if (meta.kind === 'settings_changed') {
    return html`<div class="notice notice-inline">
      <${Icon} name="settings" size=${13} />
      <span>${message.content || 'Thread settings changed'}${meta.changes ? html`<span class="muted"> · ${describeChanges(meta.changes)}</span>` : null}</span>
      <time class="time" title=${fullTime(message.created_at)}>${clock(message.created_at)}</time>
    </div>`;
  }
  return html`<div class="notice notice-inline">
    <${Icon} name="info" size=${13} />
    <${Markdown} text=${message.content || statusLabel(meta.kind || 'notice')} class="md-compact" />
    <time class="time" title=${fullTime(message.created_at)}>${clock(message.created_at)}</time>
  </div>`;
}

/** An agent's name in its role's colour, linking to the agent. */
function NameLink({ agent, id, name }) {
  const agentId = (agent && agent.id) || id;
  const label = (agent && (agent.name || roleLabel(agent.role))) || name || 'Agent';
  if (!agentId) return html`<span>${label}</span>`;
  return html`<a class=${cx('agent-link', agent && 'role-text')} style=${agent ? `--rh:${roleHue(agent.role)}` : null}
    href=${links.agent(agentId)}>${label}</a>`;
}

function AgentName({ agentId }) {
  const agent = useStore((s) => (agentId ? s.agents[agentId] : null));
  if (!agentId) return html`<span class="msg-author">Wardroom</span>`;
  return html`<span class="msg-author"><${NameLink} agent=${agent} id=${agentId} /></span>`;
}

/** A seat changed hands: "Lead handed over to Lead II", both names links, and a quiet "why?" that opens in place. */
function SuccessionNotice({ message }) {
  const meta = message.meta || {};
  const from = useStore((s) => (meta.from_agent_id ? s.agents[meta.from_agent_id] : null));
  const to = useStore((s) => (meta.to_agent_id ? s.agents[meta.to_agent_id] : null));
  const [open, setOpen] = useState(false);
  // The names are in the notice text too, for when the agents themselves are not loaded.
  const said = /^(.+) handed over to (.+)$/.exec(String(message.content || '').trim());
  const fromName = (from && from.name) || (said && said[1]) || 'An agent';
  const toName = (to && to.name) || (said && said[2]) || 'its successor';
  const age = from && from.age;
  const old = age && age.lifespan > 0 && age.tokens >= age.lifespan;
  const why = `${old ? `${fromName}’s context had grown to ${fmtTokens(age.tokens)} tokens, past the ${fmtTokens(age.lifespan)} lifespan set in Settings.`
    : 'An agent hands over when its context grows past the lifespan set in Settings, or when you ask it to.'}`
    + ` ${toName} starts fresh with ${fromName}’s testament and records, and now receives everything sent to ${fromName}.`;
  const role = (from && from.role) || (to && to.role);
  return html`<div class="notice notice-succession">
    <div class="notice-inline">
      <${Icon} name="lineage" size=${13} />
      <span><${NameLink} agent=${from} id=${meta.from_agent_id} name=${fromName} /> handed over to <${NameLink} agent=${to} id=${meta.to_agent_id} name=${toName} /></span>
      <button type="button" class="link-btn notice-why" aria-expanded=${String(open)} title=${why} onClick=${() => setOpen(!open)}>why?</button>
      <time class="time" title=${fullTime(message.created_at)}>${clock(message.created_at)}</time>
    </div>
    ${open ? html`<p class="notice-why-text">${why}${role ? html` <a href=${links.lineage(role)}>See the ${roleLabel(role).toLowerCase()} family</a>` : null}</p>` : null}
  </div>`;
}

export function MessageRow({ message: m }) {
  const writer = writerName((m.meta || {}).by, useMe());
  if (m.role === 'notice') return html`<${Notice} message=${m} />`;
  if (m.role === 'user') {
    return html`<div class=${cx('msg msg-user', writer && 'is-other', m.pending && 'is-pending', m.failed && 'is-failed')}>
      ${writer ? html`<div class="msg-by">${writer}</div>` : null}
      <div class="msg-bubble"><${Markdown} text=${m.content} /></div>
      <div class="msg-foot">
        ${m.failed ? html`<span class="text-err">Not sent. ${m.error || ''}</span>
          <button type="button" class="link-btn" onClick=${m.onRetry}>Retry</button>
          <button type="button" class="link-btn" onClick=${m.onDiscard}>Discard</button>`
          : m.pending ? html`<span class="muted">Sending…</span>`
          : html`<time class="time" title=${fullTime(m.created_at)}>${clock(m.created_at)}</time>`}
      </div>
    </div>`;
  }
  if ((m.meta || {}).kind === 'question') return html`<${Question} message=${m} author=${html`<${AgentName} agentId=${m.agent_id} />`} />`;
  // 'agent' and any future role render as an agent-style message.
  return html`<div class="msg msg-agent">
    <div class="msg-head">
      <${AgentName} agentId=${m.agent_id} />
      <time class="time" title=${fullTime(m.created_at)}>${clock(m.created_at)}</time>
    </div>
    <${Markdown} text=${m.content} />
  </div>`;
}

/** The lead agent's in-progress turn: activity line, collapsed thinking, streaming text. */
export function LiveLead({ agentId }) {
  const agent = useStore((s) => s.agents[agentId]);
  const live = useStore((s) => s.live[agentId]);
  if (!agent) return null;
  const busy = agent.status === 'running' || agent.status === 'queued';
  const blocks = (live && live.blocks) || [];
  const text = blocks.filter((b) => b.kind === 'text').map((b) => b.text).join('\n\n');
  const thinking = blocks.filter((b) => b.kind === 'thinking').map((b) => b.text).join('\n\n').trim();
  const tool = blocks.filter((b) => b.kind === 'tool_input').pop();
  if (!busy && !text) return null;
  const doing = agent.activity || (tool && tool.name ? `Using ${tool.name}` : agent.status === 'queued' ? 'Queued' : 'Working');
  return html`<div class="msg msg-agent msg-live" aria-live="off">
    <div class="msg-head">
      <span class="msg-author"><${NameLink} agent=${agent} /></span>
      <span class="live-activity" title=${doing}><span class="live-dots" aria-hidden="true"><i></i><i></i><i></i></span>
        <span class="truncate">${doing}</span></span>
    </div>
    ${thinking ? html`<details class="live-thinking">
      <summary><${Icon} name="brain" size=${13} /> Thinking</summary>
      <div class="live-thinking-body">${thinking.length > 2000 ? '…' + thinking.slice(-2000) : thinking}</div>
    </details>` : null}
    ${text ? html`<div class="live-text"><${Markdown} text=${text} /><span class="caret" aria-hidden="true"></span></div>` : null}
  </div>`;
}
