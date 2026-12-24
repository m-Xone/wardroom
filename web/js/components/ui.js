// Shared presentational primitives.
import { html, useMemo, useState } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { renderMarkdown } from '../lib/markdown.js';
import { agentMonogram, roleHue, roleLabel, statusLabel, statusTone, fmtTokens as fmtTok, fmtCost as fmtUsd } from '../lib/format.js';
import { links } from '../router.js';
import { fullTime, relTime } from '../lib/time.js';

export function cx(...parts) {
  return parts.filter(Boolean).join(' ');
}

export function Button({ variant = 'default', size, icon, busy, children, class: cls, type = 'button', ...rest }) {
  return html`<button ...${rest} type=${type} class=${cx('btn', `btn-${variant}`, size && `btn-${size}`, busy && 'is-busy', cls)}
    disabled=${!!rest.disabled || !!busy}>
    ${busy ? html`<${Spinner} size=${14} />` : icon ? html`<${Icon} name=${icon} size=${15} />` : null}
    ${children != null && children !== '' ? html`<span class="btn-label">${children}</span>` : null}
  </button>`;
}

export function IconButton({ icon, label, size = 16, class: cls, active, type = 'button', ...rest }) {
  return html`<button type=${type} class=${cx('icon-btn', active && 'is-active', cls)} aria-label=${label} title=${label}
    aria-pressed=${active == null ? null : String(!!active)} ...${rest}>
    <${Icon} name=${icon} size=${size} />
  </button>`;
}

export function Spinner({ size = 16 }) {
  return html`<span class="spinner" style=${`width:${size}px;height:${size}px`} role="status" aria-label="Loading"></span>`;
}

export function Loading({ label = 'Loading…' }) {
  return html`<div class="state-block" role="status"><${Spinner} size=${18} /><span>${label}</span></div>`;
}

export function Empty({ icon, title, children, action }) {
  return html`<div class="state-block state-empty">
    ${icon ? html`<div class="state-icon"><${Icon} name=${icon} size=${22} /></div>` : null}
    ${title ? html`<div class="state-title">${title}</div>` : null}
    ${children ? html`<div class="state-body">${children}</div>` : null}
    ${action || null}
  </div>`;
}

export function ErrorBox({ error, onRetry, compact }) {
  const msg = error && error.message ? error.message : String(error || 'Something went wrong');
  return html`<div class=${cx('error-box', compact && 'is-compact')} role="alert">
    <${Icon} name="alert" size=${16} />
    <span class="error-box-msg">${msg}</span>
    ${onRetry ? html`<${Button} size="sm" onClick=${onRetry}>Retry<//>` : null}
  </div>`;
}

/** Role identity: coloured dot + label. The hue is the same everywhere a role appears. */
export function RoleChip({ role, label, plain }) {
  return html`<span class=${cx('role-chip', plain && 'is-plain')} style=${`--rh:${roleHue(role)}`}>
    <span class="role-dot" aria-hidden="true"></span>${label || roleLabel(role)}
  </span>`;
}

/** An agent's (or the user's) avatar: a role-coloured disc with a two-character monogram. Decorative: the name
 *  is always written next to it. `agent` may be any object with {name, role, status}; pass `user` for the user. */
export function AgentAvatar({ agent, user, size = 28, class: cls }) {
  const role = user ? 'user' : (agent && agent.role) || '';
  const text = user ? 'You' : agentMonogram(agent && agent.name, role);
  return html`<span class=${cx('avatar', user && 'is-user', agent && agent.status === 'retired' && 'is-retired',
    agent && agent.status === 'running' && 'is-running', cls)}
    style=${`--rh:${roleHue(role)};--av:${size}px`} aria-hidden="true">${text}</span>`;
}

/** An agent's name as a link to its page. Falls back to plain text when there is no id (the user, the system). */
export function AgentLink({ agent, id, name, class: cls }) {
  const agentId = id || (agent && agent.id);
  const label = name || (agent && agent.name) || 'Agent';
  if (!agentId) return html`<span class=${cx('agent-link', cls)}>${label}</span>`;
  return html`<a class=${cx('agent-link', cls)} href=${links.agent(agentId)}
    style=${agent && agent.role ? `--rh:${roleHue(agent.role)}` : null}>${label}</a>`;
}

export function StatusPill({ status, label, title }) {
  const tone = statusTone(status);
  return html`<span class=${`pill tone-${tone}`} title=${title || null}>
    <span class=${cx('pill-dot', tone === 'live' && 'is-pulsing')} aria-hidden="true"></span>${label || statusLabel(status)}
  </span>`;
}

export function StatusDot({ status, label }) {
  const tone = statusTone(status);
  return html`<span class=${cx('status-dot', `tone-${tone}`, tone === 'live' && 'is-pulsing')}
    role="img" aria-label=${label || statusLabel(status)} title=${label || statusLabel(status)}></span>`;
}

export function Badge({ children, tone = 'neutral', title }) {
  return html`<span class=${`badge tone-${tone}`} title=${title || null}>${children}</span>`;
}

export function Progress({ value, max, tone = 'accent', label }) {
  const pct = max > 0 ? Math.max(0, Math.min(100, (value / max) * 100)) : 0;
  return html`<div class=${cx(`progress progress-${tone}`, max > 1 && max <= 40 && 'is-parts')} style=${`--n:${max || 1}`} role="progressbar" aria-valuemin="0" aria-valuemax=${max || 0}
    aria-valuenow=${value || 0} aria-label=${label || 'Progress'}>
    <div class="progress-fill" style=${`width:${pct}%`}></div>
  </div>`;
}

export function Tabs({ tabs, value, onChange, class: cls, label }) {
  const onKey = (e) => {
    if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') return;
    const i = tabs.findIndex((t) => t.id === value);
    const n = tabs[(i + (e.key === 'ArrowRight' ? 1 : tabs.length - 1)) % tabs.length];
    if (n) {
      onChange(n.id);
      const el = e.currentTarget.querySelector(`[data-tab="${n.id}"]`);
      if (el) el.focus();
    }
  };
  return html`<div class=${cx('tabs', cls)} role="tablist" aria-label=${label || null} onKeyDown=${onKey}>
    ${tabs.map((t) => html`<button type="button" role="tab" key=${t.id} data-tab=${t.id}
      class=${cx('tab', value === t.id && 'is-active')} aria-selected=${String(value === t.id)}
      tabindex=${value === t.id ? 0 : -1} onClick=${() => onChange(t.id)}>
      ${t.icon ? html`<${Icon} name=${t.icon} size=${15} />` : null}
      <span>${t.label}</span>
      ${t.count ? html`<span class="tab-count">${t.count}</span>` : null}
    </button>`)}
  </div>`;
}

export function Segmented({ options, value, onChange, label, size }) {
  return html`<div class=${cx('segmented', size && `segmented-${size}`)} role="radiogroup" aria-label=${label || null}>
    ${options.map((o) => html`<button type="button" role="radio" key=${o.value} aria-checked=${String(value === o.value)}
      class=${cx('segment', value === o.value && 'is-active')} onClick=${() => onChange(o.value)}>${o.label}</button>`)}
  </div>`;
}

export function Field({ label, hint, children, class: cls }) {
  return html`<label class=${cx('field', cls)}>
    <span class="field-label">${label}</span>
    ${children}
    ${hint ? html`<span class="field-hint">${hint}</span>` : null}
  </label>`;
}

export function Select({ value, onChange, options, ...rest }) {
  const known = options.some((o) => o.value === value);
  return html`<select class="input select" value=${value} onChange=${(e) => onChange(e.target.value)} ...${rest}>
    ${!known && value != null && value !== '' ? html`<option value=${value}>${value}</option>` : null}
    ${options.map((o) => html`<option key=${o.value} value=${o.value}>${o.label}</option>`)}
  </select>`;
}

/** Sanitised markdown. `text` is untrusted; see lib/markdown.js. */
export function Markdown({ text, class: cls }) {
  const out = useMemo(() => renderMarkdown(text), [text]);
  return html`<div class=${cx('md', cls)} dangerouslySetInnerHTML=${{ __html: out }} />`;
}

export function Time({ value, now, mode = 'rel' }) {
  if (!value) return null;
  return html`<time class="time" datetime=${value} title=${fullTime(value)}>${mode === 'full' ? fullTime(value) : relTime(value, now)}</time>`;
}

/** Long preformatted text that starts clamped and can be expanded. */
export function ClampedPre({ text, lines = 12, class: cls }) {
  const [open, setOpen] = useState(false);
  const str = String(text == null ? '' : text);
  const long = str.length > 1400 || str.split('\n').length > lines;
  return html`<div class=${cx('clamped', cls)}>
    <pre class=${cx('pre', long && !open && 'is-clamped')} style=${long && !open ? `max-height:${lines * 1.5}em` : null}>${str}</pre>
    ${long ? html`<button type="button" class="link-btn clamped-toggle" onClick=${() => setOpen(!open)}>
      ${open ? 'Show less' : 'Show all'}</button>` : null}
  </div>`;
}

export function Usage({ usage, compact }) {
  if (!usage) return null;
  const { input_tokens: i = 0, output_tokens: o = 0, cache_read_tokens: cr = 0, cost_usd: c = 0 } = usage;
  const title = `Input ${i.toLocaleString()} · output ${o.toLocaleString()} · cache read ${cr.toLocaleString()} · cache write ${(usage.cache_write_tokens || 0).toLocaleString()} tokens`;
  return html`<span class=${cx('usage', compact && 'is-compact')} title=${title}>
    <span class="usage-part"><span class="usage-k">in</span> ${fmtTok(i)}</span>
    <span class="usage-part"><span class="usage-k">out</span> ${fmtTok(o)}</span>
    <span class="usage-part usage-cost">${fmtUsd(c)}</span>
  </span>`;
}
