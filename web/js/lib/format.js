// Number formatting, role identity and status vocabulary shared by every page.

export function fmtTokens(n) {
  n = Number(n) || 0;
  if (n < 1000) return String(n);
  if (n < 10000) return (n / 1000).toFixed(1).replace(/\.0$/, '') + 'k';
  if (n < 1e6) return Math.round(n / 1000) + 'k';
  if (n < 1e7) return (n / 1e6).toFixed(2).replace(/\.?0+$/, '') + 'M';
  if (n < 1e9) return (n / 1e6).toFixed(1).replace(/\.0$/, '') + 'M';
  return (n / 1e9).toFixed(2).replace(/\.?0+$/, '') + 'B';
}

export function fmtCost(usd) {
  usd = Number(usd) || 0;
  if (usd === 0) return '$0.00';
  if (usd < 0.01) return '<$0.01';
  if (usd < 100) return '$' + usd.toFixed(2);
  return '$' + Math.round(usd).toLocaleString('en-US');
}

export function fmtBytes(n) {
  n = Number(n) || 0;
  if (n < 1024) return n + ' B';
  if (n < 1024 * 1024) return (n / 1024).toFixed(n < 10240 ? 1 : 0) + ' KB';
  if (n < 1024 ** 3) return (n / 1024 / 1024).toFixed(1) + ' MB';
  return (n / 1024 ** 3).toFixed(2) + ' GB';
}

export function plural(n, word, pluralWord) {
  return `${n} ${n === 1 ? word : (pluralWord || word + 's')}`;
}

export function sumUsage(list) {
  const out = { input_tokens: 0, output_tokens: 0, cache_read_tokens: 0, cache_write_tokens: 0, cost_usd: 0 };
  for (const u of list) {
    if (!u) continue;
    out.input_tokens += u.input_tokens || 0;
    out.output_tokens += u.output_tokens || 0;
    out.cache_read_tokens += u.cache_read_tokens || 0;
    out.cache_write_tokens += u.cache_write_tokens || 0;
    out.cost_usd += u.cost_usd || 0;
  }
  return out;
}

// ---- roles -------------------------------------------------------------
// Each role has one hue used everywhere (chips, bus senders, card accents).
const ROLE_HUES = {
  lead: 222, director: 268, planner: 192, architect: 244, researcher: 158,
  engineer: 26, analyst: 46, writer: 322, creator: 292, reviewer: 346,
  challenger: 10, fact_checker: 96, user: 222,
  designer: 292, tester: 68, inspector: 200,
};

export function roleHue(role) {
  if (!role) return 220;
  if (role in ROLE_HUES) return ROLE_HUES[role];
  let h = 0;
  for (let i = 0; i < role.length; i++) h = (h * 31 + role.charCodeAt(i)) % 360;
  return h;
}

export function roleLabel(role) {
  if (!role) return 'Agent';
  return String(role).replace(/[_-]+/g, ' ').replace(/^\w/, (c) => c.toUpperCase());
}

export const ROLE_ORDER = ['lead', 'director', 'planner', 'architect', 'researcher', 'analyst', 'engineer',
  'designer', 'creator', 'writer', 'tester', 'reviewer', 'challenger', 'fact_checker', 'inspector'];

/** "@engineer-2": a short handle for an agent's name, for the feed and for mentions. */
export function agentHandle(name) {
  const slug = String(name || 'agent').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '');
  return '@' + (slug || 'agent');
}

/** Two characters that identify an agent in an avatar: the role's initial and its number ("E2"), or "L" for a lead. */
export function agentMonogram(name, role) {
  const text = String(name || role || 'A');
  const digits = (text.match(/\d+/) || [''])[0];
  return (text.trim()[0] || 'A').toUpperCase() + digits.slice(0, 2);
}

/** Stable order (role, then creation) so rows never shuffle as statuses change. */
export function sortAgents(list) {
  const rank = (a) => {
    const i = ROLE_ORDER.indexOf(a.role);
    return i === -1 ? ROLE_ORDER.length : i;
  };
  return list.slice().sort((a, b) => rank(a) - rank(b)
    || String(a.created_at || '').localeCompare(String(b.created_at || ''))
    || String(a.id).localeCompare(String(b.id)));
}

// ---- statuses ----------------------------------------------------------
// tone: neutral | live | ok | warn | err | info | review
const STATUS_TONE = {
  idle: 'neutral', queued: 'warn', running: 'live', waiting: 'info', error: 'err', retired: 'neutral',
  working: 'live',
  blocked: 'neutral', ready: 'info', review: 'review', disputed: 'warn', done: 'ok', failed: 'err', cancelled: 'neutral',
  creating: 'warn', stopped: 'neutral', destroyed: 'neutral',
  starting: 'warn', crashed: 'err',
};

export function statusTone(status) {
  return STATUS_TONE[status] || 'neutral';
}

export function statusLabel(status) {
  if (!status) return 'unknown';
  return String(status).replace(/[_-]+/g, ' ');
}

export const ACTIVE_AGENT_STATUSES = ['running', 'queued', 'waiting'];

export function modelLabel(settings, id) {
  if (!id) return '';
  const m = settings && settings.models && settings.models.find((x) => x.id === id);
  return m ? m.label : id;
}

/** One-line preview of an arbitrary JSON-ish tool input. */
export function previewInput(input, max = 140) {
  if (input == null) return '';
  if (typeof input === 'string') return clip(input.replace(/\s+/g, ' '), max);
  if (typeof input !== 'object') return String(input);
  const parts = [];
  for (const [k, v] of Object.entries(input)) {
    let s;
    if (typeof v === 'string') s = v.replace(/\s+/g, ' ');
    else if (v == null || typeof v !== 'object') s = String(v);
    else s = Array.isArray(v) ? `[${v.length}]` : '{…}';
    parts.push(`${k}: ${s}`);
    if (parts.join(', ').length > max) break;
  }
  return clip(parts.join(', '), max);
}

/** Only http(s) URLs may become links; anything else renders inert. */
export function safeHref(url) {
  return typeof url === 'string' && /^https?:\/\//i.test(url) ? url : null;
}

export function clip(s, max) {
  s = String(s == null ? '' : s);
  return s.length > max ? s.slice(0, max - 1) + '…' : s;
}

export function prettyJson(v) {
  try { return JSON.stringify(v, null, 2); } catch (e) { return String(v); }
}
