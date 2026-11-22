// Settings page: model access (OAuth / token / API key), global profile, default models, limits, appearance, system status.
import { html, useEffect, useState } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { useAsync } from '../lib/hooks.js';
import { useTheme } from '../lib/theme.js';
import { duration } from '../lib/time.js';
import { roleLabel } from '../lib/format.js';
import { api } from '../api.js';
import { actions, useStore } from '../store.js';
import { Badge, Button, ErrorBox, Field, Loading, RoleChip, Segmented, Select, cx } from '../components/ui.js';
import { attempt, confirmDialog } from '../components/overlays.js';

function Section({ title, desc, children }) {
  return html`<section class="set-section card">
    <header class="set-head"><h2 class="set-title">${title}</h2>${desc ? html`<p class="set-desc">${desc}</p>` : null}</header>
    <div class="set-body">${children}</div>
  </section>`;
}

/** Shared save handling: PATCH /settings with one top-level slice. */
function useSlice(settings, key) {
  const [form, setForm] = useState(settings[key] || {});
  const [busy, setBusy] = useState(false);
  const base = JSON.stringify(settings[key] || {});
  useEffect(() => { setForm(settings[key] || {}); }, [base]);
  const dirty = JSON.stringify(form) !== base;
  const save = async (e) => {
    if (e) e.preventDefault();
    setBusy(true);
    const s = await attempt(() => api.patchSettings({ [key]: form }), 'Settings saved');
    setBusy(false);
    if (s && s.llm) actions.setSettings(s);
  };
  const patch = (p) => setForm((f) => ({ ...f, ...p }));
  const reset = () => setForm(settings[key] || {});
  return { form, patch, setForm, dirty, busy, save, reset };
}

function SaveRow({ s }) {
  return html`<div class="row set-save">
    <${Button} variant="primary" type="submit" busy=${s.busy} disabled=${!s.dirty}>Save<//>
    <${Button} variant="ghost" disabled=${!s.dirty || s.busy} onClick=${s.reset}>Reset<//>
    ${s.dirty ? html`<span class="muted">Unsaved changes</span>` : null}
  </div>`;
}

/** One "paste a secret" form; used for the OAuth token and for the API key. The value is never shown again. */
function SecretForm({ label, placeholder, hint, stored, saveLabel, removeLabel, onSave, onRemove }) {
  const [value, setValue] = useState('');
  const [show, setShow] = useState(false);
  const [busy, setBusy] = useState(false);
  const submit = async (e) => {
    e.preventDefault();
    if (!value.trim()) return;
    setBusy(true);
    const ok = await onSave(value.trim());
    setBusy(false);
    if (ok) { setValue(''); setShow(false); }
  };
  return html`<form class="set-keyform" onSubmit=${submit} autocomplete="off">
    <${Field} label=${label} hint=${hint} class="grow">
      <div class="row">
        <input class="input input-mono" type=${show ? 'text' : 'password'} value=${value} placeholder=${placeholder} spellcheck="false"
          autocomplete="off" aria-label=${label} onInput=${(e) => setValue(e.target.value)} />
        <${Button} variant="ghost" onClick=${() => setShow(!show)} aria-pressed=${String(show)}>${show ? 'Hide' : 'Show'}<//>
      </div>
    <//>
    <div class="row">
      <${Button} variant="primary" type="submit" busy=${busy} disabled=${!value.trim()}>${saveLabel}<//>
      ${stored ? html`<${Button} variant="danger" icon="trash" onClick=${onRemove}>${removeLabel}<//>` : null}
    </div>
  </form>`;
}

const CREDENTIAL_SOURCES = {
  file: 'API key saved here', token: 'OAuth token saved here', env: 'environment variable',
  profile: 'OAuth sign-in on this machine', federation: 'workload identity', mock: 'offline mock model', none: 'nothing yet',
};

function ApiKeySection({ settings }) {
  const llm = settings.llm || {};
  const info = llm.api_key || { present: false, source: 'none' };
  const stored = llm.stored || {};
  const [checking, setChecking] = useState(false);
  const apply = (s) => { if (s && s.llm) { actions.setSettings(s); return true; } return false; };
  const recheck = async () => {
    setChecking(true);
    apply(await attempt(() => api.recheckCredentials(), 'Credentials re-checked'));
    setChecking(false);
  };
  const remove = async (what, call) => {
    const ok = await confirmDialog({
      title: `Remove the saved ${what}?`, danger: true, confirmLabel: 'Remove',
      body: html`<p>Wardroom falls back to the next available credential. If there is none, agents stop with a notice in their thread until you sign in again.</p>`,
    });
    if (ok) apply(await attempt(call, `Saved ${what} removed`));
  };
  return html`<${Section} title="Model access"
    desc="How Wardroom authenticates to the Claude API. It uses the first of: an API key saved here, an OAuth token saved here, the OAuth sign-in on this machine.">
    <div class="row-wrap set-keystate">
      <${Badge} tone=${info.present ? 'ok' : 'warn'}><${Icon} name="key" size=${11} /> ${info.present ? 'Ready' : 'Not signed in'}<//>
      <span class="muted">Using: ${CREDENTIAL_SOURCES[info.source] || info.source || 'unknown'}</span>
      <${Button} variant="ghost" busy=${checking} onClick=${recheck}>Re-check<//>
    </div>
    ${info.detail ? html`<p class="muted set-keystate">${info.detail}</p>` : null}

    <div class="set-keyform">
      <h3 class="set-title">Sign in with OAuth</h3>
      <p class="muted set-keystate">Recommended, and needs no API key. In PowerShell, from the Wardroom folder, run <code>.\\wardroom.ps1 login</code>${' '}and approve in the browser tab it points you to. The sign-in is stored inside WSL next to the service and renews itself;
        Wardroom picks it up on its own (use Re-check if agents were already waiting).</p>
    </div>

    <${SecretForm} label=${stored.auth_token ? 'Replace the saved OAuth token' : 'Or paste an OAuth token'} placeholder="Paste the token"
      hint="Sent as a bearer token. Wardroom cannot renew a pasted token, so short-lived access tokens stop working when they expire."
      stored=${!!stored.auth_token} saveLabel="Save token" removeLabel="Remove token"
      onSave=${async (v) => apply(await attempt(() => api.putAuthToken(v), 'OAuth token saved'))}
      onRemove=${() => remove('OAuth token', () => api.deleteAuthToken())} />

    <${SecretForm} label=${stored.api_key ? 'Replace the saved API key' : 'Or pass through an API key'} placeholder="Paste the key"
      hint="Takes precedence over OAuth while it is saved."
      stored=${!!stored.api_key} saveLabel="Save key" removeLabel="Remove key"
      onSave=${async (v) => apply(await attempt(() => api.putApiKey(v), 'API key saved'))}
      onRemove=${() => remove('API key', () => api.deleteApiKey())} />
  <//>`;
}

function ProfileSection({ settings }) {
  const s = useSlice(settings, 'profile');
  return html`<${Section} title="Profile" desc="Global defaults for how agents talk to you. Individual threads can override these.">
    <form class="set-form" onSubmit=${s.save}>
      <div class="field-row">
        <${Field} label="Verbosity">
          <${Select} value=${s.form.verbosity || 'normal'} onChange=${(verbosity) => s.patch({ verbosity })}
            options=${[{ value: 'terse', label: 'Terse' }, { value: 'normal', label: 'Normal' }, { value: 'detailed', label: 'Detailed' }]} />
        <//>
        <${Field} label="Tone" hint="For example: direct, warm, formal">
          <input class="input" value=${s.form.tone || ''} onInput=${(e) => s.patch({ tone: e.target.value })} />
        <//>
      </div>
      <${Field} label="Custom instructions" hint="Given to every agent in every thread">
        <textarea class="input textarea" rows="6" value=${s.form.instructions || ''} onInput=${(e) => s.patch({ instructions: e.target.value })}></textarea>
      <//>
      <${SaveRow} s=${s} />
    </form>
  <//>`;
}

function DefaultsSection({ settings }) {
  const s = useSlice(settings, 'defaults');
  const models = (settings.models || []).map((m) => ({ value: m.id, label: m.label || m.id }));
  const efforts = (settings.efforts || []).map((x) => ({ value: x, label: x }));
  const roleModels = s.form.role_models || {};
  const setRole = (role, model) => {
    const next = { ...roleModels };
    if (model) next[role] = model; else delete next[role];
    s.patch({ role_models: next });
  };
  const roles = (settings.roles || []).slice();
  for (const r of Object.keys(roleModels)) if (!roles.some((x) => x.id === r)) roles.push({ id: r, label: roleLabel(r) });
  const price = (id) => {
    const m = (settings.models || []).find((x) => x.id === id);
    return m && m.input_per_mtok != null ? `$${m.input_per_mtok} in / $${m.output_per_mtok} out per million tokens` : null;
  };
  return html`<${Section} title="Models" desc="Defaults for new threads and missions. Per-role overrides apply to crew members of that role.">
    <form class="set-form" onSubmit=${s.save}>
      <div class="field-row">
        <${Field} label="Lead model" hint=${price(s.form.lead_model)}><${Select} value=${s.form.lead_model || ''} onChange=${(v) => s.patch({ lead_model: v })} options=${models} /><//>
        <${Field} label="Lead effort"><${Select} value=${s.form.lead_effort || ''} onChange=${(v) => s.patch({ lead_effort: v })} options=${efforts} /><//>
      </div>
      <div class="field-row">
        <${Field} label="Crew model" hint=${price(s.form.crew_model)}><${Select} value=${s.form.crew_model || ''} onChange=${(v) => s.patch({ crew_model: v })} options=${models} /><//>
        <${Field} label="Crew effort"><${Select} value=${s.form.crew_effort || ''} onChange=${(v) => s.patch({ crew_effort: v })} options=${efforts} /><//>
      </div>
      ${roles.length ? html`<div class="set-roles">
        <div class="field-label">Per-role model overrides</div>
        <ul class="role-rows">
          ${roles.map((r) => html`<li key=${r.id} class="role-row">
            <div class="role-row-id"><${RoleChip} role=${r.id} label=${r.label} />
              ${r.description ? html`<span class="muted role-row-desc">${r.description}</span>` : null}</div>
            <${Select} value=${roleModels[r.id] || ''} onChange=${(v) => setRole(r.id, v)} aria-label=${`Model for ${r.label || r.id}`}
              options=${[{ value: '', label: 'Use crew default' }].concat(models)} />
          </li>`)}
        </ul>
      </div>` : null}
      <${SaveRow} s=${s} />
    </form>
  <//>`;
}

const LIMITS = [
  ['max_concurrent_agents', 'Concurrent agents', 'Agents running at the same time, across all threads'],
  ['max_agents_per_mission', 'Agents per mission', 'Largest crew a director may staff'],
  ['max_concurrent_missions', 'Concurrent missions', 'Missions running at once; the rest wait in the queue'],
  ['max_review_rounds', 'Review rounds', 'How many times a task can bounce through review'],
  ['mission_budget_usd', 'Mission budget ($)', 'A mission pauses once its crew has spent this much, until you raise it. 0 for no limit'],
  ['daily_budget_usd', 'Daily limit ($)', 'Every agent pauses for the rest of the day once this much is spent. 0 for no limit'],
  ['question_reminder_minutes', 'Question reminder (minutes)', 'The lead reminds you, once, of a question you have not answered after this long. 0 for never'],
];
// Spending ceilings are dollar amounts (estimated at list prices) and may be 0; the rest are counts of at least 1.
const MONEY = ['mission_budget_usd', 'daily_budget_usd'];
const ZERO_OK = [...MONEY, 'question_reminder_minutes'];

function LimitsSection({ settings }) {
  const s = useSlice(settings, 'limits');
  const known = LIMITS.map((l) => l[0]);
  const extra = Object.keys(s.form).filter((k) => !known.includes(k) && typeof s.form[k] === 'number').map((k) => [k, roleLabel(k), '']);
  const valid = Object.entries(s.form).every(([k, v]) => typeof v !== 'number' || (Number.isFinite(v) && v >= (ZERO_OK.includes(k) ? 0 : 1)));
  return html`<${Section} title="Limits" desc="Guard rails on how much work runs at once and what it may cost, and when to be reminded. Costs are estimated at list prices.">
    <form class="set-form" onSubmit=${(e) => { e.preventDefault(); if (valid) s.save(); }}>
      <div class="limit-grid">
        ${LIMITS.concat(extra).filter(([k]) => k in s.form || known.includes(k)).map(([k, label, hint]) => html`<${Field} key=${k} label=${label} hint=${hint}>
          <input class="input" type="number" min=${ZERO_OK.includes(k) ? '0' : '1'} step=${MONEY.includes(k) ? 'any' : '1'}
            inputmode=${MONEY.includes(k) ? 'decimal' : 'numeric'} value=${s.form[k] == null ? '' : s.form[k]}
            onInput=${(e) => s.patch({ [k]: e.target.value === '' ? null : Number(e.target.value) })} />
        <//>`)}
      </div>
      ${!valid ? html`<${ErrorBox} error="Limits must be whole numbers of 1 or more; the spending limits and the question reminder may be 0." compact />` : null}
      <${SaveRow} s=${{ ...s, dirty: s.dirty && valid }} />
    </form>
  <//>`;
}

function Row({ label, tone, value, detail }) {
  return html`<li class="sys-row">
    <span class=${cx('status-dot', `tone-${tone}`)} aria-hidden="true"></span>
    <span class="sys-label">${label}</span>
    <span class="sys-value">${value}</span>
    ${detail ? html`<span class="sys-detail muted">${detail}</span>` : null}
  </li>`;
}

function SystemSection({ settings, conn }) {
  const { data: health } = useAsync(() => api.health(), [conn]);
  const sb = settings.sandbox || {};
  const stoa = settings.stoa || {};
  const mode = settings.llm ? settings.llm.mode : 'unknown';
  return html`<${Section} title="System status" desc="Read-only view of what this Wardroom instance can do right now.">
    <ul class="sys-list">
      <${Row} label="LLM mode" tone=${mode === 'live' ? 'ok' : 'warn'} value=${mode}
        detail=${mode === 'mock' ? 'Scripted offline provider for testing; no real model calls' : 'Real model calls'} />
      <${Row} label="Live stream" tone=${conn === 'open' ? 'ok' : conn === 'connecting' ? 'warn' : 'err'}
        value=${conn === 'open' ? 'connected' : conn === 'connecting' ? 'connecting' : 'disconnected'} detail="Server-sent events from /api/events" />
      <${Row} label="Sandbox runtime" tone=${sb.available ? 'ok' : 'err'} value=${sb.available ? (sb.runtime || 'available') : 'unavailable'}
        detail=${[sb.image, sb.detail].filter(Boolean).join(' · ')} />
      <${Row} label="Stoa (app hosting)" tone=${stoa.available ? 'ok' : 'warn'} value=${stoa.available ? 'running' : 'not running'} detail=${stoa.base_url || ''} />
      <${Row} label="Version" tone="neutral" value=${settings.version || (health && health.version) || 'unknown'}
        detail=${health && health.uptime_s != null ? `up ${duration(health.uptime_s)}` : ''} />
    </ul>
  <//>`;
}

function AppearanceSection() {
  const theme = useTheme();
  return html`<${Section} title="Appearance" desc="Stored in this browser only.">
    <${Segmented} label="Theme" value=${theme.pref} onChange=${theme.setPref}
      options=${[{ value: 'system', label: 'System' }, { value: 'light', label: 'Light' }, { value: 'dark', label: 'Dark' }]} />
  <//>`;
}

export function SettingsPage() {
  const settings = useStore((s) => s.settings);
  const error = useStore((s) => s.settingsError);
  const conn = useStore((s) => s.conn);
  return html`<div class="page">
    <header class="page-head"><h1 class="page-title">Settings</h1></header>
    <div class="page-body">
      <div class="page-narrow set-stack">
        ${error ? html`<${ErrorBox} error=${error} onRetry=${() => actions.loadSettings()} compact />` : null}
        ${!settings && !error ? html`<${Loading} label="Loading settings…" />` : null}
        ${settings ? html`
          <${ApiKeySection} settings=${settings} />
          <${ProfileSection} settings=${settings} />
          <${DefaultsSection} settings=${settings} />
          <${LimitsSection} settings=${settings} />` : null}
        <${AppearanceSection} />
        ${settings ? html`<${SystemSection} settings=${settings} conn=${conn} />` : null}
      </div>
    </div>
  </div>`;
}
