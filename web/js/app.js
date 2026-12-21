// Wardroom web app entry: shell (nav rail), router and boot sequence.
import { html, render, useCallback, useEffect, useErrorBoundary, useRef, useState } from './lib/preact.js';
import { Icon } from './lib/icons.js';
import { installCopyHandler } from './lib/markdown.js';
import { plural } from './lib/format.js';
import { systemStatus } from './lib/status.js';
import { useTheme } from './lib/theme.js';
import { signIn, whenSignedOut } from './api.js';
import { actions, connect, useStore } from './store.js';
import { links, navigate, useRoute } from './router.js';
import { OverlayHost } from './components/overlays.js';
import { CommandPalette } from './components/palette.js';
import { ShortcutsHelp, useGlobalKeys } from './components/shortcuts.js';
import { Button, cx } from './components/ui.js';
import { ThreadsPage } from './pages/threads.js';
import { AllHandsPage } from './pages/all-hands.js';
import { ActivityThreadPage } from './pages/activity-thread.js';
import { ActivityGlobalPage } from './pages/activity-global.js';
import { AgentPage } from './pages/agent.js';
import { GoalsPage } from './pages/goals.js';
import { FeedPage } from './pages/feed.js';
import { LineagePage } from './pages/lineage.js';
import { MemoryPage } from './pages/memory.js';
import { AppsPage } from './pages/apps.js';
import { UsagePage } from './pages/usage.js';
import { WatchPage } from './pages/watch.js';
import { SettingsPage } from './pages/settings.js';

const NAV = [
  { id: 'threads', label: 'Threads', icon: 'threads', href: links.home() },
  { id: 'goals', label: 'Goals', icon: 'goal', href: links.goals() },
  { id: 'activity', label: 'Activity', icon: 'activity', href: links.activity() },
  { id: 'feed', label: 'Feed', icon: 'feed', href: links.feed() },
  { id: 'memory', label: 'Memory', icon: 'memory', href: links.memory() },
  { id: 'lineage', label: 'Lineage', icon: 'lineage', href: links.lineage() },
  { id: 'apps', label: 'Apps', icon: 'apps', href: links.apps() },
  { id: 'usage', label: 'Usage', icon: 'usage', href: links.usage() },
  { id: 'watch', label: 'Watch', icon: 'target', href: links.watch() },
  { id: 'settings', label: 'Settings', icon: 'settings', href: links.settings() },
];
const PAGE_NAMES = { threads: 'Threads', goals: 'Goals', activity: 'Activity', agent: 'Agent', feed: 'Feed', 'all-hands': 'All Hands', memory: 'Memory', lineage: 'Lineage',
  apps: 'Apps', usage: 'Usage', watch: 'Watch', settings: 'Settings' };
const MOD = /Mac|iPhone|iPad/.test(navigator.platform || '') ? '⌘' : 'Ctrl+';

function Rail({ route, onJump }) {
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
  const needs = useStore((s) => (s.attention ? s.attention.count : 0));
  const theme = useTheme();
  const status = systemStatus(conn, settings, settingsError);
  const mode = settings && settings.llm ? settings.llm.mode : null;
  const version = settings && settings.version ? ` · v${settings.version}` : '';

  const current = route.page === 'agent' ? 'activity' : route.page;   // an agent's page belongs to Activity

  return html`<nav class="rail" aria-label="Primary">
    <a class="rail-brand" href=${links.home()} aria-label="Wardroom, go to threads" title="Wardroom">
      <img src="logo.svg" width="34" height="34" alt="" />
    </a>
    <button type="button" class="rail-link rail-jump" onClick=${onJump} title=${`Jump to anything (${MOD}K, or /)`}
      aria-label="Jump to a thread, an agent, a page or a setting" aria-keyshortcuts="Control+K Meta+K /">
      <span class="rail-icon"><${Icon} name="search" size=${19} /></span>
      <span class="rail-label">Jump</span>
    </button>
    <ul class="rail-nav">
      ${NAV.filter((n) => (n.id !== 'apps' || !(settings && settings.sign_in)) && (n.id !== 'usage' || (settings && settings.user && settings.user.role === 'admin'))).map((n) => html`<li key=${n.id} class=${n.id === 'watch' ? 'rail-wide' : null}>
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
      ${needs > 0 ? html`<button type="button" class="rail-needs" onClick=${onJump}
        title=${`${plural(needs, 'thing')} ${needs === 1 ? 'needs' : 'need'} you. Open the list.`}
        aria-label=${`${plural(needs, 'thing')} ${needs === 1 ? 'needs' : 'need'} you. Open the list.`}>
        <span class="need-dot" aria-hidden="true"></span><span class="rail-needs-n">${needs > 99 ? '99+' : needs}</span>
        <span class="rail-needs-label">${needs === 1 ? 'needs you' : 'need you'}</span>
      </button>` : null}
      ${mode ? html`<a href=${links.settings('access')} class=${cx('mode-badge', mode === 'live' ? 'is-live' : 'is-mock')}
        title=${mode === 'mock' ? 'Offline mock model: scripted answers, no real model calls' : 'Live: real model calls'}>${mode}</a>` : null}
      <a href=${links.settings('system')} class="rail-status" title=${status.text + version} aria-label=${'System status: ' + status.text}>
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

function Page({ route, onExitRoom }) {
  switch (route.page) {
    case 'all-hands': return html`<${AllHandsPage} onExit=${onExitRoom} />`;
    case 'activity':
      return route.threadId
        ? html`<${ActivityThreadPage} key=${route.threadId} threadId=${route.threadId} query=${route.query} />`
        : html`<${ActivityGlobalPage} />`;
    case 'agent': return html`<${AgentPage} key=${route.agentId} agentId=${route.agentId} query=${route.query} />`;
    case 'goals': return html`<${GoalsPage} goalId=${route.goalId} />`;
    case 'feed': return html`<${FeedPage} threadId=${route.threadId} query=${route.query} />`;
    case 'lineage': return html`<${LineagePage} role=${route.role} query=${route.query} />`;
    case 'memory': return html`<${MemoryPage} query=${route.query} />`;
    case 'apps': return html`<${AppsPage} />`;
    case 'usage': return html`<${UsagePage} />`;
    case 'watch': return html`<${WatchPage} findingId=${route.findingId} />`;
    case 'settings': return html`<${SettingsPage} section=${route.section} />`;
    default: return html`<${ThreadsPage} threadId=${route.threadId} isNew=${!!route.isNew} />`;
  }
}

function App() {
  const route = useRoute();
  const conn = useStore((s) => s.conn);
  const epoch = useStore((s) => s.epoch);
  const needs = useStore((s) => (s.attention ? s.attention.count : 0));
  const threadTitle = useStore((s) => (route.threadId && s.threads[route.threadId] ? s.threads[route.threadId].title : ''));
  const agentName = useStore((s) => (route.agentId && s.agents[route.agentId] ? s.agents[route.agentId].name : ''));
  const [palette, setPalette] = useState(false);
  const [help, setHelp] = useState(false);

  // Leaving All Hands goes back to the page it was opened from.
  const inRoom = route.page === 'all-hands';
  const cameFrom = useRef(links.home());
  useEffect(() => { if (!inRoom) cameFrom.current = location.hash || links.home(); }, [route]);
  const exitRoom = useCallback(() => navigate(cameFrom.current), []);

  const openPalette = useCallback((toggle) => { setHelp(false); setPalette((open) => (toggle ? !open : true)); }, []);
  const openHelp = useCallback(() => { setPalette(false); setHelp(true); }, []);
  useGlobalKeys({ onPalette: openPalette, onHelp: openHelp });

  useEffect(() => {
    actions.loadSettings();
    actions.loadNamespaces();
    actions.loadGoals().catch(() => {});      // the Goals page says so if they cannot be loaded
    actions.loadThreads(false);
    actions.loadAttention();
  }, [epoch]);

  // The tab's title says where you are, and how many things wait on you, so it can be read from another window.
  useEffect(() => {
    const where = route.page === 'agent' && agentName ? agentName
      : (route.page === 'threads' || route.page === 'activity') && threadTitle ? threadTitle : PAGE_NAMES[route.page] || 'Wardroom';
    document.title = `${needs ? `(${needs}) ` : ''}${where} · Wardroom`;
  }, [route.page, threadTitle, agentName, needs]);

  return html`<div class="shell">
    <button type="button" class="skip-link" onClick=${() => { const m = document.getElementById('main'); if (m) m.focus(); }}>Skip to content</button>
    <${Rail} route=${route} onJump=${() => openPalette(false)} />
    <main class="main" id="main" tabindex="-1">
      ${conn === 'down' ? html`<div class="conn-banner" role="status">
        <${Icon} name="alert" size=${14} /> Live connection lost. Reconnecting; what you see may be stale.
      </div>` : null}
      ${inRoom ? null : html`<div class="topbar"><a class="ah-open" href=${links.allHands()} title="See every agent in a live 3D room">
        <${Icon} name="orbit" size=${15} /> All Hands</a></div>`}
      <${PageBoundary} route=${route}><${Page} route=${route} onExitRoom=${exitRoom} /><//>
    </main>
    <${OverlayHost} />
    ${palette ? html`<${CommandPalette} onClose=${() => setPalette(false)} onHelp=${openHelp} />` : null}
    ${help ? html`<${ShortcutsHelp} onClose=${() => setHelp(false)} />` : null}
  </div>`;
}

const root = document.getElementById('app');

function SignedOut({ shared }) {
  if (shared) {
    return html`<div class="boot"><div><h1>You are signed out</h1>
      <p>Your browser came back from signing in without a session. It may be refusing cookies for this address. <a href="auth/sign-in">Try again</a></p></div></div>`;
  }
  return html`<div class="boot"><div><h1>Open Wardroom from its launcher</h1>
    <p>Run <code>./wardroom open</code> (Windows: <code>.\\wardroom.ps1 open</code>) to sign this browser in.</p></div></div>`;
}

async function boot() {
  let out = false;
  whenSignedOut((shared) => { if (!out) { out = true; render(html`<${SignedOut} shared=${shared} />`, root); } });
  await signIn();
  installCopyHandler();
  root.textContent = '';
  render(html`<${App} />`, root);
  connect();
}
boot();
