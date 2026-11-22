// Conversation rows: user / agent messages, notice cards, and the lead's live bubble.
import { html, useState } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { clock, elapsed, fullTime } from '../lib/time.js';
import { roleLabel, statusLabel } from '../lib/format.js';
import { useStore } from '../store.js';
import { links } from '../router.js';
import { Markdown, Progress, RoleChip, cx } from './ui.js';
import { RaiseBudget, holdText, holdTone } from './mission-hold.js';
import { Question } from './question.js';

function MissionNotice({ message }) {
  const meta = message.meta || {};
  const mission = useStore((s) => s.missions[meta.mission_id]);
  const [open, setOpen] = useState(false);
  const finished = meta.kind === 'mission_finished';
  if (finished && mission) return null;
  const status = (mission && mission.status) || meta.status || (finished ? 'done' : 'running');
  const counts = (mission && mission.counts) || null;
  const title = (mission && mission.title) || message.content || 'Mission';
  const href = links.threadActivity(message.thread_id, { mission: meta.mission_id });
  const running = status === 'running' || status === 'queued';
  const held = running ? holdText(mission) : '';
  const tone = held ? holdTone(mission) : '';
  const took = mission && mission.started_at ? elapsed(mission.started_at, mission.finished_at) : '';
  const tasksDone = counts ? `${counts.done || 0} of ${counts.tasks || 0} tasks done` : '';
  const state = held ? held : status === 'queued' ? 'Queued for a director'
    : status === 'running' ? ['Crew working', tasksDone, took].filter(Boolean).join(' · ')
    : status === 'done' ? ['Crew finished', took && `in ${took}`].filter(Boolean).join(' ')
    : status === 'failed' ? 'Mission failed' : 'Mission cancelled';
  return html`<div class=${cx('notice notice-mission', `is-${status}`)}>
    <div class="notice-line">
      <span class=${cx('crew-dot', running && !held && 'is-pulsing', `is-${status}`)} aria-hidden="true"></span>
      <span class="notice-title">${title}</span>
      <time class="time" title=${fullTime(message.created_at)}>${clock(message.created_at)}</time>
    </div>
    <div class="notice-sub">
      <span class=${status === 'failed' || tone === 'err' ? 'text-err' : tone === 'warn' ? 'text-warn' : null}>${state}</span>
      <a href=${href}>${running ? 'Watch the crew' : 'What the crew did'}</a>
      ${!running && mission && mission.report ? html`<button type="button" class="link-btn" aria-expanded=${String(open)}
        onClick=${() => setOpen(!open)}>${open ? 'Hide their report' : 'Read their report'}</button>` : null}
    </div>
    ${running && !held && counts && counts.tasks ? html`<${Progress} value=${counts.done || 0} max=${counts.tasks} label="Mission progress" />` : null}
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

function AgentName({ agentId }) {
  const agent = useStore((s) => (agentId ? s.agents[agentId] : null));
  if (!agent) return html`<span class="msg-author">Wardroom</span>`;
  return html`<span class="msg-author"><${RoleChip} role=${agent.role} label=${agent.name || roleLabel(agent.role)} plain /></span>`;
}

export function MessageRow({ message: m }) {
  if (m.role === 'notice') return html`<${Notice} message=${m} />`;
  if (m.role === 'user') {
    return html`<div class=${cx('msg msg-user', m.pending && 'is-pending', m.failed && 'is-failed')}>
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
      <span class="msg-author"><${RoleChip} role=${agent.role} label=${agent.name || roleLabel(agent.role)} plain /></span>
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
