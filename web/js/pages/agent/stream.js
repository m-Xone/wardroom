// The agent's stream: its transcript as it happens, newest at the bottom. Shared by the agent page and the
// quick-look drawer. Follows live while the reader is at the bottom; a view switch narrows it without moving them.
import { html, useEffect, useLayoutEffect, useMemo, useRef, useState } from '../../lib/preact.js';
import { Icon } from '../../lib/icons.js';
import { useStickyScroll } from '../../lib/hooks.js';
import { fullTime } from '../../lib/time.js';
import { actions, useStore } from '../../store.js';
import { AgentLink, ErrorBox, Loading, Markdown, Segmented, Spinner, cx } from '../../components/ui.js';
import { LiveTurn, STREAM_VIEWS, StreamItems, countShown, indexResults, liveBlocks } from '../activity/transcript.js';
import { Clamp } from './data.js';

const NONE = [];
const EMPTY_VIEW = {
  thoughts: 'No thinking has been recorded here. It appears when the model shares a summary of its reasoning, and streams live while a turn runs.',
  messages: 'Nothing received or sent in this stretch of the transcript.',
  tools: 'No tool calls in this stretch of the transcript.',
};

function activeRuns(s, agentId) {
  const out = [];
  for (const list of Object.values(s.sbOutput)) for (const r of list) if (r.agent_id === agentId && !r.done) out.push(r);
  return out;
}

/** Output of the commands this agent has running in a sandbox right now. */
function LiveRuns({ agentId }) {
  const runs = useStore((s) => activeRuns(s, agentId));
  if (!runs.length) return null;
  return html`<div class="st-row st-live">
    <span class="st-when st-live-tag">live</span>
    <div class="st-blocks">
      ${runs.map((r) => html`<div class="st-term" key=${r.exec_id} role="log" aria-label="Command output">
        <div class="st-term-cmd"><span aria-hidden="true">$ </span>${r.command || '(command not captured)'}</div>
        <pre class="st-term-out">${r.text.length > 6000 ? '…' + r.text.slice(-6000) : r.text}<span class="term-cursor"></span></pre>
      </div>`)}
    </div>
  </div>`;
}

/** The first visible entry and how far it sits from the top of the scroller: what "your place" means. */
function capturePlace(el) {
  const top = el.getBoundingClientRect().top;
  for (const row of el.querySelectorAll('[data-seq]')) {
    const r = row.getBoundingClientRect();
    if (r.bottom > top + 1) return { seq: Number(row.getAttribute('data-seq')), offset: r.top - top };
  }
  return null;
}

function restorePlace(el, place) {
  let best = null;
  for (const row of el.querySelectorAll('[data-seq]')) {
    if (Number(row.getAttribute('data-seq')) >= place.seq) { best = row; break; }
  }
  if (!best) { el.scrollTop = el.scrollHeight; return; }
  el.scrollTop += best.getBoundingClientRect().top - el.getBoundingClientRect().top - place.offset;
}

export function AgentStream({ agent, who, heir, view = 'all', onView, testament, testamentKnown }) {
  const agentId = agent.id;
  const t = useStore((s) => s.transcripts[agentId]);
  const live = useStore((s) => s.live[agentId]);
  const epoch = useStore((s) => s.epoch);
  const runChars = useStore((s) => activeRuns(s, agentId).reduce((n, r) => n + r.text.length + 1, 0));
  const [toggles, setToggles] = useState({});
  const items = (t && t.items) || NONE;
  const { results, consumed } = useMemo(() => indexResults(items), [items]);
  const lead = agent.role === 'lead';
  const running = agent.status === 'running';
  const retired = agent.status === 'retired';
  const liveLen = live ? live.blocks.reduce((n, b) => n + b.text.length + 1, 0) : 0;
  const lastSeq = items.length ? items[items.length - 1].seq : 0;
  const firstSeq = items.length ? items[0].seq : 0;
  const { ref, onScroll, atBottom, toBottom } = useStickyScroll(`${lastSeq}:${liveLen}:${runChars}:${view}:${agent.status}:${testament ? 1 : 0}`, agentId);
  const older = useRef(null);       // the reader's place, captured before older entries are prepended
  const place = useRef(null);       // the reader's place, captured before the view changes
  const seen = useRef(0);
  const [leftAt, setLeftAt] = useState(null);     // the last entry that was on screen when the reader scrolled up
  if (atBottom) seen.current = lastSeq;

  useEffect(() => {
    actions.loadTranscript(agentId);
    return () => actions.dropTranscript(agentId);
  }, [agentId, epoch]);

  useEffect(() => { setLeftAt(atBottom ? null : seen.current); }, [atBottom]);

  // Put the reader back where they were. Entries that have just mounted settle their height (long ones clamp)
  // right after this commit, so the place is restored now, to avoid a flash, and again once they have.
  const settle = (where) => {
    const again = () => {
      const el = ref.current;
      if (el && where) restorePlace(el, where);
      onScroll();      // a narrower view may fit without scrolling: then the reader is at the bottom
    };
    again();
    Promise.resolve().then(again);
    setTimeout(again, 0);
  };

  useLayoutEffect(() => {
    if (older.current) settle(older.current);
    older.current = null;
  }, [firstSeq]);

  useLayoutEffect(() => {
    settle(place.current);
    place.current = null;
  }, [view]);

  // Where the turn in progress begins: the last delivery from its queue. Thinking from there on stays open.
  const openFromSeq = useMemo(() => {
    if (!running || !items.length) return 0;
    for (let i = items.length - 1; i >= 0; i--) {
      const it = items[i];
      if (it.role === 'user' && it.blocks && it.blocks[0] && it.blocks[0].type === 'inbox') return it.seq;
    }
    return items[0].seq;
  }, [items, running]);
  const pendingSeq = running && items.length && items[items.length - 1].role === 'assistant' ? lastSeq : 0;

  const loadOlder = () => {
    const el = ref.current;
    if (!t || t.loading || !t.hasMore || !el) return;
    older.current = capturePlace(el);
    actions.loadOlderTranscript(agentId);
  };
  const handleScroll = (e) => {
    onScroll(e);
    if (e.currentTarget.scrollTop < 160) loadOlder();
  };
  const changeView = (v) => {
    const el = ref.current;
    place.current = el && !atBottom ? capturePlace(el) : null;
    onView(v);
  };
  const onToggle = useMemo(() => (id, open) => setToggles((cur) => ({ ...cur, [id]: open })), []);

  const fresh = leftAt == null ? 0 : countShown(items, view, lead, consumed, leftAt);
  const anyShown = useMemo(() => countShown(items, view, lead, consumed, -1) > 0, [items, view, lead, consumed]);
  const streaming = liveBlocks(live, 'all', lead).length > 0;
  const liveShown = liveBlocks(live, view, lead).length > 0;

  let body;
  if (!t || (t.loading && !items.length)) body = html`<${Loading} label="Loading its transcript…" />`;
  else if (t.error && !items.length) body = html`<${ErrorBox} error=${t.error} onRetry=${() => actions.loadTranscript(agentId)} />`;
  else if (!items.length && !streaming && !running) {
    body = html`<p class="st-empty">${retired ? `${agent.name} retired without taking a turn, so there is nothing to read.`
      : `${agent.name} has not taken a turn yet. What it is told, what it thinks, what it says and every tool it calls will appear here as it happens.`}</p>`;
  } else {
    body = html`<div class="st">
      ${t.hasMore ? html`<div class="st-edge">
        ${t.loading ? html`<${Spinner} size=${14} />` : html`<button type="button" class="link-btn" onClick=${loadOlder}>Load earlier entries</button>`}
      </div>` : html`<div class="st-edge">The start of its transcript</div>`}
      ${t.error ? html`<${ErrorBox} error=${t.error} compact />` : null}
      <${StreamItems} items=${items} results=${results} consumed=${consumed} view=${view} lead=${lead} who=${who}
        toggles=${toggles} onToggle=${onToggle} openFromSeq=${openFromSeq} pendingSeq=${pendingSeq} />
      ${!anyShown && view !== 'all' && !liveShown ? html`<p class="st-empty">${EMPTY_VIEW[view]}
        ${' '}<button type="button" class="link-btn" onClick=${() => changeView('all')}>Show everything</button></p>` : null}
      ${view === 'all' || view === 'tools' ? html`<${LiveRuns} agentId=${agentId} />` : null}
      <${LiveTurn} live=${live} view=${view} lead=${lead} />
      ${running && !streaming ? html`<div class="st-row st-live st-working" role="status">
        <span class="st-when st-live-tag">live</span>
        <div class="st-blocks"><span class="st-working-text"><span class="crew-dot is-running is-pulsing" aria-hidden="true"></span>
          ${agent.activity || 'working'}…</span></div>
      </div>` : null}
      ${retired && (view === 'all' || view === 'messages') ? html`<div class="st-row st-testament">
        <time class="st-when" title=${fullTime(agent.retired_at)}>${agent.retired_at ? 'retired' : ''}</time>
        <div class="st-blocks">
          ${testament ? html`<div class="st-msg st-out">
            <div class="st-msg-head"><span class="st-arrow" aria-hidden="true">→</span><span class="st-msg-what">Its testament</span>
              <span class="st-msg-who">the handover note it left${heir ? html` for <${AgentLink} agent=${heir} class="role-text" />` : ''}</span></div>
            <${Clamp} height=${360}><${Markdown} text=${testament} class="md-compact" /><//>
          </div>` : testamentKnown ? html`<p class="st-empty">It handed over without leaving a testament.</p>` : null}
          <p class="st-end">This is where ${agent.name}'s transcript ends. It has retired, so this is history: nothing more will be added.</p>
        </div>
      </div>` : null}
    </div>`;
  }

  return html`<section class="stream" aria-label=${`${agent.name}: live stream`}>
    <div class="stream-bar">
      <${Segmented} options=${STREAM_VIEWS} value=${view} onChange=${changeView} label="What to show in the stream" size="sm" />
      ${running ? html`<span class="stream-live"><span class="crew-dot is-running is-pulsing" aria-hidden="true"></span> live</span>` : null}
    </div>
    <div class="stream-wrap">
      <div class="stream-scroll" ref=${ref} onScroll=${handleScroll} role="log" aria-label="Transcript" tabindex="0">${body}</div>
      ${!atBottom ? html`<button type="button" class="jump-pill stream-jump" onClick=${() => toBottom(true)}>
        <${Icon} name="arrow-down" size=${13} /> Jump to latest${fresh ? html` <span class="stream-jump-n">${fresh} new</span>` : null}</button>` : null}
    </div>
  </section>`;
}
