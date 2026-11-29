// Settings: where Wardroom's model calls go and what the service's environment holds (docs/API.md §1.6).
// Nothing here has a page-level Save: each field and each row is one request, and what is on screen is what the
// server holds. The section reads top to bottom: where calls go now, what Claude Code already has, then the three
// things that can be set here (base URL, model names, variables), then what none of it reaches.
import { html, useEffect, useState } from '../../lib/preact.js';
import { plural } from '../../lib/format.js';
import { Button, cx } from '../../components/ui.js';
import { confirmDialog, toast } from '../../components/overlays.js';
import { Section } from './common.js';
import { ClaudeSettings } from './endpoint-claude.js';
import { EnvVariables } from './endpoint-env.js';
import { checkBaseUrl, checkModelName, destination, hostOf, patchEndpoint, reason } from './endpoint-lib.js';

const WHERE_FROM = { claude: 'Claude Code settings', environment: 'ANTHROPIC_BASE_URL in the environment the service was started with' };

function BaseUrl({ ep }) {
  const [text, setText] = useState(ep.base_url || '');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => { setText(ep.base_url || ''); }, [ep.base_url]);
  const dirty = text.trim() !== (ep.base_url || '');
  const custom = ep.base_url_source !== 'default';
  const host = hostOf(ep.effective_base_url);

  const send = async (url, said) => {
    setBusy(true);
    setError('');
    try {
      const s = await patchEndpoint({ base_url: url });
      toast(said(s.endpoint), 'ok');
    } catch (err) {
      setError(reason(err));
    } finally {
      setBusy(false);
    }
  };
  const save = async (e) => {
    e.preventDefault();
    if (busy || !dirty) return;
    const checked = checkBaseUrl(text);
    if (checked.error) { setError(checked.error); return; }
    if (!checked.url) { clear(); return; }
    const yes = await confirmDialog({
      title: `Send model calls to ${checked.host}?`, confirmLabel: `Send to ${checked.host}`,
      body: html`<p>Every model call Wardroom makes will go to <strong>${checked.host}</strong> instead of ${destination(ep)}, and so will
        the credential in use and every conversation. Only use an address you trust with both.</p>`,
    });
    if (yes) send(checked.url, (now) => `Model calls now go to ${destination(now)}`);
  };
  const clear = async () => {
    if (busy) return;
    // Clearing the field is a change of address too, when something below it supplies one.
    const next = ep.fallback_base_url_source === 'default' ? '' : hostOf(ep.fallback_base_url);
    if (next) {
      const yes = await confirmDialog({
        title: `Send model calls to ${next}?`, confirmLabel: `Send to ${next}`,
        body: html`<p>With no address saved here, Wardroom uses the one from ${WHERE_FROM[ep.fallback_base_url_source] || 'the layer below'}:
          <strong> ${next}</strong>. The credential in use and every conversation go there.</p>`,
      });
      if (!yes) return;
    }
    send('', (now) => `The saved address is cleared. Model calls go to ${destination(now)}.`);
  };

  return html`<div class="net-block">
    <h3 class="net-title">Base URL</h3>
    <form class="ep-line" onSubmit=${save} novalidate>
      <input class="input input-mono" value=${text} placeholder=${ep.fallback_base_url || ep.default_base_url || ''} spellcheck="false"
        autocomplete="off" autocapitalize="off" inputmode="url" aria-label="Base URL of the model API" aria-invalid=${error ? 'true' : null}
        onInput=${(e) => { setText(e.target.value); if (error) setError(''); }} />
      <${Button} type="submit" variant=${dirty ? 'primary' : 'default'} busy=${busy} disabled=${!dirty}>Save<//>
      ${ep.base_url ? html`<${Button} variant="ghost" disabled=${busy} onClick=${clear}>Use the default<//>` : null}
    </form>
    ${error ? html`<p class="net-error" role="alert">${error}</p>` : null}
    ${custom ? html`<p class="ep-warn"><span class="status-dot tone-warn" aria-hidden="true"></span><span>The credential in use and every
      conversation are sent to <strong>${host || ep.effective_base_url}</strong>${ep.base_url_source === 'settings' ? '.'
        : html`. That address comes from ${WHERE_FROM[ep.base_url_source]}; one saved here takes its place.`}</span></p>`
      : html`<p class="net-note">Empty means Anthropic’s own address. Set one to send model calls through a gateway or to another deployment;
        plain <span class="net-host">http://</span> is accepted only for this machine or a private address.</p>`}
  </div>`;
}

function ModelRow({ model, ep, busy, run }) {
  const saved = (ep.model_names || {})[model.id] || '';
  const sent = (ep.effective_model_names || {})[model.id] || model.id;
  const source = (ep.model_name_sources || {})[model.id];
  const variable = (ep.model_name_variables || {})[model.id];
  const [text, setText] = useState(saved);
  const [error, setError] = useState('');
  useEffect(() => { setText(saved); }, [saved]);
  const dirty = text.trim() !== saved;
  const save = (e) => {
    e.preventDefault();
    const checked = checkModelName(text);
    if (checked.error) { setError(checked.error); return; }
    run(model.id, checked.name, setError);
  };
  // Where the variable that supplies the name comes from, when one does.
  const row = (ep.env || []).find((r) => r.name === variable);
  const from = !row ? 'the environment the service was started with' : row.source === 'claude' ? 'Claude Code settings' : 'the variables below';
  return html`<li class=${cx('ep-row', busy === model.id && 'is-busy')}>
    <form class="ep-row-main" onSubmit=${save} novalidate>
      <span class="ep-model"><span class="ep-model-label">${model.label || model.id}</span><span class="net-host ep-model-id">${model.id}</span></span>
      <span class="ep-value"><input class="input input-mono" value=${text} placeholder=${source === 'variable' ? sent : model.id} spellcheck="false"
        autocomplete="off" autocapitalize="off" aria-label=${`Name to send for ${model.label || model.id}`} aria-invalid=${error ? 'true' : null}
        onInput=${(e) => { setText(e.target.value); if (error) setError(''); }} /></span>
      <span class="ep-actions">
        <${Button} size="sm" type="submit" variant=${dirty ? 'primary' : 'default'} busy=${busy === model.id} disabled=${!dirty || !!busy}>Save<//>
      </span>
    </form>
    ${source === 'variable' ? html`<p class="ep-row-note">Sent as <span class="net-host">${sent}</span>, which
      <span class="net-host"> ${variable}</span> supplies (from ${from}). A name saved here takes its place.</p>` : null}
    ${source === 'settings' ? html`<p class="ep-row-note">Sent as <span class="net-host">${sent}</span>. Empty the field and save to stop renaming it here.</p>` : null}
    ${error ? html`<p class="net-error" role="alert">${error}</p>` : null}
  </li>`;
}

function ModelNames({ ep, models }) {
  const [busy, setBusy] = useState('');
  const run = async (id, name, onError) => {
    if (busy) return;
    setBusy(id);
    try {
      const s = await patchEndpoint({ model_names: { [id]: name } });
      const model = models.find((m) => m.id === id) || { id };
      const sent = s.endpoint.effective_model_names[id];
      toast(sent === id ? `${model.label || id} is sent under its own name` : `${model.label || id} is now sent as ${sent}`, 'ok');
    } catch (err) {
      onError(reason(err));
    } finally {
      setBusy('');
    }
  };
  return html`<div class="net-block">
    <h3 class="net-title">Model names</h3>
    <p class="net-note">The name each model is sent under, for an endpoint that calls it something else. Only the name on the wire changes:
      Wardroom still shows, stores and prices the model under its own name.</p>
    <ul class="ep-rows" aria-label="Model names">
      ${models.map((m) => html`<${ModelRow} key=${m.id} model=${m} ep=${ep} busy=${busy} run=${run} />`)}
    </ul>
  </div>`;
}

export function EndpointSection({ settings }) {
  const ep = settings.endpoint;
  if (!ep) return null;
  const models = settings.models || [];
  const mock = settings.llm && settings.llm.mode === 'mock';
  const renamed = models.filter((m) => ((ep.effective_model_names || {})[m.id] || m.id) !== m.id).length;
  const variables = (ep.env || []).length;
  const direct = ep.base_url_source === 'default';
  const extras = [renamed ? `${plural(renamed, 'model name')} changed` : null, variables ? `${plural(variables, 'variable')} set` : null].filter(Boolean);
  const state = `${direct ? 'Using Anthropic’s API directly' : `Model calls go to ${destination(ep)}`}${extras.length ? `, with ${extras.join(' and ')}` : ''}.`;

  return html`<${Section} id="set-endpoint" title="Model endpoint and environment"
    desc="Where Wardroom’s model calls go, what each model is called there, and variables for the Wardroom service. For a gateway, a proxy or another deployment; most installations leave all of it empty.">
    <div class="sbx-state">
      <p class="sbx-lead"><span class=${cx('status-dot', direct ? 'tone-ok' : 'tone-info')} aria-hidden="true"></span><strong>${state}</strong></p>
      ${mock ? html`<p class="sbx-line">This instance runs on the offline mock model, so nothing is sent anywhere now. What you set here is stored and
        put in force, and is used as soon as Wardroom runs on the real model.</p>` : null}
    </div>
    <div class="net-lists">
      <${ClaudeSettings} ep=${ep} />
      <${BaseUrl} ep=${ep} />
      <${ModelNames} ep=${ep} models=${models} />
      <${EnvVariables} ep=${ep} />
    </div>
    <p class="net-limits"><strong>What this reaches, and what it does not.</strong> It applies to Wardroom’s own model calls, from the next call on,
      with no restart; agents that had stopped on an error are given another go. It is not passed to sandboxes, to apps hosted by Stoa or to the
      sandboxes’ network proxy, and no agent can read or change it. A variable you remove goes back to whatever the service was started with.
      Values are kept in a private file next to the saved credentials, never in the database.</p>
  <//>`;
}
