// Settings: how agent code is kept apart from this machine. One sentence of state, said plainly; no tiles.
import { html, useState } from '../../lib/preact.js';
import { api } from '../../api.js';
import { actions } from '../../store.js';
import { attempt } from '../../components/overlays.js';
import { Button, cx } from '../../components/ui.js';
import { Section } from './common.js';

/** The tier in a few words, for places that have room for only that (the sandboxes list, the status line). */
export const TIER_WORDS = {
  gvisor: 'gVisor container',
  container: 'ordinary container',
  process: 'process sandbox',
  basic: 'basic protection',
  off: 'no sandbox',
};

export function tierWords(mode, runtime) {
  if (mode === 'gvisor' && runtime && !/runsc/.test(runtime)) return `${runtime} container`;
  return TIER_WORDS[mode] || (mode ? `${mode} sandbox` : 'sandbox');
}

/** Turning on the tier that is never chosen by itself. What it does and does not cover is said before the button. */
function BasicProtection({ basic }) {
  const [busy, setBusy] = useState(false);
  const set = async (on) => {
    setBusy(true);
    const s = await attempt(() => api.patchSettings({ sandbox: { basic: on } }), on ? null : 'Basic protection is off');      // on: the page says how the check went
    if (s) actions.setSettings(s);
    setBusy(false);
  };
  return html`<div class="sbx-state">
    <p class="sbx-lead"><strong>${basic.on ? 'Basic protection is on.' : 'Basic protection'}</strong></p>
    ${basic.problem ? html`<p class="sbx-line">It is not used, because it did not pass its check: ${basic.problem}.</p>` : null}
    ${basic.on ? null : html`<p class="sbx-line">Lets agents run code on this computer without Docker, inside the operating system’s own sandbox. The code can change only its thread’s workspace, and cannot read your other files or use the network.</p>
      <p class="sbx-line">It is weaker than a container: a flaw in the operating system could let code out. Wardroom checks that it holds each time before relying on it.</p>
      <p class="sbx-line">While it is on, it is also what agents use whenever Docker is installed but not running.</p>`}
    <p><${Button} busy=${busy} onClick=${() => set(!basic.on)}>${basic.on ? 'Turn off' : 'Turn on basic protection'}<//></p>
  </div>`;
}

export function SandboxSection({ settings }) {
  const sb = settings.sandbox || {};
  const mode = sb.mode || (sb.available === false ? 'off' : 'gvisor');
  const off = mode === 'off' || sb.available === false;
  const reduced = !off && !!sb.reduced;
  const tone = off ? 'err' : reduced ? 'warn' : 'ok';
  const lead = off ? 'Code execution is unavailable on this machine.'
    : reduced ? 'Isolation is reduced on this machine.' : 'Agent code runs with the strongest isolation Wardroom offers.';
  const forced = sb.configured && sb.configured !== 'auto';
  const facts = [
    sb.engine ? `Engine: ${sb.engine}` : null,
    sb.runtime ? `Runtime: ${sb.runtime}` : null,
    !off && sb.image ? `Image: ${sb.image}` : null,
    forced ? `Tier forced by WARDROOM_SANDBOX_MODE=${sb.configured}` : null,
  ].filter(Boolean);
  return html`<${Section} id="set-sandbox" title="Sandbox" desc="Where agents run code, and what separates that code from this machine.">
    <div class="sbx-state">
      <p class="sbx-lead"><span class=${cx('status-dot', `tone-${tone}`)} aria-hidden="true"></span><strong>${lead}</strong></p>
      ${sb.isolation ? html`<p class="sbx-line">${sb.isolation}</p>` : null}
      ${off ? html`<p class="sbx-line">Everything that does not run code still works, including workspace files, web search and memory. Agents are told to say when code could not be run, rather than guess its result.</p>` : null}
      ${reduced ? html`<p class="sbx-line">This is weaker than the gVisor tier, which keeps agent code from using this machine’s kernel directly.</p>` : null}
      ${sb.improve ? html`<p class="sbx-line"><span class="sbx-label">To improve it</span> ${sb.improve}</p>` : null}
    </div>
    ${sb.basic && (sb.basic.possible || sb.basic.on) ? html`<${BasicProtection} basic=${sb.basic} />` : null}
    ${sb.detail || facts.length ? html`<details class="sbx-detail">
      <summary>What Wardroom found on this machine</summary>
      ${sb.detail ? html`<p>${sb.detail}</p>` : null}
      ${facts.length ? html`<p class="muted">${facts.join(' · ')}</p>` : null}
    </details>` : null}
  <//>`;
}
