// Settings, on an install where people sign in: who you are, and for administrators, who else is here.
import { html, useState } from '../../lib/preact.js';
import { fmtCost, plural } from '../../lib/format.js';
import { useAsync, useNow } from '../../lib/hooks.js';
import { ago, fullTime } from '../../lib/time.js';
import { api, signOut } from '../../api.js';
import { Button, ErrorBox } from '../../components/ui.js';
import { attempt, confirmDialog, promptDialog } from '../../components/overlays.js';
import { Section } from './common.js';

export function AccountSection({ settings }) {
  const u = settings.user;
  return html`<${Section} id="set-account" title="Your account" desc="From your organization’s sign-in. Change it there.">
    <p><strong>${u.name || u.email || u.id}</strong>${u.name && u.email ? ` · ${u.email}` : ''}${u.role === 'admin' ? ' · administrator' : ''}</p>
    <div class="row"><${Button} onClick=${() => attempt(signOut)}>Sign out<//></div>
  <//>`;
}

const DAY = 86400000;
const day = (v) => new Date(v).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });

/** What happens to the private data of somebody who is disabled, in one sentence. */
function fate(p, now) {
  if (p.data_destroyed_at) return `Their private data was destroyed on ${day(p.data_destroyed_at)}.`;
  if (p.hold) {
    const by = p.hold.by ? ` by ${p.hold.by.name}` : '';
    return `Their private data is kept: a legal hold${by}, since ${day(p.hold.at)}. ${p.hold.reason ? `Reason: ${p.hold.reason}` : 'The reason cannot be shown.'}`;
  }
  if (!p.data_until) return '';
  const left = Math.ceil((new Date(p.data_until).getTime() - now) / DAY);
  return left > 0 ? `Their private data will be destroyed on ${day(p.data_until)}, in ${plural(left, 'day')}.` : 'Their private data is about to be destroyed.';
}

// What the record calls it -> in a sentence after the name of whoever did it.
const DONE = {
  disabled: 'disabled', enabled: 'enabled', held: 'put a hold on', released: 'released the hold on', 'put off': 'gave another week to',
  destroyed: 'destroyed the private data of', 'let go of': 'let go of the former account of',
};
const called = (p) => p.name || p.email || p.id;

function PeopleRecord({ record }) {
  const [older, setOlder] = useState([]);
  const [busy, setBusy] = useState(false);
  const [end, setEnd] = useState(false);
  if (record.error) return html`<${ErrorBox} error=${record.error} onRetry=${record.reload} compact />`;
  const latest = record.data || [];
  if (!latest.length) return null;
  const rows = [...latest, ...older.filter((r) => r.id < latest[latest.length - 1].id)];
  const more = async () => {
    setBusy(true);
    const found = await attempt(() => api.peopleRecord(rows[rows.length - 1].id));
    if (found) { setOlder([...older, ...found]); setEnd(!found.length); }
    setBusy(false);
  };
  return html`<details class="wk-more">
    <summary>What was done about people</summary>
    <ul class="net-rows" aria-label="What was done about people">
      ${rows.map((r) => html`<li key=${r.id} class="net-row people-row"><span class="ns-person">${r.by ? called(r.by) : 'Wardroom'} ${DONE[r.what] || r.what} <strong>${called(r.about)}</strong>
        <br /><span class="net-row-note">${fullTime(r.at)}${r.reason ? ` · ${r.reason}` : ''}</span></span></li>`)}
    </ul>
    ${latest.length < 200 || end ? null : html`<${Button} size="sm" variant="ghost" busy=${busy} onClick=${more}>Show earlier<//>`}
  </details>`;
}

export function PeopleSection({ me }) {
  const people = useAsync(() => api.people(), []);
  const record = useAsync(() => api.peopleRecord(), []);
  const [busy, setBusy] = useState(null);
  const now = useNow(60000);
  const change = async (p) => {
    const off = p.status === 'active';
    if (off && !(await confirmDialog({ title: `Disable ${p.name || p.email}?`, danger: true, confirmLabel: 'Disable',
      body: html`<p>They are signed out everywhere at once and their agents pause. You can enable them again.</p>
        <p>After 90 days their private threads, files and memory are destroyed for good, unless you put a hold on them. What they did in shared namespaces stays.</p>` }))) return;
    if (p.data_destroyed_at && !(await confirmDialog({ title: `Let ${p.name || p.email} back in?`, confirmLabel: 'Let them back in',
      body: html`<p>Their private data was destroyed on ${day(p.data_destroyed_at)} and does not come back. When they next sign in they get a new account, and have to be added to
        shared namespaces again. This entry goes away, and the record below keeps what was done.</p>` }))) return;
    await run(p, () => api.setPerson(p.id, off ? 'disabled' : 'active'), off ? 'Disabled' : p.data_destroyed_at ? 'They can sign in again' : 'Enabled');
  };
  const run = async (p, act, said) => {
    setBusy(p.id);
    await attempt(act, said);
    setBusy(null);
    people.reload();
    record.reload();
  };
  const hold = async (p) => {
    const reason = await promptDialog({ title: `Keep the private data of ${p.name || p.email}?`, label: 'Why, for whoever decides later whether it can go',
      placeholder: 'Legal hold: the case, and who asked for it', confirmLabel: 'Keep it' });
    if (reason) await run(p, () => api.holdPerson(p.id, reason), 'It is kept until the hold is released');
  };
  const release = async (p) => {
    if (await confirmDialog({ title: 'Release the hold?', danger: true, confirmLabel: 'Release',
      body: p.status === 'active' ? html`<p>Nothing is destroyed while ${p.name || p.email} is enabled.</p>`
        : html`<p>The private data of ${p.name || p.email} will be destroyed for good on ${day(Math.max(new Date(p.data_until || 0).getTime(), Date.now() + 7 * DAY))},
          or a little later. The other administrators are told that you released it.</p>` })) {
      await run(p, () => api.releasePerson(p.id), 'Released');
    }
  };
  return html`<${Section} id="set-people" title="People" desc="Everybody who has signed in, and what they use. You do not see what they work on.">
    ${people.error ? html`<${ErrorBox} error=${people.error} onRetry=${people.reload} compact />` : null}
    <ul class="net-rows" aria-label="People">
      ${(people.data || []).map((p) => html`<li key=${p.id} class="net-row people-row">
        <span class="ns-person"><strong>${p.name || p.id}</strong>${p.id === me ? ' (you)' : ''}<br />
          <span class="net-row-note">${p.email || 'no email'}${p.email && !p.email_verified ? ' (not verified)' : ''}${p.role === 'admin' ? ' · administrator' : ''}${' · '}${p.last_seen_at ? `here ${ago(p.last_seen_at, now)}` : 'never here'} · ${plural(p.running_agents, 'agent')} running · ${fmtCost(p.spent_today_usd)} today</span>
          ${p.status !== 'active' || p.hold ? html`<br /><span class="net-row-note">${fate(p, now)}</span>` : null}</span>
        ${p.hold ? html`<${Button} size="sm" variant="ghost" busy=${busy === p.id} onClick=${() => release(p)}>Release hold<//>`
          : p.data_until ? html`<${Button} size="sm" variant="ghost" busy=${busy === p.id} onClick=${() => hold(p)}>Keep data<//>` : null}
        ${p.id === me ? null : html`<${Button} size="sm" variant=${p.status === 'active' ? 'ghost' : 'default'} busy=${busy === p.id} onClick=${() => change(p)}>${p.status === 'active' ? 'Disable' : 'Enable'}<//>`}
      </li>`)}
    </ul>
    <${PeopleRecord} record=${record} />
  <//>`;
}
