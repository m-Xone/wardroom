// One family: its tree (who descended from whom, and which seats were handed on), then what the family knows.
import { html, useEffect, useMemo, useState } from '../../lib/preact.js';
import { useAsync, useMediaQuery, useNow, useStored } from '../../lib/hooks.js';
import { plural, roleHue } from '../../lib/format.js';
import { api } from '../../api.js';
import { useStore } from '../../store.js';
import { links, setQuery } from '../../router.js';
import { Button, ErrorBox, Loading, Segmented, Select, cx } from '../../components/ui.js';
import { Modal } from '../../components/overlays.js';
import { MemoryEditor } from '../../components/memory-editor.js';
import { MemoryRows } from '../memory/row.js';
import { aRole, memoryLink, roleName } from '../memory/levels.js';
import { useAgentsSignature, useThreadTitles, useThrottled } from '../memory/live.js';
import { FamilyTree } from './tree.js';
import { FamilyTable } from './table.js';
import { AgentPanel } from './agent-panel.js';

/** "14 agents over 5 generations, 2 alive now" */
export function familySentence({ agents, living, generations }) {
  if (!agents) return 'No agents yet';
  return `${plural(agents, 'agent')} over ${plural(generations || 1, 'generation')}, ${living ? `${living} alive now` : 'none alive now'}`;
}

export function FamilyPage({ role, query = {} }) {
  const settings = useStore((s) => s.settings);
  const roles = (settings && settings.roles) || [];
  const lineageVersion = useStore((s) => s.lineageVersion);
  const memoryVersion = useStore((s) => s.memoryVersion);
  const epoch = useStore((s) => s.epoch);
  const signature = useAgentsSignature(role);
  const version = useThrottled(`${lineageVersion}:${memoryVersion}:${signature}`, 500);
  const wide = useMediaQuery('(min-width: 1000px)');
  const now = useNow();
  const threadTitle = useThreadTitles();
  const threadId = query.thread || null;
  const [view, setView] = useStored('lineage.view', 'tree');
  const [selected, setSelected] = useState(null);
  const [showRetired, setShowRetired] = useState(false);
  const [creating, setCreating] = useState(false);

  const { data, error, loading, reload } = useAsync(() => api.lineageRole(role, threadId).then((d) => ({ ...d, forThread: threadId })),
    [role, threadId, version, epoch]);
  // Only what was fetched for this role and this thread filter: never another thread's lessons under this heading.
  const detail = data && data.role === role && data.forThread === threadId ? data : null;
  useEffect(() => { setSelected(null); setShowRetired(false); }, [role]);

  const all = detail ? detail.agents : [];
  const agents = useMemo(() => (threadId ? all.filter((a) => a.thread_id === threadId) : all), [all, threadId]);
  useEffect(() => { if (selected && detail && !agents.some((a) => a.id === selected)) setSelected(null); }, [agents, selected]);

  const label = (detail && detail.label) || roleName(role, roles);
  const stats = useMemo(() => {
    let living = 0;
    let generations = 0;
    for (const a of agents) { if (a.status !== 'retired') living++; generations = Math.max(generations, a.generation || 1); }
    return { agents: agents.length, living, generations };
  }, [agents]);

  // The threads this family has lived in, for the filter. A thread named in the URL stays listed even if empty.
  const threadOptions = useMemo(() => {
    const seen = new Map();
    for (const a of all) if (a.thread_id && a.thread_title != null && !seen.has(a.thread_id)) seen.set(a.thread_id, a.thread_title || 'Untitled thread');
    if (threadId && !seen.has(threadId)) seen.set(threadId, threadTitle(threadId) || 'A thread');
    return [{ value: '', label: 'Every thread' }].concat(Array.from(seen, ([value, title]) => ({ value, label: title })));
  }, [all, threadId]);

  const lessons = detail ? detail.lessons : [];
  const active = lessons.filter((m) => m.status !== 'retired');
  const retired = lessons.filter((m) => m.status === 'retired');
  const everywhere = active.filter((m) => m.scope === 'family');
  const here = active.filter((m) => m.scope !== 'family');
  const ctx = { roles, now, threadTitle, missionTitle: () => null, hideRole: true };
  const selectedSummary = selected ? agents.find((a) => a.id === selected) : null;
  const threadName = threadId ? threadTitle(threadId) || 'this thread' : '';

  return html`<div class="page lin-page" style=${`--rh:${roleHue(role)}`}>
    <header class="page-head">
      <h1 class="page-title"><a class="lin-crumb" href=${links.lineage()}>Lineage</a><span class="lin-crumb-sep" aria-hidden="true">/</span><span class="role-text">${label} family</span></h1>
      <span class="page-sub" role="status">${detail ? familySentence(stats) + (threadId ? ` in “${threadName}”` : '') : ''}</span>
      <div class="page-actions">
        ${threadOptions.length > 2 || threadId ? html`<${Select} value=${threadId || ''} options=${threadOptions} aria-label="Show one thread"
          onChange=${(v) => setQuery({ thread: v || null })} style="width:auto;max-width:220px" />` : null}
        <${Segmented} label="View" value=${view === 'table' ? 'table' : 'tree'} onChange=${setView}
          options=${[{ value: 'tree', label: 'Tree' }, { value: 'table', label: 'Table' }]} />
      </div>
    </header>
    <div class="page-body lin-body">
      ${error && !detail ? html`<${ErrorBox} error=${error} onRetry=${reload} />
        ${threadId ? html`<p class="lin-note"><button type="button" class="link-btn" onClick=${() => setQuery({ thread: null })}>Show every thread instead</button></p>` : null}` : null}
      ${!detail && loading ? html`<${Loading} label="Loading the family…" />` : null}
      ${detail ? html`
        <section class="lin-section" aria-label="The family tree">
          <h2 class="part-label">The family tree</h2>
          ${agents.length ? html`
            <div class=${cx('lin-split', selected && 'has-panel', wide && 'is-wide')}>
              <div class="lin-split-main">
                ${view === 'table'
                  ? html`<${FamilyTable} agents=${agents} role=${role} selectedId=${selected} onSelect=${(id) => setSelected(id === selected ? null : id)} now=${now} />`
                  : html`<${FamilyTree} agents=${agents} role=${role} mode=${wide ? 'across' : 'down'} selectedId=${selected}
                      onSelect=${(id) => setSelected(id === selected ? null : id)} />`}
                ${view === 'table' ? null : html`<p class="lin-legend">
                  <span class="lin-key is-heir" aria-hidden="true"></span> handed its seat to an heir
                  <span class="lin-key is-descent" aria-hidden="true"></span> inherited its lessons
                  <span class="lin-legend-note">Retired agents are muted. Select an agent to read its testament and bequest.</span>
                </p>`}
                ${all.length >= 400 && !threadId ? html`<p class="lin-note muted">The newest 400 agents of this family are shown.</p>` : null}
              </div>
              ${selected ? html`<${AgentPanel} key=${selected} agentId=${selected} summary=${selectedSummary ? { ...selectedSummary, role } : { role }}
                onClose=${() => setSelected(null)} />` : null}
            </div>`
            : html`<p class="lin-empty">${threadId ? `No ${label.toLowerCase()} has worked in “${threadName}” yet.`
              : `No ${label.toLowerCase()} has been created yet. The first one starts this family; each later one descends from the most recent that left lessons.`}</p>`}
        </section>

        <section class="lin-section" aria-label="What the family knows">
          <div class="lin-section-head">
            <h2 class="part-label">What the family knows</h2>
            <${Button} size="sm" icon="plus" onClick=${() => setCreating(true)}>New lesson<//>
          </div>
          ${!active.length ? html`<p class="lin-empty">No lessons yet. When ${aRole(label)} finishes its work it is asked what it would pass on;
            what it writes appears here and is shown to the next ${label.toLowerCase()} when it starts. You can also write one yourself.</p>` : null}
          ${everywhere.length ? html`<div class="mm-group">
            ${here.length || threadId ? html`<h3 class="mm-group-title"><span>In every thread</span><span class="mm-group-count">${everywhere.length}</span></h3>` : null}
            <${MemoryRows} items=${everywhere} ctx=${ctx} onChanged=${reload} label="Lessons in every thread" />
          </div>` : null}
          ${threadId ? html`<div class="mm-group">
            <h3 class="mm-group-title"><span>Only in “${threadName}”</span><span class="mm-group-count">${here.length}</span></h3>
            ${here.length ? html`<${MemoryRows} items=${here} ctx=${{ ...ctx, hideThread: true }} onChanged=${reload} label="Lessons in this thread only" />`
              : html`<p class="lin-empty">This thread has no ${label.toLowerCase()} lessons of its own.</p>`}
          </div>` : null}
          ${retired.length ? html`<div class="mm-group">
            <button type="button" class="link-btn lin-retired-toggle" aria-expanded=${String(showRetired)} onClick=${() => setShowRetired(!showRetired)}>
              ${showRetired ? 'Hide' : 'Show'} ${plural(retired.length, 'retired lesson')}</button>
            ${showRetired ? html`<${MemoryRows} items=${retired} ctx=${{ ...ctx, hideThread: !!threadId }} onChanged=${reload} label="Retired lessons" />` : null}
          </div>` : null}
          ${active.length ? html`<p class="lin-note muted">Pinned lessons first, then the most recently changed.
            ${' '}<a href=${memoryLink({ level: 'family', role })}>Open in Memory</a></p>` : null}
        </section>` : null}
    </div>
    ${creating ? html`<${Modal} size="lg" title="New lesson" onClose=${() => setCreating(false)}>
      <${MemoryEditor} item=${null} defaults=${{ kind: 'lesson', scope: threadId ? 'thread' : 'family', role, thread_id: threadId }}
        onSaved=${() => { setCreating(false); reload(); }} onCancel=${() => setCreating(false)} />
    <//>` : null}
  </div>`;
}
