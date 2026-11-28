// The four levels of memory as a short outline with counts. Role families open to the roles that have lessons;
// Threads opens to the threads that have memory, and a thread to its missions. On narrow screens the same
// choices are one select above the list.
import { html } from '../../lib/preact.js';
import { roleHue } from '../../lib/format.js';
import { cx } from '../../components/ui.js';
import { LEVELS, roleName } from './levels.js';

const sameSel = (a, b) => a.level === b.level && (a.role || '') === (b.role || '') && (a.thread || '') === (b.thread || '')
  && (a.mission || '') === (b.mission || '');

/** The outline's entries with whatever the current selection points at added when it has no items yet. */
export function outlineEntries(outline, sel, { roles, threadTitle, missionTitle }) {
  const o = outline || { about_you: 0, notes: 0, families: { count: 0, roles: [] }, threads: { count: 0, threads: [] } };
  const families = o.families.roles.map((r) => ({ ...r }));
  if (sel.level === 'family' && sel.role && !families.some((r) => r.role === sel.role)) {
    families.push({ role: sel.role, label: roleName(sel.role, roles), count: 0 });
  }
  const threads = o.threads.threads.map((t) => ({ ...t, missions: t.missions.map((m) => ({ ...m })) }));
  if (sel.level === 'thread' && sel.thread) {
    let t = threads.find((x) => x.thread_id === sel.thread);
    if (!t) { t = { thread_id: sel.thread, title: null, count: 0, own: 0, missions: [] }; threads.push(t); }
    if (sel.mission && !t.missions.some((m) => m.mission_id === sel.mission)) t.missions.push({ mission_id: sel.mission, title: null, count: 0 });
  }
  for (const t of threads) {
    t.title = t.title || threadTitle(t.thread_id) || 'A thread that no longer exists';
    for (const m of t.missions) m.title = m.title || missionTitle(m.mission_id) || 'Untitled mission';
  }
  return { counts: { global: o.about_you, family: o.families.count, thread: o.threads.count, notes: o.notes }, families, threads };
}

function Entry({ on, depth = 0, label, count, line, hue, expanded, onClick }) {
  return html`<button type="button" class=${cx('mm-entry', `depth-${depth}`, on && 'is-on')} aria-current=${on ? 'true' : null}
    aria-expanded=${expanded == null ? null : String(expanded)} onClick=${onClick}>
    <span class="mm-entry-top">
      <span class=${cx('mm-entry-label', hue != null && 'role-text')} style=${hue != null ? `--rh:${hue}` : null}>${label}</span>
      <span class="mm-entry-count" aria-label=${`${count} ${count === 1 ? 'item' : 'items'}`}>${count}</span>
    </span>
    ${line ? html`<span class="mm-entry-line">${line}</span>` : null}
  </button>`;
}

export function Outline({ entries, sel, searching, onSelect }) {
  const { counts, families, threads } = entries;
  const is = (s) => !searching && sameSel(sel, s);
  return html`<nav class=${cx('mm-outline', searching && 'is-searching')} aria-label="Levels of memory">
    <ul class="mm-outline-list">
      ${LEVELS.map((l) => {
        const open = !searching && sel.level === l.level;
        const kids = l.level === 'family' ? families : l.level === 'thread' ? threads : null;
        return html`<li key=${l.level}>
          <${Entry} on=${is({ level: l.level })} label=${l.title} count=${counts[l.level]} line=${l.line}
            expanded=${kids && kids.length ? open : null} onClick=${() => onSelect({ level: l.level })} />
          ${open && l.level === 'family' && families.length ? html`<ul class="mm-outline-sub">
            ${families.map((r) => html`<li key=${r.role}>
              <${Entry} depth=${1} on=${is({ level: 'family', role: r.role })} label=${r.label} hue=${roleHue(r.role)} count=${r.count}
                onClick=${() => onSelect({ level: 'family', role: r.role })} />
            </li>`)}
          </ul>` : null}
          ${open && l.level === 'thread' && threads.length ? html`<ul class="mm-outline-sub">
            ${threads.map((t) => {
              const tOpen = sel.thread === t.thread_id;
              return html`<li key=${t.thread_id}>
                <${Entry} depth=${1} on=${is({ level: 'thread', thread: t.thread_id })} label=${t.title} count=${t.count}
                  expanded=${t.missions.length ? tOpen : null} onClick=${() => onSelect({ level: 'thread', thread: t.thread_id })} />
                ${tOpen && t.missions.length ? html`<ul class="mm-outline-sub">
                  ${t.missions.map((m) => html`<li key=${m.mission_id}>
                    <${Entry} depth=${2} on=${is({ level: 'thread', thread: t.thread_id, mission: m.mission_id })} label=${m.title} count=${m.count}
                      onClick=${() => onSelect({ level: 'thread', thread: t.thread_id, mission: m.mission_id })} />
                  </li>`)}
                </ul>` : null}
              </li>`;
            })}
          </ul>` : null}
        </li>`;
      })}
    </ul>
  </nav>`;
}

const encode = (s) => [s.level, s.role || s.thread || '', s.mission || ''].join('|');

function decode(value) {
  const [level, a, mission] = String(value).split('|');
  if (level === 'family') return { level, role: a || null };
  if (level === 'thread') return { level, thread: a || null, mission: mission || null };
  return { level };
}

/** The same outline as one select, for narrow screens. */
export function OutlineSelect({ entries, sel, onSelect }) {
  const { counts, families, threads } = entries;
  const title = (level) => LEVELS.find((l) => l.level === level).title;
  const current = LEVELS.find((l) => l.level === sel.level) || LEVELS[0];
  return html`<div class="mm-outline-select">
    <select class="input select" aria-label="Level of memory" value=${encode(sel)} onChange=${(e) => onSelect(decode(e.target.value))}>
      <option value="global||">${title('global')} (${counts.global})</option>
      <optgroup label=${title('family')}>
        <option value="family||">All role families (${counts.family})</option>
        ${families.map((r) => html`<option key=${r.role} value=${`family|${r.role}|`}>${r.label} (${r.count})</option>`)}
      </optgroup>
      <optgroup label=${title('thread')}>
        <option value="thread||">All threads (${counts.thread})</option>
        ${threads.map((t) => [
          html`<option key=${t.thread_id} value=${`thread|${t.thread_id}|`}>${t.title} (${t.count})</option>`,
          ...t.missions.map((m) => html`<option key=${m.mission_id} value=${`thread|${t.thread_id}|${m.mission_id}`}>${'   '}Mission: ${m.title} (${m.count})</option>`),
        ])}
      </optgroup>
      <option value="notes||">${title('notes')} (${counts.notes})</option>
    </select>
    <p class="mm-outline-line">${current.line}</p>
  </div>`;
}
