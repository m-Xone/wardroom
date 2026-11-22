// Renderers for an agent's transcript: every TranscriptItem block type, plus the live buffer.
import { html, useMemo, useState } from '../../lib/preact.js';
import { Icon } from '../../lib/icons.js';
import { clockSec, fullTime } from '../../lib/time.js';
import { previewInput, prettyJson, statusLabel } from '../../lib/format.js';
import { ClampedPre, Markdown, cx } from '../../components/ui.js';

const INBOX_LABELS = {
  user_message: 'Message from you', mission_kickoff: 'Mission kickoff', task_assignment: 'Task assignment',
  task_update: 'Task update', review_feedback: 'Review feedback', message: 'Bus message', mission_report: 'Mission report',
  wakeup: 'Scheduled wake-up', nudge: 'Nudge', notice: 'Notice', context: 'Context',
};

function Thinking({ text, live }) {
  const body = (text || '').trim();
  return html`<details class="tx-thinking" open=${live ? true : null}>
    <summary><${Icon} name="brain" size=${13} /> ${live ? 'Thinking…' : 'Thinking'}${!body && !live ? html` <span class="muted">(no summary)</span>` : null}</summary>
    ${body ? html`<div class="tx-thinking-body">${body}</div>` : null}
  </details>`;
}

function ToolCall({ block, result, server, live }) {
  const [open, setOpen] = useState(false);
  const isErr = result && result.is_error;
  const hasInput = block.input != null && !(typeof block.input === 'object' && !Object.keys(block.input).length);
  return html`<div class=${cx('tx-tool', isErr && 'is-error', live && 'is-live')}>
    <button type="button" class="tx-tool-head" aria-expanded=${String(open)} onClick=${() => setOpen(!open)}>
      <${Icon} name=${open ? 'chevron-down' : 'chevron-right'} size=${13} class="tx-chevron" />
      <${Icon} name=${server ? 'globe' : 'wrench'} size=${13} />
      <span class="tx-tool-name">${block.name || 'tool'}</span>
      ${server ? html`<span class="badge tone-neutral">provider</span>` : null}
      <span class="tx-tool-preview truncate">${typeof block.input === 'string' ? block.input : previewInput(block.input, 200)}</span>
      ${live ? html`<span class="spinner" style="width:12px;height:12px"></span>`
        : result ? html`<span class=${cx('badge', isErr ? 'tone-err' : 'tone-ok')}>${isErr ? 'error' : 'ok'}</span>`
        : html`<span class="badge tone-neutral">no result yet</span>`}
    </button>
    ${open && hasInput ? html`<div class="tx-tool-input"><div class="tx-sub">Input</div>
      <pre class="pre">${typeof block.input === 'string' ? block.input : prettyJson(block.input)}</pre></div>` : null}
    ${result && (open || isErr || (result.text || '').length < 600) && result.text ? html`<div class="tx-tool-result">
      <div class="tx-sub">${isErr ? 'Error' : 'Result'}</div>
      <${ClampedPre} text=${result.text} lines=${open ? 40 : 8} />
    </div>` : null}
    ${result && !open && !isErr && (result.text || '').length >= 600 ? html`<button type="button" class="link-btn tx-tool-more"
      onClick=${() => setOpen(true)}>Show result (${result.text.length.toLocaleString()} chars)</button>` : null}
  </div>`;
}

function Inbox({ block }) {
  const label = INBOX_LABELS[block.kind] || statusLabel(block.kind || 'item');
  const text = String(block.text || '');
  return html`<div class="tx-inbox">
    <div class="tx-inbox-head">
      <span class="tx-chip"><${Icon} name="inbox" size=${12} /> Delivered from queue</span>
      <span class="tx-inbox-kind">${label}</span>
      ${block.from ? html`<span class="muted">from <strong>${block.from}</strong></span>` : null}
    </div>
    ${text ? (text.length > 900 ? html`<${ClampedPre} text=${text} lines=${9} class="tx-inbox-pre" />`
      : html`<${Markdown} text=${text} class="md-compact" />`) : null}
  </div>`;
}

function Block({ block, results, consumed }) {
  switch (block.type) {
    case 'text':
      return block.text ? html`<${Markdown} text=${block.text} class="md-compact tx-text" />` : null;
    case 'thinking':
      return html`<${Thinking} text=${block.text} />`;
    case 'tool_use':
      return html`<${ToolCall} block=${block} result=${results.get(block.id)} />`;
    case 'tool_result':
      if (consumed.has(block.tool_use_id)) return null; // shown under its call
      return html`<div class=${cx('tx-tool', block.is_error && 'is-error')}>
        <div class="tx-tool-head is-static"><${Icon} name="wrench" size=${13} />
          <span class="tx-tool-name">Tool result</span>
          <span class=${cx('badge', block.is_error ? 'tone-err' : 'tone-ok')}>${block.is_error ? 'error' : 'ok'}</span></div>
        ${block.text ? html`<div class="tx-tool-result"><${ClampedPre} text=${block.text} lines=${8} /></div>` : null}
      </div>`;
    case 'server_tool':
      return html`<${ToolCall} block=${block} server />`;
    case 'server_tool_result':
      return html`<div class="tx-tool">
        <div class="tx-tool-head is-static"><${Icon} name="globe" size=${13} />
          <span class="tx-tool-name">${block.name || 'provider tool'}</span><span class="badge tone-neutral">result</span></div>
        ${block.text ? html`<div class="tx-tool-result"><${ClampedPre} text=${block.text} lines=${8} /></div>` : null}
      </div>`;
    case 'inbox':
      return html`<${Inbox} block=${block} />`;
    case 'system':
      return html`<div class="tx-system"><${Icon} name="system" size=${13} />
        <div><div class="tx-sub">Operator instruction</div><div class="tx-system-text">${block.text}</div></div></div>`;
    case 'compaction':
      return html`<div class="tx-compaction" role="separator"><span><${Icon} name="archive" size=${12} /> ${block.text || 'Context was compacted'}</span></div>`;
    default:
      return html`<div class="tx-tool"><div class="tx-tool-head is-static"><${Icon} name="info" size=${13} />
        <span class="tx-tool-name">${block.type || 'unknown block'}</span></div>
        <div class="tx-tool-result"><${ClampedPre} text=${block.text != null ? String(block.text) : prettyJson(block)} lines=${8} /></div></div>`;
  }
}

/** Pair tool results with their calls across the loaded window. */
export function indexResults(items) {
  const results = new Map();
  const calls = new Set();
  for (const it of items) {
    for (const b of it.blocks || []) {
      if (b.type === 'tool_use' && b.id) calls.add(b.id);
      else if (b.type === 'tool_result' && b.tool_use_id) results.set(b.tool_use_id, b);
    }
  }
  const consumed = new Set();
  for (const id of results.keys()) if (calls.has(id)) consumed.add(id);
  return { results, consumed };
}

const ROLE_LABEL = { assistant: 'Agent', user: 'Input', system: 'System' };

export function TranscriptItemView({ item, results, consumed, agentName }) {
  const blocks = (item.blocks || []).filter((b) => !(b.type === 'tool_result' && consumed.has(b.tool_use_id)));
  if (!blocks.length) return null;
  const onlyMarkers = blocks.every((b) => b.type === 'compaction');
  if (onlyMarkers) return html`<div class="tx-item tx-bare">${blocks.map((b, i) => html`<${Block} key=${i} block=${b} results=${results} consumed=${consumed} />`)}</div>`;
  return html`<div class=${cx('tx-item', `tx-${item.role}`)}>
    <div class="tx-gutter">
      <span class="tx-role">${item.role === 'assistant' ? (agentName || 'Agent') : (ROLE_LABEL[item.role] || item.role)}</span>
      <time class="time" title=${fullTime(item.created_at)}>${clockSec(item.created_at)}</time>
      <span class="tx-seq muted">#${item.seq}</span>
    </div>
    <div class="tx-blocks">
      ${blocks.map((b, i) => html`<${Block} key=${i} block=${b} results=${results} consumed=${consumed} />`)}
    </div>
  </div>`;
}

/** Streaming blocks for the turn in progress. */
export function LiveBlocks({ live, agentName }) {
  const blocks = (live && live.blocks) || [];
  if (!blocks.length) return null;
  return html`<div class="tx-item tx-assistant tx-live">
    <div class="tx-gutter"><span class="tx-role">${agentName || 'Agent'}</span><span class="tx-live-tag">live</span></div>
    <div class="tx-blocks">
      ${blocks.map((b) => {
        if (b.kind === 'thinking') return html`<${Thinking} key=${b.index} text=${b.text} live />`;
        if (b.kind === 'tool_input') {
          return html`<div class="tx-tool is-live" key=${b.index}>
            <div class="tx-tool-head is-static"><${Icon} name="wrench" size=${13} /><span class="tx-tool-name">${b.name || 'tool'}</span>
              <span class="spinner" style="width:12px;height:12px"></span></div>
            <div class="tx-tool-input"><pre class="pre">${b.text}</pre></div>
          </div>`;
        }
        return html`<div key=${b.index} class="tx-text"><${Markdown} text=${b.text} class="md-compact" /><span class="caret caret-sm"></span></div>`;
      })}
    </div>
  </div>`;
}

export function useResultIndex(items) {
  return useMemo(() => indexResults(items), [items]);
}
