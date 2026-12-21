// Threads page: thread list | conversation | details panel.
import { html, useEffect, useState } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { useMediaQuery, useStored } from '../lib/hooks.js';
import { plural } from '../lib/format.js';
import { attentionWords, threadAttention } from '../lib/attention.js';
import { noCredential } from '../lib/status.js';
import { api } from '../api.js';
import { actions, useStore } from '../store.js';
import { links, navigate } from '../router.js';
import { Button, Empty, ErrorBox, IconButton, Loading, Select, StatusPill, cx } from '../components/ui.js';
import { attempt, openMenu, toast } from '../components/overlays.js';
import { ThreadList, threadMenuItems } from '../components/thread-list.js';
import { Conversation } from '../components/conversation.js';
import { Composer } from '../components/composer.js';
import { ThreadPanel } from '../components/thread-panel.js';
import { sharedNamespaces, useMe, useSharedNamespace } from '../lib/namespaces.js';

const MOD = /Mac|iPhone|iPad/.test(navigator.platform || '') ? '⌘' : 'Ctrl+';

// What a first message could be, and what each one shows off. Clicking one puts it in the box; nothing is sent.
// (The offline mock model is scripted: it sends one specialist only for a message that starts with "quick:".)
const tries = (mock) => [
  ['What can you do, and how do you work?', 'The lead answers.'],
  [`${mock ? 'quick: write' : 'Write'} a script that renames my photos by the date they were taken`, 'One specialist does it.'],
  ['Research the options for a personal budgeting app, build a small prototype and write up what you recommend',
    'A crew does it, led by a director.'],
];

const MAP = [
  ['Threads', links.home(), 'Your conversations, and which ones need you.'],
  ['Goals', links.goals(), 'Things too big for one crew, and who is doing which part.'],
  ['Activity', links.activity(), 'Who is working, on what, and today’s cost.'],
  ['Feed', links.feed(), 'What agents say to each other. You can reply.'],
  ['Memory', links.memory(), 'Facts about you, project notes and lessons.'],
  ['Lineage', links.lineage(), 'How lessons pass between agents of the same role.'],
  ['Apps', links.apps(), 'Web apps your agents deploy.'],
  ['Settings', links.settings(), 'Model access, spending, sandbox and network.'],
];

function NewThread({ onOpenList, narrow }) {
  const [sending, setSending] = useState(false);
  const [seed, setSeed] = useState(null);
  const shared = useStore(sharedNamespaces);
  const [chosen, setChosen] = useStored('thread.namespace', '');
  const namespace = shared.some((n) => n.id === chosen) ? chosen : '';
  const settings = useStore((s) => s.settings);
  // A brand-new install: no thread exists, archived or not. The page then explains itself; afterwards it is just the composer.
  const none = useStore((s) => s.threadsLoaded && !s.threadsError && Object.keys(s.threads).length === 0);
  const archivedKnown = useStore((s) => s.archivedLoaded);
  useEffect(() => { if (none && !archivedKnown) actions.loadThreads(true); }, [none, archivedKnown]);    // archived threads count as "not new"
  const firstRun = none && archivedKnown;
  const create = async (content) => {
    setSending(true);
    try {
      const t = await api.createThread({ message: content, namespace_id: namespace || undefined });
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
  const noKey = noCredential(settings);
  const ownKey = !!(settings && settings.own_key) && (settings.own_key.required || (settings.user && settings.user.role !== 'admin'));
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
        <p class="new-thread-sub">${firstRun ? html`Tell a <strong>lead</strong> agent what you need. It answers directly, or puts a specialist or a whole crew on it.`
          : `Ask a question or hand over a job, big or small.`}</p>
        ${noKey ? html`<div class="new-thread-warn"><${Icon} name="key" size=${14} /> Agents cannot run yet: Wardroom has no access to a model.
          <a href=${links.settings(ownKey ? 'own-key' : 'access')}>${ownKey ? 'Save an API key of your own in Settings' : 'Sign in or add a key in Settings'}</a></div>` : null}
        <${Composer} draftKey="new" placeholder=${firstRun ? 'Describe what you need' : 'Describe what you need'}
          sending=${sending} onSend=${create} autoFocus seed=${seed} />
        ${shared.length ? html`<label class="ns-pick"><span>In</span>
          <${Select} value=${namespace} onChange=${setChosen} aria-label="Namespace of the new thread"
            options=${[{ value: '', label: 'Private, only you' }, ...shared.map((n) => ({ value: n.id, label: n.name }))]} />
          <span class="muted">${namespace ? 'Its members can read and write here, and its agents can work together.' : ''}</span></label>` : null}
        ${firstRun ? html`
          <div class="first-part">
            <h4 class="part-label">Something to try</h4>
            <ul class="first-tries">
              ${tries(mock).map(([text, why]) => html`<li key=${text}>
                <button type="button" class="first-try" onClick=${() => setSeed({ text, n: Date.now() })}>${text}</button>
                <span class="first-why">${why}</span>
              </li>`)}
            </ul>
            ${mock ? html`<p class="first-note">Running on the offline mock model: agents’ answers are scripted.</p>` : null}
            ${noCode && !mock ? html`<p class="first-note">Agents cannot run code on this machine yet. Everything else works.
              <a href=${links.settings('sandbox')}> See what to install</a>.</p>` : null}
          </div>
          <div class="first-part">
            <h4 class="part-label">Find your way around</h4>
            <dl class="first-map">
              ${MAP.map(([name, href, what]) => html`<div key=${name} class="first-map-row"><dt><a href=${href}>${name}</a></dt><dd>${what}</dd></div>`)}
            </dl>
            <p class="first-note"><kbd class="kbd">${MOD}K</kbd> to jump anywhere, <kbd class="kbd">?</kbd> for all shortcuts.</p>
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
  const ns = useSharedNamespace(thread ? thread.namespace_id : null);
  const me = useMe();
  const goal = useStore((s) => Object.values(s.goals || {}).find((g) => g.thread_id === threadId || g.parts.some((p) => p.thread_id === threadId)) || null);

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
  if (ns) meta.push(thread.owner && thread.owner.id !== me && !thread.owner.left ? `${ns.name}, started by ${thread.owner.name}` : ns.name);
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
            ${goal ? html`<a class="conv-meta truncate" href=${links.goals(goal.id)}>${goal.thread_id === threadId ? 'Coordinates a goal' : `Part of the goal “${goal.title}”`}</a>` : null}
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
      ${thread.owner && thread.owner.left ? html`<div class="conn-banner" role="status">Whoever started this thread has left ${ns ? ns.name : 'the namespace'}, so its agents are paused.
        <button type="button" class="link-btn" onClick=${async () => { const t = await attempt(() => api.takeThread(thread.id), 'The thread is yours now'); if (t && t.id) actions.upsertThread(t); }}>Take it over</button>
        Its costs will then count against your limits.</div>` : null}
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
