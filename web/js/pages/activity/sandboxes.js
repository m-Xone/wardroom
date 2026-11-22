// Sandboxes: list with controls + a live terminal-style output pane.
import { html, useEffect, useMemo, useState } from '../../lib/preact.js';
import { Icon } from '../../lib/icons.js';
import { useNow, useStickyScroll } from '../../lib/hooks.js';
import { ago } from '../../lib/time.js';
import { safeHref } from '../../lib/format.js';
import { api } from '../../api.js';
import { actions, useStore } from '../../store.js';
import { Badge, Button, Empty, StatusPill, cx } from '../../components/ui.js';
import { attempt, confirmDialog } from '../../components/overlays.js';

const NONE = [];

function Terminal({ sandbox }) {
  const runs = useStore((s) => s.sbOutput[sandbox.id]) || NONE;
  const agents = useStore((s) => s.agents);
  const size = runs.reduce((n, r) => n + r.text.length, 0);
  const lastDone = runs.length ? runs[runs.length - 1].done : false;
  const { ref, onScroll, atBottom, toBottom } = useStickyScroll(`${runs.length}:${size}:${lastDone}`, sandbox.id);
  return html`<div class="term-wrap">
    <div class="term-bar">
      <${Icon} name="terminal" size=${14} />
      <span class="term-title truncate">${sandbox.name} <span class="term-dim">· ${sandbox.image || 'sandbox'}</span></span>
      <span class="term-dim">live output</span>
    </div>
    <div class="term" ref=${ref} onScroll=${onScroll} role="log" aria-label=${`Output of sandbox ${sandbox.name}`} tabindex="0">
      ${!runs.length ? html`<div class="term-empty">Output appears here while agents run commands in this sandbox.
        Earlier runs are not replayed; only what happens while this page is open.</div>` : null}
      ${runs.map((r) => {
        const who = r.agent_id && agents[r.agent_id] ? agents[r.agent_id].name : null;
        return html`<div class="term-run" key=${r.exec_id}>
          <div class="term-cmd"><span class="term-prompt">$</span> <span class="term-cmd-text">${r.command || '(command not captured)'}</span>
            ${who ? html`<span class="term-who">${who}</span>` : null}</div>
          ${r.text ? html`<pre class="term-out">${r.text}</pre>` : null}
          ${r.done ? html`<div class=${cx('term-exit', r.exit_code ? 'is-fail' : 'is-ok')}>
              ${r.exit_code == null ? 'finished' : `exit ${r.exit_code}`}</div>`
            : html`<div class="term-running"><span class="term-cursor"></span></div>`}
        </div>`;
      })}
    </div>
    ${!atBottom ? html`<button type="button" class="jump-pill term-jump" onClick=${() => toBottom(true)}>
      <${Icon} name="arrow-down" size=${13} /> Follow output</button>` : null}
  </div>`;
}

function SandboxRow({ sandbox: sb, selected, onSelect, now }) {
  const creator = useStore((s) => (sb.created_by ? s.agents[sb.created_by] : null));
  const hasOutput = useStore((s) => {
    const runs = s.sbOutput[sb.id];
    return !!(runs && runs.length && !runs[runs.length - 1].done);
  });
  const [busy, setBusy] = useState('');
  const gone = sb.status === 'destroyed';
  const act = async (kind) => {
    if (kind === 'destroy') {
      const ok = await confirmDialog({
        title: `Destroy sandbox “${sb.name}”?`, danger: true, confirmLabel: 'Destroy sandbox',
        body: html`<p>The container and everything inside it that is not in the thread workspace will be removed.
          Any agent using it will have its commands fail. This cannot be undone.</p>`,
      });
      if (!ok) return;
    }
    setBusy(kind);
    const res = await attempt(() => (kind === 'stop' ? api.stopSandbox(sb.id) : api.destroySandbox(sb.id)),
      kind === 'stop' ? 'Sandbox stopped' : 'Sandbox destroyed');
    setBusy('');
    if (res && res.id) actions.upsertSandbox(res);
  };
  return html`<li class=${cx('sb', selected && 'is-selected', gone && 'is-gone')}>
    <button type="button" class="sb-main" onClick=${() => onSelect(sb.id)} aria-pressed=${String(selected)}>
      <span class="row">
        <${Icon} name="box" size=${15} />
        <span class="sb-name truncate">${sb.name || sb.id}</span>
        ${hasOutput ? html`<span class="status-dot tone-live is-pulsing" title="Command running"></span>` : null}
        <span class="grow"></span>
        <${StatusPill} status=${sb.status} />
      </span>
      <span class="row-wrap sb-meta">
        <${Badge} tone=${sb.network === 'egress' ? 'info' : 'neutral'} title="Network policy">
          <${Icon} name=${sb.network === 'egress' ? 'globe' : 'shield'} size=${11} /> ${sb.network === 'egress' ? 'egress' : sb.network === 'none' ? 'no network' : sb.network}<//>
        <${Badge} title="Container runtime">${sb.runtime || 'runtime?'}<//>
        <span class="muted truncate">${sb.image}</span>
      </span>
      <span class="sb-foot muted truncate">
        ${creator ? `by ${creator.name} · ` : ''}${sb.last_used_at ? `used ${ago(sb.last_used_at, now)}` : `created ${ago(sb.created_at, now)}`}
      </span>
    </button>
    ${(sb.previews || []).length ? html`<div class="sb-previews">
      ${sb.previews.map((p) => html`<a key=${p.port} class="sb-preview" href=${safeHref(p.url)} target="_blank" rel="noopener noreferrer">
        <${Icon} name="external" size=${12} /> Preview :${p.port}</a>`)}
    </div>` : null}
    <div class="sb-actions">
      <${Button} size="sm" icon="stop" busy=${busy === 'stop'} disabled=${sb.status !== 'running' && sb.status !== 'creating'} onClick=${() => act('stop')}>Stop<//>
      <${Button} size="sm" variant="danger" icon="trash" busy=${busy === 'destroy'} disabled=${gone} onClick=${() => act('destroy')}>Destroy<//>
    </div>
  </li>`;
}

export function SandboxesView({ sandboxes }) {
  const now = useNow();
  const sorted = useMemo(() => sandboxes.slice().sort((a, b) => {
    const ga = a.status === 'destroyed' ? 1 : 0;
    const gb = b.status === 'destroyed' ? 1 : 0;
    return ga - gb || String(a.created_at || '').localeCompare(String(b.created_at || ''));
  }), [sandboxes]);
  const [sel, setSel] = useState(null);
  useEffect(() => {
    if ((!sel || !sorted.some((s) => s.id === sel)) && sorted.length) setSel(sorted[0].id);
  }, [sorted, sel]);
  const current = sorted.find((s) => s.id === sel) || null;

  if (!sorted.length) {
    return html`<${Empty} icon="box" title="No sandboxes">Agents create gVisor sandboxes when they need to run code. They are listed here with live output.<//>`;
  }
  return html`<section class="sandboxes" aria-label="Sandboxes">
    <ul class="sb-list">
      ${sorted.map((sb) => html`<${SandboxRow} key=${sb.id} sandbox=${sb} selected=${sb.id === sel} onSelect=${setSel} now=${now} />`)}
    </ul>
    ${current ? html`<${Terminal} key=${current.id} sandbox=${current} />` : null}
  </section>`;
}
