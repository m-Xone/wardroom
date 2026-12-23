// Apps page: web apps that agents deployed (docs/API.md §1.5). Where several people share the install, also whose an app is, who can
// open it, what it uses, and the apps of others that you can open.
import { html, useEffect, useRef, useState } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { useAsync, useNow } from '../lib/hooks.js';
import { ago, fullTime } from '../lib/time.js';
import { fmtBytes, plural, safeHref } from '../lib/format.js';
import { useMe, useSharedNamespace } from '../lib/namespaces.js';
import { api } from '../api.js';
import { useStore } from '../store.js';
import { links } from '../router.js';
import { Button, Empty, ErrorBox, IconButton, Loading, Select, StatusPill, cx } from '../components/ui.js';
import { Modal, attempt, confirmDialog, openMenu, toast } from '../components/overlays.js';
import { Switch } from './settings/common.js';

function LogsModal({ app, onClose }) {
  const [tail, setTail] = useState('200');
  const { data, error, loading, reload } = useAsync(() => api.appLogs(app.id, Number(tail)), [app.id, tail]);
  const ref = useRef(null);
  useEffect(() => { if (ref.current) ref.current.scrollTop = ref.current.scrollHeight; }, [data]);
  const text = data ? (data.text || '') : '';
  return html`<${Modal} size="xl" title=${`Logs · ${app.name}`} onClose=${onClose} class="logs-modal">
    <div class="logs-bar">
      <span class="muted">Last</span>
      <${Select} value=${tail} onChange=${setTail} aria-label="Number of lines" style="width:110px"
        options=${['100', '200', '500', '1000', '5000'].map((v) => ({ value: v, label: `${v} lines` }))} />
      <${Button} size="sm" icon="refresh" busy=${loading} onClick=${reload}>Refresh<//>
      <span class="grow"></span>
      <${StatusPill} status=${app.status} />
    </div>
    ${error ? html`<${ErrorBox} error=${error} onRetry=${reload} compact />` : null}
    <pre class="logs" ref=${ref} tabindex="0" aria-label="Log output">${loading && !data ? 'Loading…' : (text || 'No log output.')}</pre>
  <//>`;
}

function RollbackModal({ app, onClose, onDone }) {
  const releases = (app.releases || []).filter((r) => r.n !== app.release).sort((a, b) => b.n - a.n);
  const [pick, setPick] = useState(releases.length ? releases[0].n : null);
  const [busy, setBusy] = useState(false);
  const go = async () => {
    setBusy(true);
    const res = await attempt(() => api.rollbackApp(app.id, pick), `Rolled back to release ${pick}`);
    setBusy(false);
    if (res) { onDone(res); onClose(); }
  };
  return html`<${Modal} size="sm" title=${`Roll back ${app.name}`} onClose=${onClose}
    footer=${html`<${Button} variant="ghost" onClick=${onClose}>Cancel<//>
      <${Button} variant="primary" busy=${busy} disabled=${pick == null} onClick=${go}>Roll back<//>`}>
    ${!releases.length ? html`<p class="muted">There is no earlier release to roll back to.</p>` : html`
      <p class="dialog-text">Currently live: <strong>release ${app.release}</strong>. Choose the release to make live again.</p>
      <ul class="release-list" role="radiogroup" aria-label="Release">
        ${releases.map((r) => html`<li key=${r.n}><label class=${cx('release', pick === r.n && 'is-active')}>
          <input type="radio" name="release" checked=${pick === r.n} onChange=${() => setPick(r.n)} />
          <span class="release-n">Release ${r.n}</span>
          <span class="muted truncate grow">${r.note || ''}</span>
          <span class="time" title=${fullTime(r.created_at)}>${ago(r.created_at)}</span>
        </label></li>`)}
      </ul>`}
  <//>`;
}

const person = (p) => p.name || p.email || 'Somebody';

/** Who can open an app, in a few words. */
function whoCan(app, ns) {
  const { everyone, people } = app.access;
  if (everyone) return 'Everybody who can sign in here';
  const base = ns ? `The members of ${ns.name}` : 'Only you';
  if (!people.length) return base;
  const others = people.length <= 2 ? people.map(person).join(' and ') : plural(people.length, 'other person', 'other people');
  return ns ? `${base}, and ${others},` : `You and ${others}`;
}

function ShareModal({ app, ns, onClose, onChanged }) {
  const { data } = useAsync(() => api.users(), []);
  const me = useMe();
  const [who, setWho] = useState('');
  const [busy, setBusy] = useState(false);
  const { everyone, tell_visitor: tells, people } = app.access;
  const run = async (fn, said) => {
    setBusy(true);
    const res = await attempt(fn, said);
    setBusy(false);
    if (res) await onChanged();
    return res;
  };
  const add = async (e) => {
    e.preventDefault();
    if (!who.trim() || busy) return;
    setBusy(true);
    try {
      await api.letIntoApp(app.id, who.trim());
      toast('Added', 'ok');
      setWho('');
      await onChanged();
    } catch (err) {
      const found = err.data && err.data.found;
      if (!found) toast(err.message, 'error');
      else if (await confirmDialog({ title: 'Is this who you mean?', confirmLabel: 'Add them',
        body: html`<p><strong>${found.name || 'No name'}</strong><br />${found.email || 'No email address'}${found.email && !found.email_verified ? ' (unconfirmed address)' : ''}</p>
          <p>People can choose their name here themselves${found.email && !found.email_verified ? ', and your organization has not confirmed that this address is theirs' : ''}. If you are not sure, ask them first.</p>` })
        && await run(() => api.letIntoApp(app.id, found.id), 'Added')) setWho('');
    }
    setBusy(false);
  };
  const known = (data || []).filter((u) => u.id !== me && !people.some((p) => p.id === u.id) && !(ns && ns.members.some((m) => m.id === u.id)));
  return html`<${Modal} title=${`Share ${app.name}`} onClose=${onClose} class="share-modal">
    <p class="dialog-text">${ns ? html`The members of <strong>${ns.name}</strong> can open it.` : 'You can open it.'} Add others by their email address or name.</p>
    <form class="net-add" onSubmit=${add}>
      <input class="input" data-autofocus list="share-people" autocomplete="off" spellcheck="false" value=${who} placeholder="name@example.org"
        aria-label="Email address or name" onInput=${(e) => setWho(e.target.value)} />
      <datalist id="share-people">${known.map((u) => html`<option key=${u.id} value=${u.email || u.name}>${u.name}</option>`)}</datalist>
      <${Button} type="submit" icon="plus" busy=${busy} disabled=${!who.trim()}>Add<//>
    </form>
    ${people.length ? html`<ul class="net-rows" aria-label="People who were added">
      ${people.map((p) => html`<li key=${p.id} class="net-row">
        <span class="ns-person">${person(p)}${p.email && p.name ? html` <span class="muted">${p.email}${p.email_verified ? '' : ' (unconfirmed address)'}</span>` : null}</span>
        <${IconButton} icon="x" class="net-row-remove" disabled=${busy} label=${`Remove ${person(p)}`} onClick=${() => run(() => api.takeOffApp(app.id, p.id), `${person(p)} removed`)} />
      </li>`)}
    </ul>` : null}
    <${Switch} checked=${everyone} busy=${busy} label="Everybody who can sign in here can open it"
      hint="That is everybody your organization gives an account for this Wardroom, now or later. There is no setting that lets in people without one."
      onChange=${(on) => run(() => api.setAppAccess(app.id, { everyone: on }))} />
    <${Switch} checked=${tells} busy=${busy} label="Tell the app who is visiting"
      hint="The app gets each visitor’s name and email address, and can keep them. Visitors are told before they open it for the first time."
      onChange=${(on) => run(() => api.setAppAccess(app.id, { tell_visitor: on }))} />
  <//>`;
}

const Sharing = (props) => html`<${ShareModal} ...${props} ns=${useSharedNamespace(props.app.namespace_id)} />`;

/** Memory and disk, against what the app may use. */
function usageLine(app) {
  const { usage: u, limits: l } = app;
  if (!u || !l) return '';
  const parts = [];
  if (app.kind === 'service' && app.status === 'running') parts.push(`${fmtBytes(u.memory_bytes)} of ${fmtBytes(l.memory_mb * 1048576)} memory`);
  parts.push(`${fmtBytes(u.disk_bytes)} of ${fmtBytes(l.disk_mb * 1048576)} disk`);
  if (app.kind === 'service' && l.idle_minutes) parts.push(`stops after ${l.idle_minutes >= 120 ? plural(Math.round(l.idle_minutes / 60), 'hour') : plural(l.idle_minutes, 'minute')} without a visitor`);
  return parts.join(' · ');
}

function AppRow({ app, threads, now, onChanged, onLogs, onRollback, onShare }) {
  const [busy, setBusy] = useState('');
  const ns = useSharedNamespace(app.namespace_id);
  const steward = !app.access || app.steward;          // on an install of one's own there is no question
  const manifest = app.manifest || {};
  const thread = manifest.thread_id ? threads[manifest.thread_id] : null;
  const running = ['running', 'starting', 'asleep'].includes(app.status);

  const act = async (action) => {
    setBusy(action);
    const res = await attempt(() => api.appAction(app.id, action), `${app.name}: ${action} requested`);
    setBusy('');
    if (res) onChanged();
  };
  const remove = async () => {
    const ok = await confirmDialog({
      title: `Delete app “${app.name}”?`, danger: true, confirmLabel: 'Delete app', requireText: app.name,
      body: html`<p>This removes the app's container, every release and its data volume. It cannot be undone.</p>`,
    });
    if (!ok) return;
    setBusy('delete');
    const res = await attempt(() => api.deleteApp(app.id), `${app.name} deleted`);
    setBusy('');
    if (res) onChanged();
  };
  // One obvious action per state on the row (open it, or start it); everything that changes the app lives in
  // the menu, where it cannot be hit by accident.
  const more = (e) => openMenu(e.currentTarget, [
    running ? { label: 'Restart', icon: 'restart', onSelect: () => act('restart') } : null,
    running ? { label: 'Stop', icon: 'stop', onSelect: () => act('stop') } : null,
    { label: 'Roll back…', icon: 'undo', disabled: (app.releases || []).length < 2, onSelect: onRollback },
    steward ? 'sep' : null,
    steward ? { label: 'Delete…', icon: 'trash', danger: true, onSelect: remove } : null,
  ].filter(Boolean));

  const releases = (app.releases || []).length;
  const bad = app.status === 'crashed' || app.status === 'failed';
  // What it is, in one line: the facts a reader would otherwise open something to learn.
  const facts = [app.kind === 'static' ? 'static site' : app.kind === 'service' ? 'service' : (app.kind || 'app'),
    app.release == null ? 'no release yet' : `release ${app.release}${releases > 1 ? ` (${releases} kept)` : ''}`,
    manifest.port ? `port ${manifest.port} inside its container` : ''].filter(Boolean).join(' · ');
  return html`<li class=${cx('app-row', `is-${app.status}`)}>
    <div class="app-main">
      <div class="app-top">
        <h2 class="app-name truncate">${app.name}</h2>
        ${app.status !== 'running' ? html`<${StatusPill} status=${app.status} />` : null}
        ${app.access ? null : html`<a class="app-url truncate" href=${safeHref(app.url)} target="_blank" rel="noopener noreferrer">${String(app.url || '').replace(/^https?:\/\//, '').replace(/\/$/, '')}</a>`}
      </div>
      ${app.status_detail ? html`<p class=${cx('app-detail', bad && 'is-err')}>${app.status_detail}</p>` : null}
      ${manifest.description ? html`<p class="app-desc">${manifest.description}</p>` : null}
      <p class="app-meta">${facts} · <span title=${fullTime(app.updated_at)}>updated ${ago(app.updated_at, now)}</span>${manifest.thread_id
        ? html` · built in <a href=${links.thread(manifest.thread_id)}>${thread ? (thread.title || 'a thread') : 'a thread'}</a>` : null}</p>
      ${app.access ? html`<p class="app-meta">${ns ? html`<strong>${ns.name}</strong> · by ${app.by.name} · ` : null}${whoCan(app, ns)} can open it${app.access.tell_visitor ? ' · it is told who visits' : ''}</p>` : null}
      ${usageLine(app) ? html`<p class="app-meta">${usageLine(app)}</p>` : null}
    </div>
    <div class="app-actions">
      ${running
        ? html`<a class="btn btn-sm btn-primary" href=${safeHref(app.url)} target="_blank" rel="noopener noreferrer"><${Icon} name="external" size=${13} /><span class="btn-label">Open</span></a>`
        : html`<${Button} size="sm" variant="primary" icon="play" busy=${busy === 'start'} disabled=${!!busy} onClick=${() => act('start')}>Start<//>`}
      ${app.access && steward ? html`<${Button} size="sm" icon="user" onClick=${onShare}>Share<//>` : null}
      <${Button} size="sm" icon="logs" onClick=${onLogs}>Logs<//>
      <${IconButton} icon="more" label=${`More actions for ${app.name}`} onClick=${more} />
    </div>
  </li>`;
}

/** Apps of other namespaces that you can open, and can do nothing else with. */
function OpenToYou({ apps }) {
  return html`<section class="apps-others" aria-labelledby="apps-others">
    <h2 class="net-title" id="apps-others">Shared with you</h2>
    <ul class="app-rows">
      ${apps.map((a) => html`<li key=${a.id} class="app-row">
        <div class="app-main">
          <div class="app-top"><h3 class="app-name truncate">${a.name}</h3></div>
          ${a.description ? html`<p class="app-desc">${a.description}</p>` : null}
          <p class="app-meta">by ${a.by}${a.tells_you ? ' · is told your name and email address when you open it' : ''}</p>
        </div>
        <div class="app-actions"><a class="btn btn-sm btn-primary" href=${safeHref(a.url)} target="_blank" rel="noopener noreferrer"><${Icon} name="external" size=${13} /><span class="btn-label">Open</span></a></div>
      </li>`)}
    </ul>
  </section>`;
}

export function AppsPage() {
  const version = useStore((s) => s.appsVersion);
  const epoch = useStore((s) => s.epoch);
  const threads = useStore((s) => s.threads);
  const now = useNow();
  const { data, error, loading, reload } = useAsync(() => api.apps(), [version, epoch]);
  const [logsFor, setLogsFor] = useState(null);
  const [rollbackFor, setRollbackFor] = useState(null);
  const [shareFor, setShareFor] = useState(null);
  const apps = ((data && data.apps) || []).slice().sort((a, b) => String(a.name).localeCompare(String(b.name)));
  const others = (data && data.open_to_you) || [];
  const byId = (id) => apps.find((a) => a.id === id);

  const up = apps.filter((a) => a.status === 'running').length;
  const broken = apps.filter((a) => a.status === 'crashed' || a.status === 'failed').length;
  const lead = !data ? 'Web apps your agents build and deploy'
    : data.available === false ? (data.reason ? 'Not available' : 'The app host (Stoa) is not running')
    : !apps.length ? (others.length ? `${plural(others.length, 'app')} shared with you` : 'Nothing deployed yet')
    : `${plural(apps.length, 'app')}, ${up === apps.length ? 'all running' : `${up} running`}${broken ? `, ${broken} stopped on an error` : ''}`;

  let body;
  if (loading && !data) body = html`<${Loading} label="Loading apps…" />`;
  else if (error && !data) body = html`<${ErrorBox} error=${error} onRetry=${reload} />`;
  else if (data && data.available === false && data.reason) {
    body = html`<${Empty} icon="apps" title="No hosted apps here"
      action=${html`<${Button} icon="refresh" busy=${loading} onClick=${reload}>Check again<//>`}>${data.reason}<//>`;
  } else if (data && data.available === false) {
    body = html`<${Empty} icon="apps" title="Stoa is not running"
      action=${html`<${Button} icon="refresh" busy=${loading} onClick=${reload}>Check again<//>`}>
      Stoa hosts the apps your agents build${data.base_url ? html` (expected at <span class="mono">${data.base_url}</span>)` : null}.
      Agents cannot deploy until it is running.<//>`;
  } else if (!apps.length && !others.length) {
    body = html`<${Empty} icon="apps" title="No apps deployed yet">Ask a lead to “build and deploy” something.<//>`;
  } else {
    body = html`${apps.length ? html`<ul class="app-rows">
      ${apps.map((a) => html`<${AppRow} key=${a.id} app=${a} threads=${threads} now=${now} onChanged=${reload}
        onLogs=${() => setLogsFor(a.id)} onRollback=${() => setRollbackFor(a.id)} onShare=${() => setShareFor(a.id)} />`)}
    </ul>` : null}
    ${others.length ? html`<${OpenToYou} apps=${others} />` : null}`;
  }

  return html`<div class="page">
    <header class="page-head">
      <h1 class="page-title">Apps</h1>
      <span class="page-sub" role="status">${lead}</span>
      <div class="page-actions"><${IconButton} icon="refresh" label="Refresh" onClick=${reload} /></div>
    </header>
    <div class="page-body">
      ${error && data ? html`<${ErrorBox} error=${error} onRetry=${reload} compact />` : null}
      ${data && data.services ? html`<p class="net-note apps-note">Only static apps can run here at the moment. ${data.services}</p>` : null}
      ${body}
    </div>
    ${shareFor && byId(shareFor) ? html`<${Sharing} app=${byId(shareFor)} onClose=${() => setShareFor(null)} onChanged=${reload} />` : null}
    ${logsFor && byId(logsFor) ? html`<${LogsModal} app=${byId(logsFor)} onClose=${() => setLogsFor(null)} />` : null}
    ${rollbackFor && byId(rollbackFor) ? html`<${RollbackModal} app=${byId(rollbackFor)} onClose=${() => setRollbackFor(null)} onDone=${reload} />` : null}
  </div>`;
}
