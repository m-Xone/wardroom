// Apps page: web apps that agents deployed to Stoa (reached only through core's /api/apps).
import { html, useEffect, useRef, useState } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { useAsync, useNow } from '../lib/hooks.js';
import { ago, fullTime } from '../lib/time.js';
import { plural, safeHref } from '../lib/format.js';
import { api } from '../api.js';
import { useStore } from '../store.js';
import { links } from '../router.js';
import { Button, Empty, ErrorBox, IconButton, Loading, Select, StatusPill, cx } from '../components/ui.js';
import { Modal, attempt, confirmDialog, openMenu } from '../components/overlays.js';

function LogsModal({ app, onClose }) {
  const [tail, setTail] = useState('200');
  const { data, error, loading, reload } = useAsync(() => api.appLogs(app.name, Number(tail)), [app.name, tail]);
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
    const res = await attempt(() => api.rollbackApp(app.name, pick), `Rolled back to release ${pick}`);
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

function AppRow({ app, threads, now, onChanged, onLogs, onRollback }) {
  const [busy, setBusy] = useState('');
  const manifest = app.manifest || {};
  const thread = manifest.thread_id ? threads[manifest.thread_id] : null;
  const running = app.status === 'running' || app.status === 'starting';

  const act = async (action) => {
    setBusy(action);
    const res = await attempt(() => api.appAction(app.name, action), `${app.name}: ${action} requested`);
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
    const res = await attempt(() => api.deleteApp(app.name), `${app.name} deleted`);
    setBusy('');
    if (res) onChanged();
  };
  // One obvious action per state on the row (open it, or start it); everything that changes the app lives in
  // the menu, where it cannot be hit by accident.
  const more = (e) => openMenu(e.currentTarget, [
    running ? { label: 'Restart', icon: 'restart', onSelect: () => act('restart') } : null,
    running ? { label: 'Stop', icon: 'stop', onSelect: () => act('stop') } : null,
    { label: 'Roll back…', icon: 'undo', disabled: (app.releases || []).length < 2, onSelect: onRollback },
    'sep',
    { label: 'Delete…', icon: 'trash', danger: true, onSelect: remove },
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
        <a class="app-url truncate" href=${safeHref(app.url)} target="_blank" rel="noopener noreferrer">${String(app.url || '').replace(/^https?:\/\//, '').replace(/\/$/, '')}</a>
      </div>
      ${app.status_detail ? html`<p class=${cx('app-detail', bad && 'is-err')}>${app.status_detail}</p>` : null}
      ${manifest.description ? html`<p class="app-desc">${manifest.description}</p>` : null}
      <p class="app-meta">${facts} · <span title=${fullTime(app.updated_at)}>updated ${ago(app.updated_at, now)}</span>${manifest.thread_id
        ? html` · built in <a href=${links.thread(manifest.thread_id)}>${thread ? (thread.title || 'a thread') : 'a thread'}</a>` : null}</p>
    </div>
    <div class="app-actions">
      ${running
        ? html`<a class="btn btn-sm btn-primary" href=${safeHref(app.url)} target="_blank" rel="noopener noreferrer"><${Icon} name="external" size=${13} /><span class="btn-label">Open</span></a>`
        : html`<${Button} size="sm" variant="primary" icon="play" busy=${busy === 'start'} disabled=${!!busy} onClick=${() => act('start')}>Start<//>`}
      <${Button} size="sm" icon="logs" onClick=${onLogs}>Logs<//>
      <${IconButton} icon="more" label=${`More actions for ${app.name}`} onClick=${more} />
    </div>
  </li>`;
}

export function AppsPage() {
  const version = useStore((s) => s.appsVersion);
  const epoch = useStore((s) => s.epoch);
  const threads = useStore((s) => s.threads);
  const now = useNow();
  const { data, error, loading, reload } = useAsync(() => api.apps(), [version, epoch]);
  const [logsFor, setLogsFor] = useState(null);
  const [rollbackFor, setRollbackFor] = useState(null);
  const apps = ((data && data.apps) || []).slice().sort((a, b) => String(a.name).localeCompare(String(b.name)));
  const byName = (n) => apps.find((a) => a.name === n);

  const up = apps.filter((a) => a.status === 'running').length;
  const broken = apps.filter((a) => a.status === 'crashed' || a.status === 'failed').length;
  const lead = !data ? 'Web apps your agents build and deploy'
    : data.available === false ? 'The app host (Stoa) is not running'
    : !apps.length ? 'Nothing deployed yet'
    : `${plural(apps.length, 'app')}, ${up === apps.length ? 'all running' : `${up} running`}${broken ? `, ${broken} stopped on an error` : ''}`;

  let body;
  if (loading && !data) body = html`<${Loading} label="Loading apps…" />`;
  else if (error && !data) body = html`<${ErrorBox} error=${error} onRetry=${reload} />`;
  else if (data && data.available === false) {
    body = html`<${Empty} icon="apps" title="Stoa is not running"
      action=${html`<${Button} icon="refresh" busy=${loading} onClick=${reload}>Check again<//>`}>
      Stoa is the local service that hosts apps built by your agents${data.base_url ? html` (expected at <span class="mono">${data.base_url}</span>)` : null}.
      Start it and this page will list every deployed app. Agents cannot deploy while it is down.<//>`;
  } else if (!apps.length) {
    body = html`<${Empty} icon="apps" title="No apps deployed yet">When an agent ships a web app it is hosted on this machine and listed here, with
      its address, its releases and its logs. Ask a lead to “build and deploy” something to see one.<//>`;
  } else {
    body = html`<ul class="app-rows">
      ${apps.map((a) => html`<${AppRow} key=${a.name} app=${a} threads=${threads} now=${now} onChanged=${reload}
        onLogs=${() => setLogsFor(a.name)} onRollback=${() => setRollbackFor(a.name)} />`)}
    </ul>`;
  }

  return html`<div class="page">
    <header class="page-head">
      <h1 class="page-title">Apps</h1>
      <span class="page-sub" role="status">${lead}</span>
      <div class="page-actions"><${IconButton} icon="refresh" label="Refresh" onClick=${reload} /></div>
    </header>
    <div class="page-body">
      ${error && data ? html`<${ErrorBox} error=${error} onRetry=${reload} compact />` : null}
      ${body}
    </div>
    ${logsFor && byName(logsFor) ? html`<${LogsModal} app=${byName(logsFor)} onClose=${() => setLogsFor(null)} />` : null}
    ${rollbackFor && byName(rollbackFor) ? html`<${RollbackModal} app=${byName(rollbackFor)} onClose=${() => setRollbackFor(null)} onDone=${reload} />` : null}
  </div>`;
}
