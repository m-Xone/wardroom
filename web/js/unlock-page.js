// The unlock service's page, served by that service at /unlock/ on an origin of its own (core/wardroom/unlock/web.py). It imports
// nothing from the main web app: the main server must not be able to change what is shown here before somebody signs it. Every act is prepared by the service,
// shown here as it will be signed, and signed with a security key over exactly that.
const root = document.getElementById('unlock');
let me = null;
let view = null;            // {token, request}: kept in memory only

const b64u = (buf) => btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
const unb64u = (s) => Uint8Array.from(atob(s.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - (s.length % 4)) % 4)), (c) => c.charCodeAt(0));

async function call(method, path, body, headers) {
  const r = await fetch(path, { method, credentials: 'same-origin', headers: { 'content-type': 'application/json', ...(headers || {}) },
    body: body ? JSON.stringify(body) : undefined });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || `The unlock service answered ${r.status}.`);
  return data;
}

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k.startsWith('on')) node.addEventListener(k.slice(2), v);
    else if (v !== false && v != null) node.setAttribute(k, v === true ? '' : v);
  }
  for (const c of children.flat()) if (c != null && c !== false) node.append(c.nodeType ? c : String(c));
  return node;
}

function say(text, bad) {
  const box = document.getElementById('said');
  if (box) { box.textContent = text; box.className = bad ? 'bad' : ''; }
}

function asGet(options) {
  return { ...options, challenge: unb64u(options.challenge), allowCredentials: (options.allowCredentials || []).map((c) => ({ ...c, id: unb64u(c.id) })) };
}

async function signed(options) {
  const c = await navigator.credentials.get({ publicKey: asGet(options) });
  return { id: b64u(c.rawId), clientDataJSON: b64u(c.response.clientDataJSON), authenticatorData: b64u(c.response.authenticatorData),
    signature: b64u(c.response.signature) };
}

/** Prepare an act, show it, sign it, carry it out. */
async function act(what) {
  try {
    const draft = await call('POST', '/unlock/api/drafts', what);
    if (!confirm(`You are about to sign this, exactly:\n\n${JSON.stringify(draft.act, null, 2)}`)) return null;
    say('Touch your security key…');
    const done = await call('POST', '/unlock/api/sign', { draft: draft.draft, signature: await signed(draft.sign) });
    say('Done.');
    return done;
  } catch (e) {
    say(e.message, true);
    return null;
  } finally {
    await render();
  }
}

async function addKey() {
  try {
    const begun = await call('POST', '/unlock/api/keys/begin', { label: document.getElementById('key-label').value });
    const o = begun.create;
    say('Touch the new key…');
    const c = await navigator.credentials.create({ publicKey: { ...o, challenge: unb64u(o.challenge), user: { ...o.user, id: unb64u(o.user.id) },
      excludeCredentials: o.excludeCredentials.map((x) => ({ ...x, id: unb64u(x.id) })) } });
    const done = await call('POST', '/unlock/api/keys/finish', { draft: begun.draft,
      credential: { id: b64u(c.rawId), clientDataJSON: b64u(c.response.clientDataJSON), attestationObject: b64u(c.response.attestationObject) } });
    say(done.state === 'active' ? 'The key is registered.' : 'The key is registered. It signs nothing until another administrator vouches for it (or, for a further key, one of yours). Every administrator was told.');
  } catch (e) { say(e.message, true); }
  await render();
}

function askForm(people) {
  const names = Object.fromEntries(people.people.map((p) => [p.id, p.name || p.email || p.id]));
  const scope = el('select', { id: 'scope' }, el('option', { value: '' }, 'Choose one namespace…'),
    people.namespaces.map((n) => el('option', { value: n.id }, n.kind === 'private' ? `Private namespace of ${names[n.id] || n.id}`
      : `Shared namespace ${n.id}: ${n.members.map((m) => names[m] || m).join(', ')}`)));
  const field = (label, input) => el('label', { class: 'row' }, el('span', {}, label), input);
  const form = el('form', { onsubmit: (e) => {
    e.preventDefault();
    const v = (id) => document.getElementById(id);
    const hold = v('case').value.trim() ? { case: v('case').value.trim(), days: Number(v('days').value) } : null;
    act({ act: 'request', namespace_id: v('scope').value, thread_id: v('thread').value.trim(), minutes: Number(v('minutes').value), reason: v('reason').value,
      export: v('export').checked, emergency: v('emergency').checked, hold });
  } },
  el('h2', {}, 'Ask for access'),
  field('Namespace', scope), field('or one thread (its id)', el('input', { id: 'thread', placeholder: 'th_…' })),
  field('For how many minutes', el('input', { id: 'minutes', type: 'number', min: 15, max: 480, value: 60 })),
  field('Reason, which the people concerned will read', el('textarea', { id: 'reason', rows: 3, required: true })),
  field('Export everything in scope', el('input', { id: 'export', type: 'checkbox' })),
  field('Emergency: open now, alone, up to 60 minutes', el('input', { id: 'emergency', type: 'checkbox' })),
  field('Delay telling them, for a legal case (reference)', el('input', { id: 'case' })),
  field('… for how many days (up to 90)', el('input', { id: 'days', type: 'number', min: 1, max: 90, value: 30 })),
  el('button', { type: 'submit' }, 'Sign and ask'));
  return form;
}

function requestBlock(r) {
  const mine = r.by.id === me.user.id;
  const buttons = [];
  if (r.status === 'waiting' && !mine && !r.approved_by) buttons.push(el('button', { onclick: () => act({ act: 'approve', request: r.id }) }, 'Approve'));
  if (r.status === 'waiting' && !mine && r.hold_requested && !r.hold_requested.approved_by) {
    buttons.push(el('button', { onclick: () => act({ act: 'approve-hold', request: r.id }) }, 'Approve the delay of the notice'));
  }
  if (r.emergency && !r.reviewed && !mine && r.status !== 'waiting') {
    buttons.push(el('button', { onclick: () => { const note = prompt('What did the review find?'); if (note) act({ act: 'review', request: r.id, note }); } }, 'Review'));
  }
  if (r.held && r.status !== 'waiting') {
    buttons.push(el('button', { onclick: () => { const days = prompt('Renew the delay for how many days (up to 90)?', '30'); if (days) act({ act: 'renew', request: r.id, case: r.held.case, days: Number(days) }); } }, 'Ask to renew the delay'));
    if (r.renewal && r.renewal.by.id !== me.user.id) {
      buttons.push(el('button', { onclick: () => act({ act: 'approve-renewal', request: r.id }) }, `Approve the renewal: case ${r.renewal.case}, ${r.renewal.days} days`));
    }
  }
  if (mine && r.status === 'open') {
    buttons.push(el('button', { onclick: async () => { const done = await act({ act: 'view', request: r.id }); if (done) { view = { token: done.view, request: done.request }; render(); } } }, 'Read'));
  }
  if (r.status === 'open' || r.status === 'waiting') {
    buttons.push(el('button', { onclick: async () => { try { await call('POST', `/unlock/api/requests/${encodeURIComponent(r.id)}/end`); } catch (e) { say(e.message, true); } render(); } },
      r.status === 'open' ? 'End now' : 'Withdraw'));
  }
  const scope = r.scope.thread ? `thread ${r.scope.thread}` : `namespace ${r.scope.namespace}`;
  return el('div', { class: 'req' },
    el('h3', {}, `${r.emergency ? 'Emergency: ' : ''}${r.by.name} asks for ${scope}, ${r.minutes} minutes — ${r.status}`),
    el('p', {}, r.reason),
    el('p', { class: 'note' }, [r.approved_by ? `Approved by ${r.approved_by.name}. ` : '', r.lapses_at ? `Lapses ${r.lapses_at}. ` : '',
      r.ends_at && r.status === 'open' ? `Open until ${r.ends_at}. ` : '', r.held ? `Notice delayed until ${r.held.until} (case ${r.held.case}). ` : '',
      r.hold_requested && !r.held ? `A delay of the notice is asked for (case ${r.hold_requested.case}, ${r.hold_requested.days} days). ` : '',
      r.review_due && !r.reviewed ? `To be reviewed by ${r.review_due}. ` : '', r.reviewed ? `Reviewed by ${r.reviewed.by.name}: ${r.reviewed.note}. ` : '',
      r.disabled_lately && r.disabled_lately.length ? `Disabled lately, which an approval covers: ${r.disabled_lately.map((p) => `${p.name} (${p.email})`).join(', ')}. ` : '',
      `${r.opened.length} records read, ${r.searches} searches.`, ...r.mail.filter((m) => m.outcome !== 'sent').slice(0, 1).map((m) => ` ${m.outcome}`)].join('')),
    el('div', { class: 'buttons' }, buttons));
}

async function readView(what, query, offset = 0) {
  const out = document.getElementById('rows');
  try {
    const q = new URLSearchParams({ ...(query || {}), offset }).toString();
    const data = await call('GET', `/unlock/api/view/${what}${q ? `?${q}` : ''}`, null, { 'x-unlock-view': view.token });
    if (what === 'export') {
      if (data.more) readView(what, query, offset + data.rows.length);
      const a = el('a', { href: URL.createObjectURL(new Blob([JSON.stringify(data.rows, null, 2)], { type: 'application/json' })), download: `${view.request.id}-${offset}.json` });
      a.click();
      return;
    }
    out.replaceChildren(...data.rows.map((r) => el('details', {}, el('summary', {}, `${r.record[0]} ${r.record[1]}${r.title ? ` — ${r.title}` : ''}`),
      el('pre', {}, JSON.stringify(r, null, 2)))));
    if (!data.rows.length) out.replaceChildren(el('p', {}, 'Nothing.'));
    if (data.more) {
      out.append(what === 'search' ? el('p', { class: 'note' }, 'There are more matches than are shown: search for something narrower.')
        : el('button', { onclick: () => readView(what, query, offset + data.rows.length) }, `There is more: show the next ${data.rows.length}`));
    }
  } catch (e) {
    out.replaceChildren(el('p', { class: 'bad' }, e.message));
    if (/ended|Sign/.test(e.message)) { view = null; render(); }
  }
}

async function viewPanel() {
  const kinds = (await call('GET', '/unlock/api/view/kinds', null, { 'x-unlock-view': view.token })).kinds;
  const search = el('input', { id: 'q', placeholder: 'Search within what was approved' });
  return el('section', { class: 'view' }, el('h2', {}, `Reading: ${view.request.scope.thread || view.request.scope.namespace} (read-only, every record you open is recorded)`),
    el('div', { class: 'buttons' }, kinds.map((k) => el('button', { onclick: () => readView('rows', { kind: k }) }, k)),
      el('form', { onsubmit: (e) => { e.preventDefault(); readView('search', { q: search.value }); } }, search, el('button', { type: 'submit' }, 'Search')),
      view.request.export ? el('button', { onclick: () => readView('export') }, 'Export everything (as approved)') : null,
      el('button', { onclick: () => { view = null; render(); } }, 'Close')),
    el('div', { id: 'rows' }));
}

async function render() {
  try {
    me = await call('GET', '/unlock/api/me');
  } catch (e) {
    root.replaceChildren(el('h1', {}, 'Supervised access'), el('p', { class: 'bad' }, e.message),
      el('p', {}, el('a', { href: root.dataset.wardroom }, 'Come here from Wardroom')));
    return;
  }
  const [people, requests, waiting] = await Promise.all([call('GET', '/unlock/api/people'), call('GET', '/unlock/api/requests'), call('GET', '/unlock/api/keys/waiting')]);
  const parts = [el('h1', {}, 'Supervised access'), el('p', { id: 'said', role: 'status' }),
    me.trial_log ? el('p', { class: 'bad' }, 'The log is a file on this machine, for trying this out only: whoever runs the machine can change it.') : null,
    me.mail ? null : el('p', { class: 'bad' }, 'This install has no mail settings, so nobody is told by email. They are told in Wardroom.'),
    el('h2', {}, 'Your security keys'),
    el('ul', {}, me.keys.map((k) => el('li', {}, `${k.label}${k.state === 'pending' ? ' (waiting to be vouched for)' : ''}`))),
    waiting.length ? el('h2', {}, 'Keys waiting to be vouched for') : null,
    ...waiting.map((k) => el('p', {}, `${k.for.name} (${k.for.email}): “${k.label}”, key ${k.key_hash.slice(0, 16)}… `,
      el('button', { onclick: () => act({ act: 'vouch-key', credential: k.credential_id }) }, 'Vouch for it'))),
    el('form', { onsubmit: (e) => { e.preventDefault(); addKey(); } }, el('input', { id: 'key-label', placeholder: 'A name for the key' }), el('button', { type: 'submit' }, 'Register a security key'))];
  if (view) parts.push(await viewPanel());
  if (me.keys.some((k) => k.state === 'active')) parts.push(askForm(people));
  if (me.keys.some((k) => k.state === 'active')) {
    parts.push(el('p', {}, el('button', { onclick: () => {
      const ns = prompt('Which namespace (its id) may another administrator open in an emergency, for a day, although people were disabled?');
      const who = ns && prompt('The ids of the people disabled, separated by spaces:');
      if (ns && who) act({ act: 'lift-block', namespace_id: ns.trim(), people: who.split(/\s+/).filter(Boolean) });
    } }, 'Let an emergency go ahead although people were disabled')));
  }
  parts.push(el('h2', {}, 'Requests'), ...(requests.length ? requests.map(requestBlock) : [el('p', {}, 'None.')]));
  root.replaceChildren(...parts);
}

const style = document.createElement('style');
style.textContent = `body{margin:0;font:15px/1.5 system-ui,sans-serif;background:Canvas;color:CanvasText;color-scheme:light dark}
#unlock{max-width:56rem;margin:0 auto;padding:24px}.row{display:grid;grid-template-columns:18rem 1fr;gap:8px;margin:6px 0}
.req{border-top:1px solid GrayText;padding:8px 0}.note{color:GrayText}.bad{color:#b00020}.buttons{display:flex;gap:8px;flex-wrap:wrap}
pre{white-space:pre-wrap;word-break:break-word}`;
document.head.append(style);
render();
