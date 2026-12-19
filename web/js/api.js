// Fetch helpers for the wardroom-core REST API (docs/API.md section 1).

export class ApiError extends Error {
  constructor(message, status) {
    super(message);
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

let onSignedOut = null;
export function whenSignedOut(fn) { onSignedOut = fn; }
function signedOut() { if (onSignedOut) onSignedOut(); }

/** Run before anything else: redeem a sign-in code in the address, if there is one, and take it out of the address. */
export async function signIn() {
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
  const init = { method, headers: { Accept: 'application/json', ...authHeader() }, signal };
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
    throw new ApiError(msg, res.status);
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

  // apps (proxied to Stoa by core)
  apps: () => get('/apps'),
  app: (name) => get(`/apps/${enc(name)}`),
  appAction: (name, action) => post(`/apps/${enc(name)}/${action}`),
  rollbackApp: (name, release) => post(`/apps/${enc(name)}/rollback`, release == null ? {} : { release }),
  deleteApp: (name) => del(`/apps/${enc(name)}`),
  appLogs: (name, tail) => get(`/apps/${enc(name)}/logs`, { tail }),

  // settings & system
  settings: () => get('/settings'),
  patchSettings: (body) => patch('/settings', body),
  putApiKey: (key) => put('/settings/api-key', { key }),
  deleteApiKey: () => del('/settings/api-key'),
  putAuthToken: (token) => put('/settings/auth-token', { token }),
  deleteAuthToken: () => del('/settings/auth-token'),
  recheckCredentials: () => post('/settings/credentials/recheck'),
  // the model endpoint and environment are part of settings: patchSettings({endpoint: …}); this re-reads Claude Code's file
  reloadEndpoint: () => post('/settings/endpoint/reload'),
  missionTimeline: (id) => get(`/missions/${encodeURIComponent(id)}/timeline`),
  health: () => get('/health'),
};

export const eventsUrl = () => `${BASE}/events?ticket=${encodeURIComponent(access.ticket)}`;
