// Fetch helpers for the wardroom-core REST API (docs/API.md section 1).

import { forgetDrafts, lsGet, lsSet } from './lib/storage.js';

export class ApiError extends Error {
  constructor(message, status, data = null) {
    super(message);
    this.data = data;
    this.name = 'ApiError';
    this.status = status;
  }
}

const BASE = 'api';

// ---- access: the launcher opens #login=<code>; the code is exchanged once for a token kept in this origin's storage
const KEY = 'wardroom.access';
let access = { token: '', ticket: '' };
try { access = { ...access, ...JSON.parse(localStorage.getItem(KEY) || '{}') }; } catch (e) { /* storage unavailable */ }

const authHeader = () => (access.token ? { Authorization: `Bearer ${access.token}` } : {});

// ---- on a shared install people sign in with their organization, and the browser sends a cookie by itself. Requests say
// whether a person has been doing anything, because pages ask for things all day and only people keep a session going.
let signInAt = null;             // where to sign in, or null on a local install
let lastActive = Date.now();
for (const e of ['pointerdown', 'keydown', 'wheel', 'touchstart']) window.addEventListener(e, () => { lastActive = Date.now(); }, { passive: true, capture: true });
const activeHeader = () => (signInAt && Date.now() - lastActive < 120000 ? { 'X-Wardroom-Active': '1' } : {});

/** Go and sign in, and come back to this very place. False when that was just tried: then going again would never end. */
function goSignIn() {
  const KEY_TRIED = 'wardroom.signin';
  let tried = 0;
  try { tried = Number(sessionStorage.getItem(KEY_TRIED)) || 0; sessionStorage.setItem(KEY_TRIED, String(Date.now())); } catch (e) { /* storage unavailable */ }
  if (Date.now() - tried < 15000) return false;
  location.assign(`${signInAt}?to=${encodeURIComponent(location.pathname + location.hash)}`);
  return true;
}

/** End the session here, then go wherever the organization's provider ends its own. */
export async function signOut() {
  const res = await fetch('auth/sign-out', { method: 'POST' });
  const { location: next } = await res.json();
  forgetDrafts();
  lsSet('signed-out', Date.now());        // tells the other tabs
  location.assign(next);
}

/** Called with who is signed in. A session can also end by itself, and somebody else be the next to sign in here. */
export function signedInAs(id) {
  if (!signInAt || lsGet('user', null) === id) return;
  if (lsGet('user', null)) forgetDrafts();
  lsSet('user', id);
}

let onSignedOut = null;
export function whenSignedOut(fn) { onSignedOut = fn; }
function signedOut() {
  if (signInAt && goSignIn()) return;
  if (onSignedOut) onSignedOut(!!signInAt);
}

/** Run before anything else: redeem a sign-in code in the address, if there is one, and take it out of the address. */
export async function signIn() {
  const health = await fetch(`${BASE}/health`).then((r) => r.json()).catch(() => null);
  signInAt = (health && health.sign_in) || null;
  if (signInAt) {
    // Another tab signed out. This one must not go and sign in again by itself, which the provider may do without asking.
    window.addEventListener('storage', (e) => { if (e.key === 'wardroom.signed-out' && e.newValue) location.replace('/auth/signed-out'); });
  }
  const m = /^#login=([A-Za-z0-9_-]+)$/.exec(location.hash);
  if (!m) return;
  history.replaceState(null, '', location.pathname + '#/');
  const res = await fetch(`${BASE}/login`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ code: m[1] }) }).catch(() => null);
  if (!res || !res.ok) return;
  const got = await res.json();
  access = { token: got.token, ticket: got.ticket };
  try { localStorage.setItem(KEY, JSON.stringify(access)); } catch (e) { /* kept for this page only */ }
}

function buildUrl(path, params) {
  let url = BASE + path;
  if (params) {
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) {
      if (v !== undefined && v !== null && v !== '') q.set(k, String(v));
    }
    const s = q.toString();
    if (s) url += '?' + s;
  }
  return url;
}

async function request(method, path, { params, body, signal } = {}) {
  const init = { method, headers: { Accept: 'application/json', ...authHeader(), ...activeHeader() }, signal };
  if (body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  let res;
  try {
    res = await fetch(buildUrl(path, params), init);
  } catch (e) {
    if (e && e.name === 'AbortError') throw e;
    throw new ApiError('Cannot reach Wardroom. Is the server running?', 0);
  }
  let data = null;
  const text = await res.text();
  if (text) {
    try { data = JSON.parse(text); } catch (e) { data = null; }
  }
  if (res.status === 401) signedOut();
  if (!res.ok) {
    const msg = (data && typeof data.error === 'string' && data.error) || `Request failed (${res.status})`;
    throw new ApiError(msg, res.status, data);
  }
  return data;
}

const enc = encodeURIComponent;
const get = (path, params, signal) => request('GET', path, { params, signal });
const post = (path, body) => request('POST', path, { body: body === undefined ? {} : body });
const patch = (path, body) => request('PATCH', path, { body });
const put = (path, body) => request('PUT', path, { body });
const del = (path) => request('DELETE', path);

export const api = {
  // threads & conversation
  threads: (archived) => get('/threads', { archived: archived ? 1 : 0 }),
  thread: (id) => get(`/threads/${enc(id)}`),
  createThread: (body) => post('/threads', body),
  patchThread: (id, body) => patch(`/threads/${enc(id)}`, body),
  deleteThread: (id) => del(`/threads/${enc(id)}`),
  messages: (id, afterSeq = 0, limit = 500) => get(`/threads/${enc(id)}/messages`, { after_seq: afterSeq, limit }),
  postMessage: (id, content) => post(`/threads/${enc(id)}/messages`, { content }),
  markRead: (id) => post(`/threads/${enc(id)}/read`),
  interruptThread: (id) => post(`/threads/${enc(id)}/interrupt`),
  todos: (id) => get(`/threads/${enc(id)}/todos`),
  createTodo: (id, body) => post(`/threads/${enc(id)}/todos`, body),
  patchTask: (id, body) => patch(`/tasks/${enc(id)}`, body),
  deleteTask: (id) => del(`/tasks/${enc(id)}`),
  schedules: (id) => get(`/threads/${enc(id)}/schedules`),
  decisions: (id) => get(`/threads/${enc(id)}/decisions`),
  patchDecision: (id, body) => patch(`/decisions/${enc(id)}`, body),
  deleteSchedule: (id) => del(`/schedules/${enc(id)}`),

  // activity
  threadActivity: (id) => get(`/threads/${enc(id)}/activity`),
  activity: () => get('/activity'),
  agentsIndex: () => get('/agents', { living: 1, limit: 1000 }),
  agent: (id) => get(`/agents/${enc(id)}`),
  transcript: (id, params) => get(`/agents/${enc(id)}/transcript`, params),
  messageAgent: (id, content) => post(`/agents/${enc(id)}/message`, { content }),
  interruptAgent: (id) => post(`/agents/${enc(id)}/interrupt`),
  retireAgent: (id) => post(`/agents/${enc(id)}/retire`),
  agentLineage: (id) => get(`/agents/${enc(id)}/lineage`),
  agentTraffic: (id, params) => get(`/agents/${enc(id)}/traffic`, params),
  patchAgent: (id, body) => patch(`/agents/${enc(id)}`, body),
  activityTurns: () => get('/activity/turns'),
  attention: () => get('/attention'),
  usageRequests: (id, limit) => get(`/threads/${enc(id)}/usage/requests`, { limit }),
  cancelMission: (id) => post(`/missions/${enc(id)}/cancel`),
  setMissionBudget: (id, body) => post(`/missions/${enc(id)}/budget`, body),
  answerQuestion: (messageId, body) => post(`/messages/${enc(messageId)}/answer`, body),
  mission: (id) => get(`/missions/${enc(id)}`),
  files: (id, path) => get(`/threads/${enc(id)}/files`, { path: path || '' }),
  fileContent: (id, path) => get(`/threads/${enc(id)}/files/content`, { path }),
  fileRawUrl: (id, path) => `${BASE}/threads/${enc(id)}/files/raw?path=${enc(path)}&ticket=${enc(access.ticket)}`,
  stopSandbox: (id) => post(`/sandboxes/${enc(id)}/stop`),
  destroySandbox: (id) => post(`/sandboxes/${enc(id)}/destroy`),

  // namespaces, and work between threads (docs/API.md §1.10)
  namespaces: () => get('/namespaces'),
  createNamespace: (name) => post('/namespaces', { name }),
  renameNamespace: (id, name) => patch(`/namespaces/${enc(id)}`, { name }),
  setMember: (id, userId, role) => put(`/namespaces/${enc(id)}/members/${enc(userId)}`, { role }),
  removeMember: (id, userId) => del(`/namespaces/${enc(id)}/members/${enc(userId)}`),
  leaveNamespace: (id) => post(`/namespaces/${enc(id)}/leave`),
  users: () => get('/users'),
  people: () => get('/people'),
  accessNotices: () => get('/access'),
  // the security watch (docs/API.md §1.12); `…ForAll` and the record are for administrators
  watch: () => get('/watch'),
  watchFinding: (id) => get(`/watch/findings/${enc(id)}`),
  decideWatch: (id, decision, reason) => post(`/watch/findings/${enc(id)}/decide`, { decision, reason }),
  watchEverybody: () => get('/watch/everybody'),
  decideWatchForAll: (id, decision, reason) => post(`/watch/everybody/${enc(id)}/decide`, { decision, reason }),
  watchRecord: () => get('/watch/record'),
  fleetUsage: (days) => get('/usage/fleet', { days }),
  peopleRecord: (before) => get(`/people/record${before ? `?before=${before}` : ''}`),
  setPerson: (id, status) => patch(`/people/${enc(id)}`, { status }),
  holdPerson: (id, reason) => put(`/people/${enc(id)}/hold`, { reason }),
  releasePerson: (id) => del(`/people/${enc(id)}/hold`),
  goals: () => get('/goals'),
  goal: (id) => get(`/goals/${enc(id)}`),
  createGoal: (body) => post('/goals', body),
  startGoal: (id) => post(`/goals/${enc(id)}/start`),
  setGoalBudget: (id, body) => post(`/goals/${enc(id)}/budget`, body),
  closeGoal: (id) => post(`/goals/${enc(id)}/close`),
  takeThread: (id) => post(`/threads/${enc(id)}/take`),
  withdrawRequest: (id) => post(`/requests/${enc(id)}/withdraw`),

  // memory
  memory: (params, signal) => get('/memory', params, signal),
  createMemory: (body) => post('/memory', body),
  patchMemory: (id, body) => patch(`/memory/${enc(id)}`, body),
  deleteMemory: (id) => del(`/memory/${enc(id)}`),
  memoryHistory: (id) => get(`/memory/${enc(id)}/history`),
  memoryOutline: (status) => get('/memory/outline', { status }),

  // lineage
  lineage: () => get('/lineage'),
  lineageRole: (role, threadId) => get(`/lineage/${enc(role)}`, { thread_id: threadId }),

  // feed (docs/API.md §1.9). The two replies are ordinary messages that also name the post they answer.
  feed: (params, signal) => get('/feed', params, signal),
  feedThread: (postId) => get(`/feed/${enc(postId)}/thread`),
  replyToThread: (threadId, content, postId) => post(`/threads/${enc(threadId)}/messages`, { content, reply_to: postId || undefined }),
  replyToAgent: (agentId, content, postId) => post(`/agents/${enc(agentId)}/message`, { content, reply_to: postId || undefined }),

  // sandbox network policy (the policy itself is part of settings: patchSettings({egress: …}))
  egressLog: (params) => get('/egress/log', params),
  egressBlocked: (threadId) => get('/egress/blocked', { thread_id: threadId }),

  // hosted apps; an app's id is its name on a local install, and its address on a shared one
  apps: () => get('/apps'),
  appAction: (id, action) => post(`/apps/${enc(id)}/${action}`),
  rollbackApp: (id, release) => post(`/apps/${enc(id)}/rollback`, release == null ? {} : { release }),
  deleteApp: (id) => del(`/apps/${enc(id)}`),
  appLogs: (id, tail) => get(`/apps/${enc(id)}/logs`, { tail }),
  setAppAccess: (id, body) => patch(`/apps/${enc(id)}`, body),
  letIntoApp: (id, who) => post(`/apps/${enc(id)}/people`, { who }),
  takeOffApp: (id, userId) => del(`/apps/${enc(id)}/people/${enc(userId)}`),

  // settings & system
  settings: () => get('/settings'),
  patchSettings: (body) => patch('/settings', body),
  putApiKey: (key) => put('/settings/api-key', { key }),
  deleteApiKey: () => del('/settings/api-key'),
  putAuthToken: (token) => put('/settings/auth-token', { token }),
  deleteAuthToken: () => del('/settings/auth-token'),
  // your own API key; `destination` stands for where the page said it goes (settings.own_key.destination)
  putOwnKey: (key, destination) => put('/settings/own-key', { key, destination }),
  deleteOwnKey: () => del('/settings/own-key'),
  tryOwnKey: (destination) => post('/settings/own-key/again', { destination }),
  recheckCredentials: () => post('/settings/credentials/recheck'),
  // the model endpoint and environment are part of settings: patchSettings({endpoint: …}); this re-reads Claude Code's file
  reloadEndpoint: () => post('/settings/endpoint/reload'),
  missionTimeline: (id) => get(`/missions/${encodeURIComponent(id)}/timeline`),
  health: () => get('/health'),
};

export const eventsUrl = () => `${BASE}/events?ticket=${encodeURIComponent(access.ticket)}`;
