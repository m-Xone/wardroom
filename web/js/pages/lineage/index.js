// Lineage index: one row per family. Which families exist, how deep they run, who is alive, what they know.
import { html, useMemo } from '../../lib/preact.js';
import { useAsync, useNow } from '../../lib/hooks.js';
import { plural, roleHue } from '../../lib/format.js';
import { ago } from '../../lib/time.js';
import { api } from '../../api.js';
import { useStore } from '../../store.js';
import { links } from '../../router.js';
import { ErrorBox, Loading } from '../../components/ui.js';
import { arrowNav } from '../../components/shortcuts.js';
import { useAgentsSignature, useThrottled } from '../memory/live.js';

const NO_ROLES = [];

function sentence(f) {
  const lessons = (f.lessons.family || 0) + (f.lessons.thread || 0);
  const known = lessons ? plural(lessons, 'lesson') : 'no lessons yet';
  if (!f.agents) return `No agents yet, ${known}`;
  return `${plural(f.agents, 'agent')} over ${plural(f.generations || 1, 'generation')}, ${f.living ? `${f.living} alive now` : 'none alive now'}, ${known}`;
}

export function LineageIndex() {
  const lineageVersion = useStore((s) => s.lineageVersion);
  const memoryVersion = useStore((s) => s.memoryVersion);
  const epoch = useStore((s) => s.epoch);
  const signature = useAgentsSignature();
  const version = useThrottled(`${lineageVersion}:${memoryVersion}:${signature}`, 500);
  const now = useNow();
  // The newest lesson of each family is the gist of its row. Lessons come newest-changed first; the index wants newest-written.
  const { data, error, loading, reload } = useAsync(() => Promise.all([api.lineage(), api.memory({ kind: 'lesson' })])
    .then(([lineage, lessons]) => ({ families: (lineage && lineage.families) || [], lessons: lessons || [] })), [version, epoch]);

  const newest = useMemo(() => {
    const out = {};
    for (const m of (data ? data.lessons : [])) {
      if (!m.role) continue;
      if (!out[m.role] || String(m.created_at) > String(out[m.role].created_at)) out[m.role] = m;
    }
    return out;
  }, [data]);

  const roles = useStore((s) => (s.settings && s.settings.roles) || NO_ROLES);
  const legacy = useMemo(() => new Set(roles.filter((r) => r.legacy).map((r) => r.id)), [roles]);
  const families = data ? data.families : [];
  const withLife = families.filter((f) => f.agents || f.lessons.family || f.lessons.thread);
  // Retired roles (planner, creator) get no new agents: a family of theirs is listed only if it ever had members.
  const empty = families.filter((f) => !(f.agents || f.lessons.family || f.lessons.thread) && !legacy.has(f.role));
  const agents = withLife.reduce((n, f) => n + f.agents, 0);
  const living = withLife.reduce((n, f) => n + f.living, 0);
  const deepest = withLife.reduce((best, f) => (f.generations > (best ? best.generations : 0) ? f : best), null);
  const lead = !data ? '' : !agents ? 'No agents have been created yet'
    : `${plural(withLife.filter((f) => f.agents).length, 'family', 'families')}, ${plural(agents, 'agent')}, ${living} alive now`;

  return html`<div class="page lin-page">
    <header class="page-head">
      <h1 class="page-title">Lineage</h1>
      <span class="page-sub" role="status">${lead}</span>
    </header>
    <div class="page-body lin-body">
      <div class="lin-index">
        ${error && !data ? html`<${ErrorBox} error=${error} onRetry=${reload} />` : null}
        ${loading && !data ? html`<${Loading} label="Loading families…" />` : null}
        ${data ? html`
          <p class="lin-intro">Agents of one role form a family. Each new agent descends from the most recent of its role that left lessons,
            inherits them, and is asked for its own when its work is done.${deepest && deepest.generations > 1
              ? ` The longest line so far is the ${deepest.label.toLowerCase()} family’s, ${plural(deepest.generations, 'generation')} deep.` : ''}</p>
          ${withLife.length ? html`<ul class="lin-fams" onKeyDown=${arrowNav('a.lin-fam')}>
            ${withLife.map((f) => {
              const m = newest[f.role];
              return html`<li key=${f.role}>
                <a class="lin-fam" href=${links.lineage(f.role)} style=${`--rh:${roleHue(f.role)}`}>
                  <span class="lin-fam-name role-text">${f.label}</span>
                  <span class="lin-fam-text">
                    <span class="lin-fam-line">${sentence(f)}</span>
                    <span class="lin-fam-gist">${m ? html`Newest lesson: “${m.title}”` : f.agents ? 'Nothing passed on yet' : ''}</span>
                  </span>
                  <span class="lin-fam-when">${f.last_born_at ? `newest born ${ago(f.last_born_at, now)}` : ''}</span>
                </a>
              </li>`;
            })}
          </ul>` : html`<p class="lin-empty">No family has begun. Start a thread: its lead is the first of the lead family, and the crews it
            commissions start the others. Each family’s agents, generations and lessons will be listed here.</p>`}
          ${empty.length && withLife.length ? html`<p class="lin-note muted">No agents yet in: ${empty.map((f, i) => html`${i ? ', ' : ''}<a class="mm-quiet-link"
            href=${links.lineage(f.role)}>${f.label}</a>`)}.</p>` : null}` : null}
      </div>
    </div>
  </div>`;
}
