// Who this agent is and what state it is in. Always visible at the top of the agent page, and (compact) of the
// quick-look drawer. The state is one sentence built from the data; errors and holds are said in words.
import { h, html } from '../../lib/preact.js';
import { Icon } from '../../lib/icons.js';
import { useNow } from '../../lib/hooks.js';
import { fmtCost, modelLabel, plural, roleLabel, statusTone } from '../../lib/format.js';
import { elapsed } from '../../lib/time.js';
import { useStore } from '../../store.js';
import { links } from '../../router.js';
import { AgentAvatar, AgentLink, RoleChip, cx } from '../../components/ui.js';
import { holdText, holdTone } from '../../components/mission-hold.js';
import { acceptanceOf } from '../../lib/missions.js';
import { stateSentence } from './words.js';

/** How full its session is before the earlier part is summarised, and how often it has been. */
function Session({ session, age }) {
  if (age && age.lifespan) return html`<${Age} age=${age} />`;
  if (!session || !session.tokens || !session.compact_at) return null;
  const { tokens, compact_at: at, compactions: n, handover_after: most } = session;
  const pct = (100 * tokens) / at;
  const title = `Its session holds ${tokens.toLocaleString()} tokens. At ${at.toLocaleString()} the earlier part is summarised.`
    + (most ? ` After ${plural(most, 'full session')} summarised, it hands over to a successor.` : '');
  return html`<span class=${cx('agh-age', pct >= 85 && 'is-old')} title=${title}>
    <span class="agh-age-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow=${Math.min(100, Math.round(pct))}
      aria-label="How full its session is"><i style=${`width:${Math.min(100, Math.max(2, pct))}%`}></i></span>
    ${`session ${pct < 1 ? 'under 1' : Math.min(100, Math.round(pct))}% full`}${n ? `, summarised ${n === 1 ? 'once' : `${n} times`}` : ''}
  </span>`;
}

/** How far through its life the agent is, where the user has set a size at which it hands over. */
function Age({ age }) {
  if (!age || !age.lifespan || !age.tokens) return null;
  const pct = Math.round(age.pct);
  const over = age.pct >= 100;
  return html`<span class=${cx('agh-age', age.pct >= 85 && 'is-old')}
    title=${`Its latest prompt was ${age.tokens.toLocaleString()} tokens; it is asked to hand over at ${age.lifespan.toLocaleString()} (Settings).`}>
    <span class="agh-age-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow=${Math.min(100, pct)}
      aria-label="Share of its lifespan used"><i style=${`width:${Math.min(100, Math.max(2, age.pct))}%`}></i></span>
    ${over ? `past its lifespan (${pct}%)` : `${pct < 1 ? 'under 1' : pct}% of its lifespan`}
  </span>`;
}

/** The holds and errors that affect this agent, each as a sentence. */
function alerts(ctx) {
  const { agent, mission, missions } = ctx;
  const out = [];
  if (agent.status === 'error') out.push({ tone: 'err', text: agent.error ? `It stopped on an error: ${agent.error}` : 'It stopped on an error.' });
  const open = (m) => m && (m.status === 'queued' || m.status === 'running');
  const held = agent.role === 'lead' ? missions.filter((m) => open(m) && m.hold) : open(mission) && mission.hold ? [mission] : [];
  for (const m of held) {
    out.push({ tone: holdTone(m) || 'info', text: `${agent.role === 'lead' ? `“${m.title}”` : 'Its mission'} is on hold. ${holdText(m)}` });
  }
  if (agent.role !== 'lead' && open(mission)) {
    const check = acceptanceOf(mission);
    if (check) {
      out.push({ tone: 'info', text: check.state === 'sent_back' ? `Its mission’s report was ${check.words}; the director is revising it.`
        : `Its mission’s report is ${check.words}.` });
    }
  }
  return out;
}

export function AgentHeader({ ctx, lineage, compact, children }) {
  const { agent, thread, threadId } = ctx;
  const settings = useStore((s) => s.settings);
  const turnStart = useStore((s) => s.turnStart[agent.id]);
  const running = agent.status === 'running';
  const now = useNow(running ? 1000 : 30000);
  const retired = agent.status === 'retired';
  const tone = statusTone(agent.status);
  const sentence = stateSentence(agent, { ...ctx, now });
  const parent = ctx.parent || (lineage && lineage.ancestors && lineage.ancestors[0]) || null;
  const cost = (agent.usage || {}).cost_usd || 0;
  const notes = alerts(ctx);

  return html`<header class=${cx('agh', compact && 'is-compact', retired && 'is-retired')}>
    ${compact ? null : html`<a class="agh-back" href=${threadId ? links.threadActivity(threadId) : links.activity()}>
      <${Icon} name="arrow-left" size=${14} /><span class="truncate">${thread ? (thread.title || 'Untitled thread') : 'Activity'}</span>
      <span class="agh-back-what">mission control</span></a>`}
    <div class="agh-id">
      <${AgentAvatar} agent=${agent} size=${compact ? 32 : 44} />
      <div class="agh-text">
        <div class="agh-name-row">
          ${h(compact ? 'h2' : 'h1', { class: 'agh-name' }, agent.name || 'Agent')}
          <${RoleChip} role=${agent.role} label=${roleLabel(agent.role)} />
          ${children}
        </div>
        <p class="agh-state">
          <span class=${cx('status-dot', `tone-${tone}`, running && 'is-pulsing')} aria-hidden="true"></span>
          <span><span role="status">${sentence}</span>${running && turnStart ? html`<span class="agh-for"> · for ${elapsed(turnStart, null, now)}</span>` : null}</span>
        </p>
      </div>
    </div>
    <p class="agh-meta">
      <span>${modelLabel(settings, agent.model) || 'Model not set'}${agent.effort ? `, ${agent.effort} effort` : ''}</span>
      <span>${plural(agent.turns || 0, 'turn')}</span>
      <span>${cost ? `${fmtCost(cost)} spent` : 'nothing spent yet'}</span>
      <span>generation ${agent.generation || 1}${parent ? html`, ${parent.heir_id === agent.id ? 'heir of' : 'descended from'}
        ${' '}<${AgentLink} agent=${parent} />` : agent.parent_id ? ', of a parent that no longer exists' : ''}</span>
      ${retired ? null : html`<${Session} session=${agent.session} age=${agent.age} />`}
      ${!retired && agent.pending_inbox > 0 && agent.status !== 'queued' ? html`<span class="text-warn">${plural(agent.pending_inbox, 'item')} waiting in its queue</span>` : null}
    </p>
    ${notes.map((n, i) => html`<p key=${i} class=${cx('agh-alert', `is-${n.tone}`)} role=${n.tone === 'err' ? 'alert' : 'status'}>${n.text}</p>`)}
    ${compact || !threadId ? null : html`<nav class="agh-links" aria-label="Around this agent">
      <a href=${links.thread(threadId)}>Conversation</a>
      ${ctx.mission ? html`<a href=${links.threadActivity(threadId, { mission: ctx.mission.id })}>Its ${ctx.mission.mode === 'solo' ? 'order' : 'mission'}</a>` : null}
      <a href=${links.feed(threadId, { agent: agent.id })}>Its posts in the feed</a>
      <a href=${links.lineage(agent.role)}>The ${roleLabel(agent.role).toLowerCase()} family</a>
    </nav>`}
  </header>`;
}
