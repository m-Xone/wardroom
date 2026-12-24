// Client-side state: one mutable root object whose top-level slices are replaced
// immutably, a batched notifier, and a single EventSource feeding it.
import { useEffect, useReducer, useRef } from './lib/preact.js';
import { api, signedInAs, eventsUrl } from './api.js';

const LIVE_BLOCK_MAX = 24000;     // chars kept per streaming block
const BUS_MAX = 600;              // bus messages kept per thread
const SB_EXEC_MAX = 120;          // command runs kept per sandbox
const SB_CHARS_MAX = 200000;      // output chars kept per sandbox
const TRANSCRIPT_PAGE = 100;

export const state = {
  conn: 'connecting',             // connecting | open | down
  epoch: 0,                       // bumps on every SSE (re)connect after the first → pages refetch
  settings: null,
  settingsError: null,
  threads: {},                    // id → Thread
  threadsLoaded: false,
  threadsError: null,
  archivedLoaded: false,
  messages: {},                   // threadId → Message[] (ascending seq)
  agents: {},                     // id → Agent
  missions: {},                   // id → Mission
  tasks: {},                      // id → Task
  bus: {},                        // threadId → BusMessage[]
  requests: {},                   // id → work one thread asked of another
  goals: null,                    // id → Goal; null until loaded
  namespaces: null,               // the namespaces you are in, the private one first; null until loaded
  sandboxes: {},                  // id → Sandbox
  sbOutput: {},                   // sandboxId → [{exec_id, agent_id, command, text, done, exit_code}]
  usage: {},                      // threadId → Usage (as last fetched)
  activityLoaded: {},             // threadId → true | {error}
  global: null,                   // last GET /activity payload (usage_today, queue_depth, threads)
  live: {},                       // agentId → {turn, blocks: [{index, kind, name, text}]}
  tail: {},                       // agentId → {kind, name, text} last committed output (for cards)
  turnStart: {},                  // agentId → ISO time the turn it is in began (agent.turn_started, GET /activity/turns)
  transcripts: {},                // agentId → {items, hasMore, loading, error}
  memoryVersion: 0,
  lineageVersion: 0,              // bumps on lineage.changed → lineage views refetch
  egressVersion: 0,               // bumps on egress.event → blocked-request views refetch
  appsVersion: 0,
  watchVersion: 0,                // bumps on watch.changed → the Watch page refetches
  schedVersion: {},               // threadId → n
  decisionVersion: {},            // threadId → n
  attention: null,                // last GET /attention: {items, count, threads: {threadId → n}}; null until first loaded
};

// ---- subscriptions -----------------------------------------------------
const listeners = new Set();
let scheduled = false;

function flush() {
  scheduled = false;
  for (const l of Array.from(listeners)) l();
}

function notify() {
  if (scheduled) return;
  scheduled = true;
  setTimeout(flush, 30); // coalesce bursts of deltas into ~30 fps renders
}

function set(patch) {
  Object.assign(state, patch);
  notify();
}

function shallowEqual(a, b) {
  if (Object.is(a, b)) return true;
  if (typeof a !== 'object' || typeof b !== 'object' || !a || !b) return false;
  if (Array.isArray(a) !== Array.isArray(b)) return false;
  if (Array.isArray(a)) {
    if (a.length !== b.length) return false;
    for (let i = 0; i < a.length; i++) if (!Object.is(a[i], b[i])) return false;
    return true;
  }
  const ka = Object.keys(a);
  if (ka.length !== Object.keys(b).length) return false;
  for (const k of ka) if (!Object.is(a[k], b[k])) return false;
  return true;
}

/** Subscribe a component to a slice of state; re-renders only when the slice changes (shallow). */
export function useStore(selector) {
  const [, force] = useReducer((x) => x + 1, 0);
  const value = selector(state);
  const ref = useRef(null);
  ref.current = { selector, value };
  useEffect(() => {
    const l = () => {
      const next = ref.current.selector(state);
      if (!shallowEqual(next, ref.current.value)) force();
    };
    listeners.add(l);
    l();
    return () => listeners.delete(l);
  }, []);
  return value;
}

// ---- reducers ----------------------------------------------------------
function upsert(slice, obj) {
  if (!obj || !obj.id) return;
  set({ [slice]: { ...state[slice], [obj.id]: obj } });
}

function removeKey(slice, id) {
  if (!(id in state[slice])) return;
  const next = { ...state[slice] };
  delete next[id];
  set({ [slice]: next });
}

function addMessage(m) {
  if (!m) return;
  const list = state.messages[m.thread_id];
  if (!list) return; // conversation not loaded; thread.updated carries the preview
  if (list.some((x) => x.id === m.id)) return;
  const next = list.concat(m).sort((a, b) => a.seq - b.seq);
  set({ messages: { ...state.messages, [m.thread_id]: next } });
  // The lead's streamed text has now become a real message; drop the live copy.
  if (m.role === 'agent' && m.agent_id && state.live[m.agent_id]) clearLive(m.agent_id);
}

/** A message changed after it was posted (a question was answered). */
function updateMessage(m) {
  if (!m) return;
  const list = state.messages[m.thread_id];
  if (!list || !list.some((x) => x.id === m.id)) return;
  set({ messages: { ...state.messages, [m.thread_id]: list.map((x) => (x.id === m.id ? m : x)) } });
}

function clearLive(agentId) {
  if (!state.live[agentId]) return;
  const next = { ...state.live };
  delete next[agentId];
  set({ live: next });
}

function appendDelta(d) {
  if (!d || !d.agent_id || typeof d.text !== 'string') return;
  const cur = state.live[d.agent_id];
  let blocks = cur && cur.turn === d.turn ? cur.blocks.slice() : [];
  const index = d.index == null ? 0 : d.index;
  const i = blocks.findIndex((b) => b.index === index);
  if (i === -1) {
    blocks.push({ index, kind: d.kind || 'text', name: d.name || null, text: d.text });
    blocks.sort((a, b) => a.index - b.index);
  } else {
    let text = blocks[i].text + d.text;
    if (text.length > LIVE_BLOCK_MAX) text = text.slice(text.length - LIVE_BLOCK_MAX);
    blocks[i] = { ...blocks[i], name: blocks[i].name || d.name || null, text };
  }
  set({ live: { ...state.live, [d.agent_id]: { turn: d.turn, blocks } } });
}

function noteTurnStart(agentId, ts) {
  if (agentId && ts && state.turnStart[agentId] !== ts) set({ turnStart: { ...state.turnStart, [agentId]: ts } });
}

function summariseItem(item) {
  const blocks = (item && item.blocks) || [];
  for (let i = blocks.length - 1; i >= 0; i--) {
    const b = blocks[i];
    if (!b) continue;
    if (b.type === 'tool_use' || b.type === 'server_tool') {
      let text = '';
      try { text = JSON.stringify(b.input); } catch (e) { text = ''; }
      return { kind: 'tool_input', name: b.name, text: (text || '').slice(0, 600) };
    }
    if (b.type === 'text' && b.text) return { kind: 'text', name: null, text: b.text.slice(-600) };
    if (b.type === 'tool_result' || b.type === 'server_tool_result') {
      return { kind: b.is_error ? 'tool_error' : 'tool_result', name: b.name || null, text: String(b.text || '').slice(-600) };
    }
    if (b.type === 'thinking' && b.text) return { kind: 'thinking', name: null, text: b.text.slice(-600) };
  }
  return null;
}

function commitStep(agentId, item) {
  if (!agentId || !item) return;
  if (item.role === 'assistant') clearLive(agentId);
  const summary = summariseItem(item);
  if (summary) set({ tail: { ...state.tail, [agentId]: summary } });
  const t = state.transcripts[agentId];
  if (t && !t.items.some((x) => x.seq === item.seq)) {
    set({ transcripts: { ...state.transcripts, [agentId]: { ...t, items: t.items.concat(item) } } });
  }
}

function addBus(m) {
  if (!m) return;
  // One between two threads belongs to both, and its event arrives once for each.
  for (const tid of [m.thread_id, m.other_thread_id]) {
    const list = state.bus[tid] || [];
    if (!tid || list.some((x) => x.id === m.id)) continue;
    let next = list.concat(m);
    if (next.length > BUS_MAX) next = next.slice(next.length - BUS_MAX);
    set({ bus: { ...state.bus, [tid]: next } });
  }
}

function appendSandboxOutput(d) {
  if (!d || !d.sandbox_id) return;
  let runs = (state.sbOutput[d.sandbox_id] || []).slice();
  let i = runs.findIndex((r) => r.exec_id === d.exec_id);
  if (i === -1) {
    runs.push({ exec_id: d.exec_id, agent_id: d.agent_id || null, command: d.command || '', text: '', done: false, exit_code: null });
    i = runs.length - 1;
  }
  const run = { ...runs[i] };
  if (d.command && !run.command) run.command = d.command;
  if (d.text) run.text += d.text;
  if (d.done) {
    run.done = true;
    run.exit_code = d.exit_code == null ? null : d.exit_code;
  }
  runs[i] = run;
  if (runs.length > SB_EXEC_MAX) runs = runs.slice(runs.length - SB_EXEC_MAX);
  let total = runs.reduce((n, r) => n + r.text.length, 0);
  while (total > SB_CHARS_MAX && runs.length > 1) {
    total -= runs[0].text.length;
    runs.shift();
  }
  if (total > SB_CHARS_MAX) {
    const last = runs[runs.length - 1];
    runs[runs.length - 1] = { ...last, text: '[…earlier output trimmed…]\n' + last.text.slice(last.text.length - SB_CHARS_MAX) };
  }
  set({ sbOutput: { ...state.sbOutput, [d.sandbox_id]: runs } });
}

function removeThread(id) {
  removeKey('threads', id);
  const drop = (slice, pred) => {
    const cur = state[slice];
    let changed = false;
    const next = {};
    for (const k of Object.keys(cur)) {
      if (pred(cur[k], k)) changed = true; else next[k] = cur[k];
    }
    if (changed) set({ [slice]: next });
  };
  drop('messages', (_, k) => k === id);
  drop('bus', (_, k) => k === id);
  drop('agents', (a) => a.thread_id === id);
  drop('missions', (m) => m.thread_id === id);
  drop('tasks', (t) => t.thread_id === id);
  drop('sandboxes', (s) => s.thread_id === id);
}

// ---- attention ---------------------------------------------------------
// Where the user is needed (GET /attention) has no event of its own: it is refetched, quietly and at most a couple
// of times a second, when something it is built from changes in a way that could add or remove an item.
let attentionTimer = null;
let attentionBusy = false;
let attentionAgain = false;

function touchAttention(delay = 450) {
  clearTimeout(attentionTimer);
  attentionTimer = setTimeout(() => { actions.loadAttention(); }, delay);
}

/** Whether an update to a thread, mission or agent could change what needs the user. */
function mattersToAttention(slice, next) {
  if (!next || !next.id) return false;
  const prev = state[slice][next.id];
  if (!prev) return true;
  if (slice === 'threads') return prev.unread !== next.unread || prev.open_questions !== next.open_questions || prev.archived !== next.archived || prev.title !== next.title;
  if (slice === 'missions') {
    return prev.status !== next.status || ((prev.hold || {}).reason !== (next.hold || {}).reason)
      || ((prev.acceptance || {}).state !== (next.acceptance || {}).state);
  }
  // An agent: only stopping on an error (or recovering), and starting or ending a wait (how a spending limit shows).
  // Ordinary running/idle flips happen every turn and change nothing about what needs the user.
  const flag = (a) => `${a.status === 'error'}:${a.status === 'waiting'}`;
  return flag(prev) !== flag(next);
}

function upsertWatched(slice, obj) {
  if (mattersToAttention(slice, obj)) touchAttention();
  upsert(slice, obj);
}

const handlers = {
  'thread.created': (d) => upsert('threads', d.thread),
  'thread.updated': (d) => upsertWatched('threads', d.thread),
  // Read on one of your pages: the others follow. Nobody else is told.
  'thread.read': (d) => { const t = state.threads[d.thread_id]; if (t) upsertWatched('threads', { ...t, unread: 0 }); },
  'thread.deleted': (d) => { removeThread(d.thread_id); touchAttention(); },
  'message.created': (d) => addMessage(d.message),
  'message.updated': (d) => { updateMessage(d.message); touchAttention(); },
  'agent.created': (d) => upsert('agents', d.agent),
  'agent.updated': (d) => upsertWatched('agents', d.agent),
  'agent.turn_started': (d, env) => { clearLive(d.agent_id); noteTurnStart(d.agent_id, env && env.ts); },
  'agent.delta': (d) => appendDelta(d),
  'agent.step': (d) => commitStep(d.agent_id, d.item),
  'agent.turn_finished': (d) => clearLive(d.agent_id),
  'mission.created': (d) => upsert('missions', d.mission),
  'mission.updated': (d) => upsertWatched('missions', d.mission),
  'task.created': (d) => upsert('tasks', d.task),
  'task.updated': (d) => upsert('tasks', d.task),
  'task.deleted': (d) => removeKey('tasks', d.task_id),
  'bus.message': (d) => addBus(d.message),
  'request.changed': (d) => upsert('requests', d.request),
  'goal.changed': (d) => { if (state.goals) upsert('goals', d.goal); touchAttention(); },
  'goal.deleted': (d) => { if (state.goals) removeKey('goals', d.id); },
  // Somebody joined or left: what you can see may have changed with it.
  'namespaces.changed': () => { actions.loadNamespaces(); actions.loadThreads(state.archivedLoaded); touchAttention(); },
  'sandbox.updated': (d) => {
    upsert('sandboxes', d.sandbox);
    if (d.sandbox.status === 'destroyed' && state.sbOutput[d.sandbox.id]) {      // nobody can look at it any more
      const { [d.sandbox.id]: gone, ...rest } = state.sbOutput;
      set({ sbOutput: rest });
    }
  },
  'sandbox.output': (d) => appendSandboxOutput(d),
  'memory.changed': () => set({ memoryVersion: state.memoryVersion + 1 }),
  'lineage.changed': () => set({ lineageVersion: state.lineageVersion + 1 }),
  'egress.event': () => { set({ egressVersion: state.egressVersion + 1 }); touchAttention(); },
  'watch.changed': () => { set({ watchVersion: state.watchVersion + 1 }); touchAttention(); },
  'schedule.changed': (d, env) => {
    const tid = (d && d.thread_id) || env.thread_id;
    if (tid) set({ schedVersion: { ...state.schedVersion, [tid]: (state.schedVersion[tid] || 0) + 1 } });
  },
  'decision.changed': (d) => set({ decisionVersion: { ...state.decisionVersion, [d.thread_id]: (state.decisionVersion[d.thread_id] || 0) + 1 } }),
  'app.changed': () => set({ appsVersion: state.appsVersion + 1 }),
  'settings.changed': () => { actions.loadSettings(); touchAttention(); },     // an allowed site, a raised daily limit
};

// ---- live stream -------------------------------------------------------
let es = null;
let everOpened = false;
let reopenTimer = null;

// Views that keep their own data (the feed) listen to the stream itself: every persisted or ephemeral event,
// as its envelope, after the store has applied it. Returns the function that stops listening.
const taps = new Set();
export function onLiveEvent(fn) {
  taps.add(fn);
  return () => taps.delete(fn);
}

function onEvent(ev) {
  let env;
  try { env = JSON.parse(ev.data); } catch (e) { return; }
  if (!env) return;
  if (taps.size) setTimeout(() => { for (const tap of Array.from(taps)) { try { tap(env); } catch (e) { console.error('event tap failed', env.type, e); } } }, 0);
  const fn = handlers[env.type || ev.type];
  if (!fn) return;
  try { fn(env.data || {}, env); } catch (e) { console.error('event handler failed', env.type, e); }
}

export function connect() {
  if (es) return;
  clearTimeout(reopenTimer);
  set({ conn: 'connecting' });
  let source;
  try {
    source = new EventSource(eventsUrl());
  } catch (e) {
    set({ conn: 'down' });
    reopenTimer = setTimeout(connect, 4000);
    return;
  }
  es = source;
  source.onopen = () => {
    // Every (re)connect after the first means we may have missed ephemeral
    // state, so visible resources are refetched via the epoch counter.
    if (everOpened) set({ conn: 'open', epoch: state.epoch + 1, live: {} });
    else set({ conn: 'open' });
    everOpened = true;
  };
  source.onerror = () => {
    set({ conn: source.readyState === 0 ? 'connecting' : 'down' });
    if (source.readyState === 2) { // closed for good (e.g. HTTP error) → rebuild
      source.close();
      if (es === source) es = null;
      reopenTimer = setTimeout(connect, 3000);
    }
  };
  for (const type of Object.keys(handlers)) source.addEventListener(type, onEvent);
  source.onmessage = onEvent; // tolerate servers that send unnamed events
}

// ---- loaders -----------------------------------------------------------
function replaceThreadScoped(slice, threadId, list, keep) {
  const next = {};
  const cur = state[slice];
  for (const k of Object.keys(cur)) {
    const o = cur[k];
    if (o.thread_id !== threadId || (keep && keep(o))) next[k] = o;
  }
  for (const o of list || []) if (o && o.id) next[o.id] = o;
  return next;
}

export const actions = {
  async loadSettings() {
    try {
      const settings = await api.settings();
      if (settings.user) signedInAs(settings.user.id);
      set({ settings, settingsError: null });
    } catch (e) {
      set({ settingsError: e.message });
    }
  },

  setSettings(s) { if (s) set({ settings: s }); },

  async loadGoals() {
    const list = await api.goals();
    set({ goals: Object.fromEntries((list || []).map((g) => [g.id, g])) });
  },

  upsertGoal(g) { if (g && g.id) set({ goals: { ...(state.goals || {}), [g.id]: g } }); },

  async loadNamespaces() {
    try {
      const list = await api.namespaces();
      if (Array.isArray(list)) set({ namespaces: list });
    } catch (e) {
      // keep what was known; the connection banner says why
    }
  },

  /** Where the user is needed. One request at a time; a change that arrives meanwhile asks once more afterwards. */
  async loadAttention() {
    if (attentionBusy) { attentionAgain = true; return; }
    attentionBusy = true;
    try {
      const a = await api.attention();
      if (a && Array.isArray(a.items)) set({ attention: a });
    } catch (e) {
      // keep what was known: a failed refresh must not make the signal vanish (the connection banner says why)
    } finally {
      attentionBusy = false;
      if (attentionAgain) { attentionAgain = false; touchAttention(200); }
    }
  },

  touchAttention,

  async loadThreads(includeArchived) {
    try {
      const lists = [await api.threads(false)];
      if (includeArchived) lists.push(await api.threads(true));
      const fetched = {};
      for (const list of lists) for (const t of list || []) fetched[t.id] = t;
      // Replace what we fetched; keep threads we know only from other fetches
      // (e.g. archived ones when this call did not ask for them).
      const next = {};
      for (const t of Object.values(state.threads)) {
        if (t.archived && !includeArchived) next[t.id] = t;
      }
      Object.assign(next, fetched);
      set({ threads: next, threadsLoaded: true, threadsError: null, archivedLoaded: state.archivedLoaded || !!includeArchived });
    } catch (e) {
      set({ threadsError: e.message, threadsLoaded: true });
    }
  },

  upsertThread(t) { upsert('threads', t); },
  removeThread,

  async loadThread(id) {
    const t = await api.thread(id);
    upsert('threads', t);
    return t;
  },

  /** Load (or incrementally top up) a thread's conversation. */
  async loadMessages(threadId) {
    const have = state.messages[threadId] || [];
    let after = have.length ? have[have.length - 1].seq : 0;
    let all = have;
    for (let page = 0; page < 40; page++) {
      const batch = await api.messages(threadId, after, 500);
      if (!batch || !batch.length) break;
      const seen = new Set(all.map((m) => m.id));
      all = all.concat(batch.filter((m) => !seen.has(m.id)));
      after = batch[batch.length - 1].seq;
      if (batch.length < 500) break;
    }
    // Merge with anything SSE delivered while we were fetching.
    const latest = state.messages[threadId] || [];
    const ids = new Set(all.map((m) => m.id));
    const merged = all.concat(latest.filter((m) => !ids.has(m.id))).sort((a, b) => a.seq - b.seq);
    set({ messages: { ...state.messages, [threadId]: merged } });
  },

  addMessage(m) {
    if (m && !state.messages[m.thread_id]) set({ messages: { ...state.messages, [m.thread_id]: [] } });
    addMessage(m);
  },

  updateMessage,

  async loadActivity(threadId) {
    try {
      const a = await api.threadActivity(threadId);
      const patch = {
        agents: replaceThreadScoped('agents', threadId, a.agents),
        missions: replaceThreadScoped('missions', threadId, a.missions),
        tasks: replaceThreadScoped('tasks', threadId, a.tasks, (t) => t.kind === 'todo'),
        sandboxes: replaceThreadScoped('sandboxes', threadId, a.sandboxes),
        usage: { ...state.usage, [threadId]: a.usage || null },
        activityLoaded: { ...state.activityLoaded, [threadId]: true },
        requests: { ...state.requests, ...Object.fromEntries((a.requests || []).map((r) => [r.id, r])) },
      };
      const fetchedBus = a.bus || [];
      const ids = new Set(fetchedBus.map((m) => m.id));
      const lastFetched = fetchedBus.length ? fetchedBus[fetchedBus.length - 1].created_at : '';
      const newer = (state.bus[threadId] || []).filter((m) => !ids.has(m.id) && m.created_at >= lastFetched);
      patch.bus = { ...state.bus, [threadId]: fetchedBus.concat(newer).slice(-BUS_MAX) };
      if (a.thread) patch.threads = { ...state.threads, [a.thread.id]: a.thread };
      set(patch);
    } catch (e) {
      set({ activityLoaded: { ...state.activityLoaded, [threadId]: { error: e.message, status: e.status } } });
    }
  },

  async loadGlobalActivity() {
    const g = await api.activity();
    const agents = { ...state.agents };
    // The response is the authoritative set of active agents: anything we still
    // believe is active but is not listed went idle while we were not looking.
    const listed = new Set((g.agents || []).map((a) => a.id));
    for (const a of Object.values(agents)) {
      if (!listed.has(a.id) && (a.status === 'running' || a.status === 'queued' || a.status === 'waiting')) {
        agents[a.id] = { ...a, status: 'idle', activity: '' };
      }
    }
    for (const a of g.agents || []) agents[a.id] = a;
    const missions = { ...state.missions };
    for (const m of g.missions || []) missions[m.id] = m;
    set({ agents, missions, global: g });
    return g;
  },

  async loadTodos(threadId) {
    const list = await api.todos(threadId);
    const next = {};
    for (const t of Object.values(state.tasks)) {
      if (!(t.thread_id === threadId && t.kind === 'todo')) next[t.id] = t;
    }
    for (const t of list || []) next[t.id] = t;
    set({ tasks: next });
  },

  upsertTask(t) { upsert('tasks', t); },
  removeTask(id) { removeKey('tasks', id); },
  upsertMission(m) { upsert('missions', m); },
  upsertSandbox(s) { upsert('sandboxes', s); },
  upsertAgent(a) { upsert('agents', a); },

  /** Load the newest page of an agent's transcript (replaces any cached copy). */
  async loadTranscript(agentId) {
    const prev = state.transcripts[agentId];
    set({ transcripts: { ...state.transcripts, [agentId]: { items: prev ? prev.items : [], hasMore: false, loading: true, error: null } } });
    try {
      // No "latest N" query exists, so ask for the page below a very large seq.
      const res = await api.transcript(agentId, { before_seq: 2147483647, limit: TRANSCRIPT_PAGE });
      const items = (res.items || []).slice().sort((a, b) => a.seq - b.seq);
      // Keep anything committed over SSE while the request was in flight.
      const cur = state.transcripts[agentId];
      const seen = new Set(items.map((i) => i.seq));
      const top = items.length ? items[items.length - 1].seq : 0;
      const extra = cur ? cur.items.filter((i) => !seen.has(i.seq) && i.seq > top) : [];
      set({ transcripts: { ...state.transcripts, [agentId]: {
        items: items.concat(extra), hasMore: items.length >= TRANSCRIPT_PAGE && items[0].seq > 1, loading: false, error: null,
      } } });
    } catch (e) {
      set({ transcripts: { ...state.transcripts, [agentId]: { items: [], hasMore: false, loading: false, error: e.message } } });
    }
  },

  async loadOlderTranscript(agentId) {
    const t = state.transcripts[agentId];
    if (!t || t.loading || !t.hasMore || !t.items.length) return;
    set({ transcripts: { ...state.transcripts, [agentId]: { ...t, loading: true } } });
    try {
      const res = await api.transcript(agentId, { before_seq: t.items[0].seq, limit: TRANSCRIPT_PAGE });
      const older = (res.items || []).slice().sort((a, b) => a.seq - b.seq);
      const cur = state.transcripts[agentId] || t;
      const seen = new Set(cur.items.map((i) => i.seq));
      const fresh = older.filter((i) => !seen.has(i.seq));
      set({ transcripts: { ...state.transcripts, [agentId]: {
        ...cur, items: fresh.concat(cur.items), loading: false,
        hasMore: older.length >= TRANSCRIPT_PAGE && older[0].seq > 1,
      } } });
    } catch (e) {
      const cur = state.transcripts[agentId] || t;
      set({ transcripts: { ...state.transcripts, [agentId]: { ...cur, loading: false, error: e.message } } });
    }
  },

  dropTranscript(agentId) { removeKey('transcripts', agentId); },

  /** When the turn each running agent is in began (turns that start later arrive with agent.turn_started). */
  async loadTurnStarts() {
    const res = await api.activityTurns();
    const next = { ...state.turnStart };
    for (const t of (res && res.turns) || []) {
      // an event that arrived while the request was in flight is newer than the answer
      if (t.agent_id && t.started_at && !(next[t.agent_id] > t.started_at)) next[t.agent_id] = t.started_at;
    }
    set({ turnStart: next });
  },
};

// ---- selectors used in several places ------------------------------------
export function threadAgents(s, threadId) {
  return Object.values(s.agents).filter((a) => a.thread_id === threadId);
}
