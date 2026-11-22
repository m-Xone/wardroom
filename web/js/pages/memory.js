// Memory page: CRUD over shared memory and notes (global and per-thread).
import { html, useEffect, useMemo, useState } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { useAsync, useMediaQuery, useNow } from '../lib/hooks.js';
import { plainSnippet } from '../lib/markdown.js';
import { api } from '../api.js';
import { useStore } from '../store.js';
import { Badge, Button, Empty, ErrorBox, IconButton, Loading, Markdown, Segmented, Select, Time, cx } from '../components/ui.js';
import { Modal, attempt } from '../components/overlays.js';
import { MemoryEditor } from '../components/memory-editor.js';

function scopeLabel(m, threads) {
  if (m.scope !== 'thread') return 'Global';
  const t = threads[m.thread_id];
  return t ? (t.title || 'Thread') : 'Thread';
}

function MemoryCard({ item: m, threads, selected, onOpen, onTogglePin, onTag, activeTag, now }) {
  return html`<li class=${cx('mem-card', selected && 'is-selected', m.pinned && 'is-pinned')}>
    <button type="button" class="mem-card-main" onClick=${() => onOpen(m)} aria-current=${selected ? 'true' : null}>
      <span class="row">
        <span class="mem-title truncate">${m.title || 'Untitled'}</span>
        <${Time} value=${m.updated_at} now=${now} />
      </span>
      <span class="mem-snippet">${plainSnippet(m.content, 220) || 'No content'}</span>
    </button>
    <div class="mem-card-foot">
      <${Badge} tone=${m.kind === 'note' ? 'info' : 'neutral'}>${m.kind}<//>
      <${Badge} tone=${m.scope === 'thread' ? 'warn' : 'neutral'} title=${m.scope === 'thread' ? 'Visible only inside this thread' : 'Visible to every thread'}>
        ${scopeLabel(m, threads)}<//>
      <${Badge} tone=${m.source === 'agent' ? 'review' : 'ok'} title="Who wrote it">${m.source === 'agent' ? 'agent' : 'you'}<//>
      ${(m.tags || []).map((t) => html`<button type="button" key=${t} class=${cx('tag', activeTag === t && 'is-active')}
        onClick=${() => onTag(activeTag === t ? '' : t)} title=${`Filter by ${t}`}>${t}</button>`)}
      <span class="grow"></span>
      <${IconButton} icon="pin" label=${m.pinned ? 'Unpin' : 'Pin'} active=${!!m.pinned} class="mem-pin" onClick=${() => onTogglePin(m)} />
    </div>
  </li>`;
}

export function MemoryPage() {
  const threads = useStore((s) => s.threads);
  const version = useStore((s) => s.memoryVersion);
  const epoch = useStore((s) => s.epoch);
  const wide = useMediaQuery('(min-width: 1080px)');
  const now = useNow();
  const [kind, setKind] = useState('');
  const [scope, setScope] = useState('all'); // all | global | <thread id>
  const [qInput, setQInput] = useState('');
  const [q, setQ] = useState('');
  const [tag, setTag] = useState('');
  const [openId, setOpenId] = useState(null); // memory id | 'new' | null
  const [newKind, setNewKind] = useState('memory');

  useEffect(() => {
    const t = setTimeout(() => setQ(qInput.trim()), 220);
    return () => clearTimeout(t);
  }, [qInput]);

  const params = useMemo(() => {
    const p = { kind: kind || undefined, q: q || undefined };
    if (scope === 'global') p.scope = 'global';
    else if (scope !== 'all') { p.scope = 'thread'; p.thread_id = scope; }
    return p;
  }, [kind, scope, q]);
  const { data, error, loading, reload, setData } = useAsync(() => api.memory(params), [params, version, epoch]);

  const items = data || [];
  const allTags = useMemo(() => {
    const counts = new Map();
    for (const m of items) for (const t of m.tags || []) counts.set(t, (counts.get(t) || 0) + 1);
    return Array.from(counts.entries()).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  }, [items]);
  const shown = tag ? items.filter((m) => (m.tags || []).includes(tag)) : items;
  const current = openId && openId !== 'new' ? items.find((m) => m.id === openId) || null : null;
  useEffect(() => { if (tag && !allTags.some(([t]) => t === tag)) setTag(''); }, [allTags, tag]);

  const togglePin = async (m) => {
    const saved = await attempt(() => api.patchMemory(m.id, { pinned: !m.pinned }));
    if (saved && saved.id) { setData((d) => (d || []).map((x) => (x.id === saved.id ? saved : x))); reload(); }
  };
  const startNew = (k) => { setNewKind(k); setOpenId('new'); };
  const close = () => setOpenId(null);
  const onSaved = (saved) => { reload(); setOpenId(saved && saved.id ? saved.id : null); };
  const onDeleted = () => { close(); reload(); };

  const scopeOptions = [{ value: 'all', label: 'All scopes' }, { value: 'global', label: 'Global only' }]
    .concat(Object.values(threads).sort((a, b) => String(a.title || '').localeCompare(String(b.title || '')))
      .map((t) => ({ value: t.id, label: `Thread: ${t.title || t.id}` })));
  const defaults = { kind: newKind, scope: scope !== 'all' && scope !== 'global' ? 'thread' : 'global', thread_id: scope !== 'all' && scope !== 'global' ? scope : null };

  const editor = openId === 'new'
    ? html`<${MemoryEditor} key=${'new-' + newKind} item=${null} defaults=${defaults} onSaved=${onSaved} onCancel=${close} />`
    : current ? html`<${MemoryEditor} key=${current.id} item=${current} onSaved=${onSaved} onDeleted=${onDeleted} onCancel=${close} />` : null;

  return html`<div class="page mem-page">
    <header class="page-head">
      <h1 class="page-title">Memory</h1>
      <span class="page-sub">What agents know about you, and longer notes</span>
      <div class="page-actions">
        <${Button} icon="plus" onClick=${() => startNew('note')}>New note<//>
        <${Button} variant="primary" icon="plus" onClick=${() => startNew('memory')}>New memory<//>
      </div>
    </header>
    <div class="mem-tools">
      <${Segmented} label="Kind" value=${kind} onChange=${setKind}
        options=${[{ value: '', label: 'All' }, { value: 'memory', label: 'Memory' }, { value: 'note', label: 'Notes' }]} />
      <${Select} value=${scope} onChange=${setScope} options=${scopeOptions} aria-label="Scope" style="width:auto;max-width:240px" />
      <div class="search mem-search">
        <${Icon} name="search" size=${14} />
        <input class="input" type="search" placeholder="Search title, content and tags" aria-label="Search memory" value=${qInput}
          onInput=${(e) => setQInput(e.target.value)} />
      </div>
      <span class="muted nowrap mem-count">${data ? `${shown.length} ${shown.length === 1 ? 'entry' : 'entries'}` : ''}</span>
    </div>
    ${allTags.length ? html`<div class="mem-tags" role="group" aria-label="Filter by tag">
      <span class="section-title">Tags</span>
      ${allTags.map(([t, n]) => html`<button type="button" key=${t} class=${cx('tag', tag === t && 'is-active')} aria-pressed=${String(tag === t)}
        onClick=${() => setTag(tag === t ? '' : t)}>${t} <span class="muted">${n}</span></button>`)}
      ${tag ? html`<button type="button" class="link-btn" onClick=${() => setTag('')}>Clear</button>` : null}
    </div>` : null}
    <div class=${cx('mem-body', wide && 'is-split')}>
      <div class="mem-list-col">
        ${error && !data ? html`<${ErrorBox} error=${error} onRetry=${reload} />` : null}
        ${loading && !data ? html`<${Loading} label="Loading memory…" />` : null}
        ${data && !shown.length ? html`<${Empty} icon="memory" title=${q || tag || kind || scope !== 'all' ? 'Nothing matches these filters' : 'Memory is empty'}
          action=${q || tag || kind || scope !== 'all' ? null : html`<${Button} variant="primary" icon="plus" onClick=${() => startNew('memory')}>Add the first memory<//>`}>
          ${q || tag || kind || scope !== 'all' ? 'Try clearing the search or switching scope.'
            : 'Memory holds facts and preferences agents should always know about you. Notes hold longer documents. Agents add to both as they work.'}<//>` : null}
        <ul class="mem-list">
          ${shown.map((m) => html`<${MemoryCard} key=${m.id} item=${m} threads=${threads} selected=${m.id === openId} now=${now}
            onOpen=${(x) => setOpenId(x.id)} onTogglePin=${togglePin} onTag=${setTag} activeTag=${tag} />`)}
        </ul>
      </div>
      ${wide ? html`<div class="mem-detail-col">
        ${editor ? html`<div class="mem-detail card">${editor}</div>`
          : html`<div class="mem-detail card is-empty"><${Empty} icon="edit" title="Select an entry">Pick something on the left to read or edit it, or create a new entry.<//></div>`}
      </div>` : null}
    </div>
    ${!wide && editor ? html`<${Modal} size="lg" title=${openId === 'new' ? `New ${newKind}` : 'Edit entry'} onClose=${close}>${editor}<//>` : null}
  </div>`;
}
