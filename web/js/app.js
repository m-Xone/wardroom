// Wardroom web app entry: shell (nav rail), router and boot sequence.
import { html, render, useEffect, useErrorBoundary } from './lib/preact.js';
import { Icon } from './lib/icons.js';
import { installCopyHandler } from './lib/markdown.js';
import { useTheme } from './lib/theme.js';
import { actions, connect, useStore } from './store.js';
import { links, useRoute } from './router.js';
import { OverlayHost } from './components/overlays.js';
import { Button, cx } from './components/ui.js';
import { ThreadsPage } from './pages/threads.js';
import { ActivityThreadPage } from './pages/activity-thread.js';
import { ActivityGlobalPage } from './pages/activity-global.js';
import { AgentPage } from './pages/agent.js';
import { FeedPage } from './pages/feed.js';
import { LineagePage } from './pages/lineage.js';
import { MemoryPage } from './pages/memory.js';
import { AppsPage } from './pages/apps.js';
import { SettingsPage } from './pages/settings.js';

const NAV = [
  { id: 'threads', label: 'Threads', icon: 'threads', href: links.home() },
  { id: 'activity', label: 'Activity', icon: 'activity', href: links.activity() },
  { id: 'feed', label: 'Feed', icon: 'feed', href: links.feed() },
  { id: 'memory', label: 'Memory', icon: 'memory', href: links.memory() },
  { id: 'lineage', label: 'Lineage', icon: 'lineage', href: links.lineage() },
  { id: 'apps', label: 'Apps', icon: 'apps', href: links.apps() },
  { id: 'settings', label: 'Settings', icon: 'settings', href: links.settings() },
];

function systemStatus(conn, settings, settingsError) {
  const notes = [];
  let tone = 'ok';
  if (conn === 'down') { tone = 'err'; notes.push('Live connection lost, retrying'); }
  else if (conn === 'connecting') { tone = 'warn'; notes.push('Connecting to live stream'); }
  if (settingsError && !settings) { tone = 'err'; notes.push('Server unreachable'); }
  if (settings) {
    if (settings.llm && settings.llm.mode === 'live' && settings.llm.api_key && !settings.llm.api_key.present) {
      if (tone === 'ok') tone = 'warn';
      notes.push('No API key configured');
    }
    const sandbox = settings.sandbox;
    if (sandbox && (sandbox.mode === 'off' || sandbox.available === false)) {
      if (tone === 'ok') tone = 'warn';
      notes.push('Code execution unavailable');
    } else if (sandbox && sandbox.reduced === true) {
      // A calm note, not a warning: agents still run code, at a weaker isolation tier than gVisor (see Settings).
      notes.push('Sandbox isolation reduced');
    }
  }
  if (!notes.length) notes.push('All systems normal');
  return { tone, text: notes.join(' · ') };
}

function Rail({ route }) {
  const conn = useStore((s) => s.conn);
  const settings = useStore((s) => s.settings);
  const settingsError = useStore((s) => s.settingsError);
  const unread = useStore((s) => {
    let n = 0;
    for (const t of Object.values(s.threads)) if (!t.archived) n += t.unread || 0;
    return n;
  });
  const running = useStore((s) => {
    let n = 0;
    for (const a of Object.values(s.agents)) if (a.status === 'running') n++;
    return n;
  });
  const theme = useTheme();
  const status = systemStatus(conn, settings, settingsError);
  const mode = settings && settings.llm ? settings.llm.mode : null;
  const version = settings && settings.version ? ` · v${settings.version}` : '';

  const current = route.page === 'agent' ? 'activity' : route.page;   // an agent's page belongs to Activity

  return html`<nav class="rail" aria-label="Primary">
    <a class="rail-brand" href=${links.home()} aria-label="Wardroom, go to threads" title="Wardroom">
      <svg width="26" height="26" viewBox="0 0 32 32" aria-hidden="true">
        <rect width="32" height="32" rx="8" fill="var(--accent)" />
        <path d="M8.2 11.4H17q7 0 10.2 4.6Q24 20.6 17 20.6H8.2q-2.2 0-2.2-2.200v-4.800q0-2.200 2.200-2.200Z" fill="var(--accent-fg)"/>
        <g fill="var(--accent-fg)"><circle cx="10.4" cy="8.200" r="1.550"/><circle cx="16.2" cy="8.200" r="1.550"/><circle cx="21.6" cy="9.500" r="1.550"/>
          <circle cx="10.4" cy="23.8" r="1.550"/><circle cx="16.2" cy="23.8" r="1.550"/><circle cx="21.6" cy="22.5" r="1.550"/></g>
      </svg>
    </a>
    <ul class="rail-nav">
      ${NAV.map((n) => html`<li key=${n.id}>
        <a class=${cx('rail-link', current === n.id && 'is-active')} href=${n.href}
          aria-current=${current === n.id ? 'page' : null} title=${n.label}>
          <span class="rail-icon">
            <${Icon} name=${n.icon} size=${20} />
            ${n.id === 'threads' && unread > 0 ? html`<span class="rail-badge" aria-label=${`${unread} unread`}>${unread > 99 ? '99+' : unread}</span>` : null}
            ${n.id === 'activity' && running > 0 ? html`<span class="rail-badge rail-badge-live" aria-label=${`${running} agents running`}>${running}</span>` : null}
          </span>
          <span class="rail-label">${n.label}</span>
        </a>
      </li>`)}
    </ul>
    <div class="rail-foot">
      ${mode ? html`<a href=${links.settings()} class=${cx('mode-badge', mode === 'live' ? 'is-live' : 'is-mock')}
        title=${mode === 'mock' ? 'LLM mode: mock (scripted offline provider)' : `LLM mode: ${mode}`}>${mode}</a>` : null}
      <a href=${links.settings()} class="rail-status" title=${status.text + version} aria-label=${'System status: ' + status.text}>
        <span class=${cx('status-dot', `tone-${status.tone}`, status.tone !== 'ok' && 'is-pulsing')}></span>
      </a>
      <button type="button" class="icon-btn rail-theme" aria-label=${theme.resolved === 'dark' ? 'Switch to light theme' : 'Switch to dark theme'}
        title=${theme.resolved === 'dark' ? 'Switch to light theme' : 'Switch to dark theme'}
        onClick=${() => theme.setPref(theme.resolved === 'dark' ? 'light' : 'dark')}>
        <${Icon} name=${theme.resolved === 'dark' ? 'sun' : 'moon'} size=${17} />
      </button>
    </div>
  </nav>`;
}

function PageBoundary({ route, children }) {
  const [error, reset] = useErrorBoundary((e) => console.error(e));
  useEffect(() => { if (error) reset(); }, [route.page, route.threadId, route.agentId, route.role]);
  if (error) {
    return html`<div class="page-crash" role="alert">
      <div class="state-title">This view hit an unexpected error</div>
      <pre class="pre">${String((error && error.message) || error)}</pre>
      <div class="row"><${Button} onClick=${reset}>Try again<//><${Button} variant="ghost" onClick=${() => location.reload()}>Reload app<//></div>
    </div>`;
  }
  return children;
}

function Page({ route }) {
  switch (route.page) {
    case 'activity':
      return route.threadId
        ? html`<${ActivityThreadPage} key=${route.threadId} threadId=${route.threadId} query=${route.query} />`
        : html`<${ActivityGlobalPage} />`;
    case 'agent': return html`<${AgentPage} key=${route.agentId} agentId=${route.agentId} query=${route.query} />`;
    case 'feed': return html`<${FeedPage} threadId=${route.threadId} query=${route.query} />`;
    case 'lineage': return html`<${LineagePage} role=${route.role} query=${route.query} />`;
    case 'memory': return html`<${MemoryPage} query=${route.query} />`;
    case 'apps': return html`<${AppsPage} />`;
    case 'settings': return html`<${SettingsPage} />`;
    default: return html`<${ThreadsPage} threadId=${route.threadId} isNew=${!!route.isNew} />`;
  }
}

function App() {
  const route = useRoute();
  const conn = useStore((s) => s.conn);
  const epoch = useStore((s) => s.epoch);

  useEffect(() => {
    actions.loadSettings();
    actions.loadThreads(false);
  }, [epoch]);

  useEffect(() => {
    const names = { threads: 'Threads', activity: 'Activity', agent: 'Agent', feed: 'Feed', memory: 'Memory', lineage: 'Lineage',
      apps: 'Apps', settings: 'Settings' };
    document.title = `${names[route.page] || 'Wardroom'} · Wardroom`;
  }, [route.page]);

  return html`<div class="shell">
    <button type="button" class="skip-link" onClick=${() => { const m = document.getElementById('main'); if (m) m.focus(); }}>Skip to content</button>
    <${Rail} route=${route} />
    <main class="main" id="main" tabindex="-1">
      ${conn === 'down' ? html`<div class="conn-banner" role="status">
        <${Icon} name="alert" size=${14} /> Live connection lost. Reconnecting; what you see may be stale.
      </div>` : null}
      <${PageBoundary} route=${route}><${Page} route=${route} /><//>
    </main>
    <${OverlayHost} />
  </div>`;
}

installCopyHandler();
connect();
const root = document.getElementById('app');
root.textContent = '';
render(html`<${App} />`, root);
