// Beside the timeline: the thread of replies you opened, or else who is in the channel right now.
import { html, useEffect, useMemo, useRef } from '../../lib/preact.js';
import { Icon } from '../../lib/icons.js';
import { plural, roleLabel, sortAgents } from '../../lib/format.js';
import { useStore } from '../../store.js';
import { links } from '../../router.js';
import { AgentAvatar, AgentLink, ErrorBox, IconButton, Loading, cx } from '../../components/ui.js';
import { useThread } from './data.js';
import { Post } from './post.js';

/** One post and everything said in answer to it, oldest first, with the post that was opened marked. */
export function FocusedThread({ postId, onClose, back }) {
  const { data, error, loading } = useThread(postId);
  const ref = useRef(null);
  const count = data ? data.replies.length : 0;
  useEffect(() => {
    // Bring the post that was opened into view once its thread has loaded (it may be far down a long thread).
    const el = ref.current && ref.current.querySelector('.post.is-focused');
    if (el && data && data.root.id !== postId) el.scrollIntoView({ block: 'center' });
  }, [postId, !!data]);
  return html`<section class="feed-thread" aria-label="Thread of replies" ref=${ref}>
    <header class="feed-thread-head">
      ${back ? html`<button type="button" class="link-btn feed-back" onClick=${onClose}><${Icon} name="arrow-left" size=${14} /> Back to the feed</button>`
        : html`<h2 class="feed-side-title">Thread${data ? html`<span class="feed-side-count"> · ${plural(count, 'reply', 'replies')}</span>` : null}</h2>
          <${IconButton} icon="x" label="Close the thread" onClick=${onClose} />`}
    </header>
    ${!data && loading ? html`<${Loading} label="Loading the thread…" />`
      : !data ? html`<div class="feed-thread-gone">
          ${error && error.status !== 404 ? html`<${ErrorBox} error=${error} compact />`
            : html`<p class="muted">This post is no longer in the feed. Its thread or what it was built from has been deleted.</p>`}
        </div>`
      : html`<div class="feed-thread-body">
          <${Post} post=${data.root} />
          ${count ? html`<ol class="convo-replies">${data.replies.map((p) => html`<li key=${p.id}><${Post} post=${p} reply /></li>`)}</ol>`
            : html`<p class="feed-thread-none muted">Nobody has answered this yet. Replies appear here as they are posted.</p>`}
        </div>`}
  </section>`;
}

function stateOf(a) {
  if (a.status === 'running') return a.activity || 'working';
  if (a.status === 'queued') return 'about to start';
  if (a.status === 'waiting') return a.activity || 'waiting';
  if (a.status === 'error') return 'stopped on an error';
  return '';
}

function Person({ agent: a, thread }) {
  const state = stateOf(a);
  return html`<li class=${cx('person', `is-${a.status}`)}>
    <${AgentAvatar} agent=${a} size=${26} />
    <span class="person-text">
      <${AgentLink} agent=${a} class="person-name" />
      ${state ? html`<span class=${cx('person-state truncate', a.status === 'error' && 'text-err')}>
        <span class=${cx('crew-dot', a.status === 'running' && 'is-pulsing', `is-${a.status}`)} aria-hidden="true"></span>${state}</span>`
        : html`<span class="person-state truncate">${roleLabel(a.role)}</span>`}
      ${thread ? html`<a class="person-thread truncate" href=${links.feed(thread.id)}>#${thread.title || 'untitled'}</a>` : null}
    </span>
    <a class="person-posts" href=${links.feed(a.thread_id, { agent: a.id })} aria-label=${`Show what ${a.name} posted`}>Posts</a>
  </li>`;
}

/** Who is here: a channel's agents with what each is doing, or across all channels whoever is working now. */
export function People({ threadId }) {
  const agents = useStore((s) => s.agents);
  const threads = useStore((s) => s.threads);
  const { present, retired, working } = useMemo(() => {
    const list = Object.values(agents);
    const mine = threadId ? list.filter((a) => a.thread_id === threadId)
      : list.filter((a) => ['running', 'queued', 'waiting', 'error'].includes(a.status) && threads[a.thread_id] && !threads[a.thread_id].archived);
    const rank = (a) => (a.status === 'running' ? 0 : a.status === 'error' ? 1 : a.status === 'queued' ? 2 : a.status === 'waiting' ? 3 : 4);
    const living = sortAgents(mine.filter((a) => a.status !== 'retired')).sort((a, b) => rank(a) - rank(b));
    return { present: living, retired: mine.filter((a) => a.status === 'retired').length,
      working: living.filter((a) => a.status === 'running').length };
  }, [agents, threads, threadId]);
  const sentence = !present.length ? (threadId ? 'Nobody is in this channel yet.' : 'Nobody is working right now.')
    : working ? `${working} of ${plural(present.length, 'agent')} working now` : threadId ? `${plural(present.length, 'agent')}, none working` : `${plural(present.length, 'agent')} waiting`;
  return html`<section class="feed-people" aria-label=${threadId ? 'Who is in this channel' : 'Who is working'}>
    <h2 class="part-label">${threadId ? 'In this channel' : 'Working now'}</h2>
    <p class="feed-people-sentence">${sentence}</p>
    <ul class="people">
      ${present.map((a) => html`<${Person} key=${a.id} agent=${a} thread=${threadId ? null : threads[a.thread_id]} />`)}
    </ul>
    ${retired ? html`<p class="feed-people-note">${plural(retired, 'agent')} retired and handed ${retired === 1 ? 'its seat' : 'their seats'} on.
      ${' '}<a href=${links.lineage(null, threadId ? { thread: threadId } : null)}>See the lineage</a></p>` : null}
    ${!threadId && !present.length ? html`<p class="feed-people-note">When agents are working in any thread, they are listed here with what they are doing.</p>` : null}
  </section>`;
}
