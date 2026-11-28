// Memory: what the agents know, at which level, who wrote it, and how it has fared.
//   left   the four levels as an outline with counts (a select on narrow screens)
//   right  the items of the selected level as rows; history, editing and moving happen in place
// The route's query is the state: ?level=&role=&thread=&mission=&q=&status=
import { html, useEffect, useMemo, useRef, useState } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { useAsync, useMediaQuery, useNow } from '../lib/hooks.js';
import { plural, roleHue } from '../lib/format.js';
import { api } from '../api.js';
import { useStore } from '../store.js';
import { links, setQuery } from '../router.js';
import { Button, ErrorBox, Loading, Segmented, cx } from '../components/ui.js';
import { Modal } from '../components/overlays.js';
import { MemoryEditor } from '../components/memory-editor.js';
import { LEVELS, LEVEL_IDS, KIND_LABEL, aRole, defaultsFor, levelOf, matches, queriesFor, roleName } from './memory/levels.js';
import { Outline, OutlineSelect, outlineEntries } from './memory/outline.js';
import { MemoryRows } from './memory/row.js';
import { useThreadTitles, useThrottled } from './memory/live.js';

const LIST_CAP = 500;       // GET /memory returns at most this many

function selection(query) {
  const level = LEVEL_IDS.includes(query.level) ? query.level : 'global';
  return {
    level,
    role: level === 'family' ? query.role || null : null,
    thread: level === 'thread' ? query.thread || null : null,
    mission: level === 'thread' && query.thread ? query.mission || null : null,
    q: (query.q || '').trim(),
  };
}

/** The state of memory in one sentence. */
function summary(o) {
  if (!o) return '';
  if (!o.active && !o.retired) return 'Nothing is remembered yet';
  const parts = [];
  if (o.status === 'active') {
    if (o.about_you) parts.push(`${o.about_you} about you`);
    if (o.families.count) parts.push(`${plural(o.families.count, 'lesson')} in ${plural(o.families.roles.length, 'role family', 'role families')}`);
    if (o.threads.count) parts.push(`${o.threads.count} in ${plural(o.threads.threads.length, 'thread')}`);
    if (o.notes) parts.push(plural(o.notes, 'note'));
  }
  const head = `${plural(o.active, 'thing')} remembered`;
  return `${head}${parts.length ? ': ' + parts.join(', ') : ''}${o.retired ? `. ${o.retired} retired` : ''}`;
}

function emptyText(sel, status, names, legacyOff) {
  if (sel.q) return ['Nothing matches', `No ${status === 'retired' ? 'retired ' : ''}item has “${sel.q}” in its title, content or tags.`];
  if (status === 'retired') {
    return ['Nothing is retired here', 'A lesson that successors drop more often than they keep, or that is displaced from a full estate, is kept here with the reason, and can be restored. So is anything you retire yourself.'];
  }
  if (sel.level === 'notes') return ['No notes yet', 'Notes are longer documents: a style guide, a glossary, standing instructions. Every agent is shown their titles and can look one up when it needs it. Leads write them when you ask, and you can add your own.'];
  if (sel.level === 'family') {
    const off = legacyOff ? ' Asking for lessons is switched off in Settings, so none will arrive until it is switched on.' : '';
    return sel.role ? [`The ${names.role} family has no lessons yet`, `When ${aRole(names.role)} finishes its work it is asked what it would pass on. What it writes appears here, and the next ${names.role.toLowerCase()} is shown it when it starts.${off}`]
      : ['No lessons yet', `When an agent finishes its work it is asked what it would pass on to the next agent of its role. Those lessons appear here, each with a record of who kept, revised or dropped it.${off}`];
  }
  if (sel.level === 'thread') {
    if (sel.mission) return ['This mission has no notes', 'A crew keeps working knowledge here while a mission runs: a decision, an interface, a trap. It is shown to crew members who join later.'];
    if (sel.thread) return ['This thread has no memory yet', 'The thread’s lead saves project knowledge here, crews keep working notes for each mission, and agents leave lessons that only apply to this thread.'];
    return ['No thread has memory yet', 'Project knowledge for one thread lives here: what its lead saves, what each mission’s crew notes down, and lessons that only apply in that thread.'];
  }
  return ['Nothing about you yet', 'Leads save facts and preferences here as they learn them (“prefers metric units”, “works in Lisbon”), and you can add your own. Every agent is told these when it starts.'];
}

/** Split a flat list into the headed groups a selection calls for. Each group: {key, title, hue, href, line, items, ctx}. */
function groupsFor(items, sel, names) {
  const by = (keyOf) => {
    const map = new Map();
    for (const m of items) { const k = keyOf(m); if (!map.has(k)) map.set(k, []); map.get(k).push(m); }
    return map;
  };
  if (sel.q) {
    const map = by(levelOf);
    return LEVELS.filter((l) => map.has(l.level)).map((l) => ({ key: l.level, title: l.title, items: map.get(l.level), ctx: { mixed: true } }));
  }
  if (sel.level === 'family' && !sel.role) {
    const map = by((m) => m.role || '');
    const order = names.roleOrder.filter((r) => map.has(r)).concat(Array.from(map.keys()).filter((r) => !names.roleOrder.includes(r)));
    return order.map((r) => ({ key: r, title: names.roleLabel(r), hue: roleHue(r), select: { level: 'family', role: r }, items: map.get(r), ctx: { hideRole: true } }));
  }
  if (sel.level === 'thread' && !sel.thread) {
    const map = by((m) => m.thread_id || '');
    const order = names.threadOrder.filter((t) => map.has(t)).concat(Array.from(map.keys()).filter((t) => !names.threadOrder.includes(t)));
    return order.map((t) => ({ key: t, title: names.thread(t) || 'A thread that no longer exists', select: { level: 'thread', thread: t },
      items: map.get(t), ctx: { hideThread: true } }));
  }
  if (sel.level === 'thread' && sel.thread && !sel.mission) {
    const own = items.filter((m) => m.scope !== 'mission');
    const map = by((m) => (m.scope === 'mission' ? m.mission_id || '' : null));
    map.delete(null);
    const out = own.length ? [{ key: 'own', title: map.size ? 'The thread itself' : null, items: own, ctx: { hideThread: true } }] : [];
    for (const [id, list] of map) {
      out.push({ key: id, title: `Mission: ${names.mission(id) || 'Untitled mission'}`, select: { level: 'thread', thread: sel.thread, mission: id },
        items: list, ctx: { hideThread: true, hideMission: true } });
    }
    return out;
  }
  const ctx = sel.level === 'family' ? { hideRole: true } : sel.level === 'thread' ? { hideThread: true, hideMission: true } : {};
  return items.length ? [{ key: 'all', title: null, items, ctx }] : [];
}

export function MemoryPage({ query = {} }) {
  const settings = useStore((s) => s.settings);
  const missions = useStore((s) => s.missions);
  const liveVersion = useStore((s) => s.memoryVersion);
  const epoch = useStore((s) => s.epoch);
  const version = useThrottled(liveVersion, 350);
  const wide = useMediaQuery('(min-width: 1000px)');
  const now = useNow();
  const threadTitle = useThreadTitles();
  const roles = (settings && settings.roles) || [];

  const sel = useMemo(() => selection(query), [query.level, query.role, query.thread, query.mission, query.q]);
  const status = query.status === 'retired' ? 'retired' : 'active';
  const [qInput, setQInput] = useState(sel.q);
  const [creating, setCreating] = useState(null);      // kind | null
  // The search box and the route's ?q= follow each other. `pushed` is the last value this box put in the route,
  // so that its own update coming back never overwrites what has been typed since.
  const pushed = useRef(sel.q);
  useEffect(() => {
    if (sel.q !== pushed.current) { pushed.current = sel.q; setQInput(sel.q); }
  }, [sel.q]);
  useEffect(() => {
    const v = qInput.trim();
    if (v === pushed.current) return undefined;
    const t = setTimeout(() => { pushed.current = v; setQuery({ q: v || null }); }, 250);
    return () => clearTimeout(t);
  }, [qInput]);

  const outline = useAsync(() => api.memoryOutline(status), [status, version, epoch]);
  const queries = useMemo(() => queriesFor(sel, status), [sel, status]);
  const list = useAsync(() => Promise.all(queries.map((p) => api.memory(p))).then((lists) => {
    const seen = new Set();
    const capped = lists.some((l) => (l || []).length >= LIST_CAP);
    const items = [].concat(...lists.map((l) => l || [])).filter((m) => (seen.has(m.id) ? false : seen.add(m.id)));
    return { items, capped, key: JSON.stringify(queries) };
  }), [queries, version, epoch]);
  const fresh = list.data && list.data.key === JSON.stringify(queries);       // not the previous selection's rows
  const items = fresh ? list.data.items.filter((m) => matches(m, sel, status)) : [];
  const reload = () => { outline.reload(); list.reload(); };

  const o = outline.data;
  const missionTitle = (id) => {
    if (missions[id]) return missions[id].title;
    for (const t of (o ? o.threads.threads : [])) for (const m of t.missions) if (m.mission_id === id) return m.title;
    return null;
  };
  const entries = useMemo(() => outlineEntries(o, sel, { roles, threadTitle, missionTitle }), [o, sel, roles, threadTitle]);
  const names = {
    role: sel.role ? roleName(sel.role, roles) : '',
    roleLabel: (r) => roleName(r, roles),
    roleOrder: entries.families.map((r) => r.role),
    thread: (id) => threadTitle(id) || (entries.threads.find((t) => t.thread_id === id) || {}).title || null,
    threadOrder: entries.threads.map((t) => t.thread_id),
    mission: missionTitle,
  };
  const ctxBase = { roles, now, threadTitle: names.thread, missionTitle };
  const groups = groupsFor(items, sel, names);

  const select = (s) => setQuery({ level: s.level, role: s.role || null, thread: s.thread || null, mission: s.mission || null, q: null }, { replace: false });
  const setStatus = (v) => setQuery({ status: v === 'retired' ? 'retired' : null });
  const onCreated = (saved) => {
    setCreating(null);
    reload();
    // Go to where the new item lives, so it is in front of the user whatever level they started from.
    if (saved && saved.id) {
      setQuery({ level: levelOf(saved), role: saved.scope === 'family' ? saved.role : null, thread: saved.thread_id || null,
        mission: saved.mission_id || null, q: null, status: null }, { replace: false });
    }
  };

  // The heading over the list: what is selected, in words, and where else it leads.
  const level = LEVELS.find((l) => l.level === sel.level);
  let heading = { title: level.title, line: level.line };
  if (sel.q) heading = { title: `Results for “${sel.q}”`, line: 'Searched across every level: titles, content and tags.' };
  else if (sel.level === 'family' && sel.role) {
    heading = { title: `${names.role} family`, hue: roleHue(sel.role), line: `Lessons that every new ${names.role.toLowerCase()} inherits, wherever it works.`,
      link: { href: links.lineage(sel.role), label: 'Family tree' } };
  } else if (sel.level === 'thread' && sel.mission) {
    heading = { title: missionTitle(sel.mission) || 'Mission', line: `Working knowledge of this mission’s crew, in “${names.thread(sel.thread) || 'a thread'}”.`,
      link: { href: links.threadActivity(sel.thread, { mission: sel.mission }), label: 'Open the mission' } };
  } else if (sel.level === 'thread' && sel.thread) {
    heading = { title: names.thread(sel.thread) || 'A thread that no longer exists', line: 'What this thread’s agents know: project knowledge, lessons for this thread only, and each mission’s notes.',
      link: threadTitle(sel.thread) ? { href: links.thread(sel.thread), label: 'Open the thread' } : null };
  }
  const [emptyTitle, emptyBody] = emptyText(sel, status, names, settings && settings.limits && settings.limits.legacy_reflection === 0);
  const count = items.length;
  const loading = !fresh && list.loading;

  return html`<div class="page mm-page">
    <header class="page-head">
      <h1 class="page-title">Memory</h1>
      <span class="page-sub" role="status">${summary(o)}</span>
      <div class="page-actions">
        <${Button} icon="plus" onClick=${() => setCreating('lesson')}>New lesson<//>
        <${Button} icon="plus" onClick=${() => setCreating('note')}>New note<//>
        <${Button} variant="primary" icon="plus" onClick=${() => setCreating('memory')}>New memory<//>
      </div>
    </header>
    <div class="mm-tools">
      <div class="search mm-search">
        <${Icon} name="search" size=${14} />
        <input class="input" type="search" placeholder="Search every level" aria-label="Search memory" value=${qInput}
          onInput=${(e) => setQInput(e.target.value)} />
      </div>
      <${Segmented} label="Show" value=${status} onChange=${setStatus}
        options=${[{ value: 'active', label: 'Active' }, { value: 'retired', label: o && o.retired ? `Retired · ${o.retired}` : 'Retired' }]} />
    </div>
    <div class=${cx('mm-body', wide && 'is-split')}>
      ${wide ? html`<${Outline} entries=${entries} sel=${sel} searching=${!!sel.q} onSelect=${select} />` : null}
      <section class="mm-main" aria-label=${heading.title}>
        ${!wide && !sel.q ? html`<${OutlineSelect} entries=${entries} sel=${sel} onSelect=${select} />` : null}
        ${outline.error && !o && !(list.error && !fresh) ? html`<${ErrorBox} error=${outline.error} onRetry=${outline.reload} compact />` : null}
        <header class="mm-heading">
          <h2 class="mm-heading-title" style=${heading.hue != null ? `--rh:${heading.hue}` : null}>
            <span class=${heading.hue != null ? 'role-text' : null}>${heading.title}</span>
            ${fresh ? html`<span class="mm-heading-count">${status === 'retired' ? `${count} retired` : count}</span>` : null}
          </h2>
          <p class="mm-heading-line">${heading.line}${heading.link ? html` <a href=${heading.link.href}>${heading.link.label}</a>` : null}
            ${sel.q ? html` <button type="button" class="link-btn" onClick=${() => setQInput('')}>Clear the search</button>` : null}</p>
        </header>
        ${list.error && !fresh ? html`<${ErrorBox} error=${list.error} onRetry=${reload} compact />` : null}
        ${loading ? html`<${Loading} label="Loading memory…" />` : null}
        ${fresh && !count ? html`<div class="mm-empty">
          <p class="mm-empty-title">${emptyTitle}</p>
          <p class="mm-empty-body">${emptyBody}</p>
        </div>` : null}
        ${groups.map((g) => html`<section key=${g.key} class="mm-group" aria-label=${g.title || heading.title}>
          ${g.title ? html`<h3 class="mm-group-title">
            ${g.select ? html`<button type="button" class=${cx('mm-group-link', g.hue != null && 'role-text')} style=${g.hue != null ? `--rh:${g.hue}` : null}
              onClick=${() => select(g.select)}>${g.title}</button>` : html`<span>${g.title}</span>`}
            <span class="mm-group-count">${g.items.length}</span>
          </h3>` : null}
          <${MemoryRows} items=${g.items} ctx=${{ ...ctxBase, ...g.ctx }} onChanged=${reload} label=${g.title || heading.title} />
        </section>`)}
        ${fresh && list.data.capped ? html`<p class="mm-cap muted">Only the first ${LIST_CAP} are listed. Pick a narrower level, or search, to see the rest.</p>` : null}
      </section>
    </div>
    ${creating ? html`<${Modal} size="lg" title=${`New ${KIND_LABEL[creating].toLowerCase()}`} onClose=${() => setCreating(null)}>
      <${MemoryEditor} key=${creating} item=${null} defaults=${defaultsFor(creating, sel.q ? null : sel)} onSaved=${onCreated} onCancel=${() => setCreating(null)} />
    <//>` : null}
  </div>`;
}
