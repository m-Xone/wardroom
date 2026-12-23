// Settings: who read what. An administrator reads somebody's content only through the unlock service (/unlock/), with a second
// administrator's approval, and the members of the namespace are told here and by email: who asked, who approved, why, and, once it
// ended, every record that was opened. Administrators also find emergency unlocks here, and the way to the unlock service.
import { html } from '../../lib/preact.js';
import { useAsync } from '../../lib/hooks.js';
import { fullTime } from '../../lib/time.js';
import { api } from '../../api.js';
import { links } from '../../router.js';
import { ErrorBox, Loading } from '../../components/ui.js';
import { Section } from './common.js';

const TABLES = { threads: 'Thread', messages: 'Message', agents: 'Agent', transcript: 'Agent transcript', missions: 'Mission', tasks: 'Task',
  decisions: 'Decision', bus: 'Message between agents', memory: 'Memory', goals: 'Goal', requests: 'Request' };

function mailSaid(mail) {
  const bad = Object.values(mail || {}).filter((m) => m !== 'sent');
  return bad.length ? html`<p class="set-note">${bad[0]}</p>` : null;
}

function Notice({ n }) {
  const named = (p) => (p.email ? `${p.name} (${p.email})` : p.name);
  const who = n.by ? named(n.by) : 'An administrator';
  const how = n.approved_by ? `approved by ${named(n.approved_by)}` : 'alone, in an emergency';
  if (n.kind === 'not opened') return html`<div class="net-block"><h3 class="net-title">${who} asked for access, and it did not open</h3><p>${n.reason}</p></div>`;
  if (n.kind === 'key' || n.kind === 'keys forgotten') {
    return html`<div class="net-block"><h3 class="net-title">${n.what === 'security keys forgotten' ? `The security keys of ${who} were forgotten`
      : n.what === 'security key vouched for' ? `${who} vouched for a key of ${n.for ? named(n.for) : 'another administrator'}`
        : n.what === 'link by vouching removed' ? `The record that ${who} vouched for ${n.for ? named(n.for) : 'another administrator'} was removed`
          : n.what === 'set-up opened again' ? 'Security keys are being set up again' : `${who} registered a security key`}
      <span class="net-count">${fullTime(n.at)}</span></h3>${n.reason ? html`<p>${n.reason}</p>` : null}</div>`;
  }
  const what = n.scope && n.scope.thread ? 'one thread' : 'a namespace';
  const state = n.for_admins ? (n.kind === 'reviewed' ? `reviewed by ${n.reviewed ? n.reviewed.by.name : 'another administrator'}` : `to be reviewed by ${fullTime(n.review_due)}`)
    : n.kind === 'open' ? `open until ${fullTime(n.ends_at)}` : `ended ${fullTime(n.ended_at)}`;
  return html`<div class="net-block">
    <h3 class="net-title">${who}, ${how}: ${what} <span class="net-count">${state}</span></h3>
    <p>${n.reason}</p>
    ${n.held ? html`<p class="set-note">Telling you was delayed for a legal case (${n.held.case}) until ${fullTime(n.held.until)}.</p>` : null}
    ${mailSaid(n.mail)}
    ${n.searches ? html`<p class="set-note">${n.searches} searches were made, whatever they found.</p>` : null}
    ${n.opened.length ? html`<ul class="net-rows" aria-label="What was read">
      ${n.opened.map((o) => html`<li key=${o.table + o.id} class="net-row">
        <span>${TABLES[o.table] || o.table}${o.title ? html` in ${o.thread_id ? html`<a href=${links.thread(o.thread_id)}>${o.title}</a>` : o.title}` : ''}</span>
        <span class="net-row-note">${fullTime(o.at)}</span></li>`)}
    </ul>` : n.kind === 'ended' ? html`<p class="set-note">Nothing was read.</p>` : null}
  </div>`;
}

export function SupervisedSection({ admin }) {
  const { data, error, loading, reload } = useAsync(() => api.accessNotices(), []);
  return html`<${Section} id="set-supervised" title="Who read what"
    desc="An administrator can read your content only through the unlock service, with a second administrator's approval, for a limited time. You are told here and by email, with their names, and once it ends, with every record that was opened.">
    ${admin ? html`<p><a href="/auth/unlock">Open the unlock service</a> to register a security key, ask for access, approve or review.</p>` : null}
    ${error ? html`<${ErrorBox} error=${error} onRetry=${reload} compact />` : null}
    ${loading && !data ? html`<${Loading} label="Loading…" />` : null}
    ${data && !data.length ? html`<p class="set-note">Nobody has read your content this way.</p>` : null}
    ${(data || []).map((n) => html`<${Notice} key=${n.id} n=${n} />`)}
  <//>`;
}
