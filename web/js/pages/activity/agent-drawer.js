// Agent drawer: full transcript (paged backwards, live-appended) + message box + interrupt.
import { html, useEffect, useLayoutEffect, useRef, useState } from '../../lib/preact.js';
import { Icon } from '../../lib/icons.js';
import { useStickyScroll } from '../../lib/hooks.js';
import { modelLabel } from '../../lib/format.js';
import { ago } from '../../lib/time.js';
import { api } from '../../api.js';
import { actions, useStore } from '../../store.js';
import { Button, Empty, ErrorBox, Loading, RoleChip, Spinner, StatusPill, Usage } from '../../components/ui.js';
import { Drawer, attempt } from '../../components/overlays.js';
import { Composer } from '../../components/composer.js';
import { LiveBlocks, TranscriptItemView, useResultIndex } from './transcript.js';

const NONE = [];

function Transcript({ agentId, agentName }) {
  const t = useStore((s) => s.transcripts[agentId]);
  const live = useStore((s) => s.live[agentId]);
  const epoch = useStore((s) => s.epoch);
  const items = (t && t.items) || NONE;
  const { results, consumed } = useResultIndex(items);
  const liveLen = live ? live.blocks.reduce((n, b) => n + b.text.length, 0) : 0;
  const lastSeq = items.length ? items[items.length - 1].seq : 0;
  const { ref, onScroll, atBottom, toBottom } = useStickyScroll(`${lastSeq}:${liveLen}`, agentId);
  const anchor = useRef(null); // {height, top} captured before older items are prepended

  useEffect(() => {
    actions.loadTranscript(agentId);
    return () => actions.dropTranscript(agentId);
  }, [agentId, epoch]);

  const firstSeq = items.length ? items[0].seq : 0;
  useLayoutEffect(() => {
    const el = ref.current;
    if (el && anchor.current) {
      el.scrollTop = anchor.current.top + (el.scrollHeight - anchor.current.height);
      anchor.current = null;
    }
  }, [firstSeq]);

  const loadOlder = () => {
    const el = ref.current;
    if (!t || t.loading || !t.hasMore || !el) return;
    anchor.current = { height: el.scrollHeight, top: el.scrollTop };
    actions.loadOlderTranscript(agentId);
  };
  const handleScroll = (e) => {
    onScroll(e);
    if (e.currentTarget.scrollTop < 120) loadOlder();
  };

  let body;
  if (!t || (t.loading && !items.length)) body = html`<${Loading} label="Loading transcript…" />`;
  else if (t.error && !items.length) body = html`<${ErrorBox} error=${t.error} onRetry=${() => actions.loadTranscript(agentId)} />`;
  else if (!items.length && !(live && live.blocks.length)) {
    body = html`<${Empty} icon="logs" title="Nothing in the transcript yet">This agent has not taken a turn.<//>`;
  } else {
    body = html`<div class="tx">
      ${t.hasMore ? html`<div class="tx-older">
        ${t.loading ? html`<${Spinner} size=${14} />` : html`<button type="button" class="link-btn" onClick=${loadOlder}>Load earlier entries</button>`}
      </div>` : html`<div class="tx-start muted">Start of transcript</div>`}
      ${t.error ? html`<${ErrorBox} error=${t.error} compact />` : null}
      ${items.map((it) => html`<${TranscriptItemView} key=${it.seq} item=${it} results=${results} consumed=${consumed} agentName=${agentName} />`)}
      <${LiveBlocks} live=${live} agentName=${agentName} />
    </div>`;
  }

  return html`<div class="tx-wrap">
    <div class="tx-scroll" ref=${ref} onScroll=${handleScroll} role="log" aria-label="Agent transcript" tabindex="0">${body}</div>
    ${!atBottom ? html`<button type="button" class="jump-pill tx-jump" onClick=${() => toBottom(true)}>
      <${Icon} name="arrow-down" size=${13} /> Jump to latest</button>` : null}
  </div>`;
}

export function AgentDrawer({ agentId, onClose }) {
  const agent = useStore((s) => s.agents[agentId]);
  const task = useStore((s) => (agent && agent.task_id ? s.tasks[agent.task_id] : null));
  const settings = useStore((s) => s.settings);
  const [sending, setSending] = useState(false);
  const [interrupting, setInterrupting] = useState(false);
  const [missing, setMissing] = useState(null);

  useEffect(() => {
    if (agent) return;
    api.agent(agentId).then((a) => actions.upsertAgent(a), (e) => setMissing(e));
  }, [agentId, !!agent]);

  const send = async (content) => {
    setSending(true);
    const ok = await attempt(() => api.messageAgent(agentId, content), 'Delivered to the agent’s work queue');
    setSending(false);
    return !!ok;
  };
  const interrupt = async () => {
    setInterrupting(true);
    await attempt(() => api.interruptAgent(agentId), 'Interrupt requested');
    setInterrupting(false);
  };

  const name = agent ? (agent.name || agent.id) : 'Agent';
  const busy = agent && (agent.status === 'running' || agent.status === 'queued');
  const header = agent ? html`<div class="adrawer-head">
    <div class="row">
      <${RoleChip} role=${agent.role} />
      <h2 class="modal-title">${name}</h2>
      <${StatusPill} status=${agent.status} />
    </div>
    <div class="adrawer-meta">
      <span>${modelLabel(settings, agent.model)}${agent.effort ? ` · ${agent.effort}` : ''}</span>
      <span>${agent.turns || 0} turns</span>
      ${agent.pending_inbox > 0 ? html`<span class="text-warn">${agent.pending_inbox} queued</span>` : null}
      <${Usage} usage=${agent.usage} />
      ${agent.last_active_at ? html`<span>active ${ago(agent.last_active_at)}</span>` : null}
    </div>
    ${task || agent.activity ? html`<div class="adrawer-doing truncate">
      ${task ? html`<span class="task-key">${task.key}</span> <span class="adrawer-task">${task.title}</span>` : null}
      ${agent.activity ? html`<span class="muted">${task ? ' · ' : ''}${agent.activity}</span>` : null}
    </div>` : null}
    ${agent.status === 'error' && agent.error ? html`<div class="adrawer-error" role="alert"><${Icon} name="alert" size=${13} /> ${agent.error}</div>` : null}
  </div>` : html`<h2 class="modal-title">Agent</h2>`;

  return html`<${Drawer} size="lg" label=${`${name} transcript`} header=${header} onClose=${onClose} class="adrawer"
    footer=${agent ? html`<div class="adrawer-foot">
      <${Composer} draftKey=${'agent.' + agentId} placeholder=${`Message ${name} directly`} sending=${sending} onSend=${send}
        hint=${html`Goes straight into this agent's work queue and wakes it.`} />
      <${Button} variant="danger" icon="stop" busy=${interrupting} disabled=${!busy} onClick=${interrupt}
        title=${busy ? 'Ask this agent to stop at its next step' : 'Agent is not running'}>Interrupt<//>
    </div>` : null}>
    ${agent ? html`<${Transcript} key=${agentId} agentId=${agentId} agentName=${name} />`
      : missing ? html`<${Empty} icon="agents" title="Agent not found">${missing.message}<//>`
      : html`<${Loading} />`}
  <//>`;
}
