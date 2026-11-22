// Threads page: thread list | conversation | details panel.
import { html, useEffect, useState } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { useMediaQuery, useStored } from '../lib/hooks.js';
import { plural } from '../lib/format.js';
import { api } from '../api.js';
import { actions, useStore } from '../store.js';
import { links, navigate } from '../router.js';
import { Button, Empty, ErrorBox, IconButton, Loading, StatusPill, cx } from '../components/ui.js';
import { openMenu, toast } from '../components/overlays.js';
import { ThreadList, threadMenuItems } from '../components/thread-list.js';
import { Conversation } from '../components/conversation.js';
import { Composer } from '../components/composer.js';
import { ThreadPanel } from '../components/thread-panel.js';

function NewThread({ onOpenList, narrow }) {
  const [sending, setSending] = useState(false);
  const settings = useStore((s) => s.settings);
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
  return html`<section class="conv-col">
    <header class="conv-head">
      ${narrow ? html`<${IconButton} icon="menu" label="Show threads" onClick=${onOpenList} />` : null}
      <h2 class="conv-title">New thread</h2>
    </header>
    <div class="new-thread">
      <div class="new-thread-inner">
        <h1 class="new-thread-title">What should we work on?</h1>
        <p class="new-thread-sub">Your first message opens a thread with its own lead agent. Ask a question, or describe real work
          and the lead will hand a mission to the director, who plans it and staffs a crew.</p>
        ${noKey ? html`<div class="new-thread-warn"><${Icon} name="key" size=${14} /> No API key is configured yet.
          <a href=${links.settings()}>Add one in Settings</a></div>` : null}
        <${Composer} draftKey="new" placeholder="Describe what you need" sending=${sending} onSend=${create} autoFocus />
      </div>
    </div>
  </section>`;
}

function ThreadView({ threadId, narrow, onOpenList, panelOpen, setPanelOpen, overlayPanel }) {
  const thread = useStore((s) => s.threads[threadId]);
  const threadsLoaded = useStore((s) => s.threadsLoaded);
  const epoch = useStore((s) => s.epoch);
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
      api.markRead(threadId).catch(() => {});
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
  if (thread.active_agents > 0) meta.push(plural(thread.active_agents, 'agent') + ' active');
  if (thread.open_missions > 0) meta.push(plural(thread.open_missions, 'open mission'));

  return html`
    <section class="conv-col">
      <header class="conv-head">
        ${narrow ? html`<${IconButton} icon="menu" label="Show threads" onClick=${onOpenList} />` : null}
        <div class="conv-head-main">
          <h2 class="conv-title truncate" title=${thread.title}>${thread.title || 'Untitled thread'}</h2>
          <div class="conv-sub">
            ${thread.state && thread.state !== 'idle' ? html`<${StatusPill} status=${thread.state} />` : null}
            ${thread.archived ? html`<span class="badge tone-neutral">archived</span>` : null}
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
  useEffect(() => {
    if (!listOpen) return undefined;
    const onKey = (e) => { if (e.key === 'Escape') setListOpen(false); };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [listOpen]);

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
