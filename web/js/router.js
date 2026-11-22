// Hash router. Routes:
//   #/                      threads (list; empty conversation on wide screens)
//   #/new                   new-thread composer
//   #/t/<id>                a thread
//   #/t/<id>/activity       mission control for a thread   (?view=&mission=&agent=)
//   #/activity              global activity
//   #/memory  #/apps  #/settings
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
  if (seg[0] === 'memory' || seg[0] === 'apps' || seg[0] === 'settings') return { page: seg[0], threadId: null, query };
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
  memory: () => '#/memory',
  apps: () => '#/apps',
  settings: () => '#/settings',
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
