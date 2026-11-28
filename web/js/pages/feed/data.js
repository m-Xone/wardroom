// The feed's data: one window of posts for a scope (a channel, a filter, a search), kept current from the
// live stream. Posts are held by id, so anything the server sends again simply replaces what is there.
//
//   posts    what matches the scope and is on screen
//   context  posts needed to draw those (the top of each thread, parents, first replies) that are not in the window
//   pending  new posts that arrived while the reader was scrolled down: shown when they ask for them
import { useCallback, useEffect, useReducer, useRef } from '../../lib/preact.js';
import { api } from '../../api.js';
import { onLiveEvent, useStore } from '../../store.js';

const PAGE = 60;
const SETTLE_MS = 400;          // how long to let a burst of events gather before asking the server once
const OWN_POST_MS = 15000;      // after sending something, your own post is shown at once wherever you are

export const FILTERS = [
  { value: 'everything', label: 'Everything', types: null },
  { value: 'conversations', label: 'Conversations', types: ['message', 'conversation', 'question'] },
  { value: 'work', label: 'Work', types: ['handoff', 'review', 'mission'] },
  { value: 'lineage', label: 'Lineage', types: ['succession', 'legacy'] },
];

// Events that can create a post or change one that is showing.
const LIVE = new Set(['bus.message', 'message.created', 'message.updated', 'task.updated', 'mission.created',
  'mission.updated', 'agent.updated', 'memory.changed', 'thread.deleted']);

/** Posts sort by time, then id. Timestamps are fixed-width, so one string compares the same way. */
export const postKey = (p) => `${p.ts}|${p.id}`;

function query(scope, extra) {
  return { thread_id: scope.threadId, mission_id: scope.missionId, agent_id: scope.agentId,
    types: scope.types ? scope.types.join(',') : undefined, q: scope.q || undefined, ...extra };
}

function fresh(key, scope) {
  return { key, scope, posts: new Map(), context: new Map(), pending: new Map(), order: new Map(), newest: null, oldest: null,
    hasMore: false, status: 'loading', error: null, loadingOlder: false, dirty: new Set(), timer: null,
    syncing: false, again: false, showOwnUntil: 0 };
}

/** Put a post wherever this window already holds it; otherwise keep it as context. */
function absorb(st, post, asContext) {
  if (st.posts.has(post.id)) st.posts.set(post.id, post);
  else if (st.pending.has(post.id)) st.pending.set(post.id, post);
  else if (asContext || st.context.has(post.id)) st.context.set(post.id, post);
}

/**
 * Where a conversation sits in the timeline: at its latest activity that the reader has been shown from the top.
 * A reply that lands while they are reading further down is drawn in place and does not reshuffle the page.
 */
function place(st, post, onlyIfNew) {
  const at = st.order.get(post.root);
  if (at === undefined || (!onlyIfNew && at < postKey(post))) st.order.set(post.root, postKey(post));
}

function forget(st, id) {
  st.posts.delete(id);
  st.pending.delete(id);
  st.context.delete(id);
}

/**
 * scope: {threadId, missionId, agentId, types, q}. atTop: () => boolean, whether the reader is at the top of the
 * timeline (new posts are then shown at once; otherwise they wait in `pending`).
 */
export function useFeed(scope, atTop) {
  const key = JSON.stringify(scope);
  const [version, bump] = useReducer((x) => x + 1, 0);
  const ref = useRef(null);
  if (!ref.current || ref.current.key !== key) {
    if (ref.current) clearTimeout(ref.current.timer);
    ref.current = fresh(key, scope);
  }
  const atTopRef = useRef(atTop);
  atTopRef.current = atTop;
  const epoch = useStore((s) => s.epoch);

  const load = useCallback(async () => {
    const st = ref.current;
    try {
      const res = await api.feed(query(st.scope, { limit: PAGE }));
      if (ref.current !== st) return;
      st.posts = new Map(res.posts.map((p) => [p.id, p]));
      st.context = new Map(res.context.map((p) => [p.id, p]));
      st.pending = new Map();
      st.order = new Map();
      for (const p of res.posts) place(st, p);
      Object.assign(st, { newest: res.newest, oldest: res.oldest, hasMore: res.has_more, status: 'ready', error: null });
    } catch (e) {
      if (ref.current !== st) return;
      // What was on screen stays there through a hiccup; a 404 means the thread (or agent, or mission) is gone.
      Object.assign(st, { status: st.status === 'ready' && e.status !== 404 ? 'ready' : 'error', error: e });
    }
    bump();
    if (st.again) { st.again = false; schedule(); }
  }, []);

  const loadOlder = useCallback(async () => {
    const st = ref.current;
    if (st.loadingOlder || !st.hasMore || !st.oldest || st.status !== 'ready') return;
    st.loadingOlder = true;
    bump();
    try {
      // A search that matches little answers in steps (few or no posts, "there may be more"): keep going a while.
      for (let round = 0, got = 0; round < 6 && st.hasMore && got < 20; round++) {
        const res = await api.feed(query(st.scope, { before: st.oldest, limit: PAGE }));
        if (ref.current !== st) return;
        for (const p of res.posts) {
          if (!st.posts.has(p.id)) got++;
          st.pending.delete(p.id);
          st.context.delete(p.id);
          st.posts.set(p.id, p);
          place(st, p);
        }
        for (const p of res.context) absorb(st, p, true);
        st.oldest = res.oldest || st.oldest;
        st.hasMore = res.has_more;
      }
      st.error = null;
    } catch (e) {
      if (ref.current === st) st.error = e;
    } finally {
      if (ref.current === st) { st.loadingOlder = false; bump(); }
    }
  }, []);

  const sync = useCallback(async () => {
    const st = ref.current;
    if (st.status === 'error') return;               // nothing on screen to keep current; Retry, or a reconnect, loads again
    if (st.syncing || st.status === 'loading') { st.again = true; return; }
    if (!st.newest) { st.dirty = new Set(); await load(); return; }       // nothing on screen yet: start over
    st.syncing = true;
    const dirty = st.dirty;
    st.dirty = new Set();
    try {
      const arrived = [];
      for (let round = 0; round < 20; round++) {
        const res = await api.feed(query(st.scope, { after: st.newest, limit: PAGE }));
        if (ref.current !== st) return;
        arrived.push(...res.posts);
        for (const p of res.context) absorb(st, p, true);
        st.newest = res.newest || st.newest;
        if (!res.has_more) break;
      }
      const top = atTopRef.current ? atTopRef.current() : true;
      for (const p of arrived) {
        const own = p.author && p.author.kind === 'user' && Date.now() < st.showOwnUntil;
        if (st.posts.has(p.id) || st.pending.has(p.id)) absorb(st, p);
        else if (top || own) { st.context.delete(p.id); st.posts.set(p.id, p); place(st, p, !top); }
        else st.pending.set(p.id, p);
        if (p.reply_to) dirty.add(p.reply_to);       // what it answers now has one more reply
        if (p.root !== p.id) dirty.add(p.root);
      }
      const held = [...dirty].filter((id) => st.posts.has(id) || st.pending.has(id) || st.context.has(id));
      for (let i = 0; i < held.length; i += 60) {
        const part = held.slice(i, i + 60);
        const res = await api.feed({ ids: part.join(',') });
        if (ref.current !== st) return;
        const back = new Map(res.posts.map((p) => [p.id, p]));
        for (const id of part) {
          if (back.has(id)) absorb(st, back.get(id));
          else forget(st, id);                       // it is no longer a post (its source was deleted)
        }
        for (const p of res.context) absorb(st, p);
      }
      st.error = null;
    } catch (e) {
      if (e && e.status === 404) {
        Object.assign(st, { status: 'error', error: e });       // what this view was of has been deleted
      } else {
        for (const id of dirty) st.dirty.add(id);    // keep what was to be refreshed, and try again shortly
        setTimeout(() => { if (ref.current === st) schedule(); }, 3000);
      }
    } finally {
      st.syncing = false;
      if (ref.current === st) {
        bump();
        if (st.again) { st.again = false; schedule(); }
      }
    }
  }, []);

  const schedule = useCallback(() => {
    const st = ref.current;
    if (st.timer) return;
    st.timer = setTimeout(() => { st.timer = null; if (ref.current === st) sync(); }, SETTLE_MS);
  }, []);

  useEffect(() => { load(); }, [key, epoch]);

  useEffect(() => {
    const off = onLiveEvent((env) => {
      const st = ref.current;
      const d = env.data || {};
      if (!LIVE.has(env.type)) return;
      if (env.type === 'thread.deleted') {
        for (const map of [st.posts, st.pending, st.context]) for (const [id, p] of map) if (p.thread_id === d.thread_id) map.delete(id);
        // The channel being read is itself gone: the page says so (as it would had the server answered 404).
        if (st.scope.threadId === d.thread_id) Object.assign(st, { status: 'error', error: { status: 404, message: 'This thread was deleted.' }, hasMore: false });
        bump();
        return;
      }
      if (st.scope.threadId && env.thread_id && env.thread_id !== st.scope.threadId) return;
      if (env.type === 'agent.updated' && !(d.agent && d.agent.status === 'retired')) return;
      if (env.type === 'message.updated' && d.message) {
        // A question was answered: show that at once, the reply count follows with the refresh.
        for (const map of [st.posts, st.pending, st.context]) {
          const p = map.get(d.message.id);
          if (p && p.type === 'question') map.set(p.id, { ...p, meta: { ...p.meta, question: d.message } });
        }
        st.dirty.add(d.message.id);
        bump();
      } else if (env.type === 'task.updated' && d.task) {
        for (const map of [st.posts, st.pending, st.context]) {
          for (const id of map.keys()) if (id === d.task.id || id.startsWith(d.task.id + '#')) st.dirty.add(id);
        }
      } else if ((env.type === 'mission.updated' || env.type === 'mission.created') && d.mission) {
        st.dirty.add(`${d.mission.id}#start`);
        st.dirty.add(`${d.mission.id}#end`);
      } else if (env.type === 'bus.message' && d.message && d.message.reply_to) {
        st.dirty.add(d.message.reply_to);
      } else if (env.type === 'memory.changed' && d.memory && d.memory.author && d.memory.author.agent_id) {
        // An agent may leave lessons more than once; each time is a post of its own ("<agent>#legacy.<n>").
        const mine = `${d.memory.author.agent_id}#legacy`;
        for (const map of [st.posts, st.pending, st.context]) for (const id of map.keys()) if (id.startsWith(mine)) st.dirty.add(id);
      }
      schedule();
    });
    return () => { off(); clearTimeout(ref.current.timer); ref.current.timer = null; };
  }, []);

  const st = ref.current;
  return {
    version, scopeKey: key, posts: st.posts, context: st.context, order: st.order, pending: st.pending.size, status: st.status, error: st.error,
    hasMore: st.hasMore, loadingOlder: st.loadingOlder, loadOlder, reload: load,
    /** Show the posts that were held back while the reader was scrolled down. */
    showPending() {
      const cur = ref.current;
      for (const [id, p] of cur.pending) { cur.context.delete(id); cur.posts.set(id, p); place(cur, p); }
      cur.pending = new Map();
      bump();
    },
    /** The reader just sent something: their post should appear without waiting to be asked for. */
    noteSent() { ref.current.showOwnUntil = Date.now() + OWN_POST_MS; schedule(); },
  };
}

/** The whole thread of replies one post belongs to, refetched as replies arrive. */
export function useThread(postId) {
  const [state, set] = useReducer((s, patch) => ({ ...s, ...patch }), { id: null, data: null, error: null });
  const ref = useRef({ id: postId, timer: null });
  ref.current.id = postId;
  const fetchNow = useCallback(async () => {
    const id = ref.current.id;
    if (!id) return;
    try {
      const data = await api.feedThread(id);
      if (ref.current.id === id) set({ id, data, error: null });
    } catch (e) {
      if (ref.current.id === id) set({ id, data: e.status === 404 ? null : undefined, error: e });
    }
  }, []);
  const epoch = useStore((s) => s.epoch);
  useEffect(() => { fetchNow(); }, [postId, epoch]);
  useEffect(() => {
    const off = onLiveEvent((env) => {
      if (!LIVE.has(env.type) || (env.type === 'agent.updated' && !(env.data && env.data.agent && env.data.agent.status === 'retired'))) return;
      if (ref.current.timer) return;
      ref.current.timer = setTimeout(() => { ref.current.timer = null; fetchNow(); }, SETTLE_MS + 100);
    });
    return () => { off(); clearTimeout(ref.current.timer); ref.current.timer = null; };
  }, []);
  const mine = state.id === postId;
  return { data: mine ? state.data : null, error: mine ? state.error : null, loading: !mine || (!state.data && !state.error) };
}
