// Settings: model access (OAuth sign-in, a pasted OAuth token, or an API key). On a shared install it is the organization's, and
// an administrator also says here who may use it.
import { html, useState } from '../../lib/preact.js';
import { Icon } from '../../lib/icons.js';
import { api } from '../../api.js';
import { actions } from '../../store.js';
import { Badge, Button, Field } from '../../components/ui.js';
import { attempt, confirmDialog } from '../../components/overlays.js';
import { Section, Switch } from './common.js';

/** One "paste a secret" form; used for the OAuth token, for the API key and for a person's own. The value is never shown again. */
export function SecretForm({ label, placeholder, hint, stored, saveLabel, removeLabel, onSave, onRemove }) {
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

export function ApiKeySection({ settings }) {
  const llm = settings.llm || {};
  const info = llm.api_key || { present: false, source: 'none' };
  const stored = llm.stored || {};
  const [checking, setChecking] = useState(false);
  const [switching, setSwitching] = useState(false);
  const own = settings.own_key;
  const setRequired = async (on) => {
    if (on && !(await confirmDialog({ title: 'Have everybody use their own key?', confirmLabel: 'Turn on',
      body: html`<p>Agents of people who have not saved one wait from now on, and those people are told what to do. Nothing is cancelled. This holds for you as well.</p>` }))) return;
    setSwitching(true);
    apply(await attempt(() => api.patchSettings({ own_key_required: on }), on ? 'Everybody brings their own key' : 'The organization’s credential can be used'));
    setSwitching(false);
  };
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
  return html`<${Section} id="set-access" title="Model access"
    desc="How Wardroom authenticates to the Claude API. It uses the first one it finds: an API key saved here, an OAuth token saved here, or the OAuth sign-in on this machine.">
    <div class="row-wrap set-keystate">
      <${Badge} tone=${info.present ? 'ok' : 'warn'}><${Icon} name="key" size=${11} /> ${info.present ? 'Ready' : 'Not signed in'}<//>
      <span class="muted">Using: ${CREDENTIAL_SOURCES[info.source] || info.source || 'unknown'}</span>
      <${Button} variant="ghost" busy=${checking} onClick=${recheck}>Re-check<//>
    </div>
    ${info.detail ? html`<p class="muted set-keystate">${info.detail}</p>` : null}
    ${own ? html`<${Switch} checked=${own.required} busy=${switching} onChange=${setRequired} label="Everybody uses an API key of their own"
      hint="Off: this credential is used for whoever has not saved a key of their own. On: it is used for nobody, and people without a key are asked for one." />` : null}

    <div class="set-keyform">
      <h3 class="set-title">Sign in with OAuth</h3>
      <p class="muted set-keystate">Recommended. No API key needed. In the Wardroom folder, run the launcher's login command (<code>.\\wardroom.ps1 login</code>${' '}on Windows,${' '}
        <code>./wardroom login</code>${' '}on macOS and Linux) and approve the sign-in in your browser. It is stored where Wardroom runs (this machine or the WSL distro) and renews itself.
        Wardroom detects it automatically. If agents were already waiting, use Re-check.</p>
    </div>

    <${SecretForm} label=${stored.auth_token ? 'Replace the saved OAuth token' : 'Or paste an OAuth token'} placeholder="Paste the token"
      hint="Sent as a bearer token. Wardroom cannot renew a pasted token, so short-lived access tokens stop working when they expire."
      stored=${!!stored.auth_token} saveLabel="Save token" removeLabel="Remove token"
      onSave=${async (v) => apply(await attempt(() => api.putAuthToken(v), 'OAuth token saved'))}
      onRemove=${() => remove('OAuth token', () => api.deleteAuthToken())} />

    <${SecretForm} label=${stored.api_key ? 'Replace the saved API key' : 'Or use an API key'} placeholder="Paste the key"
      hint="While saved, this is used instead of OAuth."
      stored=${!!stored.api_key} saveLabel="Save key" removeLabel="Remove key"
      onSave=${async (v) => apply(await attempt(() => api.putApiKey(v), 'API key saved'))}
      onRemove=${() => remove('API key', () => api.deleteApiKey())} />
  <//>`;
}
