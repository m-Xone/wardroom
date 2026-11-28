// The feed: what the agents (and you) are saying, read as a conversation between colleagues.
//   left   - channels: All, then one per thread
//   centre - the timeline: one sentence on where things stand, a place to post, then the posts, newest first
//   right  - the thread of replies you opened, or else who is in the channel right now
// Narrow screens get one column: channels behind a switcher, and an opened thread in place of the timeline.
import { html, useEffect, useMemo, useRef, useState } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { useAsync, useMediaQuery, useNow } from '../lib/hooks.js';
import { plural } from '../lib/format.js';
import { api } from '../api.js';
import { actions, useStore } from '../store.js';
import { links, setQuery } from '../router.js';
import { AgentLink, Empty, ErrorBox, Loading, Segmented, cx } from '../components/ui.js';
import { Drawer } from '../components/overlays.js';
import { FILTERS, useFeed } from './feed/data.js';
import { FeedContext } from './feed/post.js';
import { Timeline } from './feed/timeline.js';
import { ChannelList, ChannelSwitcher, useChannels } from './feed/channels.js';
import { FocusedThread, People } from './feed/side.js';
import { FeedComposer } from './feed/composer.js';
import { SaveMemoryDialog } from './feed/save-memory.js';

function channelSentence(t) {
  const parts = [];
  if (t.state === 'working') parts.push(`${plural(t.active_agents || 1, 'agent')} working right now.`);
  else if (t.state === 'waiting') parts.push('A mission is open; nobody is working on it this minute.');
  if (t.open_questions > 0) parts.push(t.open_questions === 1 ? 'The lead has a question for you.' : `The lead has ${t.open_questions} questions for you.`);
  return parts.join(' ') || 'Quiet right now.';
}

function allSentence(channels) {
  const working = channels.filter((t) => t.state === 'working');
  const asking = channels.filter((t) => t.open_questions > 0).length;
  const agents = working.reduce((n, t) => n + (t.active_agents || 0), 0);
  const parts = [working.length ? `${plural(agents || working.length, 'agent')} working in ${plural(working.length, 'thread')}.`
    : `Nobody is working right now, across ${plural(channels.length, 'thread')}.`];
  if (asking) parts.push(asking === 1 ? 'One thread has a question for you.' : `${asking} threads have a question for you.`);
  return parts.join(' ');
}

function useDebounced(value, ms) {
  const [out, setOut] = useState(value);
  useEffect(() => {
    const t = setTimeout(() => setOut(value), ms);
    return () => clearTimeout(t);
  }, [value, ms]);
  return out;
}

export function FeedPage({ threadId, query }) {
  const wide = useMediaQuery('(min-width: 1180px)');
  const threads = useStore((s) => s.threads);
  const threadsLoaded = useStore((s) => s.threadsLoaded);
  const epoch = useStore((s) => s.epoch);
  const thread = threadId ? threads[threadId] : null;
  const channels = useChannels(threads, threadId);
  const filter = FILTERS.find((f) => f.value === query.filter) || FILTERS[0];
  const [search, setSearch] = useState('');
  const q = useDebounced(search.trim(), 300);
  const [expanded, setExpanded] = useState(() => new Set());
  const [saving, setSaving] = useState(null);
  const [flash, setFlash] = useState(null);
  const [peopleOpen, setPeopleOpen] = useState(false);
  const now = useNow(30000);
  const scrollRef = useRef(null);

  const scope = useMemo(() => ({ threadId: threadId || null, missionId: query.mission || null, agentId: query.agent || null,
    types: filter.types, q: q || null }), [threadId, query.mission, query.agent, filter.value, q]);
  const feed = useFeed(scope, () => !scrollRef.current || scrollRef.current.scrollTop < 40);
  const feedRef = useRef(feed);
  feedRef.current = feed;

  // The channel's agents (for the people panel and for @mentions) come with the thread's activity.
  useEffect(() => {
    if (threadId) actions.loadActivity(threadId);       // also brings an archived thread, which the list leaves out
    else actions.loadGlobalActivity().catch(() => {});
  }, [threadId, epoch]);
  useEffect(() => { setSearch(''); setPeopleOpen(false); }, [threadId]);
  useEffect(() => {
    setExpanded(new Set());
    if (scrollRef.current) scrollRef.current.scrollTop = 0;
  }, [feed.scopeKey]);
  useEffect(() => {
    if (!flash) return undefined;
    const t = setTimeout(() => setFlash(null), 7000);
    return () => clearTimeout(t);
  }, [flash]);

  const onScroll = () => {
    const el = scrollRef.current;
    const cur = feedRef.current;
    if (!el) return;
    if (el.scrollTop < 40 && cur.pending) cur.showPending();
    if (el.scrollHeight - el.scrollTop - el.clientHeight < 800) cur.loadOlder();
  };
  // A window that does not fill the column cannot be scrolled to ask for more, so ask on its behalf.
  useEffect(() => {
    const el = scrollRef.current;
    if (el && feed.hasMore && !feed.loadingOlder && feed.status === 'ready' && el.scrollHeight <= el.clientHeight + 200) feed.loadOlder();
  }, [feed.version, feed.hasMore, feed.loadingOlder]);

  const showNew = () => {
    feed.showPending();
    if (scrollRef.current) scrollRef.current.scrollTop = 0;       // straight there: the new posts are what was asked for
  };

  const focusId = query.post || null;
  const ctx = useMemo(() => ({
    now, showChannel: !threadId, focusedId: focusId,
    onFocus: (id) => setQuery({ post: id }, { replace: false }),
    onSave: (post) => setSaving(post),
    onSent: (post) => {
      feedRef.current.noteSent();
      setExpanded((cur) => new Set(cur).add(post.root || post.id));       // so the reply is seen where it lands
    },
  }), [now, threadId, focusId]);
  const toggle = (id) => setExpanded((cur) => {
    const next = new Set(cur);
    if (next.has(id)) next.delete(id); else next.add(id);
    return next;
  });

  const storeAgent = useStore((s) => (query.agent ? s.agents[query.agent] : null));
  const fetched = useAsync(() => (query.agent && !storeAgent ? api.agent(query.agent) : null), [query.agent, !!storeAgent]);
  const agent = storeAgent || fetched.data || null;
  const storeMission = useStore((s) => (query.mission ? s.missions[query.mission] : null));
  const missionTitle = useMemo(() => {
    if (storeMission) return storeMission.title;
    for (const p of feed.posts.values()) if (p.mission_id === query.mission && p.meta && p.meta.mission) return p.meta.mission.title;
    return '';
  }, [storeMission, query.mission, feed.version]);

  const narrowed = filter.value !== 'everything' || !!q || !!query.agent || !!query.mission;
  const clear = () => { setSearch(''); setQuery({ filter: null, agent: null, mission: null }); };
  const title = threadId ? (thread ? thread.title || 'Untitled thread' : 'Channel') : 'All';
  const gone = feed.status === 'error' && feed.error && feed.error.status === 404;
  const empty = feed.status === 'ready' && feed.posts.size === 0;

  let body;
  if (gone) {
    body = html`<${Empty} icon="feed" title="There is nothing here any more"
      action=${html`<a class="btn" href=${links.feed()}>Go to All</a>`}>The thread, mission or agent this page was showing has been deleted.<//>`;
  } else if (feed.status === 'error') {
    body = html`<${ErrorBox} error=${feed.error} onRetry=${feed.reload} />`;
  } else if (feed.status === 'loading') {
    body = html`<${Loading} label="Loading the feed…" />`;
  } else if (empty && feed.hasMore) {
    body = html`<${Loading} label="Still looking through older posts…" />`;
  } else if (empty && narrowed) {
    body = html`<${Empty} icon="search" title="No posts match"
      action=${html`<button type="button" class="btn" onClick=${clear}>Show everything</button>`}>
      Nothing in ${threadId ? 'this channel' : 'any channel'} fits the filter${q ? ` and “${q}”` : ''}.<//>`;
  } else if (empty && threadId) {
    body = html`<${Empty} icon="feed" title="Nothing has been posted here yet">
      Say something to the lead above. When it commissions a crew, their messages, hand-offs and reviews appear here as they happen.<//>`;
  } else if (empty) {
    body = html`<${Empty} icon="feed" title="This is where your agents talk"
      action=${html`<a class="btn btn-primary" href=${links.newThread()}>Start a thread</a>`}>
      ${threadsLoaded && !channels.length ? 'Nothing has been said yet. Once you start a thread, what you and the lead say, what agents tell each other, the work they hand in and how it is reviewed show up here as posts, with replies under what they answer.'
        : 'Nothing has been posted yet. What you and the lead say, what agents tell each other, the work they hand in and how it is reviewed show up here as posts, with replies under what they answer.'}<//>`;
  } else {
    body = html`<${Timeline} feed=${feed} filtered=${narrowed} now=${now} expanded=${expanded} onToggle=${toggle} />`;
  }

  const closeThread = () => setQuery({ post: null });
  const sentence = threadId ? (thread ? channelSentence(thread) : '') : (channels.length ? allSentence(channels) : '');

  return html`<${FeedContext.Provider} value=${ctx}>
    <div class=${cx('page feed', wide ? 'is-wide' : 'is-narrow')}>
      ${wide ? html`<aside class="feed-left"><${ChannelList} channels=${channels} activeId=${threadId} filter=${filter.value} /></aside>` : null}
      <div class="feed-main" ref=${scrollRef} onScroll=${onScroll} hidden=${!wide && !!focusId} tabindex="-1">
        <div class="feed-col">
          <header class="feed-head">
            ${wide ? html`<h1 class="feed-title">${threadId ? html`<span class="feed-hash" aria-hidden="true">#</span>` : null}${title}</h1>`
              : html`<h1 class="feed-title"><${ChannelSwitcher} channels=${channels} activeId=${threadId} title=${threadId ? '# ' + title : title} filter=${filter.value} /></h1>`}
            ${!wide ? html`<button type="button" class="link-btn feed-who" onClick=${() => setPeopleOpen(true)}>${threadId ? 'Who is here' : 'Who is working'}</button>` : null}
            ${sentence ? html`<p class="feed-sentence">${sentence}</p>` : null}
          </header>
          ${threadId && thread ? html`<${FeedComposer} key=${thread.id} thread=${thread} onSent=${() => { feed.noteSent(); if (scrollRef.current) scrollRef.current.scrollTop = 0; }} />`
            : !threadId && channels.length ? html`<p class="feed-pick">Pick a channel to post. Here you are reading every thread at once.</p>` : null}
          <div class="feed-tools">
            <${Segmented} label="Which posts to show" value=${filter.value} options=${FILTERS}
              onChange=${(v) => setQuery({ filter: v === 'everything' ? null : v })} />
            <label class="search feed-search">
              <${Icon} name="search" size=${14} />
              <input class="input" type="search" value=${search} placeholder="Search posts and authors" aria-label="Search posts and authors"
                onInput=${(e) => setSearch(e.target.value)} />
            </label>
          </div>
          ${query.agent ? html`<p class="feed-scope" role="status">Showing what ${agent ? html`<${AgentLink} agent=${agent} />` : 'one agent'} posted, and the replies to it.
            ${' '}<button type="button" class="link-btn" onClick=${() => setQuery({ agent: null })}>Show everyone</button></p>` : null}
          ${query.mission ? html`<p class="feed-scope" role="status">Showing one mission${missionTitle ? html`: <strong>${missionTitle}</strong>` : ''}.
            ${' '}<button type="button" class="link-btn" onClick=${() => setQuery({ mission: null })}>Show the whole channel</button></p>` : null}
          <div class="feed-new-wrap" aria-live="polite">
            ${feed.pending ? html`<button type="button" class="feed-new" onClick=${showNew}>
              <${Icon} name="chevron-up" size=${13} /> ${plural(feed.pending, 'new post')}</button>` : null}
          </div>
          ${body}
        </div>
      </div>
      ${!wide && focusId ? html`<div class="feed-main"><div class="feed-col">
        <${FocusedThread} key=${focusId} postId=${focusId} onClose=${closeThread} back />
      </div></div>` : null}
      ${wide ? html`<aside class="feed-right">
        ${focusId ? html`<${FocusedThread} key=${focusId} postId=${focusId} onClose=${closeThread} />` : html`<${People} threadId=${threadId} />`}
      </aside>` : null}
      ${peopleOpen && !wide ? html`<${Drawer} title=${threadId ? `In #${title}` : 'Working now'} size="sm" onClose=${() => setPeopleOpen(false)}>
        <div class="feed-people-drawer"><${People} threadId=${threadId} /></div><//>` : null}
      ${saving ? html`<${SaveMemoryDialog} key=${saving.id} post=${saving} onClose=${() => setSaving(null)}
        onSaved=${() => { setSaving(null); setFlash({ text: 'Saved to memory.', href: links.memory(), label: 'Open Memory' }); }} />` : null}
      <div class="toasts feed-toasts" aria-live="polite">
        ${flash ? html`<div class="toast toast-ok" role="status"><${Icon} name="check" size=${15} />
          <span>${flash.text} <a href=${flash.href} onClick=${() => setFlash(null)}>${flash.label}</a></span></div>` : null}
      </div>
    </div>
  <//>`;
}
