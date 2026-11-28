// Settings page. A long form, so it is a list of sections, each with a heading and a sentence saying what it
// controls, and a row of links at the top to jump to one. The sections live in pages/settings/.
import { html } from '../lib/preact.js';
import { actions, useStore } from '../store.js';
import { ErrorBox, Loading } from '../components/ui.js';
import { ApiKeySection } from './settings/access.js';
import { AppearanceSection, DefaultsSection, ProfileSection, SystemSection } from './settings/general.js';
import { LimitsSection, LineageSection } from './settings/limits.js';
import { SandboxSection } from './settings/sandbox.js';
import { NetworkSection } from './settings/network.js';
import { BlockedSection } from './settings/blocked.js';

const JUMPS = [
  ['set-access', 'Model access'], ['set-profile', 'Profile'], ['set-models', 'Models'], ['set-limits', 'Limits'],
  ['set-lineage', 'Lifespan and lessons'], ['set-sandbox', 'Sandbox'], ['set-network', 'Network access'], ['set-blocked', 'Blocked requests'],
  ['set-appearance', 'Appearance'], ['set-system', 'System status'],
];

function jump(id) {
  const el = document.getElementById(id);
  if (!el) return;
  const reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  el.scrollIntoView({ behavior: reduce ? 'auto' : 'smooth', block: 'start' });
  const heading = el.querySelector('.set-title');
  if (heading) { heading.setAttribute('tabindex', '-1'); heading.focus({ preventScroll: true }); }
}

export function SettingsPage() {
  const settings = useStore((s) => s.settings);
  const error = useStore((s) => s.settingsError);
  const conn = useStore((s) => s.conn);
  const hasEgress = !!(settings && settings.egress);
  const hasLineage = !!(settings && settings.limits && 'lifespan_tokens' in settings.limits);
  const jumps = JUMPS.filter(([id]) => (settings || id === 'set-appearance')
    && (hasEgress || (id !== 'set-network' && id !== 'set-blocked')) && (hasLineage || id !== 'set-lineage'));
  return html`<div class="page">
    <header class="page-head"><h1 class="page-title">Settings</h1></header>
    <div class="page-body">
      <div class="page-narrow set-stack">
        ${settings ? html`<nav class="set-nav" aria-label="Sections of this page">
          ${jumps.map(([id, label]) => html`<button type="button" key=${id} class="link-btn" onClick=${() => jump(id)}>${label}</button>`)}
        </nav>` : null}
        ${error ? html`<${ErrorBox} error=${error} onRetry=${() => actions.loadSettings()} compact />` : null}
        ${!settings && !error ? html`<${Loading} label="Loading settings…" />` : null}
        ${settings ? html`
          <${ApiKeySection} settings=${settings} />
          <${ProfileSection} settings=${settings} />
          <${DefaultsSection} settings=${settings} />
          <${LimitsSection} settings=${settings} />
          <${LineageSection} settings=${settings} />
          <${SandboxSection} settings=${settings} />
          ${hasEgress ? html`<${NetworkSection} settings=${settings} /><${BlockedSection} />` : null}` : null}
        <${AppearanceSection} />
        ${settings ? html`<${SystemSection} settings=${settings} conn=${conn} />` : null}
      </div>
    </div>
  </div>`;
}
