// Hash router. Routes:
//   #/                      threads (list; empty conversation on wide screens)
//   #/new                   new-thread composer
//   #/t/<id>                a thread
//   #/t/<id>/activity       mission control for a thread   (?view=&mission=&agent=)
//   #/activity              global activity
//   #/agent/<id>            one agent: live stream, steering, traffic, lineage   (?tab=)
//   #/feed  #/feed/<id>     the feed: every thread, or one thread as a channel   (?post=&filter=&agent=&mission=)
//   #/goals  #/goals/<id>   goals several threads work towards, and the board of one
//   #/lineage  #/lineage/<role>   families of agents and what they have learned   (?thread=)
//   #/all-hands            every living agent in one live 3D room
//   #/memory  #/apps  #/usage
//   #/watch  #/watch/<id>   what the security watch found, one of them opened
//   #/settings  #/settings/<section>   settings, scrolled to one section (account, people, access, endpoint, profile, namespaces, models, limits,
//                                      lineage, watch, sandbox, network, blocked, appearance, system)
import { useEffect, useState } from './lib/preact.js';

export function parseHash(hash) {
  let h = String(hash || '').replace(/^#/, '');
  if (!h.startsWith('/')) h = '/' + h;
  const qi = h.indexOf('?');
  const pathPart = qi === -1 ? h : h.slice(0, qi);
  const query = {};
  if (qi !== -1) for (const [k, v] of new URLSearchParams(h.slice(qi + 1))) query[k] = v;
  const seg = pathPart.split('/').filter(Boolean).map((s) => {
    try { return decodeURIComponent(s); } catch (e) { return s; }
  });
  if (seg[0] === 't' && seg[1]) {
    return { page: seg[2] === 'activity' ? 'activity' : 'threads', threadId: seg[1], query };
  }
  if (seg[0] === 'new') return { page: 'threads', threadId: null, isNew: true, query };
  if (seg[0] === 'activity') return { page: 'activity', threadId: null, query };
  if (seg[0] === 'agent' && seg[1]) return { page: 'agent', threadId: null, agentId: seg[1], query };
  if (seg[0] === 'feed') return { page: 'feed', threadId: seg[1] || null, query };
  if (seg[0] === 'goals') return { page: 'goals', threadId: null, goalId: seg[1] || null, query };
  if (seg[0] === 'lineage') return { page: 'lineage', threadId: null, role: seg[1] || null, query };
  if (seg[0] === 'watch') return { page: 'watch', threadId: null, findingId: seg[1] || null, query };
  if (seg[0] === 'settings') return { page: 'settings', threadId: null, section: seg[1] || null, query };
  if (seg[0] === 'all-hands') return { page: 'all-hands', threadId: null, query };
  if (seg[0] === 'memory' || seg[0] === 'apps' || seg[0] === 'usage') return { page: seg[0], threadId: null, query };
  return { page: 'threads', threadId: null, query };
}

function withQuery(base, query) {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(query || {})) {
    if (v !== undefined && v !== null && v !== '') q.set(k, v);
  }
  const s = q.toString();
  return s ? `${base}?${s}` : base;
}

export const links = {
  home: () => '#/',
  newThread: () => '#/new',
  thread: (id) => `#/t/${encodeURIComponent(id)}`,
  threadActivity: (id, query) => withQuery(`#/t/${encodeURIComponent(id)}/activity`, query),
  activity: () => '#/activity',
  agent: (id, query) => withQuery(`#/agent/${encodeURIComponent(id)}`, query),
  feed: (threadId, query) => withQuery(threadId ? `#/feed/${encodeURIComponent(threadId)}` : '#/feed', query),
  goals: (id) => (id ? `#/goals/${encodeURIComponent(id)}` : '#/goals'),
  lineage: (role, query) => withQuery(role ? `#/lineage/${encodeURIComponent(role)}` : '#/lineage', query),
  allHands: () => '#/all-hands',
  memory: () => '#/memory',
  apps: () => '#/apps',
  usage: () => '#/usage',
  watch: (id) => (id ? `#/watch/${encodeURIComponent(id)}` : '#/watch'),
  settings: (section) => (section ? `#/settings/${encodeURIComponent(section)}` : '#/settings'),
};

export function navigate(hash, { replace = false } = {}) {
  if (replace) {
    history.replaceState(null, '', hash);
    window.dispatchEvent(new HashChangeEvent('hashchange'));
  } else if (location.hash !== hash) {
    location.hash = hash;
  }
}

/** Patch the query string of the current route (null/'' removes a key). */
export function setQuery(patch, { replace = true } = {}) {
  const h = location.hash || '#/';
  const qi = h.indexOf('?');
  const base = qi === -1 ? h : h.slice(0, qi);
  const cur = parseHash(h).query;
  navigate(withQuery(base, { ...cur, ...patch }), { replace });
}

export function useRoute() {
  const [route, setRoute] = useState(() => parseHash(location.hash));
  useEffect(() => {
    const on = () => setRoute(parseHash(location.hash));
    window.addEventListener('hashchange', on);
    return () => window.removeEventListener('hashchange', on);
  }, []);
  return route;
}
