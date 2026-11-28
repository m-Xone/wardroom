// The family as a table: the same agents as the tree, one per row, for reading and for screen readers.
import { html } from '../../lib/preact.js';
import { fmtCost } from '../../lib/format.js';
import { ago, elapsed, fullTime } from '../../lib/time.js';
import { links } from '../../router.js';
import { AgentAvatar, AgentLink, cx } from '../../components/ui.js';
import { bequestWords } from './tree.js';

export function FamilyTable({ agents, role, selectedId, onSelect, now }) {
  const byId = new Map(agents.map((a) => [a.id, a]));
  // Newest first: the living and the recent are what the user is most likely looking for.
  const rows = agents.slice().reverse();
  return html`<div class="lin-table-wrap">
    <table class="lin-table">
      <thead><tr>
        <th scope="col">Agent</th><th scope="col" class="num">Generation</th><th scope="col">Descends from</th><th scope="col">Thread</th>
        <th scope="col">Lived</th><th scope="col" class="num">Turns</th><th scope="col" class="num">Cost</th><th scope="col">Bequest</th>
        <th scope="col"><span class="sr-only">Details</span></th>
      </tr></thead>
      <tbody>
        ${rows.map((a) => {
          const parent = a.parent_id ? byId.get(a.parent_id) : null;
          const retired = a.status === 'retired';
          const left = bequestWords(a.bequest);
          return html`<tr key=${a.id} class=${cx(retired && 'is-retired', a.id === selectedId && 'is-selected')}>
            <th scope="row"><span class="lin-table-agent">
              <${AgentAvatar} agent=${{ name: a.name, role, status: a.status }} size=${22} />
              <${AgentLink} id=${a.id} name=${a.name} />${retired ? html`<span class="muted"> · retired</span>` : null}
            </span></th>
            <td class="num">${a.generation || 1}</td>
            <td>${parent ? html`<${AgentLink} id=${parent.id} name=${parent.name} />${parent.heir_id === a.id ? html`<span class="muted"> · took over its seat</span>` : null}`
              : a.parent_id ? html`<span class="muted">an agent no longer listed</span>` : html`<span class="muted">first of its line</span>`}</td>
            <td>${a.thread_title ? html`<a class="mm-quiet-link" href=${links.thread(a.thread_id)}>${a.thread_title}</a>` : html`<span class="muted">deleted</span>`}</td>
            <td title=${`${fullTime(a.created_at)}${a.retired_at ? ' to ' + fullTime(a.retired_at) : ''}`}>${a.retired_at
              ? `${elapsed(a.created_at, a.retired_at)}, until ${ago(a.retired_at, now)}` : `born ${ago(a.created_at, now)}`}</td>
            <td class="num">${a.turns || 0}</td>
            <td class="num">${fmtCost(a.cost_usd)}</td>
            <td>${left || html`<span class="muted">nothing</span>`}${a.has_testament ? ' · testament' : ''}</td>
            <td><button type="button" class="link-btn" aria-pressed=${String(a.id === selectedId)} onClick=${() => onSelect(a.id)}
              aria-label=${`Show the testament and bequest of ${a.name}`}>Details</button></td>
          </tr>`;
        })}
      </tbody>
    </table>
  </div>`;
}
