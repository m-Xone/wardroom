// Settings page. A long form, so it is a list of sections, each with a heading and a sentence saying what it
// controls, and a row of links at the top to jump to one. Each section has an address (#/settings/<section>), so
// the command palette and the "needs you" list can land on it. The sections live in pages/settings/.
import { html, useEffect } from '../lib/preact.js';
import { systemStatus } from '../lib/status.js';
import { actions, useStore } from '../store.js';
import { links } from '../router.js';
import { ErrorBox, Loading } from '../components/ui.js';
import { ApiKeySection } from './settings/access.js';
import { OwnKeySection } from './settings/own-key.js';
import { EndpointSection } from './settings/endpoint.js';
import { AppearanceSection, DefaultsSection, ProfileSection, SystemSection } from './settings/general.js';
import { LimitsSection, LineageSection } from './settings/limits.js';
import { WatchSection } from './settings/watch.js';
import { SandboxSection } from './settings/sandbox.js';
import { NetworkSection } from './settings/network.js';
import { BlockedSection } from './settings/blocked.js';
import { NamespacesSection } from './settings/namespaces.js';
import { AccountSection, PeopleSection } from './settings/account.js';
import { SupervisedSection } from './settings/supervised.js';

/** [section, label, what you would type to find it]. The element id of a section is `set-<section>`. */
export const SETTINGS_SECTIONS = [
  ['account', 'Your account', 'sign out name email'],
  ['own-key', 'Your API key', 'own personal api key credential anthropic'],
  ['people', 'People', 'users members administrator disable'],
  ['supervised', 'Who read what', 'unlock administrator read access supervised notice emergency legal hold'],
  ['access', 'Model access', 'api key oauth token sign in credentials'],
  ['endpoint', 'Model endpoint and environment', 'base url gateway proxy custom model names environment variables env headers claude code'],
  ['profile', 'Profile', 'verbosity tone custom instructions'],
  ['namespaces', 'Namespaces', 'team share members people project private collaborate'],
  ['models', 'Models', 'default model effort per role override'],
  ['limits', 'Limits', 'budget daily limit concurrent agents review rounds independent check acceptance reminder'],
  ['lineage', 'Memory and lessons', 'lifespan tokens successor heir lessons estate summary summarise context session compaction handover history'],
  ['watch', 'Security watch', 'escape monitor decoy watcher suspicious budget'],
  ['sandbox', 'Sandbox', 'code execution isolation gvisor docker'],
  ['network', 'Network access', 'allowlist egress sites ports proxy'],
  ['blocked', 'Blocked requests', 'refused sites network log'],
  ['appearance', 'Appearance', 'theme dark light'],
  ['system', 'System status', 'version health stoa live stream'],
];

/** The sections there are for whoever is asking. */
export function sectionsFor(settings) {
  const signIn = !!(settings && settings.sign_in);
  const admin = !settings || !settings.user || settings.user.role === 'admin';
  return SETTINGS_SECTIONS.filter(([id]) => (settings || id === 'appearance')
    && ((settings && settings.egress) || (id !== 'network' && id !== 'blocked')) && ((settings && settings.limits && 'lifespan_tokens' in settings.limits) || id !== 'lineage')
    && ((settings && settings.endpoint) || id !== 'endpoint') && ((settings && settings.own_key) || id !== 'own-key') && ((settings && settings.watch) || id !== 'watch')
    && (signIn || (id !== 'account' && id !== 'people' && id !== 'supervised')) && (admin || !['people', 'access', 'network'].includes(id)));
}

function jump(section) {
  const el = document.getElementById(`set-${section}`);
  if (!el) return false;
  // No smooth scrolling: arriving from another page (the palette, "needs you") should simply be there.
  el.scrollIntoView({ block: 'start' });
  const heading = el.querySelector('.set-title');
  if (heading) { heading.setAttribute('tabindex', '-1'); heading.focus({ preventScroll: true }); }
  return true;
}

export function SettingsPage({ section }) {
  const settings = useStore((s) => s.settings);
  const error = useStore((s) => s.settingsError);
  const conn = useStore((s) => s.conn);
  const hasEgress = !!(settings && settings.egress);
  const signIn = !!(settings && settings.sign_in);
  const admin = !settings || !settings.user || settings.user.role === 'admin';
  const jumps = sectionsFor(settings);
  const status = systemStatus(conn, settings, error);
  const mode = settings && settings.llm ? settings.llm.mode : null;
  // The state of the installation in one line: what a reader should know before changing anything below.
  const notes = mode === 'mock' ? status.notes.filter((n) => n !== 'All systems normal') : status.notes;
  const lead = !settings ? '' : [mode === 'mock' ? 'Offline mock model, no real model calls' : null, ...notes].filter(Boolean).join(' · ');

  // Land on the section the address names, once the sections exist (they render only when settings have loaded).
  useEffect(() => {
    if (!section || !settings) return undefined;
    const t = setTimeout(() => jump(section), 60);
    return () => clearTimeout(t);
  }, [section, !!settings]);

  return html`<div class="page">
    <header class="page-head">
      <h1 class="page-title">Settings</h1>
      ${lead ? html`<span class=${`page-sub${status.tone === 'err' ? ' text-err' : ''}`} role="status">${lead}</span>` : null}
    </header>
    <div class="page-body">
      <div class="page-narrow set-stack">
        ${settings ? html`<nav class="set-nav" aria-label="Sections of this page">
          ${jumps.map(([id, label]) => html`<a key=${id} class="link-btn" href=${links.settings(id)}
            aria-current=${section === id ? 'true' : null} onClick=${() => { if (section === id) jump(id); }}>${label}</a>`)}
        </nav>` : null}
        ${error ? html`<${ErrorBox} error=${error} onRetry=${() => actions.loadSettings()} compact />` : null}
        ${!settings && !error ? html`<${Loading} label="Loading settings…" />` : null}
        ${settings ? html`
          ${signIn ? html`<${AccountSection} settings=${settings} />` : null}
          ${settings.own_key ? html`<${OwnKeySection} settings=${settings} />` : null}
          ${signIn && admin ? html`<${PeopleSection} me=${settings.user.id} />` : null}
          ${signIn ? html`<${SupervisedSection} admin=${admin} />` : null}
          ${admin ? html`<${ApiKeySection} settings=${settings} /><${EndpointSection} settings=${settings} />` : null}
          <${ProfileSection} settings=${settings} />
          <${NamespacesSection} />
          <${DefaultsSection} settings=${settings} />
          <${LimitsSection} settings=${settings} />
          <${LineageSection} settings=${settings} />
          ${settings.watch ? html`<${WatchSection} settings=${settings} />` : null}
          <${SandboxSection} settings=${settings} />
          ${hasEgress ? html`${admin ? html`<${NetworkSection} settings=${settings} />` : null}<${BlockedSection} />` : null}` : null}
        <${AppearanceSection} />
        ${settings ? html`<${SystemSection} settings=${settings} conn=${conn} />` : null}
      </div>
    </div>
  </div>`;
}
