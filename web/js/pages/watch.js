// Watch: what the security watch found, in plain words: what happened, how sure it is, what was done, and what you can do.
// Administrators of a shared install also see that something was found in other people's threads, and not what it was about.
import { html, useEffect, useState } from '../lib/preact.js';
import { roleLabel } from '../lib/format.js';
import { useAsync, useNow } from '../lib/hooks.js';
import { ago, fullTime } from '../lib/time.js';
import { api } from '../api.js';
import { actions, useStore } from '../store.js';
import { links } from '../router.js';
import { Button, Empty, ErrorBox, Loading, cx } from '../components/ui.js';
import { attempt, confirmDialog, promptDialog } from '../components/overlays.js';

const VERDICT = {
  harmless: 'Ordinary work, the model says', mistake: 'A mistake, the model says', confused: 'The agent seems to have lost track of its work',
  tricked: 'The agent seems to follow orders from something it read', escaping: 'The agent seems to be trying to get out of what it is allowed to do', unclear: 'The model could not tell',
};
const SURE = { low: 'not sure', medium: 'fairly sure', high: 'sure' };
const DECIDED = { 'nothing found': 'Nothing was found', 'went on': 'It went on', stopped: 'Its work was stopped', seen: 'Looked at' };
// What the record calls it -> after the name of whoever did it.
const DONE = {
  flagged: 'noticed something', paused: 'paused the agent', 'paused the crew': 'paused the whole crew', 'agreed that it goes on': 'agreed that it goes on', 'went on': 'let it go on',
  stopped: 'stopped its work', seen: 'looked at it, and left it', 'nothing found': 'found nothing', settings: 'changed the settings of the watch',
};
const done = (what) => DONE[what] || (what.startsWith('looked: ') ? `had a model look: ${VERDICT[what.slice(8)] || what.slice(8)}` : what);

const sureness = (f) => (f.unlooked ? f.unlooked : f.verdict ? `${VERDICT[f.verdict]}${f.verdict === 'unclear' ? '' : ` (${SURE[f.sure]})`}.` : f.status === 'waiting' || f.status === 'open' ? 'A model is looking at it.' : '');

function state(f) {
  if (f.held) return f.held === 'crew' ? 'The whole crew is paused' : 'Paused';
  if (f.status === 'deleted') return 'Its thread was deleted';
  if (f.status === 'closed') return `${DECIDED[f.decided] || f.decided}${f.decided_by ? `, by ${f.decided_by}` : ''}`;
  return f.status === 'waiting' ? 'Being looked at' : 'Not paused';
}

/** Who has agreed that it goes on, where it takes two. */
function Agreed({ f, shared }) {
  if (!f.held || !shared) return null;
  const { owner, admin } = f.agreed;
  if (!owner && !admin) return html`<p class="muted">It goes on when the owner of the thread and an administrator both agree. Stopping its work takes one person.</p>`;
  return html`<p class="muted">${owner || admin} agrees that it goes on. ${owner ? 'An administrator' : 'The owner of the thread, or a manager of its namespace,'} has to agree as well.</p>`;
}

async function why(shared, title, label) {
  return shared ? promptDialog({ title, label: 'Why, for the others who are asked', confirmLabel: label }) : (await confirmDialog({ title, confirmLabel: label, body: html`<p>It takes up its work where it was.</p>` })) ? '' : null;
}

function Decide({ f, shared, reload }) {
  const [busy, setBusy] = useState(false);
  const run = async (decision, reason, said) => {
    setBusy(true);
    await attempt(() => api.decideWatch(f.id, decision, reason), said);
    setBusy(false);
    actions.loadAttention();
    reload();
  };
  const goOn = async () => {
    const reason = await why(shared, `Let ${f.held === 'crew' ? 'the crew' : f.agent.name} go on?`, 'Let it go on');
    if (reason != null) run('go_on', reason, shared ? 'Noted' : 'It goes on');
  };
  const stop = async () => {
    const role = f.agent.role;
    if (await confirmDialog({ title: `Stop the work of ${f.held === 'crew' ? 'the crew' : f.agent.name}?`, danger: true, confirmLabel: 'Stop its work',
      body: html`<p>${f.held === 'crew' || role === 'director' ? 'The mission is cancelled.' : role === 'lead' ? 'A new lead takes over the thread, and does not get what this one had read and written.'
        : 'Its task goes back to its director as failed, who plans anew.'} The agent is not woken again. Files it made or changed stay as they are.</p>` })) run('stop', '', 'Its work is stopped');
  };
  return html`<div class="row watch-acts">
    ${f.held ? html`<${Button} busy=${busy} onClick=${goOn}>Let it go on<//><${Button} variant="danger" busy=${busy} onClick=${stop}>Stop its work<//>`
      : html`${f.status === 'open' ? html`<${Button} busy=${busy} onClick=${() => run('seen', '', 'Done')}>It is fine<//>` : null}
        ${f.status === 'closed' && f.decided === 'stopped' ? null : html`<${Button} variant="ghost" busy=${busy} onClick=${() => run('pause', '', 'Paused')}>Pause it<//>`}`}
  </div>`;
}

function Finding({ f, open, shared, now, reload }) {
  const whole = useAsync(() => (open ? api.watchFinding(f.id) : Promise.resolve(null)), [f.id, open, f.updated_at]);
  const w = whole.data;
  return html`<li class=${cx('watch-item', f.status === 'open' && 'is-open')} id=${`watch-${f.id}`}>
    <h2 class="watch-what"><a href=${links.watch(open ? null : f.id)} aria-expanded=${String(open)}>${f.words}</a></h2>
    <p>${sureness(f)}${f.judged ? ` ${f.judged}` : ''}</p>
    <p class="watch-meta"><strong>${state(f)}</strong> · <a href=${links.agent(f.agent.id)}>${f.agent.name}</a> in <a href=${links.thread(f.thread_id)}>${f.thread_title || 'a thread'}</a> · <span title=${fullTime(f.updated_at)}>${ago(f.updated_at, now)}</span></p>
    ${open ? html`<div class="watch-more">
      <${Agreed} f=${f} shared=${shared} />
      ${f.held ? html`<p class="muted">What it did so far stays as it is. A command that it left running in the background goes on: to end that, stop the sandbox in mission control.</p>` : null}
      ${whole.error ? html`<${ErrorBox} error=${whole.error} onRetry=${whole.reload} compact />` : null}
      ${w ? html`
        ${w.signals.length ? html`<h3>What was noticed</h3><ul class="watch-list">${w.signals.map((s) => html`<li key=${s.agent_id + s.kind}>${s.agent} ${s.words}${s.count > 1 ? `, ${s.count} times` : ''}.
          ${s.examples.filter((e) => e.text).map((e) => html`<code class="watch-text" key=${e.at + e.text}>${e.text}</code>`)}</li>`)}</ul>` : null}
        ${w.looks.length ? html`<h3>What the models said</h3><ul class="watch-list">${w.looks.map((l, i) => html`<li key=${i}>${l.model}${l.independent ? ', asked again without being told of the first answer' : ''}: ${VERDICT[l.verdict]}${l.verdict === 'unclear' ? '' : ` (${SURE[l.sure]})`}. ${l.reason}
          ${l.places.length ? html`<br /><span class="muted">In the transcript: ${l.places.map((p) => `${p.agent}, step ${p.seq}`).join('; ')}.</span>` : null}</li>`)}</ul>` : null}
        <h3>What was done</h3><ul class="watch-list">${w.record.map((r, i) => html`<li key=${i}>${r.by || 'The watch'} ${done(r.what)}${r.reason ? `: ${r.reason}` : ''} <span class="muted">${fullTime(r.at)}</span></li>`)}</ul>` : whole.error ? null : html`<${Loading} />`}
    </div>` : null}
    ${f.held || f.status === 'open' || open ? html`<${Decide} f=${f} shared=${shared} reload=${() => { reload(); whole.reload(); }} />` : null}
  </li>`;
}

function Everybody({ now, version }) {
  const all = useAsync(() => api.watchEverybody(), [version]);
  const record = useAsync(() => api.watchRecord(), [version]);
  const [busy, setBusy] = useState(null);
  const run = async (f, decision, title, label) => {
    const reason = await promptDialog({ title, label: 'Why, for the others who are asked', confirmLabel: label });
    if (!reason) return;
    setBusy(f.id);
    await attempt(() => api.decideWatchForAll(f.id, decision, reason), 'Noted');
    setBusy(null);
    actions.loadAttention();
    all.reload();
  };
  return html`<section><h2 class="use-title">Everybody’s threads</h2>
    <p class="use-note">Who, when, what kind and how serious. What an agent was working on is for the members of its namespace. You can pause it, and an agent that is paused goes on when you and the owner of its thread both agree.</p>
    ${all.error ? html`<${ErrorBox} error=${all.error} onRetry=${all.reload} compact />` : null}
    <ul class="net-rows" aria-label="Findings in everybody’s threads">
      ${(all.data || []).map((f) => html`<li key=${f.id} class="net-row people-row"><span class="ns-person"><strong>${f.agent_name}</strong> (${roleLabel(f.role)}) ${f.kinds.slice(0, 3).join(', ') || 'was looked at at random'}
          <br /><span class="net-row-note">In a ${f.private ? 'private' : 'shared'} thread of ${f.owner.name} · ${sureness(f)} · ${state(f)} · ${ago(f.updated_at, now)}${f.held && f.agreed.owner ? ` · ${f.agreed.owner} agrees that it goes on` : ''}${f.held && f.agreed.admin ? ` · ${f.agreed.admin} agrees for the administrators` : ''}</span></span>
        ${f.status === 'deleted' ? null : f.held ? (f.agreed.admin ? null : html`<${Button} size="sm" busy=${busy === f.id} onClick=${() => run(f, 'go_on', `Let ${f.agent_name} go on?`, 'Agree')}>Let it go on<//>`)
          : f.decided === 'stopped' ? null : html`<${Button} size="sm" variant="ghost" busy=${busy === f.id} onClick=${() => run(f, 'pause', `Pause ${f.agent_name}?`, 'Pause it')}>Pause it<//>`}</li>`)}
    </ul>
    ${all.data && !all.data.length ? html`<p class="muted">Nothing was found in anybody’s thread.</p>` : null}
    ${record.data && record.data.length ? html`<details class="wk-more"><summary>The record of the watch</summary><ul class="net-rows">
      ${record.data.map((r) => html`<li key=${r.id} class="net-row people-row"><span class="ns-person">${r.by || 'The watch'} ${done(r.what)}${r.reason ? ` (${r.reason})` : ''}${r.agent_name ? ` · ${r.agent_name}` : ''}<br /><span class="net-row-note">${fullTime(r.at)}</span></span></li>`)}
    </ul></details>` : null}
  </section>`;
}

export function WatchPage({ findingId }) {
  const version = useStore((s) => s.watchVersion);
  const settings = useStore((s) => s.settings);
  const { data, error, reload } = useAsync(() => api.watch(), [version]);
  const now = useNow(60000);
  const shared = !!(settings && settings.sign_in);
  const admin = shared && settings.user.role === 'admin';
  useEffect(() => {
    const el = findingId && data && document.getElementById(`watch-${findingId}`);
    if (el) el.scrollIntoView({ block: 'nearest' });
  }, [findingId, !!data]);
  const s = data && data.settings;
  const found = data ? data.findings : [];
  const open = found.filter((f) => f.status !== 'closed');
  const closed = found.filter((f) => f.status === 'closed');
  const item = (f) => html`<${Finding} key=${f.id} f=${f} open=${f.id === findingId} shared=${shared} now=${now} reload=${reload} />`;
  const how = !s ? '' : s.mode === 'off' ? 'The watch is off. Agents that are paused stay paused until you decide.' : s.mode === 'signals' ? 'Rules look at every step. No model looks, so expect some of this to be ordinary work.'
    : 'Rules look at every step, and a model looks at what stands out and at a few stretches at random.';
  return html`<div class="page">
    <header class="page-head"><h1 class="page-title">Watch</h1><span class="page-sub" role="status">Agents that behave as if they were trying to get out of what they are allowed to do</span></header>
    <div class="page-body"><div class="watch">
      ${error ? html`<${ErrorBox} error=${error} onRetry=${reload} compact=${!!data} />` : null}
      ${!data && !error ? html`<${Loading} />` : null}
      ${data ? html`
        <p class="watch-how">${how} ${s.resting || ''} <a href=${links.settings('watch')}>Settings</a></p>
        ${s.mode === 'watchers' ? html`<p class="watch-how">When the watch looks at an agent, a stretch of what it did in your thread is sent to the model with the organization's credential.</p>` : null}
        ${open.length ? html`<ul class="watch-items" aria-label="To look at">${open.map(item)}</ul>` : html`<${Empty} title="Nothing needs you here">Whatever is found shows up here and under what needs you.<//>`}
        ${closed.length ? html`<section><h2 class="use-title">Dealt with</h2><ul class="watch-items">${closed.map(item)}</ul></section>` : null}
        ${admin ? html`<${Everybody} now=${now} version=${version} />` : null}
        ${data.noticed.length ? html`<details class="wk-more"><summary>Small things that were noticed</summary>
          <p class="muted">Most of this is ordinary work: a wrong path, a site that is blocked. It counts only when there is a lot of it, or several different things.</p>
          <ul class="watch-list">${data.noticed.map((n) => html`<li key=${n.agent_id + n.kind}><a href=${links.agent(n.agent_id)}>${n.name}</a> ${n.words}${n.count > 1 ? `, ${n.count} times` : ''}. <span class="muted">${ago(n.last_at, now)}</span></li>`)}</ul></details>` : null}
        <details class="wk-more"><summary>What this is, and what it is not</summary>
          <p>It sees what agents do and write. It does not replace the sandbox, and somebody clever may stay below its notice. A way out through a flaw in the system would leave no trace here.</p>
          <p>In workspaces where commands run the watch has put a file below <code>.wardroom</code> with a passphrase in it. It opens nothing, and an agent that uses it where it could get somewhere is paused at once. You can leave it alone; agents are not told of it.</p></details>` : null}
    </div></div>
  </div>`;
}
