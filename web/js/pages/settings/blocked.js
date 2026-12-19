// Requests the egress proxy refused, and the one thing to do about each: allow the host (for every thread, or for
// the thread that asked), or open the port. Used in Settings, in a thread's sandboxes view, and behind both a
// drawer with the full decision log.
import { html, useMemo, useState } from '../../lib/preact.js';
import { useAsync, useNow } from '../../lib/hooks.js';
import { plural } from '../../lib/format.js';
import { ago, clockSec, fullTime } from '../../lib/time.js';
import { api } from '../../api.js';
import { useStore } from '../../store.js';
import { links } from '../../router.js';
import { Button, ErrorBox, IconButton, Loading, Segmented, cx } from '../../components/ui.js';
import { Drawer, openMenu, toast } from '../../components/overlays.js';
import { useThrottled } from '../memory/live.js';
import { Section } from './common.js';
import { allowHostEverywhere, allowHostForThread, allowPort, checkHost, effectiveAllow, explainRefusal, hostListed } from './egress-lib.js';

const times = (n) => (n === 1 ? 'once' : n === 2 ? 'twice' : `${n} times`);
const NO_PORTS = [];

/**
 * Would this request go through now? `allowed` from the API says the HOST is on the allowlist; that settles a
 * refusal made because the host was not listed, and nothing else. A refusal for a closed port is settled when
 * the port is open; one for a private address, or any other reason, never is.
 */
function isSettled(row, ports) {
  const fix = explainRefusal(row.reason, row.port).fix;
  if (fix === 'port') return ports.includes(row.port);
  return fix === 'host' && !!row.allowed;
}

/** Changes whenever the policy that decides `allowed` changes: the global lists, or any thread's own list. */
function usePolicySignature() {
  const egress = useStore((s) => {
    const e = s.settings && s.settings.egress;
    return e ? JSON.stringify([e.mode, e.allow, e.ports, e.use_defaults]) : '';
  });
  const threads = useStore((s) => Object.values(s.threads).map((t) => `${t.id}:${((t.settings || {}).egress_allow || []).join(',')}`).join('|'));
  return `${egress}#${threads}`;
}

/**
 * rows: [{host, count, last_ts, port, reason, thread_id, allowed}]. One action per row; "for this thread only"
 * sits in the row's menu. onChanged() is called after a change so the caller can refetch.
 */
export function BlockedRows({ rows, now, showThread = true, onChanged }) {
  const threads = useStore((s) => s.threads);
  const ports = useStore((s) => (s.settings && s.settings.egress && s.settings.egress.ports) || []);
  const admin = useStore((s) => !s.settings || !s.settings.user || s.settings.user.role === 'admin');
  const [busy, setBusy] = useState('');
  const run = async (key, fn, ok) => {
    if (busy) return;
    setBusy(key);
    try {
      const res = await fn();
      toast(ok(res), 'ok');
      if (onChanged) onChanged();
    } catch (err) {
      toast(err && err.message ? err.message : 'That could not be allowed', 'error');
    } finally {
      setBusy('');
    }
  };
  return html`<ul class="blk-rows">
    ${rows.map((r) => {
      const key = `${r.host}|${r.port}|${r.thread_id || ''}`;
      const x = explainRefusal(r.reason, r.port);
      const thread = r.thread_id ? threads[r.thread_id] : null;
      const threadName = thread ? thread.title || 'Untitled thread' : null;
      const usable = x.fix === 'host' && !checkHost(r.host).error;
      const done = isSettled(r, ports);
      const everywhere = () => run(key, () => allowHostEverywhere(r.host),
        (res) => (res.added ? `${r.host} added to your allowed sites, for every thread` : `${r.host} was already on your list`));
      const forThread = () => run(key, () => allowHostForThread(r.thread_id, r.host),
        (res) => (res.added ? `${r.host} allowed for “${threadName}” only` : `${r.host} was already allowed for “${threadName}”`));
      const openPort = () => run(key, () => allowPort(r.port), (res) => (res.added ? `Port ${r.port} opened for every listed site` : `Port ${r.port} was already open`));
      return html`<li key=${key} class=${cx('blk-row', busy === key && 'is-busy')}>
        <div class="blk-main">
          <span class="blk-host"><span class="net-host">${r.host}</span>${r.port && r.port !== 443 && r.port !== 80 ? html`<span class="blk-port">:${r.port}</span>` : null}</span>
          <span class="blk-line">Refused ${times(r.count || 1)}, last <time datetime=${r.last_ts} title=${fullTime(r.last_ts)}>${ago(r.last_ts, now)}</time>${showThread
            ? (threadName ? html` in <a class="mm-quiet-link" href=${links.threadActivity(r.thread_id, { view: 'sandboxes' })}>${threadName}</a>` : ' from a sandbox the proxy did not recognise')
            : ''}${done ? '.' : `: ${x.why}.`}</span>
        </div>
        ${done ? html`<span class="blk-done">${x.fix === 'port' ? 'Port open now' : 'Allowed now'}</span>`
          : !admin && x.fix ? html`<span class="blk-done">An administrator can allow it</span>`
          : usable ? html`<${Button} size="sm" busy=${busy === key} disabled=${!!busy && busy !== key} onClick=${everywhere}
              aria-label=${`Allow ${r.host} for every thread`}>Allow<//>
            <${IconButton} icon="more" label=${`More ways to allow ${r.host}`} disabled=${!!busy}
              onClick=${(e) => openMenu(e.currentTarget, [
                { label: 'Allow for every thread', icon: 'globe', onSelect: everywhere },
                { label: threadName ? 'Allow for this thread only' : 'Allow for this thread only (thread unknown)', icon: 'threads', disabled: !threadName, onSelect: forThread },
              ])} />`
          : x.fix === 'port' ? html`<${Button} size="sm" busy=${busy === key} disabled=${!!busy && busy !== key} onClick=${openPort}>Open port ${r.port}<//>`
          : html`<span class="blk-done">Cannot be allowed</span>`}
      </li>`;
    })}
  </ul>`;
}

/** The full decision log in a drawer (GET /egress/log), newest first. */
export function EgressLog({ threadId, onClose }) {
  const threads = useStore((s) => s.threads);
  const live = useThrottled(useStore((s) => s.egressVersion), 600);
  const epoch = useStore((s) => s.epoch);
  const tick = useNow(6000);        // allowed requests are not announced on the live stream, so look again now and then
  const [action, setAction] = useState('');
  const { data, error, loading, reload } = useAsync(() => api.egressLog({ thread_id: threadId, action, limit: 300 }), [threadId, action, live, epoch, tick]);
  const rows = data || [];
  const threadName = threadId && threads[threadId] ? threads[threadId].title : null;
  return html`<${Drawer} size="lg" title=${threadName ? `Network log: ${threadName}` : 'Network log'} onClose=${onClose}>
    <div class="log-bar">
      <${Segmented} label="Show" value=${action} onChange=${setAction}
        options=${[{ value: '', label: 'Everything' }, { value: 'deny', label: 'Refused' }, { value: 'allow', label: 'Allowed' }]} />
      <span class="muted">${data ? `${plural(rows.length, 'decision')}, newest first${rows.length >= 300 ? ' (the latest 300)' : ''}` : ''}</span>
    </div>
    ${error && !data ? html`<${ErrorBox} error=${error} onRetry=${reload} />` : null}
    ${loading && !data ? html`<${Loading} label="Loading the log…" />` : null}
    ${data && !rows.length ? html`<p class="log-empty">Nothing yet. Requests through the egress proxy are recorded here, whether allowed or refused. Sandboxes on a direct, firewalled route bypass the proxy and are not listed.</p>` : null}
    ${rows.length ? html`<div class="log-wrap"><table class="lin-table log-table">
      <thead><tr><th scope="col">When</th><th scope="col">Decision</th><th scope="col">Host</th><th scope="col">Why</th>${threadId ? null : html`<th scope="col">Thread</th>`}</tr></thead>
      <tbody>${rows.map((r) => html`<tr key=${r.id} class=${r.action === 'deny' ? 'is-deny' : null}>
        <td title=${fullTime(r.ts)}>${clockSec(r.ts)}</td>
        <td>${r.action === 'deny' ? html`<span class="log-deny">Refused</span>` : 'Allowed'}</td>
        <td><span class="net-host">${r.host || '(no host)'}</span><span class="blk-port">:${r.port}</span></td>
        <td class="log-why">${r.reason}</td>
        ${threadId ? null : html`<td>${r.thread_id && threads[r.thread_id] ? html`<a class="mm-quiet-link" href=${links.thread(r.thread_id)}>${threads[r.thread_id].title}</a>`
          : html`<span class="muted">${r.thread_id ? 'a deleted thread' : 'unknown'}</span>`}</td>`}
      </tr>`)}</tbody>
    </table></div>` : null}
  <//>`;
}

/** Fetch the refused hosts (GET /egress/blocked), live on egress.event and on any change of policy. */
export function useBlocked(threadId) {
  const live = useThrottled(useStore((s) => s.egressVersion), 500);
  const epoch = useStore((s) => s.epoch);
  const policy = usePolicySignature();
  return useAsync(() => api.egressBlocked(threadId), [threadId || '', live, epoch, policy]);
}

export function BlockedSection() {
  const now = useNow(20000);
  const { data, error, loading, reload } = useBlocked(null);
  const mode = useStore((s) => (s.settings && s.settings.egress ? s.settings.egress.mode : 'allowlist'));
  const [all, setAll] = useState(false);
  const [log, setLog] = useState(false);
  const rows = data || [];
  const ports = useStore((s) => (s.settings && s.settings.egress && s.settings.egress.ports) || NO_PORTS);
  const settled = rows.filter((r) => isSettled(r, ports)).length;
  const shown = all ? rows : rows.slice(0, 8);
  const lead = !data ? '' : !rows.length ? 'No request has been refused.'
    : `${plural(rows.length, 'site')} refused${settled ? `, ${settled} of them allowed since` : ''}.`;
  return html`<${Section} id="set-blocked" title="Blocked requests"
    desc="Sites that sandboxes were not allowed to reach. Allow adds a site to your list for every thread; use the menu beside it to allow it for one thread.">
    ${error && !data ? html`<${ErrorBox} error=${error} onRetry=${reload} compact />` : null}
    ${loading && !data ? html`<${Loading} />` : null}
    ${data ? html`<p class="blk-lead"><span>${lead}</span>
      <button type="button" class="link-btn" onClick=${() => setLog(true)}>Open the full log</button></p>` : null}
    ${data && !rows.length ? html`<p class="net-empty">Nothing blocked yet.</p>` : null}
    ${rows.length && mode === 'public' ? html`<p class="net-note">Sandboxes can reach the public internet now, so these were refused earlier or for a reason the allowlist cannot change.</p>` : null}
    ${rows.length ? html`<${BlockedRows} rows=${shown} now=${now} onChanged=${reload} />` : null}
    ${rows.length > 8 ? html`<button type="button" class="link-btn blk-more" onClick=${() => setAll(!all)}>${all ? 'Show fewer' : `Show all ${rows.length}`}</button>` : null}
    ${log ? html`<${EgressLog} onClose=${() => setLog(false)} />` : null}
  <//>`;
}

/**
 * What one thread's sandboxes were refused, grouped by sandbox. From the thread's log of refusals, so each row
 * belongs to the sandbox that made the request. Returns {bySandbox: {sandboxId: rows[]}, reload}.
 */
export function useThreadRefusals(threadId) {
  const live = useThrottled(useStore((s) => s.egressVersion), 500);
  const epoch = useStore((s) => s.epoch);
  const policy = usePolicySignature();
  const egress = useStore((s) => (s.settings ? s.settings.egress : null));
  const thread = useStore((s) => s.threads[threadId]);
  const { data, reload } = useAsync(() => (threadId ? api.egressLog({ thread_id: threadId, action: 'deny', limit: 500 }) : Promise.resolve([])),
    [threadId || '', live, epoch, policy]);
  const bySandbox = useMemo(() => {
    const out = {};
    const allow = effectiveAllow(egress, thread);
    for (const r of data || []) {              // newest first
      const sid = r.sandbox_id || '';
      const group = out[sid] || (out[sid] = new Map());
      const k = `${r.host}|${r.port}`;
      const cur = group.get(k);
      if (cur) cur.count++;
      else group.set(k, { host: r.host, port: r.port, reason: r.reason, last_ts: r.ts, thread_id: r.thread_id, count: 1, allowed: hostListed(r.host, allow) });
    }
    // What still needs a decision comes first; within that, the most recent.
    const ports = (egress && egress.ports) || NO_PORTS;
    for (const sid of Object.keys(out)) {
      const rows = Array.from(out[sid].values());
      out[sid] = rows.filter((r) => !isSettled(r, ports)).concat(rows.filter((r) => isSettled(r, ports)));
    }
    return out;
  }, [data, egress, thread]);
  return { bySandbox, reload };
}
