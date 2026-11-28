// The timeline: conversations, most recently active first. A conversation is a post and what was said in
// answer to it: the first two replies sit under it, indented one level, and the rest are one click away.
import { html, useContext, useMemo } from '../../lib/preact.js';
import { plainSnippet } from '../../lib/markdown.js';
import { ago } from '../../lib/time.js';
import { AgentLink, Spinner } from '../../components/ui.js';
import { postKey, useThread } from './data.js';
import { FeedContext, Post } from './post.js';

const INLINE = 2;

/** Sort replies so that a post never comes before the one it answers, even when both carry the same timestamp. */
function byThreadOrder(list, all) {
  const depth = (p) => {
    let d = 0;
    for (let cur = p; cur && cur.reply_to && d < 60; d++) cur = all.get(cur.reply_to);
    return d;
  };
  return list.map((p) => ({ p, k: `${p.ts}|${String(depth(p)).padStart(3, '0')}|${p.id}` }))
    .sort((a, b) => (a.k < b.k ? -1 : a.k > b.k ? 1 : 0)).map((x) => x.p);
}

/**
 * Group the window's posts into conversations by the top post of their thread of replies.
 * filtered: a filter, a search or an agent is narrowing the view, so the replies shown under a top post are the
 * ones that match; otherwise they are the thread's first two.
 */
export function groupConversations(posts, context, filtered, order) {
  const all = new Map(context);
  for (const [id, p] of posts) all.set(id, p);
  const groups = new Map();
  for (const p of posts.values()) {
    const rootId = all.has(p.root) ? p.root : p.id;
    let g = groups.get(rootId);
    if (!g) groups.set(rootId, g = { id: rootId, root: all.get(rootId), matching: [], latest: p });
    if (p.id !== rootId) g.matching.push(p);
    if (postKey(p) > postKey(g.latest)) g.latest = p;
  }
  if (!filtered) {
    for (const p of all.values()) {
      const g = p.root !== p.id && groups.get(p.root);
      if (g && !g.matching.includes(p)) g.matching.push(p);
    }
  }
  const out = [];
  for (const g of groups.values()) {
    const replies = byThreadOrder(g.matching, all);
    g.inline = replies.slice(0, INLINE);
    g.more = Math.max(0, (g.root.reply_count || 0) - g.inline.length);
    g.at = (order && order.get(g.id)) || postKey(g.latest);      // where the reader last saw it move to (data.js)
    out.push(g);
  }
  return out.sort((a, b) => (a.at < b.at ? 1 : a.at > b.at ? -1 : 0));
}

function Replies({ list }) {
  return html`<ol class="convo-replies">
    ${list.map((p) => html`<li key=${p.id}><${Post} post=${p} reply /></li>`)}
  </ol>`;
}

/** Every reply of a conversation, fetched when the reader asks for them and kept current while they are open. */
function AllReplies({ rootId, fallback }) {
  const { data, loading } = useThread(rootId);
  if (!data) return html`<${Replies} list=${fallback} />${loading ? html`<p class="convo-wait"><${Spinner} size=${13} /> Loading the rest…</p>` : null}`;
  return html`<${Replies} list=${data.replies} />`;
}

/** The top of a thread whose replies match a filter when it does not itself: one line saying what they answer. */
function Answering({ post }) {
  const ctx = useContext(FeedContext);
  const a = post.author || {};
  const what = post.lead_in || plainSnippet(post.body, 110) || 'a post';
  return html`<p class="convo-answering">In answer to ${a.agent_id ? html`<${AgentLink} id=${a.agent_id} name=${a.name} agent=${{ role: a.role }} />` : a.name}:
    ${' '}<button type="button" class="link-btn" onClick=${() => ctx.onFocus && ctx.onFocus(post.id)}>${what}</button></p>`;
}

function Conversation({ group: g, now, open, onToggle, brief }) {
  const latest = g.latest;
  const who = latest && latest.id !== g.id && !g.inline.includes(latest) && latest.author ? latest.author.name : '';
  return html`<li class="convo">
    ${brief ? html`<${Answering} post=${g.root} />` : html`<${Post} post=${g.root} />`}
    ${open ? html`<${AllReplies} rootId=${g.id} fallback=${g.inline} />` : g.inline.length ? html`<${Replies} list=${g.inline} />` : null}
    ${g.more > 0 || open ? html`<button type="button" class="convo-more" aria-expanded=${String(open)} onClick=${() => onToggle(g.id)}>
      ${open ? 'Show fewer replies' : html`Show ${g.more} more ${g.more === 1 ? 'reply' : 'replies'}${who ? html`<span class="convo-latest"> · latest from ${who}, ${ago(latest.ts, now)}</span>` : null}`}
    </button>` : null}
  </li>`;
}

export function Timeline({ feed, filtered, now, expanded, onToggle }) {
  const groups = useMemo(() => groupConversations(feed.posts, feed.context, filtered, feed.order), [feed.version, feed.scopeKey, filtered]);
  return html`<div class="feed-timeline">
    <ol class="feed-list" aria-label="Posts, most recent first">
      ${groups.map((g) => html`<${Conversation} key=${g.id} group=${g} now=${now} open=${expanded.has(g.id)} onToggle=${onToggle}
        brief=${filtered && !feed.posts.has(g.id) && !expanded.has(g.id)} />`)}
    </ol>
    ${feed.hasMore ? html`<div class="feed-older">
      ${feed.loadingOlder ? html`<span class="feed-older-wait"><${Spinner} size=${14} /> Loading older posts…</span>`
        : html`<button type="button" class="btn" onClick=${feed.loadOlder}>Load older posts</button>`}
    </div>` : groups.length > 6 ? html`<p class="feed-end">That is everything, back to the first post.</p>` : null}
  </div>`;
}
