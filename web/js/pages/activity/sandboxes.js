// Sandboxes: list with controls + a live terminal-style output pane.
import { html, useEffect, useMemo, useState } from '../../lib/preact.js';
import { Icon } from '../../lib/icons.js';
import { useNow, useStickyScroll } from '../../lib/hooks.js';
import { ago } from '../../lib/time.js';
import { plural, safeHref } from '../../lib/format.js';
import { api } from '../../api.js';
import { actions, useStore } from '../../store.js';
import { links } from '../../router.js';
import { Button, Empty, StatusPill, cx } from '../../components/ui.js';
import { attempt, confirmDialog } from '../../components/overlays.js';
import { tierWords } from '../settings/sandbox.js';
import { BlockedRows, EgressLog, useThreadRefusals } from '../settings/blocked.js';

const NONE = [];

/** What people call a sandbox: a reviewer's own is named after the agent's id, one for checks after nothing they know. */
function titleOf(sb, creator) {
  if (!sb.read_only || !/^review-/.test(sb.name || '')) return sb.name || sb.id;
  return sb.name.startsWith('review-check-') ? 'Checks by the system' : `Review by ${creator ? creator.name : 'an agent'}`;
}

function Terminal({ sandbox }) {
  const runs = useStore((s) => s.sbOutput[sandbox.id]) || NONE;
  const agents = useStore((s) => s.agents);
  const title = titleOf(sandbox, agents[sandbox.created_by]);
  const size = runs.reduce((n, r) => n + r.text.length, 0);
  const lastDone = runs.length ? runs[runs.length - 1].done : false;
  const { ref, onScroll, atBottom, toBottom } = useStickyScroll(`${runs.length}:${size}:${lastDone}`, sandbox.id);
  return html`<div class="term-wrap">
    <div class="term-bar">
      <${Icon} name="terminal" size=${14} />
      <span class="term-title truncate">${title} <span class="term-dim">· ${sandbox.image || 'sandbox'}</span></span>
      <span class="term-dim">live output</span>
    </div>
    <div class="term" ref=${ref} onScroll=${onScroll} role="log" aria-label=${`Output of sandbox ${title}`} tabindex="0">
      ${!runs.length ? html`<div class="term-empty">Output appears here while agents run commands in this sandbox.
        Earlier output is not shown.</div>` : null}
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

/** How a sandbox's network is wired, in words. `sb.egress` is the route it was given; the policy says what that route lets through. */
function routeWords(sb, policyMode) {
  const route = sb.egress || (sb.network === 'none' ? 'none' : 'direct');
  if (route === 'none') return 'no network';
  if (route === 'direct') return 'public internet through the firewall';
  if (route === 'proxy') return policyMode === 'public' ? 'public internet through the proxy' : 'allowlisted network through the proxy';
  return `${route} network`;
}

function SandboxRow({ sandbox: sb, selected, onSelect, now, refusals, policyMode, onRefusalsChanged, onOpenLog }) {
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
        title: `Destroy sandbox “${titleOf(sb, creator)}”?`, danger: true, confirmLabel: 'Destroy sandbox',
        body: html`<p>The container, and everything in it outside the thread workspace, will be removed. Commands from any agent still using it will fail. This cannot be undone.</p>`,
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
        <span class="sb-name truncate" title=${sb.name}>${titleOf(sb, creator)}</span>
        ${hasOutput ? html`<span class="status-dot tone-live is-pulsing" title="Command running"></span>` : null}
        <span class="grow"></span>
        <${StatusPill} status=${sb.status} />
      </span>
      <span class="sb-meta sb-words" title=${[sb.runtime && `runtime ${sb.runtime}`, sb.image && `image ${sb.image}`].filter(Boolean).join(' · ') || null}>
        ${tierWords(sb.mode, sb.runtime)} · ${routeWords(sb, policyMode)}
      </span>
      ${sb.read_only ? html`<span class="sb-meta sb-readonly"><${Icon} name="lock" size=${12} class="inline-icon" /> Read-only: only for judging the work, and
        removed when that is done. It can read the thread’s files but not change them.</span>` : null}
      <span class="sb-foot muted truncate">
        ${creator ? `by ${creator.name} · ` : ''}${sb.last_used_at ? `used ${ago(sb.last_used_at, now)}` : `created ${ago(sb.created_at, now)}`}
      </span>
    </button>
    ${refusals && refusals.length ? html`<div class="sb-refused">
      <div class="sb-refused-head">
        <span>Refused ${plural(refusals.length, 'site')}</span>
        <button type="button" class="link-btn" onClick=${onOpenLog}>Network log</button>
      </div>
      <${BlockedRows} rows=${refusals.slice(0, 4)} now=${now} showThread=${false} onChanged=${onRefusalsChanged} />
      ${refusals.length > 4 ? html`<button type="button" class="link-btn sb-refused-more" onClick=${onOpenLog}>and ${refusals.length - 4} more in the log</button>` : null}
    </div>` : null}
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
  const [log, setLog] = useState(false);
  useEffect(() => {
    if ((!sel || !sorted.some((s) => s.id === sel)) && sorted.length) setSel(sorted[0].id);
  }, [sorted, sel]);
  const current = sorted.find((s) => s.id === sel) || null;
  const settings = useStore((s) => s.settings);
  const sbx = (settings && settings.sandbox) || null;
  const policyMode = settings && settings.egress ? settings.egress.mode : 'allowlist';
  const threadId = sorted.length ? sorted[0].thread_id : null;
  const { bySandbox, reload } = useThreadRefusals(threadId);

  if (!sorted.length) {
    const off = sbx && (sbx.mode === 'off' || sbx.available === false);
    return html`<${Empty} icon="box" title=${off ? 'Code cannot be run on this machine' : 'No sandboxes'}>${off
      ? html`${sbx.isolation || 'No sandbox is available.'} <a href=${links.settings('sandbox')}>See Settings</a> for what to install.`
      : `Agents create one (${sbx ? tierWords(sbx.mode, sbx.runtime) : 'an isolated container'}) when they need to run code.`}<//>`;
  }
  return html`<section class="sandboxes" aria-label="Sandboxes">
    <ul class="sb-list">
      ${sorted.map((sb) => html`<${SandboxRow} key=${sb.id} sandbox=${sb} selected=${sb.id === sel} onSelect=${setSel} now=${now}
        refusals=${bySandbox[sb.id]} policyMode=${policyMode} onRefusalsChanged=${reload} onOpenLog=${() => setLog(true)} />`)}
    </ul>
    ${current ? html`<${Terminal} key=${current.id} sandbox=${current} />` : null}
    ${log ? html`<${EgressLog} threadId=${threadId} onClose=${() => setLog(false)} />` : null}
  </section>`;
}
