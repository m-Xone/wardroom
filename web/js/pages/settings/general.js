// Settings: profile, default models, appearance, and the read-only system status.
import { html } from '../../lib/preact.js';
import { useAsync } from '../../lib/hooks.js';
import { useTheme } from '../../lib/theme.js';
import { duration } from '../../lib/time.js';
import { roleLabel } from '../../lib/format.js';
import { api } from '../../api.js';
import { Field, RoleChip, Segmented, Select, cx } from '../../components/ui.js';
import { SaveRow, Section, useSlice } from './common.js';

export function ProfileSection({ settings }) {
  const s = useSlice(settings, 'profile');
  return html`<${Section} id="set-profile" title="Profile" desc="Global defaults for how agents talk to you. Individual threads can override these.">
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

export function DefaultsSection({ settings }) {
  const s = useSlice(settings, 'defaults');
  const models = (settings.models || []).map((m) => ({ value: m.id, label: m.label || m.id }));
  const efforts = (settings.efforts || []).map((x) => ({ value: x, label: x }));
  const roleModels = s.form.role_models || {};
  const setRole = (role, model) => {
    const next = { ...roleModels };
    if (model) next[role] = model; else delete next[role];
    s.patch({ role_models: next });
  };
  // Retired roles (planner, creator) are no longer staffed, so they are not offered; one that still carries an
  // override from before stays listed so that the override can be seen and cleared.
  const saved = (settings.defaults && settings.defaults.role_models) || {};
  // The lead is not listed either: it always runs on the lead model above (a thread can change its own lead's).
  const roles = (settings.roles || []).filter((r) => r.id !== 'lead' && (!r.legacy || saved[r.id] || roleModels[r.id]));
  for (const r of Object.keys(roleModels)) if (r !== 'lead' && !roles.some((x) => x.id === r)) roles.push({ id: r, label: roleLabel(r) });
  const KIND_NOTE = { review: 'judges work, read-only', system: 'staffed by Wardroom' };
  const price = (id) => {
    const m = (settings.models || []).find((x) => x.id === id);
    return m && m.input_per_mtok != null ? `$${m.input_per_mtok} in / $${m.output_per_mtok} out per million tokens` : null;
  };
  return html`<${Section} id="set-models" title="Models" desc="Defaults for new threads and missions. A role override applies to every agent of that role.">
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
              ${r.legacy ? html`<span class="muted role-row-kind">retired role</span>` : KIND_NOTE[r.kind] ? html`<span class="muted role-row-kind">${KIND_NOTE[r.kind]}</span>` : null}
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

function Row({ label, tone, value, detail }) {
  return html`<li class="sys-row">
    <span class=${cx('status-dot', `tone-${tone}`)} aria-hidden="true"></span>
    <span class="sys-label">${label}</span>
    <span class="sys-value">${value}</span>
    ${detail ? html`<span class="sys-detail muted">${detail}</span>` : null}
  </li>`;
}

const TIER_WORD = { gvisor: 'gVisor', container: 'container', process: 'process', basic: 'basic protection', off: 'unavailable' };

export function SystemSection({ settings, conn }) {
  const { data: health } = useAsync(() => api.health(), [conn]);
  const sb = settings.sandbox || {};
  const stoa = settings.stoa || {};
  const mode = settings.llm ? settings.llm.mode : 'unknown';
  const tier = sb.mode || (sb.available ? 'gvisor' : 'off');
  return html`<${Section} id="set-system" title="System status" desc="What Wardroom can do right now.">
    <ul class="sys-list">
      <${Row} label="LLM mode" tone=${mode === 'live' ? 'ok' : 'warn'} value=${mode}
        detail=${mode === 'mock' ? 'Scripted offline provider for testing; no real model calls' : 'Real model calls'} />
      <${Row} label="Live stream" tone=${conn === 'open' ? 'ok' : conn === 'connecting' ? 'warn' : 'err'}
        value=${conn === 'open' ? 'connected' : conn === 'connecting' ? 'connecting' : 'disconnected'} detail="Server-sent events from /api/events" />
      <${Row} label="Sandbox" tone=${!sb.available ? 'err' : sb.reduced ? 'warn' : 'ok'} value=${TIER_WORD[tier] || tier}
        detail=${[sb.runtime, sb.image].filter(Boolean).join(' · ') || 'See Sandbox, above'} />
      <${Row} label="Stoa (app hosting)" tone=${stoa.available && !stoa.services ? 'ok' : 'warn'} value=${stoa.available ? 'running' : stoa.reason ? 'off' : 'not running'} detail=${stoa.reason || (stoa.services && `Static apps only. ${stoa.services}`) || stoa.base_url || ''} />
      <${Row} label="Version" tone="neutral" value=${settings.version || (health && health.version) || 'unknown'}
        detail=${health && health.uptime_s != null ? `up ${duration(health.uptime_s)}` : ''} />
    </ul>
  <//>`;
}

export function AppearanceSection() {
  const theme = useTheme();
  return html`<${Section} id="set-appearance" title="Appearance" desc="Stored in this browser only.">
    <${Segmented} label="Theme" value=${theme.pref} onChange=${theme.setPref}
      options=${[{ value: 'system', label: 'System' }, { value: 'light', label: 'Light' }, { value: 'dark', label: 'Dark' }]} />
  <//>`;
}
