// Threads page: thread list | conversation | details panel.
import { html, useEffect, useState } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { useMediaQuery, useStored } from '../lib/hooks.js';
import { plural } from '../lib/format.js';
import { attentionWords, threadAttention } from '../lib/attention.js';
import { api } from '../api.js';
import { actions, useStore } from '../store.js';
import { links, navigate } from '../router.js';
import { Button, Empty, ErrorBox, IconButton, Loading, StatusPill, cx } from '../components/ui.js';
import { openMenu, toast } from '../components/overlays.js';
import { ThreadList, threadMenuItems } from '../components/thread-list.js';
import { Conversation } from '../components/conversation.js';
import { Composer } from '../components/composer.js';
import { ThreadPanel } from '../components/thread-panel.js';

const MOD = /Mac|iPhone|iPad/.test(navigator.platform || '') ? '⌘' : 'Ctrl+';

// What a first message could be, and what each one shows off. Clicking one puts it in the box; nothing is sent.
// (The offline mock model is scripted: it sends one specialist only for a message that starts with "quick:".)
const tries = (mock) => [
  ['What can you do, and how do you work?', 'A question: the lead answers it itself.'],
  [`${mock ? 'quick: write' : 'Write'} a script that renames my photos by the date they were taken`, 'A well-defined job: one specialist does it and reports back.'],
  ['Research the options for a personal budgeting app, build a small prototype and write up what you recommend',
    'Real work: a director plans it, a crew does it, an inspector checks the result.'],
];

const MAP = [
  ['Threads', links.home(), 'Your conversations. Each row says what its agents are doing and whether it needs you.'],
  ['Activity', links.activity(), 'Who is working right now, on what, and what today has cost. Open a thread’s mission control from here to watch a crew.'],
  ['Feed', links.feed(), 'What the agents say to each other, as a timeline you can read and reply in.'],
  ['Memory', links.memory(), 'What agents are told when they start: facts about you, project notes, and the lessons each role has learned.'],
  ['Lineage', links.lineage(), 'Agents of one role form a family. Each generation inherits the last one’s lessons.'],
  ['Apps', links.apps(), 'Web apps your agents build and deploy, with their logs and releases.'],
  ['Settings', links.settings(), 'Model access, spending limits, the sandbox agents run code in, and what it may reach on the network.'],
];

function NewThread({ onOpenList, narrow }) {
  const [sending, setSending] = useState(false);
  const [seed, setSeed] = useState(null);
  const settings = useStore((s) => s.settings);
  // A brand-new install: no thread exists, archived or not. The page then explains itself; afterwards it is just the composer.
  const none = useStore((s) => s.threadsLoaded && !s.threadsError && Object.keys(s.threads).length === 0);
  const archivedKnown = useStore((s) => s.archivedLoaded);
  useEffect(() => { if (none && !archivedKnown) actions.loadThreads(true); }, [none, archivedKnown]);    // archived threads count as "not new"
  const firstRun = none && archivedKnown;
  const create = async (content) => {
    setSending(true);
    try {
      const t = await api.createThread({ message: content });
      actions.upsertThread(t);
      navigate(links.thread(t.id));
      return true;
    } catch (e) {
      toast(e.message, 'error');
      return false;
    } finally {
      setSending(false);
    }
  };
  const noKey = settings && settings.llm && settings.llm.mode === 'live' && settings.llm.api_key && !settings.llm.api_key.present;
  const mock = settings && settings.llm && settings.llm.mode === 'mock';
  const noCode = settings && settings.sandbox && (settings.sandbox.mode === 'off' || settings.sandbox.available === false);
  return html`<section class="conv-col">
    <header class="conv-head">
      ${narrow ? html`<${IconButton} icon="menu" label="Show threads" onClick=${onOpenList} />` : null}
      <h2 class="conv-title">New thread</h2>
    </header>
    <div class=${cx('new-thread', firstRun && 'is-first')}>
      <div class="new-thread-inner">
        <h3 class="new-thread-title">${firstRun ? 'Welcome to Wardroom' : 'What should we work on?'}</h3>
        <p class="new-thread-sub">${firstRun ? html`Wardroom is a team of AI agents that works for you. You talk to one of them, a <strong>lead</strong>,
            in a thread. It answers what it can itself; for real work it sends one specialist, or commissions a crew under a director, and
            brings you the result. A crew’s report is checked by an independent inspector before you get it.`
          : `Your first message opens a thread with its own lead agent. Ask a question, or describe real work: the lead sends one
            specialist for a well-defined job, or commissions a crew under a director for anything larger.`}</p>
        ${noKey ? html`<div class="new-thread-warn"><${Icon} name="key" size=${14} /> Agents cannot run yet: Wardroom has no access to a model.
          <a href=${links.settings('access')}>Sign in or add a key in Settings</a></div>` : null}
        <${Composer} draftKey="new" placeholder=${firstRun ? 'Say what you need, in your own words' : 'Describe what you need'}
          sending=${sending} onSend=${create} autoFocus seed=${seed} />
        ${firstRun ? html`
          <div class="first-part">
            <h4 class="part-label">Something to try</h4>
            <ul class="first-tries">
              ${tries(mock).map(([text, why]) => html`<li key=${text}>
                <button type="button" class="first-try" onClick=${() => setSeed({ text, n: Date.now() })}>${text}</button>
                <span class="first-why">${why}</span>
              </li>`)}
            </ul>
            ${mock ? html`<p class="first-note">This instance runs on the offline mock model, so what agents say and do is scripted: good for looking
              around, not for real work.</p>` : null}
            ${noCode && !mock ? html`<p class="first-note">Agents cannot run code on this machine yet. Everything else works.
              <a href=${links.settings('sandbox')}> See what to install</a>.</p>` : null}
          </div>
          <div class="first-part">
            <h4 class="part-label">Where things will show up</h4>
            <dl class="first-map">
              ${MAP.map(([name, href, what]) => html`<div key=${name} class="first-map-row"><dt><a href=${href}>${name}</a></dt><dd>${what}</dd></div>`)}
            </dl>
            <p class="first-note">Press <kbd class="kbd">${MOD}K</kbd> anywhere to jump to a thread, an agent or a setting, and <kbd class="kbd">?</kbd> for the other shortcuts.</p>
          </div>` : null}
      </div>
    </div>
  </section>`;
}

function ThreadView({ threadId, narrow, onOpenList, panelOpen, setPanelOpen, overlayPanel }) {
  const thread = useStore((s) => s.threads[threadId]);
  const threadsLoaded = useStore((s) => s.threadsLoaded);
  const epoch = useStore((s) => s.epoch);
  const needs = useStore((s) => threadAttention(s.attention, threadId));
  const [loadError, setLoadError] = useState(null);
  const [missing, setMissing] = useState(null);

  const load = () => {
    setLoadError(null);
    actions.loadMessages(threadId).catch((e) => setLoadError(e));
    actions.loadActivity(threadId);
  };
  useEffect(load, [threadId, epoch]);

  // A thread we do not know (deep link to an archived one, or deleted): ask the server once.
  useEffect(() => {
    setMissing(null);
    if (thread || !threadsLoaded) return;
    actions.loadThread(threadId).catch((e) => setMissing(e));
  }, [threadId, threadsLoaded, !!thread]);

  // Mark read while the thread is open and the tab is visible.
  const unread = thread ? thread.unread : 0;
  useEffect(() => {
    if (!thread || !unread) return undefined;
    const mark = () => {
      if (document.visibilityState !== 'visible') return;
      actions.upsertThread({ ...thread, unread: 0 });
      // reading a thread is what clears "a report was delivered unchecked" from the list of what needs you
      api.markRead(threadId).then(() => actions.touchAttention(0), () => {});
    };
    mark();
    document.addEventListener('visibilitychange', mark);
    return () => document.removeEventListener('visibilitychange', mark);
  }, [threadId, unread, !!thread]);

  if (!thread) {
    return html`<section class="conv-col">
      <header class="conv-head">
        ${narrow ? html`<${IconButton} icon="menu" label="Show threads" onClick=${onOpenList} />` : null}
        <h2 class="conv-title">Thread</h2>
      </header>
      ${missing ? html`<${Empty} icon="threads" title=${missing.status === 404 ? 'Thread not found' : 'Could not open this thread'}
          action=${html`<${Button} onClick=${() => navigate(links.home())}>Back to threads<//>`}>
          ${missing.status === 404 ? 'It may have been deleted.' : missing.message}<//>`
        : html`<${Loading} label="Opening thread…" />`}
    </section>`;
  }

  const meta = [];
  if (thread.active_agents > 0) meta.push(`${plural(thread.active_agents, 'agent')} working`);
  if (thread.open_missions > 0) meta.push(`${plural(thread.open_missions, 'mission')} open`);

  return html`
    <section class="conv-col">
      <header class="conv-head">
        ${narrow ? html`<${IconButton} icon="menu" label="Show threads" onClick=${onOpenList} />` : null}
        <div class="conv-head-main">
          <h2 class="conv-title truncate" title=${thread.title}>${thread.title || 'Untitled thread'}</h2>
          <div class="conv-sub">
            ${needs.map((item) => {
              const w = attentionWords(item);
              // a question is answered right here, in the conversation; everything else is dealt with where the link leads
              return item.kind === 'question' ? html`<span key=${item.id} class="need"><span class="need-dot" aria-hidden="true"></span>${w.label}</span>`
                : html`<a key=${item.id} class="need" href=${w.href} title=${w.text}><span class="need-dot" aria-hidden="true"></span>${w.label}</a>`;
            })}
            ${thread.state === 'working' ? html`<${StatusPill} status=${thread.state} />` : null}
            ${thread.archived ? html`<span class="conv-meta">Archived</span>` : null}
            ${meta.length ? html`<span class="conv-meta truncate">${meta.join(' · ')}</span>` : null}
          </div>
        </div>
        <a class="btn btn-default conv-mc" href=${links.threadActivity(thread.id)} title="Open mission control for this thread">
          <${Icon} name="activity" size=${15} /><span class="btn-label">Mission control</span>
        </a>
        <${IconButton} icon="more" label="Thread actions"
          onClick=${(e) => openMenu(e.currentTarget, threadMenuItems(thread, { isOpen: true }))} />
        <${IconButton} icon="panel" label=${panelOpen ? 'Hide details panel' : 'Show details panel'} active=${panelOpen}
          onClick=${() => setPanelOpen(!panelOpen)} />
      </header>
      <${Conversation} key=${thread.id} thread=${thread} loadError=${loadError} onRetryLoad=${load} />
    </section>
    ${panelOpen ? html`<div class=${cx('tpanel-wrap', overlayPanel && 'is-overlay')}
        onMouseDown=${(e) => { if (overlayPanel && e.target === e.currentTarget) setPanelOpen(false); }}>
        <${ThreadPanel} key=${thread.id} thread=${thread} onClose=${() => setPanelOpen(false)} />
      </div>` : null}`;
}

export function ThreadsPage({ threadId, isNew }) {
  const narrow = useMediaQuery('(max-width: 820px)');
  const overlayPanel = useMediaQuery('(max-width: 1180px)');
  const [listOpen, setListOpen] = useState(false);
  const [panelPref, setPanelPref] = useStored('thread.detailsOpen', false);
  const [panelOverlayOpen, setPanelOverlayOpen] = useState(false);
  const threadCount = useStore((s) => Object.keys(s.threads).length);
  const threadsError = useStore((s) => s.threadsError);

  useEffect(() => { setListOpen(false); setPanelOverlayOpen(false); }, [threadId, isNew]);
  // Escape closes whichever of the two slide-over panels is open (the thread list, or the details panel when it overlays).
  const overlayOpen = listOpen || (overlayPanel && panelOverlayOpen);
  useEffect(() => {
    if (!overlayOpen) return undefined;
    const onKey = (e) => {
      if (e.key !== 'Escape' || e.defaultPrevented || document.querySelector('[role="dialog"][aria-modal="true"], [role="menu"]')) return;
      setListOpen(false);
      setPanelOverlayOpen(false);
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [overlayOpen]);

  // On a narrow screen the bare "#/" route is the thread list itself.
  const listIsPage = narrow && !threadId && !isNew;
  const panelOpen = overlayPanel ? panelOverlayOpen : panelPref;
  const setPanelOpen = overlayPanel ? setPanelOverlayOpen : setPanelPref;

  let centre;
  if (threadId) {
    centre = html`<${ThreadView} threadId=${threadId} narrow=${narrow} onOpenList=${() => setListOpen(true)}
      panelOpen=${panelOpen} setPanelOpen=${setPanelOpen} overlayPanel=${overlayPanel} />`;
  } else if (listIsPage) {
    centre = null;
  } else {
    centre = html`<${NewThread} narrow=${narrow} onOpenList=${() => setListOpen(true)} />`;
  }

  return html`<div class=${cx('threads-page', narrow && 'is-narrow', listIsPage && 'list-is-page', listOpen && 'list-open')}>
    ${narrow && listOpen && !listIsPage ? html`<div class="list-scrim" onMouseDown=${() => setListOpen(false)}></div>` : null}
    <div class="thread-list-col">
      <${ThreadList} activeId=${threadId} onPick=${() => setListOpen(false)} />
    </div>
    ${centre}
  </div>`;
}
