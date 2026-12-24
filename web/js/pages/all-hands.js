// All Hands: every living agent in one 3D room, with messages passing between them as they are sent.
import { html, useCallback, useEffect, useMemo, useRef, useState } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { clip, plural, roleHue, roleLabel, statusLabel } from '../lib/format.js';
import { useMediaQuery } from '../lib/hooks.js';
import { api } from '../api.js';
import { actions, onLiveEvent, state, useStore } from '../store.js';
import { links } from '../router.js';
import { Button, Empty, ErrorBox, Loading, cx } from '../components/ui.js';
import { YOU, buildRoom, passing, roster } from './all-hands/model.js';

const LOG_MAX = 40;
const STALE_MS = 20000;            // after a reconnect the stream replays what was missed; old news does not fly

const plain = (s) => String(s || '').replace(/[`*_#>]+/g, '').replace(/\s+/g, ' ').trim();

export function AllHandsPage({ onExit }) {
  const agents = useStore((s) => s.agents);
  const threads = useStore((s) => s.threads);
  const missions = useStore((s) => s.missions);
  const epoch = useStore((s) => s.epoch);
  const threadsLoaded = useStore((s) => s.threadsLoaded);
  const reduced = useMediaQuery('(prefers-reduced-motion: reduce)');
  const [index, setIndex] = useState(null);
  const [error, setError] = useState(null);
  const [failed, setFailed] = useState(null);      // the 3D view itself could not start
  const [ready, setReady] = useState(0);           // bumps each time a scene is created
  const [selected, setSelected] = useState(null);
  const [log, setLog] = useState([]);
  const [logOpen, setLogOpen] = useState(() => window.innerWidth > 700);
  const host = useRef(null);
  const labels = useRef(null);
  const room3d = useRef(null);

  const load = useCallback(async () => {
    setError(null);
    try {
      const [list] = await Promise.all([api.agentsIndex(), actions.loadGlobalActivity()]);
      setIndex(list || []);
    } catch (e) { setError(e); }
  }, []);
  useEffect(() => { load(); }, [epoch]);

  const everyone = useMemo(() => (index ? roster(index, agents, threads) : []), [index, agents, threads]);
  const room = useMemo(() => buildRoom(everyone, threads, missions), [everyone, threads, missions]);
  const latest = useRef({});
  latest.current = { everyone, room };

  // ---- the scene
  const pick = useCallback((id) => {
    setSelected(id && id !== YOU ? id : null);
    if (id && id !== YOU && room3d.current) room3d.current.flyTo(id);
  }, []);
  useEffect(() => {
    let off = false;
    import('./all-hands/scene.js').then(({ createRoom }) => {
      if (off || !host.current) return;
      room3d.current = createRoom(host.current, labels.current, { reduced, onPick: pick,
        onLost: () => setFailed('The graphics connection was lost.') });
      setReady((n) => n + 1);
    }).catch((e) => {
      console.error('All Hands could not start', e);
      if (!off) setFailed('This browser could not start 3D graphics (WebGL).');
    });
    return () => {
      off = true;
      if (room3d.current) room3d.current.dispose();
      room3d.current = null;
    };
  }, [reduced]);
  useEffect(() => { if (ready && room3d.current && index && threadsLoaded) room3d.current.update(room); }, [ready, room, index, threadsLoaded]);
  useEffect(() => { if (room3d.current) room3d.current.select(selected); }, [ready, selected]);

  // ---- what passes between them
  useEffect(() => {
    const prevTasks = new Map(Object.values(state.tasks).map((t) => [t.id, t]));
    const seen = new Set();
    return onLiveEvent((env) => {
      const p = passing(env, { agents: latest.current.everyone, storeAgents: state.agents, threads: state.threads, missions: state.missions, prevTasks });
      if (!p || seen.has(p.id)) return;
      seen.add(p.id);
      if (env.ts && Date.now() - Date.parse(env.ts) > STALE_MS) return;
      const text = plain(p.text);
      const name = (id) => (id === YOU ? 'You' : (state.agents[id] || latest.current.everyone.find((a) => a.id === id) || {}).name || 'An agent');
      setLog((l) => [{ id: p.id, kind: p.kind, from: p.from, fromName: name(p.from), toName: p.to.length > 1 ? plural(p.to.length, 'agent') : name(p.to[0]),
        text: clip(text, 160), threadId: p.threadId }].concat(l).slice(0, LOG_MAX));
      if (!document.hidden && room3d.current) room3d.current.send({ ...p, text: clip(text, 90) });
    });
  }, []);

  // Escape closes the card, then the view (unless something is open on top).
  useEffect(() => {
    const onKey = (e) => {
      if (e.key !== 'Escape' || e.defaultPrevented || document.querySelector('[role="dialog"][aria-modal="true"], [role="menu"]')) return;
      if (selected) setSelected(null); else onExit();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [selected, onExit]);

  const working = everyone.filter((a) => a.status === 'running').length;
  const who = selected ? everyone.find((a) => a.id === selected) : null;
  const loaded = index && threadsLoaded;

  return html`<section class="ah" aria-label="All Hands">
    <div class="ah-stage" ref=${host}></div>
    <div class="ah-labels" ref=${labels}></div>

    <header class="ah-head">
      <h1 class="ah-title">All Hands</h1>
      ${loaded ? html`<p class="ah-sub" role="status">${plural(everyone.length, 'agent')}, ${working} working${room.hidden ? `. Showing ${everyone.length - room.hidden}.` : ''}</p>` : null}
    </header>
    <div class="ah-tools">
      <button type="button" class="ah-btn" onClick=${() => { setSelected(null); if (room3d.current) room3d.current.reset(); }}>Reset view</button>
      <button type="button" class="ah-btn" aria-pressed=${String(logOpen)} onClick=${() => setLogOpen(!logOpen)}>Messages</button>
      <button type="button" class="ah-btn" onClick=${onExit}><${Icon} name="x" size=${14} /> Exit</button>
    </div>

    ${failed ? html`<div class="ah-over"><${Empty} icon="alert" title="The 3D view is not available"
        action=${html`<a class="btn" href=${links.activity()}>Open Activity</a>`}>${failed}<//></div>`
      : error && !index ? html`<div class="ah-over"><${ErrorBox} error=${error} onRetry=${load} /></div>`
        : !loaded || !ready ? html`<div class="ah-over"><${Loading} label="Gathering everyone…" /></div>`
          : !everyone.length ? html`<div class="ah-over"><${Empty} icon="agents" title="Nobody is here yet"
              action=${html`<a class="btn btn-primary" href=${links.newThread()}>Start a thread</a>`}>Start a thread to bring in your first agent.<//></div>` : null}

    ${who ? html`<aside class="ah-card" aria-label=${who.name}>
      <button type="button" class="ah-card-x" aria-label="Close" onClick=${() => setSelected(null)}><${Icon} name="x" size=${14} /></button>
      <h2 class="ah-card-name"><span class="ah-dot" style=${`background:hsl(${roleHue(who.role)} 62% 60%)`}></span>${who.name}</h2>
      <p class="ah-card-line">${roleLabel(who.role)}, ${who.status === 'running' ? 'working' : who.status === 'error' ? 'stopped on an error' : statusLabel(who.status)}</p>
      ${who.activity ? html`<p class="ah-card-line">${clip(who.activity, 140)}</p>` : null}
      <p class="ah-card-line muted">${(threads[who.thread_id] || {}).title || 'Untitled thread'}</p>
      <p class="ah-card-links"><a href=${links.agent(who.id)}>Open agent</a><a href=${links.thread(who.thread_id)}>Open thread</a></p>
    </aside>` : null}

    ${logOpen && loaded && !failed && everyone.length ? html`<aside class="ah-log" aria-label="Live messages">
      ${log.length ? html`<ol>${log.map((m) => html`<li key=${m.id}>
        <button type="button" class=${cx('ah-msg', `is-${m.kind}`)} onClick=${() => pick(m.from)}>
          <span class="ah-msg-who">${m.fromName} to ${m.toName}</span>
          ${room.tables.length > 1 && threads[m.threadId] ? html`<span class="ah-msg-in">${threads[m.threadId].title}</span>` : null}
          <span class="ah-msg-text">${m.text}</span>
        </button></li>`)}</ol>` : html`<p class="ah-log-empty">Messages appear here as they are sent.</p>`}
    </aside>` : null}

    <p class="ah-help"><span>Drag to tilt</span><span>Right-drag or Shift-drag to pan</span><span>Scroll to zoom</span></p>
  </section>`;
}
