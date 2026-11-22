// Apps page: web apps that agents deployed to Stoa (reached only through core's /api/apps).
import { html, useEffect, useRef, useState } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { useAsync, useNow } from '../lib/hooks.js';
import { ago, fullTime } from '../lib/time.js';
import { safeHref } from '../lib/format.js';
import { api } from '../api.js';
import { useStore } from '../store.js';
import { links } from '../router.js';
import { Badge, Button, Empty, ErrorBox, IconButton, Loading, Select, StatusPill, cx } from '../components/ui.js';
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

function AppCard({ app, threads, now, onChanged, onLogs, onRollback }) {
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
  // One obvious action per state on the card (open it, or start it); everything that changes the app lives in
  // the menu, where it cannot be hit by accident.
  const more = (e) => openMenu(e.currentTarget, [
    running ? { label: 'Restart', icon: 'restart', onSelect: () => act('restart') } : null,
    running ? { label: 'Stop', icon: 'stop', onSelect: () => act('stop') } : null,
    { label: 'Roll back…', icon: 'undo', disabled: (app.releases || []).length < 2, onSelect: onRollback },
    'sep',
    { label: 'Delete…', icon: 'trash', danger: true, onSelect: remove },
  ].filter(Boolean));

  return html`<article class=${cx('app-card card', `is-${app.status}`)}>
    <header class="app-head">
      <div class="app-icon"><${Icon} name=${app.kind === 'static' ? 'file' : 'apps'} size=${18} /></div>
      <div class="grow">
        <h2 class="app-name truncate">${app.name}</h2>
        <a class="app-url truncate" href=${safeHref(app.url)} target="_blank" rel="noopener noreferrer">${app.url} <${Icon} name="external" size=${12} class="inline-icon" /></a>
      </div>
      <${StatusPill} status=${app.status} />
    </header>
    ${app.status_detail ? html`<div class=${cx('app-detail', (app.status === 'crashed' || app.status === 'failed') && 'is-err')}>${app.status_detail}</div>` : null}
    <p class="app-desc">${manifest.description || html`<span class="muted">No description.</span>`}</p>
    <div class="row-wrap app-meta">
      <${Badge} tone="info">${app.kind || 'app'}<//>
      <${Badge} title=${`${(app.releases || []).length} releases stored`}>release ${app.release == null ? '—' : app.release}<//>
      ${manifest.port ? html`<${Badge} title="Port inside the container">port ${manifest.port}<//>` : null}
      <span class="muted" title=${fullTime(app.updated_at)}>updated ${ago(app.updated_at, now)}</span>
    </div>
    <div class="app-thread truncate">
      ${manifest.thread_id ? html`<${Icon} name="threads" size=${13} class="inline-icon" /> Built in
        <a href=${links.thread(manifest.thread_id)}> ${thread ? (thread.title || 'thread') : 'a thread'}</a>` : html`<span class="muted">No originating thread recorded</span>`}
    </div>
    <footer class="app-actions">
      ${running
        ? html`<a class="btn btn-sm btn-primary" href=${safeHref(app.url)} target="_blank" rel="noopener noreferrer"><${Icon} name="external" size=${13} /><span class="btn-label">Open</span></a>`
        : html`<${Button} size="sm" variant="primary" icon="play" busy=${busy === 'start'} disabled=${!!busy} onClick=${() => act('start')}>Start<//>`}
      <${Button} size="sm" icon="logs" onClick=${onLogs}>Logs<//>
      <span class="grow"></span>
      <${IconButton} icon="more" label=${`More actions for ${app.name}`} onClick=${more} />
    </footer>
  </article>`;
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

  let body;
  if (loading && !data) body = html`<${Loading} label="Loading apps…" />`;
  else if (error && !data) body = html`<${ErrorBox} error=${error} onRetry=${reload} />`;
  else if (data && data.available === false) {
    body = html`<${Empty} icon="apps" title="Stoa is not running"
      action=${html`<${Button} icon="refresh" busy=${loading} onClick=${reload}>Check again<//>`}>
      Stoa is the local service that hosts apps built by your agents${data.base_url ? html` (expected at <span class="mono">${data.base_url}</span>)` : null}.
      Start it and this page will list every deployed app. Agents cannot deploy while it is down.<//>`;
  } else if (!apps.length) {
    body = html`<${Empty} icon="apps" title="No apps deployed yet">When an agent ships a web app it is hosted by Stoa and appears here with its URL, releases and logs.<//>`;
  } else {
    body = html`<div class="app-grid">
      ${apps.map((a) => html`<${AppCard} key=${a.name} app=${a} threads=${threads} now=${now} onChanged=${reload}
        onLogs=${() => setLogsFor(a.name)} onRollback=${() => setRollbackFor(a.name)} />`)}
    </div>`;
  }

  return html`<div class="page">
    <header class="page-head">
      <h1 class="page-title">Apps</h1>
      <span class="page-sub">${data && data.available !== false ? `${apps.length} hosted by Stoa${data.base_url ? ' · ' + data.base_url : ''}` : 'Web apps built and deployed by your agents'}</span>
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
