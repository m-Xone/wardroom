// An item's history, in place under its row: who wrote it, who kept, revised or dropped it, and what the text
// was before each change. From GET /memory/{id}/history, refetched whenever memory changes.
import { html } from '../../lib/preact.js';
import { useAsync } from '../../lib/hooks.js';
import { fullTime, relTime } from '../../lib/time.js';
import { api } from '../../api.js';
import { useStore } from '../../store.js';
import { AgentLink, ErrorBox, Loading, cx } from '../../components/ui.js';

const STANDARD_NOTES = ['dropped by successors', 'displaced by a newer lesson', 'retired by the user', 'retired'];

function Who({ e }) {
  if (!e.agent_id) return 'You';
  return html`<${AgentLink} id=${e.agent_id} name=${e.agent_name || 'An agent that no longer exists'} />${e.generation
    ? html`<span class="muted">, generation ${e.generation},</span>` : null}`;
}

const FIELD = { scope: 'where it applies', thread_id: 'thread', mission_id: 'mission', source_ref: 'source', role: 'role', kind: 'kind',
  pinned: 'pinned', locked: 'locked', title: 'title', content: 'content', tags: 'tags' };
/** "scope, thread_id" → "where it applies, thread" (each named once). */
function fieldWords(list) {
  const words = String(list).split(',').map((f) => FIELD[f.trim()] || f.trim().replace(/_/g, ' '));
  return Array.from(new Set(words)).join(', ');
}

/** One event as a sentence. Returns {text: vnode, tone, detail}. */
function describe(e) {
  const who = html`<${Who} e=${e} />`;
  const edited = /^changed:\s*(.+)$/.exec(e.note || '');
  switch (e.op) {
    case 'created': return { text: e.agent_id ? html`${who} wrote it` : 'You added it' };
    case 'kept': return { text: html`${who} kept it`, tone: 'ok' };
    case 'revised': return { text: html`${who} revised it`, tone: 'info' };
    case 'dropped': return { text: html`${who} dropped it`, tone: 'warn' };
    case 'edited': return { text: html`${who} edited it`, detail: edited ? `Changed: ${fieldWords(edited[1])}` : null, tone: 'info' };
    case 'retired': return { text: !e.agent_id ? 'You retired it'
      : e.note === 'dropped by successors' ? html`Retired when ${who} dropped it: successors had dropped it more often than they kept it`
      : html`${who} retired it`, tone: 'warn' };
    case 'restored': return { text: html`${who} restored it`, tone: 'ok' };
    case 'displaced': return { text: e.agent_id ? html`Retired to make room: ${who} added a newer lesson when the family was full`
      : 'Retired to make room for a newer lesson', tone: 'warn' };
    default: return { text: html`${who}: ${String(e.op || 'changed').replace(/_/g, ' ')}` };
  }
}

export function MemoryHistory({ id, now }) {
  const version = useStore((s) => s.memoryVersion);
  const epoch = useStore((s) => s.epoch);
  const { data, error, loading, reload } = useAsync(() => api.memoryHistory(id), [id, version, epoch]);
  if (error && !data) return html`<div class="mm-history"><${ErrorBox} error=${error} onRetry=${reload} compact /></div>`;
  if (loading && !data) return html`<div class="mm-history"><${Loading} label="Loading history…" /></div>`;
  const events = data || [];
  if (!events.length) return html`<p class="mm-history mm-history-empty muted">No history was recorded for this item.</p>`;
  return html`<ol class="mm-history" aria-label="History, oldest first">
    ${events.map((e, i) => {
      const d = describe(e);
      const note = e.note && !STANDARD_NOTES.includes(e.note) && !/^changed:/.test(e.note) ? e.note : null;
      return html`<li key=${i} class=${cx('mm-event', d.tone && `tone-${d.tone}`)}>
        <span class="mm-event-dot" aria-hidden="true"></span>
        <div class="mm-event-body">
          <div class="mm-event-line">
            <span class="mm-event-text">${d.text}</span>
            <time class="time" datetime=${e.ts} title=${fullTime(e.ts)}>${relTime(e.ts, now)}</time>
          </div>
          ${d.detail ? html`<div class="mm-event-note muted">${d.detail}</div>` : null}
          ${note ? html`<div class="mm-event-note">“${note}”</div>` : null}
          ${e.before != null && e.before !== '' ? html`<details class="mm-event-before">
            <summary>The text before this change</summary>
            <pre class="pre">${e.before}</pre>
          </details>` : null}
        </div>
      </li>`;
    })}
  </ol>`;
}
