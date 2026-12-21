// Settings, on an install where people sign in: one's own API key, for agents in the threads one owns.
import { html, useState } from '../../lib/preact.js';
import { useNow } from '../../lib/hooks.js';
import { ago } from '../../lib/time.js';
import { api } from '../../api.js';
import { actions } from '../../store.js';
import { Badge, Button } from '../../components/ui.js';
import { attempt, confirmDialog } from '../../components/overlays.js';
import { SecretForm } from './access.js';
import { Section } from './common.js';

const apply = (s) => { if (s && s.own_key) { actions.setSettings(s); return true; } return false; };
const STATE = { missing: 'Needed', refused: 'Refused', used_up: 'Used up', moved: 'Waiting for you', unreadable: 'Cannot be read' };

/** What is wrong and what to do, for somebody who is looking at the form. (`detail` says the same to a reader elsewhere.) */
const HELP = {
  missing: () => 'Your agents wait until you save one.',
  refused: (k) => `${k.sent_to ? 'The model endpoint' : 'Anthropic'} refused it, so your agents wait. It is tried again now and then, in case that was a mistake. If it is not good any more, save another.`,
  used_up: () => 'Its account has no credit left, or has reached its limit, so your agents wait. Add credit in the Claude Console, then try again. It is also tried again every hour.',
  moved: (k) => `Where model calls go has changed. You saved your key to go to ${k.agreed_to}. It is not sent anywhere else until you agree, and your agents wait.`,
  unreadable: () => 'It cannot be read any more, so your agents wait. Save it again.',
};

export function OwnKeySection({ settings }) {
  const k = settings.own_key;
  const [busy, setBusy] = useState(false);
  const now = useNow(60000);
  const again = async () => {
    setBusy(true);
    apply(await attempt(() => api.tryOwnKey(k.destination), 'Your agents use your key again'));
    setBusy(false);
  };
  const remove = async () => {
    const ok = await confirmDialog({
      title: 'Remove your API key?', danger: true, confirmLabel: 'Remove',
      body: html`<p>${k.required ? 'Your agents wait until you save another one.' : 'Your agents use the organization’s credential from their next step.'} The key itself
        still works elsewhere: to end that, delete it in the Claude Console.</p>`,
    });
    if (ok) apply(await attempt(() => api.deleteOwnKey(), 'Your API key is removed'));
  };
  return html`<${Section} id="set-own-key" title="Your API key"
    desc=${k.required ? 'Everybody here uses an Anthropic API key of their own. Yours is for agents in the threads you own.'
      : 'Optional. With an Anthropic API key of your own, agents in the threads you own use it instead of the organization’s credential.'}>
    <div class="row-wrap set-keystate" role="status">
      <${Badge} tone=${k.problem ? 'warn' : k.saved ? 'ok' : 'neutral'}>${k.problem ? STATE[k.problem] || 'Not working' : k.saved ? 'In use' : 'Not saved'}<//>
      ${k.saved ? html`<span class="muted">Saved ${ago(k.saved_at, now)}</span>` : k.required ? null : html`<span class="muted">Using: the organization’s credential</span>`}
      ${k.saved && ['refused', 'used_up'].includes(k.problem) ? html`<${Button} variant="ghost" busy=${busy} onClick=${again}>Try again<//>` : null}
      ${k.problem === 'moved' ? html`<${Button} busy=${busy} onClick=${again}>Send it there<//>` : null}
    </div>
    ${k.problem ? html`<p class="set-keystate">${HELP[k.problem] ? HELP[k.problem](k) : k.detail}${k.saved && !k.required
      ? ' If you remove it, the organization’s credential is used instead.' : ''}</p>` : null}
    ${k.sent_to ? html`<p class="ep-warn"><span class="status-dot tone-warn" aria-hidden="true"></span><span>Your key would not go to Anthropic directly, but
      to <strong>${k.sent_to}</strong>. Whoever runs what is in between may be able to use it. Save it only if you trust them with it.</span></p>` : null}
    <${SecretForm} label=${k.saved ? 'Replace it' : 'API key'} placeholder="Paste the key"
      hint="Kept encrypted. Nobody is shown it again, administrators included. Your limits stay as they are, whoever pays."
      stored=${k.saved} saveLabel="Save key" removeLabel="Remove key"
      onSave=${async (v) => apply(await attempt(() => api.putOwnKey(v, k.destination), 'Your API key is saved'))} onRemove=${remove} />
  <//>`;
}
