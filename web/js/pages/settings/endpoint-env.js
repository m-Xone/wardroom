// Settings: named environment variables for the Wardroom service (part of "Model endpoint and environment").
// One row per variable, each saved on its own. What is on screen is what the server holds: a secret's value never
// comes back from it, so such a row says "set" and can only be replaced or removed.
import { html, useEffect, useLayoutEffect, useRef, useState } from '../../lib/preact.js';
import { Button, IconButton, cx } from '../../components/ui.js';
import { confirmDialog, toast } from '../../components/overlays.js';
import { HEADERS_VAR, checkName, checkValue, looksSecret, patchEndpoint, reason } from './endpoint-lib.js';

/** The field a value is typed into: several lines for the request headers, one line otherwise, masked for a secret. */
function ValueField({ name, value, onInput, masked, label, inputRef, placeholder }) {
  if (name === HEADERS_VAR) {
    return html`<textarea class="input input-mono textarea ep-headers" rows="3" value=${value} aria-label=${label} spellcheck="false" ref=${inputRef}
      placeholder=${'X-Team: research\nX-Gateway-Key: …'} onInput=${(e) => onInput(e.target.value)}></textarea>`;
  }
  return html`<input class="input input-mono" type=${masked ? 'password' : 'text'} value=${value} aria-label=${label} spellcheck="false"
    autocomplete="off" autocapitalize="off" placeholder=${placeholder || null} ref=${inputRef} onInput=${(e) => onInput(e.target.value)} />`;
}

function Notes({ row }) {
  const notes = [];
  if (row.source === 'settings' && row.overrides_claude) notes.push('Takes the place of the value in Claude Code settings.');
  if (row.overrides_process) notes.push('Takes the place of a value the service was started with, which comes back if this is removed.');
  if (row.name === HEADERS_VAR) notes.push('Extra request headers, sent with every model call.');
  return notes.length ? html`<p class="ep-row-note">${notes.join(' ')}</p>` : null;
}

const SetMark = () => html`<span class="ep-set"><span class="status-dot tone-ok" aria-hidden="true"></span>set</span>`;

/** A variable from Claude Code's settings file: shown, never edited here. */
function FileRow({ row, onOverride, busy }) {
  return html`<li class="ep-row">
    <div class="ep-row-main">
      <span class="ep-var">${row.name}</span>
      <span class="ep-value">${row.secret ? html`<${SetMark} />` : html`<span class="net-host">${row.value}</span>`}</span>
      <span class="ep-actions"><${Button} variant="ghost" size="sm" disabled=${!!busy} onClick=${() => onOverride(row.name)}
        aria-label=${`Set ${row.name} here instead`}>Set here instead<//></span>
    </div>
    <${Notes} row=${row} />
  </li>`;
}

/** A variable set in Wardroom. A plain value is edited in place; a secret one is replaced without ever being shown. */
function OwnRow({ row, busy, run }) {
  const [text, setText] = useState(row.secret ? '' : (row.value || ''));
  const [replacing, setReplacing] = useState(false);
  const [show, setShow] = useState(false);
  const [error, setError] = useState('');
  const fieldRef = useRef(null);
  useEffect(() => { if (!row.secret) setText(row.value || ''); }, [row.value, row.secret]);
  useLayoutEffect(() => { if (replacing && fieldRef.current) fieldRef.current.focus(); }, [replacing]);
  const editing = !row.secret || replacing;
  const dirty = row.secret ? !!text.trim() : text.trim() !== (row.value || '');
  const stop = () => { setReplacing(false); setText(row.secret ? '' : (row.value || '')); setShow(false); setError(''); };

  const save = async (e) => {
    e.preventDefault();
    const checked = checkValue(row.name, text);
    if (checked.error) { setError(checked.error); return; }
    if (await run(row.name, { [row.name]: checked.value }, row.secret ? `${row.name} replaced` : `${row.name} saved`, setError)) {
      setError('');
      if (row.secret) { setReplacing(false); setText(''); setShow(false); }
    }
  };
  const remove = async () => {
    const back = row.overrides_claude ? 'The value in Claude Code settings is used again.'
      : row.overrides_process ? 'The value the service was started with is used again.' : '';
    if (row.secret) {
      const yes = await confirmDialog({
        title: `Remove ${row.name}?`, danger: true, confirmLabel: 'Remove',
        body: html`<p>Its value is taken out of the Wardroom service at once and deleted. Wardroom cannot show it to you again. ${back}</p>`,
      });
      if (!yes) return;
    }
    run(row.name, { [row.name]: null }, `${row.name} removed${back ? `. ${back}` : ''}`, setError);
  };

  return html`<li class=${cx('ep-row', busy === row.name && 'is-busy')}>
    <form class="ep-row-main" onSubmit=${save} novalidate>
      <span class="ep-var">${row.name}</span>
      <span class="ep-value">${editing
        ? html`<${ValueField} name=${row.name} value=${text} masked=${row.secret && !show} inputRef=${fieldRef}
            label=${row.secret ? `New value of ${row.name}` : `Value of ${row.name}`}
            onInput=${(v) => { setText(v); if (error) setError(''); }} />`
        : html`<${SetMark} />`}</span>
      <span class="ep-actions">
        ${editing && row.secret && row.name !== HEADERS_VAR ? html`<${Button} variant="ghost" size="sm" onClick=${() => setShow(!show)} aria-pressed=${String(show)}>${show ? 'Hide' : 'Show'}<//>` : null}
        ${editing ? html`<${Button} size="sm" variant=${dirty ? 'primary' : 'default'} type="submit" busy=${busy === row.name && dirty} disabled=${!dirty || !!busy}>Save<//>` : null}
        ${row.secret && replacing ? html`<${Button} variant="ghost" size="sm" onClick=${stop}>Cancel<//>` : null}
        ${row.secret && !replacing ? html`<${Button} size="sm" disabled=${!!busy} onClick=${() => setReplacing(true)} aria-label=${`Replace ${row.name}`}>Replace<//>` : null}
        <${IconButton} icon="x" label=${`Remove ${row.name}`} class="ep-remove" disabled=${!!busy} onClick=${remove} />
      </span>
    </form>
    <${Notes} row=${row} />
    ${error ? html`<p class="net-error" role="alert">${error}</p>` : null}
  </li>`;
}

/** The "add a variable" row. `seed` ({name}) fills in the name of a variable from Claude Code's file to set here. */
function AddRow({ ep, busy, run, seed }) {
  const [name, setName] = useState('');
  const [value, setValue] = useState('');
  const [show, setShow] = useState(false);
  const [error, setError] = useState('');
  const valueRef = useRef(null);
  useLayoutEffect(() => {          // at once, so that what is typed next lands in the value field
    if (!seed || !seed.name) return;
    setName(seed.name);
    setValue('');
    setError('');
    if (valueRef.current) valueRef.current.focus();
  }, [seed]);
  const typed = ep.names_ignore_case ? name.trim().toUpperCase() : name.trim();
  const headers = typed === HEADERS_VAR;
  const secret = looksSecret(typed, value);

  const add = async (e) => {
    e.preventDefault();
    const n = checkName(name, ep);
    if (n.error) { setError(n.error); return; }
    const existing = (ep.env || []).find((r) => r.name === n.name);
    if (existing && existing.source === 'settings') { setError(`${n.name} is already set. Change it in its row above.`); return; }
    const v = checkValue(n.name, value);
    if (v.error) { setError(v.error); return; }
    const said = existing ? `${n.name} set. It takes the place of the value in Claude Code settings.` : `${n.name} set`;
    if (await run('add', { [n.name]: v.value }, said, setError)) { setName(''); setValue(''); setShow(false); setError(''); }
  };

  return html`<form class="ep-add" onSubmit=${add} novalidate>
    <div class="ep-row-main">
      <input class="input input-mono ep-add-name" value=${name} placeholder="NAME" aria-label="Name of a variable to add" spellcheck="false"
        autocomplete="off" autocapitalize="off" aria-invalid=${error ? 'true' : null} onInput=${(e) => { setName(e.target.value); if (error) setError(''); }} />
      <span class="ep-value"><${ValueField} name=${typed} value=${value} masked=${secret && !show} label="Its value" inputRef=${valueRef}
        placeholder="value" onInput=${(v) => { setValue(v); if (error) setError(''); }} /></span>
      <span class="ep-actions">
        ${secret && !headers ? html`<${Button} variant="ghost" size="sm" onClick=${() => setShow(!show)} aria-pressed=${String(show)}>${show ? 'Hide' : 'Show'}<//>` : null}
        <${Button} size="sm" type="submit" icon="plus" busy=${busy === 'add'} disabled=${!name.trim() || !value.trim() || (!!busy && busy !== 'add')}>Add<//>
      </span>
    </div>
    ${headers ? html`<p class="ep-row-note">One header per line, as <span class="net-host">Name: Value</span>. Sent with every model call; kept like a secret.</p>`
      : secret ? html`<p class="ep-row-note">Kept like a secret: once saved, Wardroom shows only that it is set.</p>` : null}
    ${error ? html`<p class="net-error" role="alert">${error}</p>` : null}
  </form>`;
}

export function EnvVariables({ ep }) {
  const rows = ep.env || [];
  const [busy, setBusy] = useState('');
  const [seed, setSeed] = useState(null);
  /** One request for one variable. Says so when it worked; hands the server's reason to the row when it did not. */
  const run = async (key, env, said, onError) => {
    if (busy) return false;
    setBusy(key);
    try {
      await patchEndpoint({ env });
      toast(said, 'ok');
      return true;
    } catch (err) {
      onError(reason(err));
      return false;
    } finally {
      setBusy('');
    }
  };
  const own = rows.filter((r) => r.source !== 'claude');
  const fromFile = rows.filter((r) => r.source === 'claude');
  return html`<div class="net-block">
    <h3 class="net-title">Environment variables <span class="net-count">${rows.length || 'none'}</span></h3>
    <p class="net-note">Set for the Wardroom service itself, where the model SDK and its network stack read the ones they know:
      a credential (<span class="net-host">ANTHROPIC_AUTH_TOKEN</span>), a proxy (<span class="net-host">HTTPS_PROXY</span>,${' '}
      <span class="net-host">NO_PROXY</span>), a certificate bundle (<span class="net-host">SSL_CERT_FILE</span>), extra request headers
      (<span class="net-host">${HEADERS_VAR}</span>).</p>
    ${own.length ? html`<ul class="ep-rows" aria-label="Variables set in Wardroom">
      ${own.map((row) => html`<${OwnRow} key=${row.name} row=${row} busy=${busy} run=${run} />`)}
    </ul>` : null}
    <${AddRow} ep=${ep} busy=${busy} run=${run} seed=${seed} />
    ${fromFile.length ? html`<div class="ep-from-file">
      <p class="net-note"><strong>From Claude Code settings</strong> <span class="net-count">${fromFile.length}</span> · Read from the file, so they are
        changed there. Set the same name here and Wardroom’s value takes its place.</p>
      <ul class="ep-rows" aria-label="Variables from Claude Code settings">
        ${fromFile.map((row) => html`<${FileRow} key=${row.name} row=${row} busy=${busy} onOverride=${(name) => setSeed({ name })} />`)}
      </ul>
    </div>` : null}
  </div>`;
}
