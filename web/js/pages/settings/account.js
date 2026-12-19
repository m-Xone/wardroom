// Settings, on an install where people sign in: who you are, and for administrators, who else is here.
import { html, useState } from '../../lib/preact.js';
import { fmtCost, plural } from '../../lib/format.js';
import { useAsync, useNow } from '../../lib/hooks.js';
import { ago } from '../../lib/time.js';
import { api, signOut } from '../../api.js';
import { Button, ErrorBox } from '../../components/ui.js';
import { attempt, confirmDialog } from '../../components/overlays.js';
import { Section } from './common.js';

export function AccountSection({ settings }) {
  const u = settings.user;
  return html`<${Section} id="set-account" title="Your account" desc="From your organization’s sign-in. Change it there.">
    <p><strong>${u.name || u.email || u.id}</strong>${u.name && u.email ? ` · ${u.email}` : ''}${u.role === 'admin' ? ' · administrator' : ''}</p>
    <div class="row"><${Button} onClick=${() => attempt(signOut)}>Sign out<//></div>
  <//>`;
}

export function PeopleSection({ me }) {
  const people = useAsync(() => api.people(), []);
  const [busy, setBusy] = useState(null);
  const now = useNow(60000);
  const change = async (p) => {
    const off = p.status === 'active';
    if (off && !(await confirmDialog({ title: `Disable ${p.name || p.email}?`, danger: true, confirmLabel: 'Disable',
      body: html`<p>They are signed out everywhere at once and their agents pause. Nothing is deleted, and you can enable them again.</p>` }))) return;
    setBusy(p.id);
    await attempt(() => api.setPerson(p.id, off ? 'disabled' : 'active'), off ? 'Disabled' : 'Enabled');
    setBusy(null);
    people.reload();
  };
  return html`<${Section} id="set-people" title="People" desc="Everybody who has signed in, and what they use. You do not see what they work on.">
    ${people.error ? html`<${ErrorBox} error=${people.error} onRetry=${people.reload} compact />` : null}
    <ul class="net-rows" aria-label="People">
      ${(people.data || []).map((p) => html`<li key=${p.id} class="net-row people-row">
        <span class="ns-person"><strong>${p.name || p.id}</strong>${p.id === me ? ' (you)' : ''}<br />
          <span class="net-row-note">${p.email || 'no email'}${p.email && !p.email_verified ? ' (not verified)' : ''}${p.role === 'admin' ? ' · administrator' : ''}${' · '}${p.last_seen_at ? `here ${ago(p.last_seen_at, now)}` : 'never here'} · ${plural(p.running_agents, 'agent')} running · ${fmtCost(p.spent_today_usd)} today</span></span>
        ${p.id === me ? null : html`<${Button} size="sm" variant=${p.status === 'active' ? 'ghost' : 'default'} busy=${busy === p.id} onClick=${() => change(p)}>${p.status === 'active' ? 'Disable' : 'Enable'}<//>`}
      </li>`)}
    </ul>
  <//>`;
}
