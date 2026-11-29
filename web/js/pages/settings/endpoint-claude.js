// Settings: using what Claude Code already has (part of "Model endpoint and environment").
// Claude Code keeps a base URL, model names and other variables in the `env` of its settings file. Wardroom can
// use them in place. It opens the file only when asked: to show what is in it, or once this is switched on.
import { html, useState } from '../../lib/preact.js';
import { plural } from '../../lib/format.js';
import { ago, fullTime } from '../../lib/time.js';
import { Button, cx } from '../../components/ui.js';
import { confirmDialog, promptDialog, toast } from '../../components/overlays.js';
import { Switch } from './common.js';
import { destination, fileContents, patchEndpoint, reason, rereadClaude } from './endpoint-lib.js';

const list = (parts) => (parts.length <= 1 ? parts.join('') : `${parts.slice(0, -1).join(', ')} and ${parts[parts.length - 1]}`);

/** "just now", "4m ago", "yesterday", "on Nov 3": when the file was last opened, to finish "Last read …". */
function lastRead(ts) {
  const when = ago(ts);
  return when === 'Yesterday' ? 'yesterday' : /ago$|now$/.test(when) ? when : `on ${when}`;
}

/** "a base URL (gateway.example.com), 2 model names and 3 variables", or '' when the file has nothing to use. */
function contentsInWords(cs, ep) {
  const c = fileContents(cs, ep);
  const parts = [];
  if (c.baseUrl) parts.push(`a base URL (${cs.base_url_host || 'unnamed host'})`);
  if (c.models) parts.push(plural(c.models, 'model name'));
  if (c.variables) parts.push(plural(c.variables, 'variable'));
  return list(parts);
}

export function ClaudeSettings({ ep }) {
  const cs = ep.claude_settings || {};
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const words = contentsInWords(cs, ep);
  const read = !!cs.read_at;

  const act = async (key, fn) => {
    if (busy) return undefined;
    setBusy(key);
    setError('');
    try {
      return await fn();
    } catch (err) {
      setError(reason(err));
      return undefined;
    } finally {
      setBusy('');
    }
  };

  const reread = () => act('read', async () => {
    const s = await rereadClaude();
    const now = s.endpoint.claude_settings;
    if (now.error) return;                     // the sentence above says what is wrong with the file
    toast(now.enabled ? 'Claude Code settings read again; what changed is in use' : 'Read. Nothing is in use until you switch it on.', 'ok');
  });

  const turn = (on) => act('switch', async () => {
    if (!on) {
      const s = await patchEndpoint({ claude_settings: { enabled: false } });
      toast(`Claude Code settings are no longer used. Model calls go to ${destination(s.endpoint)}.`, 'ok');
      return;
    }
    // Look first, so that the choice is made with what is in the file in front of the user.
    const fresh = (await rereadClaude()).endpoint;
    const now = fresh.claude_settings;
    if (now.error) return;
    const found = contentsInWords(now, fresh);
    const moves = fileContents(now, fresh).baseUrl && !fresh.base_url;      // a URL saved in Wardroom would still win
    const yes = await confirmDialog({
      title: 'Use Claude Code’s settings?', confirmLabel: moves ? `Send model calls to ${now.base_url_host}` : 'Use these',
      body: html`<div class="ep-dialog">
        <p>${found ? html`<span class="ep-dialog-path">${now.path_shown}</span> has ${found}.`
          : html`<span class="ep-dialog-path">${now.path_shown}</span> has nothing Wardroom can use yet (no <code>env</code> values).`}</p>
        ${moves ? html`<p><strong>Every model call, the credential in use and every conversation will be sent to ${now.base_url_host}</strong>${' '}
          instead of ${destination(fresh)}.</p>` : null}
        <p>Wardroom reads the file where it is, when it starts and when you press Re-read. Nothing from it is copied into Wardroom, and
          anything you set here yourself still wins.</p>
      </div>`,
    });
    if (!yes) return;
    const s = await patchEndpoint({ claude_settings: { enabled: true } });
    toast(`Using Claude Code settings. Model calls go to ${destination(s.endpoint)}.`, 'ok');
  });

  // Another file may hold another address. So a change of file also switches this off: the new file is used only
  // once the user has switched it on again, which shows what is in it and asks first.
  const setPath = (path, said) => act('path', async () => {
    await patchEndpoint({ claude_settings: { path, enabled: false } });
    toast(cs.enabled ? `${said}. It is switched off until you switch it on for this file.` : said, 'ok');
  });
  const changePath = async () => {
    const typed = await promptDialog({
      title: 'Where are Claude Code’s settings?', label: 'Full path of the settings.json file', value: cs.path || '', confirmLabel: 'Use this file',
      placeholder: '/home/you/.claude/settings.json',
    });
    if (typed == null || typed.trim() === cs.path) return;
    setPath(typed.trim(), 'File chosen');
  };

  // What was found, in one sentence.
  const tone = cs.error ? 'warn' : cs.enabled ? 'ok' : 'neutral';
  const sentence = cs.error ? html`${cs.path_shown} cannot be used. ${cs.error}${cs.enabled ? ' Nothing from it is in use.' : ''}`
    : !cs.exists ? html`No Claude Code settings at ${cs.path_shown}.`
    : !read ? html`Found ${cs.path_shown}. Wardroom has not opened it.`
    : cs.enabled ? html`In use: ${cs.path_shown}, with ${words || 'nothing Wardroom can use (no env values)'}.`
    : html`Found ${cs.path_shown}: ${words || 'nothing Wardroom can use (no env values)'}.`;
  const overridden = cs.overridden || [];
  const skipped = cs.skipped || [];
  const candidates = cs.candidates || [];

  return html`<div class="net-block ep-claude">
    <h3 class="net-title">Claude Code settings</h3>
    <p class="ep-found"><span class=${cx('status-dot', `tone-${tone}`)} aria-hidden="true"></span><span>${sentence}
      ${read ? html`${' '}<time class="ep-read" datetime=${cs.read_at} title=${fullTime(cs.read_at)}>Last read ${lastRead(cs.read_at)}.</time>` : null}</span></p>
    ${error ? html`<p class="net-error" role="alert">${error}</p>` : null}

    <div class="ep-claude-controls">
      <${Switch} checked=${!!cs.enabled} busy=${busy === 'switch'} disabled=${!cs.enabled && !cs.exists} label="Use these"
        hint=${cs.enabled ? 'Read where it is, not copied. Anything you set below takes its place, name by name.'
          : cs.exists ? 'Off. Switching it on shows you what is in the file and asks before anything changes.'
            : 'There is no file to use at this path.'}
        onChange=${turn} />
      <${Button} variant="ghost" size="sm" busy=${busy === 'read'} disabled=${!cs.exists || (!!busy && busy !== 'read')} onClick=${reread}>
        ${read ? 'Re-read' : 'Show what is in it'}<//>
    </div>

    <p class="net-note ep-path">${cs.path_is_default ? 'That is where Claude Code keeps its settings on this machine.' : 'That is a file you chose.'}
      ${' '}<button type="button" class="link-btn" disabled=${!!busy} onClick=${changePath}>Use another file</button>
      ${cs.path_is_default ? null : html`${' · '}<button type="button" class="link-btn" disabled=${!!busy}
        onClick=${() => setPath('', 'Back to where Claude Code keeps its settings')}>Go back to the usual place</button>`}</p>

    ${candidates.length ? html`<div class="ep-candidates">
      <p class="net-note">Wardroom runs inside WSL, and Claude Code’s settings are often on the Windows side. Found there:</p>
      <ul class="ep-rows">${candidates.map((c) => html`<li key=${c} class="ep-row"><div class="ep-row-main">
        <span class="net-host ep-candidate">${c}</span>
        <span class="ep-actions"><${Button} size="sm" disabled=${!!busy} onClick=${() => setPath(c, 'File chosen')}>Use this file<//></span>
      </div></li>`)}</ul>
    </div>` : null}

    ${overridden.length ? html`<p class="net-note">${list(overridden)} ${overridden.length === 1 ? 'is' : 'are'} also set in Wardroom, which wins.</p>` : null}
    ${skipped.length ? html`<div class="ep-skipped">
      <p class="net-note">${plural(skipped.length, 'name')} in the file ${skipped.length === 1 ? 'is' : 'are'} not used:</p>
      <ul>${skipped.map((s) => html`<li key=${s.name}><span class="net-host">${s.name}</span><span class="ep-skip-why">${s.reason}</span></li>`)}</ul>
    </div>` : null}
  </div>`;
}
