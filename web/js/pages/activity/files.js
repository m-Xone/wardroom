// Files: browser for the thread workspace with a text / markdown / image viewer.
import { html, useEffect, useMemo, useState } from '../../lib/preact.js';
import { Icon } from '../../lib/icons.js';
import { useAsync, useNow } from '../../lib/hooks.js';
import { fmtBytes } from '../../lib/format.js';
import { ago, fullTime } from '../../lib/time.js';
import { api } from '../../api.js';
import { useStore } from '../../store.js';
import { Empty, ErrorBox, IconButton, Loading, Markdown, Segmented, cx } from '../../components/ui.js';

const IMAGE_RE = /\.(png|jpe?g|gif|webp|svg|avif|bmp|ico)$/i;
const MD_RE = /\.(md|markdown)$/i;
const MAX_LINES = 5000;

function Breadcrumb({ path, onGo }) {
  const parts = path ? path.split('/').filter(Boolean) : [];
  return html`<nav class="crumbs" aria-label="Path">
    <button type="button" class="crumb" onClick=${() => onGo('')}><${Icon} name="folder" size=${13} /> workspace</button>
    ${parts.map((p, i) => html`<span class="crumb-sep" key=${'s' + i}>/</span>
      <button type="button" class="crumb" key=${i} onClick=${() => onGo(parts.slice(0, i + 1).join('/'))}>${p}</button>`)}
  </nav>`;
}

function TextView({ text }) {
  const { lines, clipped } = useMemo(() => {
    const all = String(text || '').split('\n');
    if (all.length && all[all.length - 1] === '') all.pop();
    return { lines: all.slice(0, MAX_LINES), clipped: all.length > MAX_LINES ? all.length - MAX_LINES : 0 };
  }, [text]);
  const gutter = useMemo(() => lines.map((_, i) => i + 1).join('\n'), [lines.length]);
  return html`<div class="code-view">
    <pre class="code-gutter" aria-hidden="true">${gutter}</pre>
    <pre class="code-text">${lines.join('\n')}${clipped ? `\n… ${clipped.toLocaleString()} more lines not shown` : ''}</pre>
  </div>`;
}

function FileViewer({ threadId, file, onClose }) {
  const isImage = IMAGE_RE.test(file.name);
  const isMd = MD_RE.test(file.name);
  const [mode, setMode] = useState('preview');
  const raw = api.fileRawUrl(threadId, file.path);
  const { data, error, loading, reload } = useAsync(
    () => (isImage ? Promise.resolve(null) : api.fileContent(threadId, file.path)), [threadId, file.path, file.modified_at], { keepData: false });

  let body;
  if (isImage) body = html`<div class="file-image"><img src=${raw} alt=${file.name} /></div>`;
  else if (loading) body = html`<${Loading} label="Loading file…" />`;
  else if (error) body = html`<${ErrorBox} error=${error} onRetry=${reload} />`;
  else if (!data) body = null;
  else if (data.binary) {
    body = html`<${Empty} icon="file" title="Binary file">This file cannot be shown as text.
      <a href=${raw} download=${file.name}>Download it</a> instead.<//>`;
  } else if (isMd && mode === 'preview') body = html`<div class="file-md"><${Markdown} text=${data.text} /></div>`;
  else body = html`<${TextView} text=${data.text} />`;

  return html`<div class="file-viewer">
    <div class="file-viewer-head">
      <${Icon} name="file" size=${15} />
      <span class="file-viewer-name truncate" title=${file.path}>${file.path}</span>
      <span class="muted nowrap">${fmtBytes(data && data.size != null ? data.size : file.size)}</span>
      ${isMd && data && !data.binary ? html`<${Segmented} size="sm" label="View mode" value=${mode} onChange=${setMode}
        options=${[{ value: 'preview', label: 'Preview' }, { value: 'source', label: 'Source' }]} />` : null}
      <a class="icon-btn" href=${raw} download=${file.name} title="Download" aria-label=${`Download ${file.name}`}><${Icon} name="download" size=${16} /></a>
      <${IconButton} icon="x" label="Close file" onClick=${onClose} />
    </div>
    ${data && data.truncated ? html`<div class="file-note">Showing the first part of this file only. Download it to see everything.</div>` : null}
    <div class="file-viewer-body">${body}</div>
  </div>`;
}

export function FilesView({ threadId }) {
  const [path, setPath] = useState('');
  const [file, setFile] = useState(null);
  const epoch = useStore((s) => s.epoch);
  const now = useNow();
  const { data, error, loading, reload } = useAsync(() => api.files(threadId, path), [threadId, path, epoch]);
  useEffect(() => { setPath(''); setFile(null); }, [threadId]);

  const entries = useMemo(() => ((data && data.entries) || []).slice().sort((a, b) =>
    (a.type === 'dir' ? 0 : 1) - (b.type === 'dir' ? 0 : 1) || String(a.name).localeCompare(String(b.name))), [data]);
  const parent = path.includes('/') ? path.slice(0, path.lastIndexOf('/')) : '';

  return html`<section class=${cx('files', file && 'has-file')} aria-label="Workspace files">
    <div class="files-list">
      <div class="files-bar">
        <${Breadcrumb} path=${path} onGo=${(p) => setPath(p)} />
        <${IconButton} icon="refresh" label="Refresh" onClick=${reload} />
      </div>
      <div class="files-body">
        ${error ? html`<${ErrorBox} error=${error} onRetry=${reload} />` : null}
        ${loading && !data ? html`<${Loading} />` : null}
        ${data && !entries.length && !error ? html`<${Empty} icon="folder" title=${path ? 'Empty folder' : 'Workspace is empty'}>
          ${path ? 'Nothing in here yet.' : 'Files that agents write for this thread will appear here.'}<//>` : null}
        ${entries.length || path ? html`<table class="files-table">
          <thead><tr><th>Name</th><th class="num">Size</th><th class="num">Modified</th></tr></thead>
          <tbody>
            ${path ? html`<tr><td colspan="3"><button type="button" class="file-row" onClick=${() => setPath(parent)}>
              <${Icon} name="arrow-left" size=${14} /> <span>Up one level</span></button></td></tr>` : null}
            ${entries.map((e) => html`<tr key=${e.path} class=${file && file.path === e.path ? 'is-selected' : ''}>
              <td><button type="button" class="file-row" onClick=${() => (e.type === 'dir' ? setPath(e.path) : setFile(e))}>
                <${Icon} name=${e.type === 'dir' ? 'folder' : 'file'} size=${15} class=${e.type === 'dir' ? 'file-dir' : 'file-file'} />
                <span class="truncate">${e.name}</span></button></td>
              <td class="num muted">${e.type === 'dir' ? '—' : fmtBytes(e.size)}</td>
              <td class="num muted" title=${fullTime(e.modified_at)}>${ago(e.modified_at, now)}</td>
            </tr>`)}
          </tbody>
        </table>` : null}
      </div>
    </div>
    ${file ? html`<${FileViewer} key=${file.path} threadId=${threadId} file=${file} onClose=${() => setFile(null)} />`
      : html`<div class="file-viewer file-viewer-empty"><${Empty} icon="file" title="Select a file">Text, markdown and images open here.<//></div>`}
  </section>`;
}
