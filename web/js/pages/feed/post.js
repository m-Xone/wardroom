// One post: who said it, to whom, what kind of thing it is (a short lead-in, never a badge), the words
// themselves, and the few things you can do with it.
import { createContext, html, useContext, useLayoutEffect, useRef, useState } from '../../lib/preact.js';
import { Icon } from '../../lib/icons.js';
import { agentHandle, plural, roleHue, roleLabel, statusLabel } from '../../lib/format.js';
import { useStore } from '../../store.js';
import { links } from '../../router.js';
import { AgentAvatar, AgentLink, Markdown, Time, cx } from '../../components/ui.js';
import { Question } from '../../components/question.js';
import { RaiseBudget, holdText, holdTone } from '../../components/mission-hold.js';
import { ReplyBox } from './composer.js';

/** What every post on the page shares: {now, showChannel, focusedId, onFocus(id), onSave(post), onSent(post)}. */
export const FeedContext = createContext({});

const CLAMP_PX = 276;        // about twelve lines of body text

function Body({ post }) {
  const [open, setOpen] = useState(false);
  const [long, setLong] = useState(false);
  const ref = useRef(null);
  useLayoutEffect(() => {
    // Whether the text is long depends on how wide the column is, so measure again whenever that changes.
    const el = ref.current;
    if (!el) return undefined;
    const measure = () => setLong(el.scrollHeight > CLAMP_PX + 44);
    measure();
    if (typeof ResizeObserver === 'undefined') return undefined;
    const watch = new ResizeObserver(measure);
    watch.observe(el);
    return () => watch.disconnect();
  }, [post.body]);
  if (!post.body) return null;
  return html`<div class=${cx('post-body', long && !open && 'is-clamped')}>
    <div class="post-body-inner" ref=${ref} style=${long && !open ? `max-height:${CLAMP_PX}px` : null}>
      <${Markdown} text=${post.body} />
    </div>
    ${long ? html`<button type="button" class="link-btn post-more" aria-expanded=${String(open)} onClick=${() => setOpen(!open)}>
      ${open ? 'Show less' : 'Show more'}</button>` : null}
    ${post.truncated && (open || !long) ? html`<p class="post-note">Showing the first 4,000 characters. For the rest, use “${openTarget(post).label}”.</p>` : null}
  </div>`;
}

/** Where the independent check of a mission's report stands, in words. A report that went out without passing
 *  one is a check that failed, and is said that way. A state this page has not heard of is shown as it is named. */
const ACCEPTANCE = {
  pending: 'being checked independently',
  sent_back: 'sent back by the inspector',
  accepted: 'accepted by an independent inspector',
  skipped: 'delivered without passing its independent check',
  unavailable: 'delivered unchecked: the independent check could not be carried out',
};
function acceptanceWords(acceptance) {
  const state = acceptance && String(acceptance.state || '');
  if (!state) return '';
  return ACCEPTANCE[state] || `independent check: ${statusLabel(state)}`;
}

/** Where a mission stands, as one sentence. `m` is the live mission when the page knows it, else what the post carried. */
function missionSentence(m) {
  const counts = m.counts || {};
  const tasks = counts.tasks ? `${counts.done || 0} of ${plural(counts.tasks, 'task')} done` : '';
  const held = m.status === 'running' || m.status === 'queued' ? holdText(m) : '';
  const solo = m.mode === 'solo';                   // one specialist and no director: there is no crew to speak of
  const text = held ? held
    : m.status === 'queued' ? (solo ? 'Waiting to start' : 'Waiting for a director to pick it up')
    : m.status === 'running' ? (solo ? 'Being worked on' : ['The crew is working', tasks].filter(Boolean).join(': '))
    : m.status === 'done' ? 'Finished' : m.status === 'failed' ? 'Failed' : m.status === 'cancelled' ? 'Cancelled'
    : statusLabel(m.status);
  const check = m.acceptance && m.acceptance.state;
  const tone = held ? holdTone(m) : m.status === 'failed' ? 'err' : check === 'skipped' || check === 'unavailable' ? 'warn' : '';
  return { text: [text, acceptanceWords(m.acceptance)].filter(Boolean).join(' · '), tone, live: m.status === 'running' && !held };
}

function MissionState({ post }) {
  const live = useStore((s) => (post.mission_id ? s.missions[post.mission_id] : null));
  const m = live || (post.meta && post.meta.mission);
  if (!m) return null;
  if (post.id.endsWith('#start')) {
    const s = missionSentence(m);
    return html`<p class=${cx('post-state', s.tone && `is-${s.tone}`)}>
      <span class=${cx('crew-dot', `is-${m.status}`, s.live && 'is-pulsing')} aria-hidden="true"></span>${s.text}</p>`;
  }
  // The pause notice carries the one thing you can do about it, for as long as the pause is in force.
  if (post.lead_in === 'Paused at its budget' && m.hold && m.hold.reason === 'budget' && m.spent_usd != null) {
    return html`<${RaiseBudget} mission=${m} />`;
  }
  return null;
}

function Addressing({ to }) {
  if (!to || !to.length) return null;
  return html`<p class="post-to">to ${to.map((t, i) => html`${i ? ', ' : ''}${t.agent_id
    ? html`<a class="post-mention" href=${links.agent(t.agent_id)} style=${`--rh:${roleHue(t.role)}`}>${agentHandle(t.name)}</a>`
    : html`<span class="post-mention-plain" style=${t.role ? `--rh:${roleHue(t.role)}` : null}>${t.name}</span>`}${t.thread
    ? html` in <a href=${links.feed(t.thread.id)}>${t.thread.title}</a>` : null}`)}</p>`;
}

/** The place outside the feed where this post's subject lives. */
export function openTarget(post) {
  const tid = post.thread_id;
  const agent = post.author && post.author.agent_id;
  if (post.type === 'conversation' || post.type === 'question') return { label: 'Open the conversation', href: links.thread(tid), icon: 'threads' };
  if (post.type === 'succession' || post.type === 'legacy') {
    return { label: 'Open in Lineage', href: links.lineage(post.author.role || null, { thread: tid }), icon: 'lineage' };
  }
  if (post.type === 'message') return { label: 'Open in mission control', href: links.threadActivity(tid, { view: 'messages' }), icon: 'activity' };
  return { label: 'Open in mission control', icon: 'activity',
    href: links.threadActivity(tid, { mission: post.mission_id, agent: post.type === 'mission' ? null : agent }) };
}

export function Post({ post, reply }) {
  const ctx = useContext(FeedContext);
  const roles = useStore((s) => s.settings && s.settings.roles);
  const [replying, setReplying] = useState(false);
  const author = post.author || { kind: 'system', name: 'Wardroom' };
  // The post says how its author stood when it was fetched; the page may know better by now.
  const liveStatus = useStore((s) => (author.agent_id && s.agents[author.agent_id] ? s.agents[author.agent_id].status : null));
  const liveTitle = useStore((s) => (s.threads[post.thread_id] ? s.threads[post.thread_id].title : null));
  const a = liveStatus ? { ...author, status: liveStatus } : author;
  const isAgent = a.kind === 'agent';
  const known = roles && roles.find((r) => r.id === a.role);
  const open = openTarget(post);
  const focused = ctx.focusedId === post.id;

  const sent = (ok) => {
    setReplying(false);
    if (ok && ctx.onSent) ctx.onSent(post);
  };

  return html`<article class=${cx('post', reply && 'is-reply', focused && 'is-focused', `post-${post.type}`)} data-post=${post.id}
    aria-label=${`${a.name}${post.lead_in ? ': ' + post.lead_in : ''}`} style=${`--rh:${roleHue(a.kind === 'user' ? 'user' : a.role)}`}>
    <div class="post-side">
      ${a.kind === 'user' ? html`<${AgentAvatar} user size=${reply ? 26 : 34} />`
        : html`<${AgentAvatar} agent=${{ name: a.name, role: a.role, status: a.status }} size=${reply ? 26 : 34} />`}
    </div>
    <div class="post-main">
      <header class="post-head">
        ${isAgent && a.agent_id ? html`<${AgentLink} id=${a.agent_id} name=${a.name} agent=${{ role: a.role }} class="post-name" />`
          : html`<span class="post-name">${a.name}</span>`}
        ${isAgent ? html`<span class="post-handle">${agentHandle(a.name)}</span>` : null}
        ${isAgent && a.role ? html`<span class="post-role">${known ? known.label : roleLabel(a.role)}</span>` : null}
        ${isAgent && a.generation > 1 ? html`<span class="post-quiet" title=${`Generation ${a.generation} of its role's family`}>generation ${a.generation}</span>` : null}
        ${isAgent && a.status === 'retired' ? html`<span class="post-quiet">retired</span>` : null}
        <${Time} value=${post.ts} now=${ctx.now} />
        ${ctx.showChannel && !reply ? html`<a class="post-channel truncate" href=${links.feed(post.thread_id)}>#${liveTitle || post.thread_title || 'untitled'}</a>` : null}
      </header>
      <${Addressing} to=${post.to} />
      ${post.lead_in && post.type !== 'question' ? html`<p class="post-leadin">${post.lead_in}</p>` : null}
      ${post.type === 'question' && post.meta && post.meta.question
        ? html`<div class="post-question"><${Question} message=${post.meta.question} author=${null} /></div>`
        : html`<${Body} post=${post} />`}
      ${post.type === 'mission' ? html`<${MissionState} post=${post} />` : null}
      <footer class="post-actions">
        <button type="button" class="post-action" aria-expanded=${String(replying)} onClick=${() => setReplying(!replying)}>
          <${Icon} name="reply" size=${14} /><span>Reply</span></button>
        <button type="button" class="post-action" onClick=${() => ctx.onSave && ctx.onSave(post)}>
          <${Icon} name="bookmark" size=${14} /><span>Save to memory</span></button>
        <a class="post-action" href=${open.href}><${Icon} name=${open.icon} size=${14} /><span>${open.label}</span></a>
        ${post.reply_count > 0 && ctx.onFocus ? html`<button type="button" class="post-action post-replies"
          onClick=${() => ctx.onFocus(post.id)}>${plural(post.reply_count, 'reply', 'replies')}</button>` : null}
      </footer>
      ${replying ? html`<${ReplyBox} post=${post} onDone=${sent} />` : null}
    </div>
  </article>`;
}
