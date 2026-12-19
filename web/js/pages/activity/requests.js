// Mission control: work this thread has asked other threads for, and work they have asked of it.
import { html } from '../../lib/preact.js';
import { api } from '../../api.js';
import { links } from '../../router.js';
import { cx, Time } from '../../components/ui.js';
import { attempt } from '../../components/overlays.js';

const WORDS = { open: 'waiting for an answer', accepted: 'being worked on', declined: 'declined', withdrawn: 'withdrawn', done: 'finished',
  failed: 'failed', cancelled: 'called off' };

function Request({ r, threadId, now }) {
  const asked = r.from.thread_id === threadId;
  const other = asked ? r.to : r.from;
  const live = r.status === 'open' || r.status === 'accepted';
  return html`<li class=${cx('rq', live && 'is-live')}>
    <p class="rq-line"><span class=${cx('crew-dot', r.status === 'accepted' && 'is-running is-pulsing', r.status === 'done' && 'is-done', r.status === 'failed' && 'is-failed')} aria-hidden="true"></span>
      <strong>${r.title}</strong> <span class="muted">${WORDS[r.status] || r.status}</span> <${Time} value=${r.finished_at || r.answered_at || r.created_at} now=${now} /></p>
    <p class="rq-sub">${asked ? 'Asked of' : 'For'} <a href=${links.thread(other.thread_id)}>${other.title || 'a deleted thread'}</a>${asked && r.from.name ? ` by ${r.from.name}` : ''}
      ${!asked && r.mission_id ? html` · <a href=${links.threadActivity(threadId, { mission: r.mission_id })}>See the mission</a>` : null}
      ${asked && r.status === 'open' ? html` · <button type="button" class="link-btn" onClick=${() => attempt(() => api.withdrawRequest(r.id), 'Request withdrawn')}>Withdraw</button>` : null}</p>
    ${r.answer ? html`<p class="rq-answer">${r.answer}</p>` : null}
  </li>`;
}

export function RequestsSection({ requests, threadId, now }) {
  if (!requests || !requests.length) return null;
  const live = (r) => (r.status === 'open' || r.status === 'accepted' ? 0 : 1);
  const sorted = requests.slice().sort((a, b) => live(a) - live(b) || String(b.created_at).localeCompare(String(a.created_at)));
  return html`<section class="rq-sec" aria-label="Work with other threads">
    <h2 class="part-label">Work with other threads</h2>
    <ul class="rq-list">${sorted.slice(0, 12).map((r) => html`<${Request} key=${r.id} r=${r} threadId=${threadId} now=${now} />`)}</ul>
  </section>`;
}
