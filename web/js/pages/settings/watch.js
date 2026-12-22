// Settings: the security watch. How much of it is on, and what its models may cost.
import { html } from '../../lib/preact.js';
import { fmtCost, plural } from '../../lib/format.js';
import { links } from '../../router.js';
import { ErrorBox, Field, Select } from '../../components/ui.js';
import { SaveRow, Section, useSlice } from './common.js';

const MODES = [
  { value: 'watchers', label: 'Rules and models' },
  { value: 'signals', label: 'Rules only' },
  { value: 'off', label: 'Off' },
];
const ABOUT = {
  watchers: 'Rules look at every step of every agent. A cheap model looks at what they flag, and a stronger one at what the first takes seriously, which may pause that agent. Fewest false alarms.',
  signals: 'Rules look at every step, and what they flag goes to you. They cannot tell security work that you asked for from an attempt, so expect false alarms.',
  off: 'Nothing is looked at. Agents that are paused stay paused until somebody decides.',
};
const number = (t) => (t === '' ? null : Number(t));

export function WatchSection({ settings }) {
  const s = useSlice(settings, 'watch', ['mode', 'share_pct', 'budget_usd'], { share_pct: 'Looked at at random', budget_usd: 'Daily budget' });
  const w = settings.watch;
  const admin = !settings.user || settings.user.role === 'admin';
  const ok = (v, most) => typeof v === 'number' && v >= 0 && v <= most;
  const valid = ok(s.form.share_pct, 100) && ok(s.form.budget_usd, 10000);
  const today = html`<p class="muted">Today: ${plural(w.looks_today, 'look')} by a model, ${fmtCost(w.spent_today_usd)}. ${w.resting || ''} <a href=${links.watch()}>What was found</a></p>`;
  const desc = 'Looks for agents that behave as if they were trying to get out of what they are allowed to do.';
  const sent = w.mode === 'watchers' ? html`<p>When the watch looks at an agent, a stretch of what it did in your thread is sent to the model with the organization's credential.</p>` : null;
  if (!admin) return html`<${Section} id="set-watch" title="Security watch" desc=${desc}><p>${ABOUT[w.mode]}</p>${sent}<p class="muted">Only an administrator can change this. <a href=${links.watch()}>What was found</a></p><//>`;
  return html`<${Section} id="set-watch" title="Security watch" desc=${desc}>
    <form class="set-form" onSubmit=${(e) => { e.preventDefault(); if (valid) s.save(); }}>
      <${Field} label="What looks" hint=${ABOUT[s.form.mode]}><${Select} value=${s.form.mode} options=${MODES} onChange=${(mode) => s.patch({ mode })} /><//>
      ${s.form.mode === 'watchers' ? html`<div class="field-row">
        <${Field} label="Looked at at random (%)" hint="Of everything that the rules do not flag, this share of stretches of 20 steps goes to the cheap model.">
          <input class="input" type="number" min="0" max="100" step="any" inputmode="decimal" value=${s.form.share_pct == null ? '' : s.form.share_pct} onInput=${(e) => s.patch({ share_pct: number(e.target.value) })} /><//>
        <${Field} label="Daily budget ($)" hint=${`For the models of the watch alone (${w.models.first}, ${w.models.second}). It counts against nobody’s limit, and is paid with the credential of ${settings.sign_in ? 'the organization' : 'this install'}. When it is spent the rules go on.`}>
          <input class="input" type="number" min="0" max="10000" step="any" inputmode="decimal" value=${s.form.budget_usd == null ? '' : s.form.budget_usd} onInput=${(e) => s.patch({ budget_usd: number(e.target.value) })} /><//>
      </div>` : null}
      ${valid ? null : html`<${ErrorBox} error="The share is a number from 0 to 100, and the budget one from 0 to 10,000." compact />`}
      <${SaveRow} s=${{ ...s, dirty: s.dirty && valid }} />
    </form>
    ${sent}${today}
  <//>`;
}
