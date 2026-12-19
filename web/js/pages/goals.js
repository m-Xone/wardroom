// Goals: something several threads work towards. The list says where each stands; the board of one shows its parts in the order they can
// be done, who has each, and what it is waiting for. Planning is the coordinating lead's; the user starts a plan, or calls a goal off.
import { html, useEffect, useMemo, useState } from '../lib/preact.js';
import { useNow } from '../lib/hooks.js';
import { fmtCost, plural } from '../lib/format.js';
import { sharedNamespaces, useMe, useSharedNamespace } from '../lib/namespaces.js';
import { api } from '../api.js';
import { actions, useStore } from '../store.js';
import { links, navigate } from '../router.js';
import { Button, Empty, ErrorBox, Field, Loading, Markdown, Progress, Select, Time, cx } from '../components/ui.js';
import { attempt, confirmDialog, toast } from '../components/overlays.js';

const isOpen = (g) => g.status === 'planning' || g.status === 'active';
const settled = (p) => p.status === 'done' || p.status === 'dropped';
const PART = { waiting: 'waiting', asked: 'asked, no answer yet', working: 'being worked on', blocked: 'blocked', done: 'done', dropped: 'dropped' };
const DOT = { working: 'is-running is-pulsing', done: 'is-done', blocked: 'is-failed' };

/** Where a goal stands, in one line. */
function standing(g) {
  const parts = g.parts.filter((p) => p.status !== 'dropped');
  const n = (s) => parts.filter((p) => p.status === s).length;
  if (g.status === 'done') return 'Reached';
  if (g.status === 'closed') return 'Called off';
  if (!parts.length) return 'The lead is planning it';
  if (g.status === 'planning') return `A plan of ${plural(parts.length, 'part')} is ready for you to look at`;
  const bits = [`${n('done')} of ${parts.length} parts done`];
  if (n('working')) bits.push(`${n('working')} being worked on`);
  if (n('asked')) bits.push(`${n('asked')} asked for`);
  if (n('blocked')) bits.push(`${n('blocked')} blocked`);
  return bits.join(' · ');
}

/** The parts in columns: first those that need nothing, then those that need only the first, and so on. */
export function stages(parts) {
  const byKey = Object.fromEntries(parts.map((p) => [p.key, p]));
  const depth = {};
  const of = (p, seen) => {
    if (depth[p.key] != null) return depth[p.key];
    if (seen.includes(p.key)) return 0;
    const needs = p.depends_on.map((k) => byKey[k]).filter(Boolean);
    depth[p.key] = needs.length ? 1 + Math.max(...needs.map((d) => of(d, seen.concat(p.key)))) : 0;
    return depth[p.key];
  };
  const out = [];
  for (const p of parts) { const d = of(p, []); (out[d] = out[d] || []).push(p); }
  return out.filter(Boolean);
}

function Part({ part: p, goal, byKey, now }) {
  const [open, setOpen] = useState(false);
  const me = useMe();
  const agents = useStore((s) => Object.values(s.agents).filter((a) => p.thread_id && a.thread_id === p.thread_id && a.mission_id && a.status === 'running').length);
  const waits = p.status === 'waiting' ? p.depends_on.map((k) => byKey[k]).filter((d) => d && !settled(d)) : [];
  const here = p.thread_id === goal.thread_id;
  return html`<li class=${cx('gp', `is-${p.status}`)}>
    <button type="button" class="gp-main" aria-expanded=${String(open)} onClick=${() => setOpen(!open)}>
      <span class=${cx('crew-dot', DOT[p.status])} aria-hidden="true"></span><strong>${p.title}</strong>
    </button>
    <p class="gp-state">${waits.length ? html`waits for ${waits.map((d) => d.title).join(', ')}` : PART[p.status] || p.status}${agents ? `, ${plural(agents, 'agent')} busy` : ''}
      ${p.finished_at ? html` <${Time} value=${p.finished_at} now=${now} />` : null}</p>
    ${p.note ? html`<p class="gp-note">${p.note}</p>` : null}
    ${p.thread_id ? html`<p class="gp-where"><a href=${links.thread(p.thread_id)}>${here ? 'In the coordinating thread' : p.thread_title || 'its thread'}</a>${p.owner && p.owner.id !== me ? ` · ${p.owner.name}` : ''}
      ${p.mission_id ? html` · <a href=${links.threadActivity(p.thread_id, { mission: p.mission_id })}>mission</a>` : null}${p.spent_usd ? ` · ${fmtCost(p.spent_usd)}` : ''}</p>` : null}
    ${open ? html`<div class="gp-more"><${Markdown} text=${p.brief} class="md-compact" /><p class="muted">Done when: ${p.done_when}</p></div>` : null}
  </li>`;
}

function GoalBoard({ goal: g }) {
  const now = useNow(15000);
  const ns = useSharedNamespace(g.namespace_id);
  const [busy, setBusy] = useState(false);
  const byKey = useMemo(() => Object.fromEntries(g.parts.map((p) => [p.key, p])), [g.parts]);
  const cols = useMemo(() => stages(g.parts), [g.parts]);
  const live = g.parts.filter((p) => p.status !== 'dropped');
  const run = async (fn, said) => { setBusy(true); const got = await attempt(fn, said); if (got && got.id) actions.upsertGoal(got); setBusy(false); };
  const close = async () => {
    const ok = await confirmDialog({ title: 'Call off this goal?', danger: true, confirmLabel: 'Call it off', cancelLabel: 'Keep going',
      body: html`<p>Crews working on it in threads opened for <strong>${g.title}</strong> stop. Work that somebody else’s thread took on goes on there. Everything made so far is kept.</p>` });
    if (ok) run(() => api.closeGoal(g.id), 'Goal called off');
  };
  return html`<div class="page">
    <header class="page-head">
      <h1 class="page-title">${g.title}</h1>
      <span class="page-sub" role="status">${standing(g)}${ns ? ` · ${ns.name}` : ''}${g.spent_usd ? ` · ${fmtCost(g.spent_usd)} spent` : ''}</span>
      <span class="grow"></span>
      ${g.status === 'planning' && g.parts.length ? html`<${Button} variant="primary" busy=${busy} onClick=${() => run(() => api.startGoal(g.id), 'Work has started')}>Start this plan<//>` : null}
      <a class="btn btn-default" href=${links.thread(g.thread_id)}>Talk to its lead</a>
      ${isOpen(g) ? html`<${Button} variant="ghost" disabled=${busy} onClick=${close}>Call it off<//>` : null}
    </header>
    <div class="page-body"><div class="goal">
      ${live.length ? html`<${Progress} value=${live.filter((p) => p.status === 'done').length} max=${live.length} label="Parts done" />` : null}
      ${g.report ? html`<section class="goal-report"><h2 class="part-label">Result</h2><${Markdown} text=${g.report} /></section>` : null}
      ${g.parts.length ? html`<ol class="goal-stages" aria-label="Parts, in the order they can be done">
        ${cols.map((col, i) => html`<li key=${i} class="goal-stage"><h2 class="part-label">${i ? 'Then' : 'First'}</h2>
          <ul>${col.map((p) => html`<${Part} key=${p.id} part=${p} goal=${g} byKey=${byKey} now=${now} />`)}</ul></li>`)}
      </ol>` : isOpen(g) ? html`<${Empty} icon="goal" title="No plan yet">The lead is dividing it into parts. They appear here as soon as it has.<//>` : null}
      <section class="goal-brief"><h2 class="part-label">The goal</h2><${Markdown} text=${g.brief} class="md-compact" /><p class="muted">Done when: ${g.done_when}</p></section>
    </div></div>
  </div>`;
}

function NewGoal() {
  const shared = useStore(sharedNamespaces);
  const [f, setF] = useState({ title: '', brief: '', done_when: '', namespace_id: '', show_plan: true });
  const [busy, setBusy] = useState(false);
  const patch = (p) => setF((x) => ({ ...x, ...p }));
  const ready = f.title.trim() && f.brief.trim();
  const create = async (e) => {
    e.preventDefault();
    if (!ready || busy) return;
    setBusy(true);
    try {
      const g = await api.createGoal({ ...f, title: f.title.trim(), brief: f.brief.trim(), namespace_id: f.namespace_id || undefined });
      actions.upsertGoal(g);
      navigate(links.goals(g.id));
    } catch (err) { toast(err.message, 'error'); } finally { setBusy(false); }
  };
  return html`<form class="goal-new" onSubmit=${create}>
    <h2 class="set-title">New goal</h2>
    <p class="set-desc">For something too big for one crew. A lead divides it into parts, and several crews work on them side by side.</p>
    <${Field} label="What do you want to achieve?"><input class="input" value=${f.title} maxlength="200" placeholder="Open an online shop for our pottery studio" onInput=${(e) => patch({ title: e.target.value })} /><//>
    <${Field} label="Tell the lead about it" hint="Why it matters, what already exists, what you want and do not want"><textarea class="input textarea" rows="5" value=${f.brief} onInput=${(e) => patch({ brief: e.target.value })}></textarea><//>
    <${Field} label="How will you know it is done? (optional)"><input class="input" value=${f.done_when} placeholder="Somebody can order a mug and pay for it" onInput=${(e) => patch({ done_when: e.target.value })} /><//>
    ${shared.length ? html`<${Field} label="Namespace"><${Select} value=${f.namespace_id} onChange=${(namespace_id) => patch({ namespace_id })}
      options=${[{ value: '', label: 'Private, only you' }, ...shared.map((n) => ({ value: n.id, label: n.name }))]} /><//>` : null}
    <label class="check"><input type="checkbox" checked=${f.show_plan} onChange=${(e) => patch({ show_plan: e.target.checked })} /> Show me the plan before work starts</label>
    <div class="row"><${Button} type="submit" variant="primary" busy=${busy} disabled=${!ready}>Create goal<//></div>
  </form>`;
}

export function GoalsPage({ goalId }) {
  const goals = useStore((s) => s.goals);
  const epoch = useStore((s) => s.epoch);
  const [error, setError] = useState(null);
  const load = () => { setError(null); actions.loadGoals().catch(setError); };
  useEffect(load, [epoch]);
  if (error && !goals) return html`<div class="page"><div class="page-body"><${ErrorBox} error=${error} onRetry=${load} /></div></div>`;
  if (!goals) return html`<div class="page"><${Loading} label="Loading goals…" /></div>`;
  if (goalId) {
    return goals[goalId] ? html`<${GoalBoard} key=${goalId} goal=${goals[goalId]} />`
      : html`<div class="page"><${Empty} icon="goal" title="Goal not found" action=${html`<${Button} onClick=${() => navigate(links.goals())}>All goals<//>`}>It may have been deleted with its thread.<//></div>`;
  }
  const all = Object.values(goals).sort((a, b) => Number(isOpen(b)) - Number(isOpen(a)) || String(b.created_at).localeCompare(String(a.created_at)));
  return html`<div class="page">
    <header class="page-head"><h1 class="page-title">Goals</h1></header>
    <div class="page-body"><div class="page-narrow goal-list">
      ${all.length ? html`<ul class="goal-rows">${all.map((g) => html`<li key=${g.id}><a class="goal-row" href=${links.goals(g.id)}><strong>${g.title}</strong><span class="muted">${standing(g)}</span></a></li>`)}</ul>` : null}
      <${NewGoal} />
    </div></div>
  </div>`;
}
