// Centre column of the Threads page: message history, live lead output and the composer.
import { html, useEffect, useMemo, useRef, useState } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { dayKey, dayLabel } from '../lib/time.js';
import { useStickyScroll } from '../lib/hooks.js';
import { api } from '../api.js';
import { actions, useStore } from '../store.js';
import { Empty, ErrorBox, Loading } from './ui.js';
import { attempt } from './overlays.js';
import { Composer } from './composer.js';
import { LiveLead, MessageRow } from './messages.js';

const EMPTY = [];
let tmpId = 0;

export function Conversation({ thread, loadError, onRetryLoad }) {
  const threadId = thread.id;
  const messages = useStore((s) => s.messages[threadId]);
  const leadLive = useStore((s) => s.live[thread.lead_agent_id]);
  const leadStatus = useStore((s) => (s.agents[thread.lead_agent_id] || {}).status);
  const [pending, setPending] = useState(EMPTY);
  const [sending, setSending] = useState(false);
  const [interrupting, setInterrupting] = useState(false);
  const seenCount = useRef(0);
  const [newCount, setNewCount] = useState(0);

  useEffect(() => { setPending(EMPTY); setSending(false); setNewCount(0); seenCount.current = 0; }, [threadId]);

  const list = messages || EMPTY;
  // Hide an optimistic copy as soon as the real message shows up (SSE can beat the POST response).
  const visiblePending = pending.filter((p) => p.failed || !list.some((m) => m.role === 'user' && m.seq > p.afterSeq && m.content === p.content));
  const liveLen = leadLive ? leadLive.blocks.reduce((n, b) => n + b.text.length, 0) : 0;
  const signal = `${list.length}:${visiblePending.length}:${liveLen}:${leadStatus}`;
  const { ref, onScroll, atBottom, toBottom } = useStickyScroll(signal, threadId);

  useEffect(() => {
    if (atBottom) { seenCount.current = list.length; setNewCount(0); }
    else if (list.length > seenCount.current) setNewCount(list.length - seenCount.current);
  }, [list.length, atBottom]);

  const send = async (content, existingId) => {
    const id = existingId || `tmp_${++tmpId}`;
    const afterSeq = list.length ? list[list.length - 1].seq : 0;
    const entry = { id, thread_id: threadId, role: 'user', content, pending: true, afterSeq, created_at: new Date().toISOString() };
    setPending((p) => p.filter((x) => x.id !== id).concat(entry));
    setSending(true);
    toBottom();
    try {
      const msg = await api.postMessage(threadId, content);
      actions.addMessage(msg);
      setPending((p) => p.filter((x) => x.id !== id));
    } catch (e) {
      setPending((p) => p.map((x) => (x.id === id ? { ...x, pending: false, failed: true, error: e.message } : x)));
    } finally {
      setSending(false);
    }
    return true;
  };

  const interrupt = async () => {
    setInterrupting(true);
    await attempt(() => api.interruptThread(threadId), 'Interrupt requested');
    setInterrupting(false);
  };

  const rows = useMemo(() => {
    const out = [];
    let lastDay = '';
    for (const m of list) {
      const dk = dayKey(m.created_at);
      if (dk && dk !== lastDay) {
        out.push(html`<div class="day-sep" key=${'d' + dk} role="separator"><span>${dayLabel(m.created_at)}</span></div>`);
        lastDay = dk;
      }
      out.push(html`<${MessageRow} key=${m.id} message=${m} />`);
    }
    return out;
  }, [list]);

  let body;
  if (!messages && loadError) body = html`<${ErrorBox} error=${loadError} onRetry=${onRetryLoad} />`;
  else if (!messages) body = html`<${Loading} label="Loading conversation…" />`;
  else if (!list.length && !visiblePending.length) {
    body = html`<${Empty} icon="threads" title="No messages yet">Tell the lead agent what you need. Ask a question, or hand over real work and it will open a mission.<//>`;
  } else {
    body = html`<div class="conv-inner">
      ${rows}
      ${visiblePending.map((p) => html`<${MessageRow} key=${p.id} message=${{
        ...p,
        onRetry: () => send(p.content, p.id),
        onDiscard: () => setPending((cur) => cur.filter((x) => x.id !== p.id)),
      }} />`)}
      <${LiveLead} agentId=${thread.lead_agent_id} />
    </div>`;
  }

  return html`<div class="conv">
    <div class="conv-scroll" ref=${ref} onScroll=${onScroll} role="log" aria-label="Conversation" tabindex="0">${body}</div>
    <div class="conv-bottom">
      ${!atBottom ? html`<button type="button" class="jump-pill" onClick=${() => toBottom(true)}>
        <${Icon} name="arrow-down" size=${13} /> ${newCount > 0 ? `${newCount} new` : 'Jump to latest'}
      </button>` : null}
      <${Composer} draftKey=${threadId} placeholder=${`Message ${thread.title ? '“' + thread.title + '”' : 'the lead agent'}`}
        sending=${sending} onSend=${send} working=${thread.state === 'working'} onInterrupt=${interrupt}
        interrupting=${interrupting} autoFocus />
    </div>
  </div>`;
}
