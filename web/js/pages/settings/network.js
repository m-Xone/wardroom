// Settings: what a sandbox may reach on the network (the egress policy, docs/API.md §1.7).
// Nothing here has a Save button. Each change is one request, and what is on screen is always what the server
// holds: the lists are drawn from Settings as last returned, never from what was typed.
import { html, useReducer, useState } from '../../lib/preact.js';
import { plural } from '../../lib/format.js';
import { Button, IconButton, cx } from '../../components/ui.js';
import { confirmDialog, toast } from '../../components/overlays.js';
import { Section, Switch } from './common.js';
import { MAX_HOSTS, MAX_PORTS, allowHostEverywhere, allowPort, checkHost, checkPort, patchEgress, removeHostEverywhere,
  removePort } from './egress-lib.js';

const message = (err) => (err && err.message ? err.message : 'That change could not be saved.');

/**
 * An editable list of host patterns. `hosts` is what the server holds; onAdd(host) / onRemove(host) each make
 * one request and throw with a reason when refused. Add with Enter.
 */
export function HostList({ hosts, onAdd, onRemove, label, emptyText, placeholder = 'example.com or *.example.com', addedText }) {
  const [text, setText] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(null);       // 'add' | the host being removed
  const add = async (e) => {
    e.preventDefault();
    if (busy) return;
    const checked = checkHost(text);
    if (checked.error) { setError(checked.error); return; }
    if (hosts.includes(checked.host)) { setError(`${checked.host} is already on this list.`); return; }
    if (hosts.length >= MAX_HOSTS) { setError(`This list is full (${MAX_HOSTS} sites). Remove one first.`); return; }
    setBusy('add');
    setError('');
    try {
      await onAdd(checked.host);
      setText('');
      toast(addedText ? addedText(checked.host) : `${checked.host} added`, 'ok');
    } catch (err) {
      setError(message(err));
    } finally {
      setBusy(null);
    }
  };
  const remove = async (host) => {
    if (busy) return;
    setBusy(host);
    setError('');
    try {
      await onRemove(host);
      toast(`${host} removed`, 'ok');
    } catch (err) {
      setError(message(err));
    } finally {
      setBusy(null);
    }
  };
  return html`<div class="net-list">
    ${hosts.length ? html`<ul class="net-rows" aria-label=${label}>
      ${hosts.map((h) => html`<li key=${h} class=${cx('net-row', busy === h && 'is-busy')}>
        <span class="net-host">${h}</span>
        ${h.startsWith('*.') ? html`<span class="net-row-note">every subdomain of ${h.slice(2)}</span>` : null}
        <${IconButton} icon="x" label=${`Remove ${h}`} class="net-row-remove" disabled=${!!busy} onClick=${() => remove(h)} />
      </li>`)}
    </ul>` : html`<p class="net-empty">${emptyText}</p>`}
    <form class="net-add" onSubmit=${add} novalidate>
      <input class="input input-mono" value=${text} placeholder=${placeholder} aria-label=${`Add a site to ${label}`} spellcheck="false"
        autocapitalize="off" autocomplete="off" aria-invalid=${error ? 'true' : null}
        onInput=${(e) => { setText(e.target.value); if (error) setError(''); }} />
      <${Button} type="submit" icon="plus" busy=${busy === 'add'} disabled=${!text.trim() || (!!busy && busy !== 'add')}>Add<//>
    </form>
    ${error ? html`<p class="net-error" role="alert">${error}</p>` : null}
  </div>`;
}

function PortList({ ports }) {
  const [text, setText] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(null);
  const run = async (key, fn, done) => {
    if (busy) return;
    setBusy(key);
    setError('');
    try { await fn(); done(); } catch (err) { setError(message(err)); } finally { setBusy(null); }
  };
  const add = (e) => {
    e.preventDefault();
    const checked = checkPort(text);
    if (checked.error) { setError(checked.error); return; }
    if (ports.includes(checked.port)) { setError(`Port ${checked.port} is already open.`); return; }
    if (ports.length >= MAX_PORTS) { setError(`At most ${MAX_PORTS} ports can be open. Remove one first.`); return; }
    run('add', () => allowPort(checked.port), () => { setText(''); toast(`Port ${checked.port} opened`, 'ok'); });
  };
  return html`<div class="net-list">
    <ul class="net-ports" aria-label="Open ports">
      ${ports.map((p) => html`<li key=${p} class=${cx('net-port', busy === p && 'is-busy')}>
        <span class="net-host">${p}</span>
        <${IconButton} icon="x" size=${13} label=${ports.length <= 1 ? 'At least one port must stay open' : `Close port ${p}`} class="net-row-remove"
          disabled=${!!busy || ports.length <= 1} onClick=${() => run(p, () => removePort(p), () => toast(`Port ${p} closed`, 'ok'))} />
      </li>`)}
    </ul>
    <form class="net-add is-short" onSubmit=${add} novalidate>
      <input class="input input-mono" value=${text} placeholder="8443" inputmode="numeric" aria-label="Open another port" aria-invalid=${error ? 'true' : null}
        onInput=${(e) => { setText(e.target.value); if (error) setError(''); }} />
      <${Button} type="submit" icon="plus" busy=${busy === 'add'} disabled=${!text.trim() || (!!busy && busy !== 'add')}>Open port<//>
    </form>
    ${error ? html`<p class="net-error" role="alert">${error}</p>` : null}
  </div>`;
}

const ENFORCED = {
  proxy: 'Enforced by Wardroom’s egress proxy.',
  firewall: 'Enforced by this machine’s firewall.',
  none: 'Not in force right now: no sandbox on this machine has a network.',
};

export function NetworkSection({ settings }) {
  const eg = settings.egress || {};
  const allow = eg.allow || [];
  const defaults = eg.defaults || [];
  const ports = eg.ports || [];
  const mode = eg.mode === 'public' ? 'public' : 'allowlist';
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const [, redraw] = useReducer((n) => n + 1, 0);

  const change = async (key, patch, ok) => {
    if (busy) return;
    setBusy(key);
    setError('');
    try {
      await patchEgress(patch);
      toast(ok, 'ok');
    } catch (err) {
      setError(message(err));
    } finally {
      setBusy('');
    }
  };
  const setMode = async (next) => {
    // Clicking a radio checks it in the page at once. Draw again from what the server holds, so the choice only
    // shows as made once it has been made (and never after a cancelled confirmation or a refused request).
    redraw();
    if (next === mode && eg.configured_mode != null) return;
    if (next === 'public' && mode !== 'public') {
      const yes = await confirmDialog({
        title: 'Let sandboxes reach the public internet?', confirmLabel: 'Allow the public internet',
        body: html`<p>Code that agents run will be able to connect to <strong>any public site</strong>, not only the ones you listed.
          This computer and your own network stay blocked. You can switch back to the allowlist at any time.</p>`,
      });
      if (!yes) return;
    }
    change('mode', { mode: next }, next === 'public' ? 'Sandboxes can now reach the public internet' : 'Sandboxes can now reach only the listed sites');
  };

  const sites = (eg.use_defaults === false ? 0 : defaults.length) + allow.length;
  const portWords = ports.length === 1 ? `port ${ports[0]}` : `ports ${ports.slice(0, -1).join(', ')} and ${ports[ports.length - 1]}`;
  const state = mode === 'public'
    ? 'Sandboxes can reach any public site. This computer, your network and other private addresses are always blocked.'
    : sites ? `Sandboxes can reach ${plural(sites, 'listed site')} on ${portWords}, and nothing else.`
      : 'Sandboxes cannot reach anything: the allowlist is empty.';
  const options = [
    { value: 'allowlist', label: 'Allowlist', hint: 'Only the sites below.' },
    { value: 'public', label: 'Public internet', hint: 'Anything except this computer and your network.' },
  ];

  return html`<${Section} id="set-network" title="Network access for sandboxes"
    desc="What code running in a sandbox may connect to. This is yours to decide: no agent can change it, and nothing an agent reads can widen it.">
    ${eg.enforced_by === 'none' ? html`<div class="sbx-state">
      <p class="sbx-lead"><span class="status-dot tone-neutral" aria-hidden="true"></span><strong>${ENFORCED.none}</strong></p>
      <p class="sbx-line">${eg.detail || ''} The policy below is kept, and applies as soon as a sandbox with a network can run here.</p>
      <p class="sbx-line"><span class="sbx-label">Under this policy</span> ${state}</p>
    </div>` : html`<div class="sbx-state">
      <p class="sbx-lead"><span class=${cx('status-dot', mode === 'public' ? 'tone-warn' : 'tone-ok')} aria-hidden="true"></span><strong>${state}</strong></p>
      <p class="sbx-line">${ENFORCED[eg.enforced_by] || ''} ${eg.detail || ''}</p>
    </div>`}
    ${error ? html`<p class="net-error" role="alert">${error}</p>` : null}

    <fieldset class="mm-scopes net-mode" disabled=${busy === 'mode'}>
      <legend class="field-label">Sandboxes may reach</legend>
      ${options.map((o) => html`<label key=${o.value} class=${cx('mm-scope', mode === o.value && 'is-on')}>
        <input type="radio" name="egress-mode" value=${o.value} checked=${mode === o.value} onChange=${() => setMode(o.value)} />
        <span class="mm-scope-text"><span class="mm-scope-label">${o.label}${eg.default_mode === o.value ? html`<span class="net-default"> · the default on this machine</span>` : null}</span>
          <span class="mm-scope-hint">${o.hint}</span></span>
      </label>`)}
      <p class="net-note">${eg.configured_mode == null ? `You have not chosen: this machine’s default (${eg.default_mode === 'public' ? 'public internet' : 'allowlist'}) is in use. ${eg.default_mode === 'public'
        ? 'It is public here because this machine has the firewalled bridge that keeps sandboxes away from it and from your network.'
        : 'It is the allowlist here because, without the firewalled bridge of a provisioned Linux host, a proxy is the only way to keep sandboxes away from this computer.'}`
        : html`You chose this. <button type="button" class="link-btn" disabled=${!!busy}
            onClick=${() => change('mode', { mode: null }, 'Back to this machine’s default')}>Go back to this machine’s default (${eg.default_mode === 'public' ? 'public internet' : 'allowlist'})</button>`}</p>
    </fieldset>

    <div class=${cx('net-lists', mode === 'public' && 'is-idle')}>
      ${mode === 'public' ? html`<p class="net-note">The lists below are not in use while sandboxes can reach the public internet. They are kept for when you switch back.</p>` : null}
      <div class="net-block">
        <h3 class="net-title">Your allowed sites <span class="net-count">${allow.length}</span></h3>
        <${HostList} hosts=${allow} label="your allowed sites" onAdd=${(h) => allowHostEverywhere(h)} onRemove=${(h) => removeHostEverywhere(h)}
          emptyText="None yet. Add a site here, or allow one from Blocked requests below when a sandbox asks for it." />
      </div>
      <div class="net-block">
        <h3 class="net-title">Built-in package sites <span class="net-count">${eg.use_defaults === false ? 'off' : defaults.length}</span></h3>
        <${Switch} checked=${eg.use_defaults !== false} busy=${busy === 'defaults'} label="Allow the built-in package sites"
          hint="PyPI, npm, Yarn, nodejs.org, GitHub, crates.io and the Go module proxy, so that installs work without listing each one."
          onChange=${(on) => change('defaults', { use_defaults: on }, on ? 'Built-in package sites allowed' : 'Built-in package sites no longer allowed')} />
        <details class="sbx-detail">
          <summary>The ${plural(defaults.length, 'built-in site')}</summary>
          <ul class="net-defaults">${defaults.map((h) => html`<li key=${h} class="net-host">${h}</li>`)}</ul>
        </details>
      </div>
      <div class="net-block">
        <h3 class="net-title">Ports</h3>
        <p class="net-note">Which ports a listed site can be reached on. 80 and 443 carry ordinary web traffic.</p>
        <${PortList} ports=${ports} />
      </div>
    </div>

    <p class="net-limits"><strong>What an allowlist does and does not stop.</strong> It narrows where a sandbox can connect; it does not inspect what is sent.
      A sandbox can still send data to any site you allow: if github.com is allowed, it can push to any repository there, and a site on a shared CDN
      can front for another. Only HTTP and HTTPS are carried, so there is no SSH (use https:// remotes), no raw sockets and no UDP. Removing a site does
      not cut a connection that is already open. The model provider’s own web search and web fetch run on the provider’s servers and are not covered,
      and neither are apps deployed to Stoa.</p>
  <//>`;
}
