// Settings: how agent code is kept apart from this machine. One sentence of state, said plainly; no tiles.
import { html } from '../../lib/preact.js';
import { cx } from '../../components/ui.js';
import { Section } from './common.js';

/** The tier in a few words, for places that have room for only that (the sandboxes list, the status line). */
export const TIER_WORDS = {
  gvisor: 'gVisor container',
  container: 'ordinary container',
  process: 'process sandbox',
  off: 'no sandbox',
};

export function tierWords(mode, runtime) {
  if (mode === 'gvisor' && runtime && !/runsc/.test(runtime)) return `${runtime} container`;
  return TIER_WORDS[mode] || (mode ? `${mode} sandbox` : 'sandbox');
}

export function SandboxSection({ settings }) {
  const sb = settings.sandbox || {};
  const mode = sb.mode || (sb.available === false ? 'off' : 'gvisor');
  const off = mode === 'off' || sb.available === false;
  const reduced = !off && !!sb.reduced;
  const tone = off ? 'err' : reduced ? 'warn' : 'ok';
  const lead = off ? 'Code execution is unavailable on this machine.'
    : reduced ? 'Isolation is reduced on this machine.' : 'Agent code runs at the strongest isolation Wardroom has.';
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
      ${off ? html`<p class="sbx-line">What still works: reading and writing files in a thread’s workspace, web search and fetch, memory, and everything else that does not run code.
        Agents are told to say that code could not be run, not to guess at what it would have done.</p>` : null}
      ${reduced ? html`<p class="sbx-line">This is weaker than the gVisor tier, where agent code never talks to this machine’s kernel directly.</p>` : null}
      ${sb.improve ? html`<p class="sbx-line"><span class="sbx-label">To improve it</span> ${sb.improve}</p>` : null}
    </div>
    ${sb.detail || facts.length ? html`<details class="sbx-detail">
      <summary>What was found on this machine</summary>
      ${sb.detail ? html`<p>${sb.detail}</p>` : null}
      ${facts.length ? html`<p class="muted">${facts.join(' · ')}</p>` : null}
    </details>` : null}
  <//>`;
}
