// Channels: "All", then one per thread, most recently active first. A quiet dot marks a thread whose agents
// are working. On narrow screens the same list sits behind a switcher.
import { html, useMemo } from '../../lib/preact.js';
import { Icon } from '../../lib/icons.js';
import { links, navigate } from '../../router.js';
import { openMenu } from '../../components/overlays.js';
import { cx } from '../../components/ui.js';

/** Threads as channels: not archived (unless it is the one being read), most recently active first. */
export function useChannels(threads, activeId) {
  return useMemo(() => Object.values(threads)
    .filter((t) => !t.archived || t.id === activeId)
    .sort((a, b) => String(b.updated_at || '').localeCompare(String(a.updated_at || ''))), [threads, activeId]);
}

function hint(t) {
  if (t.open_questions > 0) return 'has a question for you';
  if (t.state === 'working') return 'agents are working';
  if (t.state === 'waiting') return 'a mission is open';
  return '';
}

export function ChannelList({ channels, activeId, filter }) {
  const query = filter && filter !== 'everything' ? { filter } : null;
  return html`<nav class="feed-channels" aria-label="Channels">
    <h2 class="part-label">Channels</h2>
    <ul class="channel-list">
      <li><a class=${cx('channel', !activeId && 'is-active')} href=${links.feed(null, query)} aria-current=${!activeId ? 'page' : null}>
        <span class="channel-mark" aria-hidden="true"><${Icon} name="feed" size=${14} /></span>
        <span class="channel-name truncate">All</span>
      </a></li>
      ${channels.map((t) => html`<li key=${t.id}>
        <a class=${cx('channel', activeId === t.id && 'is-active', t.open_questions > 0 && 'is-asking')} href=${links.feed(t.id, query)}
          aria-current=${activeId === t.id ? 'page' : null} title=${hint(t) ? `${t.title}: ${hint(t)}` : t.title}>
          <span class="channel-mark" aria-hidden="true">#</span>
          <span class="channel-name truncate">${t.title || 'Untitled thread'}</span>
          ${t.state === 'working' ? html`<span class="channel-live is-pulsing" role="img" aria-label="agents are working"></span>` : null}
          ${t.open_questions > 0 ? html`<span class="channel-note">asks you</span>` : null}
        </a>
      </li>`)}
    </ul>
    ${!channels.length ? html`<p class="channel-empty">Every thread becomes a channel here.</p>` : null}
  </nav>`;
}

/** The narrow layout's way to the same list: the current channel's name, which opens a menu of the others. */
export function ChannelSwitcher({ channels, activeId, title, filter }) {
  const query = filter && filter !== 'everything' ? { filter } : null;
  const open = (e) => openMenu(e.currentTarget, [
    { label: 'All', icon: 'feed', checked: !activeId, onSelect: () => navigate(links.feed(null, query)) },
    ...(channels.length ? ['sep'] : []),
    ...channels.map((t) => ({ label: `# ${t.title || 'Untitled thread'}${t.state === 'working' ? '  (working)' : ''}`,
      checked: activeId === t.id, onSelect: () => navigate(links.feed(t.id, query)) })),
  ], { align: 'start' });
  return html`<button type="button" class="feed-switch" aria-haspopup="menu" aria-label=${`Channel: ${title}. Switch channel`} onClick=${open}>
    <span class="truncate">${title}</span><${Icon} name="chevron-down" size=${15} />
  </button>`;
}
