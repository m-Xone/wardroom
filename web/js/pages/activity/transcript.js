// Renderers for an agent's stream: every TranscriptItem block, in the words of what happened (something arrived,
// it thought, it said, it called a tool, a result came back), plus the view filter that narrows the stream.
import { html, useState } from '../../lib/preact.js';
import { Icon } from '../../lib/icons.js';
import { clockSec, fullTime } from '../../lib/time.js';
import { previewInput, prettyJson, roleLabel } from '../../lib/format.js';
import { AgentLink, Markdown, cx } from '../../components/ui.js';
import { Clamp, memo } from '../agent/data.js';
import { MESSAGE_TOOLS, gist, kindWords, whoIs } from '../agent/words.js';

export const STREAM_VIEWS = [
  { value: 'all', label: 'Everything' }, { value: 'thoughts', label: 'Thoughts' },
  { value: 'messages', label: 'Messages' }, { value: 'tools', label: 'Tools' },
];
const SILENT = '[[silent]]';
const TOOL_TYPES = ['tool_use', 'tool_result', 'server_tool', 'server_tool_result'];
// Queue items whose sender is implied by what they are; naming it adds nothing.
const IMPLIED_SENDER = ['context', 'wakeup', 'legacy', 'succession', 'mission_hold', 'question_reminder'];

const cap = (s) => (s ? s.charAt(0).toUpperCase() + s.slice(1) : s);
const spoken = (text) => String(text || '').replace(SILENT, '').trim();

/** Whether a block belongs in a view. "Messages" is what it received and what it sent, nothing else. */
export function blockShown(b, view, item, lead) {
  if (view === 'thoughts') return b.type === 'thinking';
  if (view === 'tools') return TOOL_TYPES.includes(b.type);
  if (view === 'messages') {
    if (b.type === 'inbox' || b.type === 'system') return true;
    if (b.type === 'tool_use') return MESSAGE_TOOLS.includes(b.name);
    // A lead's closing words of a turn are posted to the user: that is a message too.
    if (b.type === 'text') return !!lead && item.role === 'assistant' && !item.blocks.some((x) => x.type === 'tool_use') && !!spoken(b.text);
    return false;
  }
  return true;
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

function shownBlocks(item, view, lead, consumed) {
  const out = [];
  (item.blocks || []).forEach((b, i) => {
    if (!b || (b.type === 'tool_result' && consumed.has(b.tool_use_id))) return;      // shown under its call
    if (b.type === 'text' && !spoken(b.text)) return;                                 // it chose to say nothing
    if (blockShown(b, view, item, lead)) out.push([b, i]);
  });
  return out;
}

/** How many entries of `items` after `afterSeq` are visible in a view: the count on "Jump to latest". */
export function countShown(items, view, lead, consumed, afterSeq) {
  let n = 0;
  for (const it of items) if (it.seq > afterSeq && shownBlocks(it, view, lead, consumed).length) n++;
  return n;
}

function Who({ name, who, address }) {
  const w = whoIs(name, who, address);
  if (w.kind === 'user') return html`<strong>you</strong>`;
  if (w.kind === 'agent') return html`<${AgentLink} agent=${w.agent} class="role-text" />`;
  return html`<span>${w.name}</span>`;
}

/** Something delivered from the agent's work queue. */
function Arrival({ block, who }) {
  const [open, setOpen] = useState(false);
  const from = whoIs(block.from, who);
  const words = cap(kindWords(block.kind, from.kind, 'in'));
  const raw = String(block.from || 'system').toLowerCase();
  const named = from.kind === 'agent' || (from.kind === 'system' && raw !== 'system' && !IMPLIED_SENDER.includes(block.kind));
  const text = String(block.text || '');
  const folded = block.kind === 'context';      // long and the same for every agent: one line unless asked for
  return html`<div class="st-msg st-in">
    <div class="st-msg-head">
      <span class="st-arrow" aria-hidden="true">←</span>
      <span class="st-msg-what">${words}${from.kind === 'user' && !/ you$/.test(words) ? ' from you' : ''}</span>
      ${named ? html`<span class="st-msg-who">from <${Who} name=${block.from} who=${who} /></span>` : null}
      ${folded && text ? html`<button type="button" class="link-btn" aria-expanded=${String(open)} onClick=${() => setOpen(!open)}>
        ${open ? 'Hide' : 'Show'}</button>` : null}
    </div>
    ${text && (!folded || open) ? html`<${Clamp} height=${folded ? 420 : 190}><${Markdown} text=${text} class="md-compact" /><//>` : null}
  </div>`;
}

/** Thinking: open while it is being produced, one line once the turn is over, one click either way. */
function Thought({ id, text, openDefault, toggles, onToggle }) {
  const body = String(text || '').trim();
  if (!body) return html`<div class="st-thought is-empty"><${Icon} name="brain" size=${13} /> Thought, without sharing a summary</div>`;
  const open = id in toggles ? toggles[id] : openDefault;
  return html`<div class=${cx('st-thought', open && 'is-open')}>
    <button type="button" class="st-thought-head" aria-expanded=${String(open)} onClick=${() => onToggle(id, !open)}>
      <${Icon} name="brain" size=${13} />
      <span class="st-thought-label">Thought</span>
      ${open ? null : html`<span class="st-thought-gist truncate">${gist(body, 220) || body.slice(0, 220)}</span>`}
    </button>
    ${open ? html`<div class="st-thought-body">${body}</div>` : null}
  </div>`;
}

function addressee(to, who) {
  const raw = String(to || '').trim();
  const low = raw.toLowerCase();
  if (low === 'all' || low === 'crew' || low === 'everyone') return 'everyone on the crew';
  if (low.startsWith('role:')) return `every ${roleLabel(low.slice(5)).toLowerCase()}`;
  return html`<${Who} name=${raw} who=${who} address />`;
}

function delivery(result, who) {
  if (!result) return null;
  if (result.is_error) return { error: true, text: result.text || 'It was not delivered.' };
  try {
    const out = JSON.parse(result.text);
    if (out && Array.isArray(out.delivered_to) && out.delivered_to.length) {
      const names = out.delivered_to.map((n, i) => html`${i ? ', ' : ''}<${Who} key=${i} name=${n} who=${who} />`);
      return { text: html`Delivered to ${names}${out.wakes_recipients === false ? '; they read it when they next run' : ''}.` };
    }
  } catch (e) { /* not JSON: nothing worth adding */ }
  return null;
}

/** A tool call that is the agent speaking: to another agent, or (a lead) to the user. */
function Sent({ block, result, who }) {
  const input = block.input && typeof block.input === 'object' ? block.input : {};
  let head;
  let body;
  if (block.name === 'send_message') {
    head = html`<span class="st-msg-what">Message</span> <span class="st-msg-who">to ${addressee(input.to, who)}</span>`;
    body = input.body;
  } else if (block.name === 'ask_user') {
    head = html`<span class="st-msg-what">Question to you</span>`;
    body = input.question;
  } else {
    head = html`<span class="st-msg-what">Message to you</span>`;
    body = input.text;
  }
  const note = block.name === 'send_message' ? delivery(result, who) : result && result.is_error ? { error: true, text: result.text } : null;
  const options = block.name === 'ask_user' && Array.isArray(input.options) ? input.options : [];
  return html`<div class="st-msg st-out">
    <div class="st-msg-head"><span class="st-arrow" aria-hidden="true">→</span>${head}</div>
    ${body ? html`<${Clamp} height=${190}><${Markdown} text=${String(body)} class="md-compact" /><//>` : null}
    ${options.length ? html`<ul class="st-options">
      ${options.map((o, i) => html`<li key=${i}>${typeof o === 'string' ? o : html`<strong>${o && o.label}</strong>${o && o.description ? ` · ${o.description}` : ''}`}</li>`)}
    </ul>` : null}
    ${note ? html`<div class=${cx('st-note', note.error && 'text-err')}>${note.text}</div>` : null}
  </div>`;
}

function ToolCall({ block, result, server, pending }) {
  const isErr = !!(result && result.is_error);
  const input = block.input;
  const empty = input == null || (typeof input === 'object' && !Object.keys(input).length) || input === '';
  const full = empty ? '' : typeof input === 'string' ? input : prettyJson(input);
  const preview = empty ? '' : typeof input === 'string' ? input.replace(/\s+/g, ' ') : previewInput(input, 160);
  // The one-line preview is the whole input when it is short; only longer inputs get their own block.
  const showInput = full.length > 150 || full.split('\n').length > 6;
  return html`<div class=${cx('st-tool', isErr && 'is-error')}>
    <div class="st-tool-head">
      <${Icon} name=${server ? 'globe' : 'wrench'} size=${13} />
      <span class="st-tool-name">${block.name || 'tool'}</span>
      ${showInput ? null : html`<span class="st-tool-preview truncate">${preview}</span>`}
      ${isErr ? html`<span class="st-tool-state text-err">failed</span>`
        : pending ? html`<span class="st-tool-state"><span class="spinner" style="width:11px;height:11px"></span> running</span>`
        : !result && !server ? html`<span class="st-tool-state">no result recorded</span>` : null}
    </div>
    ${showInput ? html`<${Clamp} height=${108} class="st-tool-io"><pre class="pre">${full}</pre><//>` : null}
    ${result && result.text ? html`<${Clamp} height=${144} class=${cx('st-tool-io st-tool-result', isErr && 'is-error')}>
      <pre class="pre">${result.text}</pre><//>` : null}
  </div>`;
}

/** Where the earlier part of the session gave way to a summary: one line, and what the summary says on request. */
function Summary({ block }) {
  const [open, setOpen] = useState(false);
  return html`<div class="st-summary">
    <div class="st-rule"><span>${block.text || 'Earlier work was summarised.'}</span></div>
    ${block.summary ? html`<button type="button" class="link-btn" aria-expanded=${String(open)} onClick=${() => setOpen(!open)}>
      ${open ? 'Hide the summary' : 'Read the summary'}</button>` : null}
    ${open ? html`<${Clamp} height=${420}><${Markdown} text=${block.summary} class="md-compact" /><//>` : null}
  </div>`;
}

function Block({ block, id, results, who, toggles, onToggle, thoughtsOpen, pending }) {
  switch (block.type) {
    case 'text':
      return html`<${Markdown} text=${spoken(block.text)} class="md-compact st-text" />`;
    case 'thinking':
      return html`<${Thought} id=${id} text=${block.text} openDefault=${thoughtsOpen} toggles=${toggles} onToggle=${onToggle} />`;
    case 'tool_use':
      return MESSAGE_TOOLS.includes(block.name)
        ? html`<${Sent} block=${block} result=${results.get(block.id)} who=${who} />`
        : html`<${ToolCall} block=${block} result=${results.get(block.id)} pending=${pending && !results.get(block.id)} />`;
    case 'tool_result':      // a result whose call is outside the loaded window
      return html`<${ToolCall} block=${{ name: 'Result of an earlier call' }} result=${block} />`;
    case 'server_tool':
      return html`<${ToolCall} block=${block} server />`;
    case 'server_tool_result':
      return html`<${ToolCall} block=${{ name: `${block.name || 'provider tool'} result` }} result=${{ text: block.text }} server />`;
    case 'inbox':
      return html`<${Arrival} block=${block} who=${who} />`;
    case 'system':
      return html`<div class="st-msg st-in st-operator">
        <div class="st-msg-head"><span class="st-arrow" aria-hidden="true">←</span><span class="st-msg-what">Note from Wardroom</span></div>
        <div class="st-operator-text">${block.text}</div>
      </div>`;
    case 'compaction':
      return html`<${Summary} block=${block} />`;
    default:
      return html`<${ToolCall} block=${{ name: block.type || 'unknown block' }}
        result=${{ text: block.text != null ? String(block.text) : prettyJson(block) }} />`;
  }
}

/**
 * The committed entries of a transcript, filtered to a view. Memoised: while a turn streams beside it, nothing
 * here is touched. `openFromSeq` is where the turn in progress begins (its thinking stays open); 0 when idle.
 */
export const StreamItems = memo(function StreamItems({ items, results, consumed, view, lead, who, toggles, onToggle, openFromSeq, pendingSeq }) {
  return items.map((item) => {
    const blocks = shownBlocks(item, view, lead, consumed);
    if (!blocks.length) return null;
    if (blocks.every(([b]) => b.type === 'compaction')) {
      return html`<div class="st-row st-bare" key=${item.seq} data-seq=${item.seq}><${Block} block=${blocks[0][0]} /></div>`;
    }
    const current = openFromSeq > 0 && item.seq >= openFromSeq;
    return html`<div class=${cx('st-row', `st-${item.role}`)} key=${item.seq} data-seq=${item.seq}>
      <time class="st-when" title=${fullTime(item.created_at)}>${clockSec(item.created_at)}</time>
      <div class="st-blocks">
        ${blocks.map(([b, i]) => html`<${Block} key=${i} block=${b} id=${`${item.seq}:${i}`} results=${results} who=${who}
          toggles=${toggles} onToggle=${onToggle} thoughtsOpen=${current} pending=${item.seq === pendingSeq} />`)}
      </div>
    </div>`;
  });
});

/** The streaming blocks of the turn in progress that belong to a view. */
export function liveBlocks(live, view, lead) {
  return ((live && live.blocks) || []).filter((b) => {
    // text that is (so far) nothing but the "I have nothing to say" marker is not shown arriving
    if (b.kind === 'text' && (!spoken(b.text) || SILENT.startsWith(b.text.trim()))) return false;
    if (view === 'thoughts') return b.kind === 'thinking';
    if (view === 'tools') return b.kind === 'tool_input';
    if (view === 'messages') return (b.kind === 'tool_input' && MESSAGE_TOOLS.includes(b.name)) || (b.kind === 'text' && lead);
    return true;
  });
}

/** The turn in progress, token by token. Renders nothing when none of it belongs to the view. */
export function LiveTurn({ live, view, lead }) {
  const blocks = liveBlocks(live, view, lead);
  if (!blocks.length) return null;
  return html`<div class="st-row st-assistant st-live">
    <span class="st-when st-live-tag">live</span>
    <div class="st-blocks">
      ${blocks.map((b) => {
        if (b.kind === 'thinking') {
          return html`<div class="st-thought is-open is-live" key=${b.index}>
            <div class="st-thought-head"><${Icon} name="brain" size=${13} /><span class="st-thought-label">Thinking</span></div>
            <div class="st-thought-body">${b.text}<span class="caret caret-sm"></span></div>
          </div>`;
        }
        if (b.kind === 'tool_input') {
          return html`<div class="st-tool" key=${b.index}>
            <div class="st-tool-head"><${Icon} name="wrench" size=${13} /><span class="st-tool-name">${b.name || 'tool'}</span>
              <span class="st-tool-state"><span class="spinner" style="width:11px;height:11px"></span> preparing the call</span></div>
            ${b.text ? html`<div class="st-tool-io"><pre class="pre">${b.text.length > 1600 ? '…' + b.text.slice(-1600) : b.text}</pre></div>` : null}
          </div>`;
        }
        return html`<div key=${b.index} class="st-text"><${Markdown} text=${spoken(b.text)} class="md-compact" /><span class="caret caret-sm"></span></div>`;
      })}
    </div>
  </div>`;
}
