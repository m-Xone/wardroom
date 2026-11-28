// Posting from the feed: the channel composer (plain text goes to the lead, a message that opens with an
// @mention goes straight to that agent) and the reply box under a post.
import { html, useEffect, useMemo, useRef, useState } from '../../lib/preact.js';
import { Icon } from '../../lib/icons.js';
import { agentHandle, roleLabel, sortAgents } from '../../lib/format.js';
import { useAutoGrow } from '../../lib/hooks.js';
import { lsGet, lsSet } from '../../lib/storage.js';
import { api } from '../../api.js';
import { useStore } from '../../store.js';
import { attempt } from '../../components/overlays.js';
import { AgentAvatar, Spinner, cx } from '../../components/ui.js';

/** The agents of a thread that can still be written to (not retired), the lead first. */
export function useChannelAgents(threadId) {
  const agents = useStore((s) => s.agents);
  return useMemo(() => sortAgents(Object.values(agents).filter((a) => a.thread_id === threadId && a.status !== 'retired')),
    [agents, threadId]);
}

/** "@engineer-2 please rerun" → {agent, text: "please rerun"} when the text opens with a living agent's handle. */
export function leadingMention(text, agents) {
  const m = /^\s*(@[a-z0-9-]+)[\s,:]*/i.exec(text);
  if (!m) return null;
  const agent = agents.find((a) => agentHandle(a.name) === m[1].toLowerCase());
  return agent ? { agent, text: text.slice(m[0].length).trim() } : null;
}

/** The @word being typed at the caret, if any: where it starts and what has been typed of it. */
function mentionAt(text, caret) {
  const m = /(^|\s)@([a-z0-9-]*)$/i.exec(text.slice(0, caret));
  return m ? { start: caret - m[2].length - 1, query: m[2].toLowerCase() } : null;
}

function stateWord(a) {
  return a.status === 'running' ? (a.activity || 'working') : a.status === 'idle' ? '' : a.status;
}

export function FeedComposer({ thread, onSent }) {
  const draftKey = 'feed.draft.' + thread.id;
  const [text, setText] = useState(() => lsGet(draftKey, ''));
  const [sending, setSending] = useState(false);
  const [mention, setMention] = useState(null);
  const [index, setIndex] = useState(0);
  const agents = useChannelAgents(thread.id);
  const ref = useAutoGrow(text, 220);
  const title = thread.title || 'Untitled thread';

  useEffect(() => { setText(lsGet(draftKey, '')); setMention(null); }, [draftKey]);

  const update = (value) => { setText(value); lsSet(draftKey, value); };
  // What has been typed matches the start of a handle, or of any word of a name ("re" finds Researcher and Reviewer).
  const matches = mention ? agents.filter((a) => agentHandle(a.name).slice(1).startsWith(mention.query)
    || a.name.toLowerCase().split(/[\s-]+/).some((word) => word.startsWith(mention.query))).slice(0, 8) : [];
  const open = matches.length > 0;
  const to = leadingMention(text, agents);
  const direct = to && to.agent.role !== 'lead' ? to.agent : null;

  const pick = (agent) => {
    const el = ref.current;
    const caret = el ? el.selectionStart : text.length;
    const handle = agentHandle(agent.name) + ' ';
    const next = text.slice(0, mention.start) + handle + text.slice(caret);
    update(next);
    setMention(null);
    requestAnimationFrame(() => {
      if (!el) return;
      el.focus();
      el.selectionStart = el.selectionEnd = mention.start + handle.length;
    });
  };

  const send = async () => {
    const body = text.trim();
    if (!body || sending || (to && !to.text)) return;
    setSending(true);
    const ok = await attempt(() => (direct ? api.messageAgent(direct.id, to.text) : api.postMessage(thread.id, to ? to.text : body)));
    setSending(false);
    if (ok !== undefined) {
      update('');
      if (onSent) onSent();
    }
    if (ref.current) ref.current.focus();
  };

  const onInput = (e) => {
    update(e.target.value);
    setMention(mentionAt(e.target.value, e.target.selectionStart));
    setIndex(0);
  };

  const onKey = (e) => {
    if (open) {
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        setIndex((i) => (i + (e.key === 'ArrowDown' ? 1 : matches.length - 1)) % matches.length);
        return;
      }
      if (e.key === 'Enter' || e.key === 'Tab') { e.preventDefault(); pick(matches[Math.min(index, matches.length - 1)]); return; }
      if (e.key === 'Escape') { e.preventDefault(); setMention(null); return; }
    }
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.keyCode !== 229) { e.preventDefault(); send(); }
  };

  const goes = to && !to.text ? `Say something to ${to.agent.name}.`
    : direct ? `Goes straight to ${direct.name}, not through the lead.`
    : 'Goes to the lead. Type @ to write to one agent directly.';

  return html`<div class="feed-composer">
    <div class=${cx('composer-box', sending && 'is-sending')}>
      <textarea ref=${ref} class="composer-input" rows="1" placeholder=${`Message #${title}`} aria-label=${`Message ${title}`}
        value=${text} disabled=${sending} onInput=${onInput} onKeyDown=${onKey} onBlur=${() => setTimeout(() => setMention(null), 120)}
        onClick=${(e) => setMention(mentionAt(e.target.value, e.target.selectionStart))}
        role="combobox" aria-autocomplete="list" aria-expanded=${String(open)} aria-controls="feed-mentions"
        aria-activedescendant=${open ? `feed-mention-${Math.min(index, matches.length - 1)}` : null}></textarea>
      <div class="composer-actions">
        <button type="button" class="composer-btn composer-send" disabled=${!text.trim() || sending || !!(to && !to.text)} onClick=${send}
          aria-label="Post" title="Post (Enter)">
          ${sending ? html`<${Spinner} size=${14} />` : html`<${Icon} name="send" size=${16} />`}
        </button>
      </div>
    </div>
    ${open ? html`<ul class="mention-menu" id="feed-mentions" role="listbox" aria-label="Agents in this thread">
      ${matches.map((a, i) => html`<li key=${a.id} id=${`feed-mention-${i}`} role="option" aria-selected=${String(i === index)}
        class=${cx('mention-item', i === index && 'is-active')} onMouseDown=${(e) => { e.preventDefault(); pick(a); }}
        onMouseEnter=${() => setIndex(i)}>
        <${AgentAvatar} agent=${a} size=${22} />
        <span class="mention-name">${a.name}</span>
        <span class="mention-handle">${agentHandle(a.name)}</span>
        <span class="mention-state truncate">${stateWord(a) || roleLabel(a.role)}</span>
      </li>`)}
    </ul>` : null}
    <p class="feed-composer-hint">${goes}</p>
  </div>`;
}

/** Who a reply to this post is sent to: its author, or the lead for the lead's posts, yours and the system's. */
export function replyTarget(post) {
  const a = post.author || {};
  if (a.kind === 'agent' && a.agent_id && a.role !== 'lead') return { agentId: a.agent_id, name: a.name, retired: a.status === 'retired' };
  if (a.kind === 'user') {
    const to = (post.to || []).find((t) => t.agent_id && t.role !== 'lead');
    if (to) return { agentId: to.agent_id, name: to.name };
  }
  return { agentId: null, name: a.kind === 'agent' && a.role === 'lead' ? a.name : 'the lead' };
}

export function ReplyBox({ post, onDone }) {
  const [text, setText] = useState('');
  const [sending, setSending] = useState(false);
  const ref = useAutoGrow(text, 180);
  const target = replyTarget(post);
  useEffect(() => { if (ref.current) ref.current.focus(); }, []);

  const send = async () => {
    const body = text.trim();
    if (!body || sending) return;
    setSending(true);
    const ok = await attempt(() => (target.agentId ? api.replyToAgent(target.agentId, body, post.id)
      : api.replyToThread(post.thread_id, body, post.id)));
    setSending(false);
    if (ok !== undefined) onDone(true);
  };
  const onKey = (e) => {
    if (e.key === 'Escape') { e.preventDefault(); onDone(false); }
    else if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.keyCode !== 229) { e.preventDefault(); send(); }
  };
  const note = target.retired ? `${target.name} has retired; this goes to whoever holds its seat now.`
    : target.agentId ? `Goes straight to ${target.name}.` : 'Goes to the lead as a message in this thread.';

  return html`<div class="post-reply">
    <div class=${cx('composer-box', sending && 'is-sending')}>
      <textarea ref=${ref} class="composer-input" rows="1" value=${text} disabled=${sending} placeholder=${`Reply to ${target.name}`}
        aria-label=${`Reply to ${target.name}`} onInput=${(e) => setText(e.target.value)} onKeyDown=${onKey}></textarea>
      <div class="composer-actions">
        <button type="button" class="btn btn-ghost btn-sm" onClick=${() => onDone(false)}>Cancel</button>
        <button type="button" class="composer-btn composer-send" disabled=${!text.trim() || sending} onClick=${send}
          aria-label="Send reply" title="Send (Enter)">
          ${sending ? html`<${Spinner} size=${14} />` : html`<${Icon} name="send" size=${16} />`}
        </button>
      </div>
    </div>
    <p class="feed-composer-hint">${note}</p>
  </div>`;
}
