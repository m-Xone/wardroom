// Settings: namespaces. Who works together: the members of a shared namespace see and write in each other's threads, and their
// agents share what they learn and can ask each other for work.
import { html, useState } from '../../lib/preact.js';
import { plural } from '../../lib/format.js';
import { useAsync } from '../../lib/hooks.js';
import { sharedNamespaces, useMe } from '../../lib/namespaces.js';
import { api } from '../../api.js';
import { actions, useStore } from '../../store.js';
import { Button, IconButton, Select } from '../../components/ui.js';
import { attempt, confirmDialog, promptDialog } from '../../components/overlays.js';
import { Section } from './common.js';

const person = (u) => u.name || u.email || u.id;

function Namespace({ ns, people, me }) {
  const [busy, setBusy] = useState(false);
  const mine = ns.members.find((m) => m.id === me);
  const manager = !!mine && mine.role === 'manager';
  const run = async (fn, said) => {
    setBusy(true);
    await attempt(fn, said);
    await actions.loadNamespaces();
    setBusy(false);
  };
  const rename = async () => {
    const name = await promptDialog({ title: 'Rename namespace', label: 'Name', value: ns.name, confirmLabel: 'Rename' });
    if (name && name.trim() && name.trim() !== ns.name) run(() => api.renameNamespace(ns.id, name.trim()));
  };
  const remove = async (m) => {
    const self = m.id === me;
    const ok = await confirmDialog({
      title: self ? `Leave ${ns.name}?` : `Remove ${person(m)} from ${ns.name}?`, danger: true, confirmLabel: self ? 'Leave' : 'Remove',
      body: html`<p>${self ? 'You will' : 'They will'} no longer see its threads or memory. Threads ${self ? 'you' : 'they'} started stay here, and
        their agents pause until another member takes them over.</p>`,
    });
    if (ok) run(() => (self ? api.leaveNamespace(ns.id) : api.removeMember(ns.id, m.id)), self ? `You left ${ns.name}` : `${person(m)} removed`);
  };
  const addable = people.filter((u) => !ns.members.some((m) => m.id === u.id));
  return html`<div class="net-block ns-block">
    <h3 class="net-title">${ns.name} <span class="net-count">${plural(ns.threads, 'thread')}</span>
      ${manager ? html`<button type="button" class="link-btn ns-rename" onClick=${rename}>Rename</button>` : null}</h3>
    <ul class="net-rows" aria-label=${`Members of ${ns.name}`}>
      ${ns.members.map((m) => html`<li key=${m.id} class="net-row">
        <span class="ns-person">${person(m)}${m.id === me ? ' (you)' : ''}</span>
        ${manager && m.id !== me ? html`<${Select} value=${m.role} disabled=${busy} aria-label=${`Role of ${person(m)}`}
            options=${[{ value: 'member', label: 'Member' }, { value: 'manager', label: 'Manager' }]} onChange=${(role) => run(() => api.setMember(ns.id, m.id, role))} />`
          : html`<span class="net-row-note">${m.role === 'manager' ? 'manager' : 'member'}</span>`}
        ${(manager || m.id === me) && ns.members.length > 1 ? html`<${IconButton} icon="x" class="net-row-remove" disabled=${busy}
          label=${m.id === me ? `Leave ${ns.name}` : `Remove ${person(m)}`} onClick=${() => remove(m)} />` : null}
      </li>`)}
    </ul>
    ${manager && addable.length ? html`<div class="net-add"><${Select} value="" disabled=${busy} aria-label=${`Add somebody to ${ns.name}`}
      options=${[{ value: '', label: 'Add somebody…' }, ...addable.map((u) => ({ value: u.id, label: person(u) }))]}
      onChange=${(id) => id && run(() => api.setMember(ns.id, id, 'member'), 'Added')} /></div>` : null}
  </div>`;
}

export function NamespacesSection() {
  const shared = useStore(sharedNamespaces);
  const me = useMe();
  const people = useAsync(() => api.users(), []);
  const [name, setName] = useState('');
  const [busy, setBusy] = useState(false);
  const everybody = people.data || [];
  const create = async (e) => {
    e.preventDefault();
    if (!name.trim() || busy) return;
    setBusy(true);
    if (await attempt(() => api.createNamespace(name.trim()), 'Namespace created')) setName('');
    await actions.loadNamespaces();
    setBusy(false);
  };
  return html`<${Section} id="set-namespaces" title="Namespaces"
    desc="Threads in the same namespace share memory and lessons, and their agents can ask each other for help. Your private namespace holds everything else.">
    ${shared.map((ns) => html`<${Namespace} key=${ns.id} ns=${ns} people=${everybody} me=${me} />`)}
    <p class="net-note">Members of a namespace can read and write in all of its threads. Your profile, and what agents remember about you, stay out of it.
      ${everybody.length < 2 ? ' On your own, a namespace keeps one project’s memory apart from the rest.' : ''}</p>
    <form class="net-add" onSubmit=${create}>
      <input class="input" value=${name} maxlength="80" placeholder="Name, for example a team or a project" aria-label="Name of a new namespace"
        onInput=${(e) => setName(e.target.value)} />
      <${Button} type="submit" icon="plus" busy=${busy} disabled=${!name.trim()}>Create namespace<//>
    </form>
  <//>`;
}
