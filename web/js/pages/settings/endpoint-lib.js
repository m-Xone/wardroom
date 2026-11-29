// The model endpoint and environment, client side: checking a name or a URL before it is sent, and the requests.
// The rules mirror docs/API.md §1.6 and core/wardroom/endpoint_rules.py; the server checks again and is the
// authority, so when it refuses something its own sentence is what the user is shown.
import { api } from '../../api.js';
import { actions } from '../../store.js';

export const HEADERS_VAR = 'ANTHROPIC_CUSTOM_HEADERS';
const NAME = /^[A-Za-z_][A-Za-z0-9_]{0,127}$/;
const MODEL = /^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,199}$/;
const SECRET_WORDS = ['KEY', 'TOKEN', 'SECRET', 'PASSWORD', 'PASSWD', 'AUTH', 'CREDENTIAL', 'COOKIE', 'HEADER'];

export const message = (err) => (err && err.message ? err.message : 'That change could not be saved.');

/** The server prefixes a refusal with the field it is about ("endpoint.env.PATH: …"). The form already shows which
 *  field that is, so only the sentence is kept, with a capital. */
export function reason(err) {
  const text = message(err).replace(/^endpoint(\.[A-Za-z0-9_.-]+)?:\s*/, '');
  return text.charAt(0).toUpperCase() + text.slice(1) + (/[.…!?]$/.test(text) ? '' : '.');
}

/** `host` or `host:port` of a URL, for telling the user where things go; '' when it is not a URL. */
export function hostOf(url) {
  try {
    return new URL(String(url || '')).host;
  } catch (e) {
    return '';
  }
}

/** Would the server keep this variable's value to itself? (Decided by the name, or by a password inside a URL.) */
export function looksSecret(name, value) {
  const upper = String(name || '').toUpperCase();
  return SECRET_WORDS.some((w) => upper.includes(w)) || /:\/\/[^/\s@]*@/.test(String(value || ''));
}

/** Check a variable name as typed. Returns {name} (as the server will store it) or {error: "sentence"}. */
export function checkName(input, ep) {
  const raw = String(input == null ? '' : input).trim();
  if (!raw) return { error: 'Type the name of the variable, such as HTTPS_PROXY.' };
  if (raw.includes('=')) return { error: 'Only the name goes here. The value has its own field.' };
  if (!NAME.test(raw)) return { error: 'A name starts with a letter or an underscore and has only letters, digits and underscores.' };
  const name = ep.names_ignore_case ? raw.toUpperCase() : raw;
  if (name === 'ANTHROPIC_BASE_URL') return { error: 'The base URL has its own field above, so that there is one place to set it.' };
  const prefix = (ep.reserved_prefixes || []).find((p) => name.startsWith(p));
  if (prefix) return { error: `Names starting with ${prefix} are the service’s own configuration, which is read once when it starts.` };
  if ((ep.reserved || []).includes(name)) return { error: `${name} is reserved: the service depends on it to find its own programs and files.` };
  return { name };
}

/** Check a variable's value as typed. Returns {value} or {error}. */
export function checkValue(name, input) {
  const text = String(input == null ? '' : input);
  if (name === HEADERS_VAR) {
    if (!text.trim()) return { error: 'Type at least one header, as Name: Value.' };
    return { value: text };
  }
  const value = text.trim();
  if (!value) return { error: 'Type a value. To take a variable away, remove it.' };
  if (/[\r\n]/.test(value)) return { error: 'A value is a single line.' };
  if (value.length > 8192) return { error: 'A value is at most 8,192 characters.' };
  return { value };
}

/** Check a model name as typed ('' clears it). Returns {name} or {error}. */
export function checkModelName(input) {
  const name = String(input == null ? '' : input).trim();
  if (name && !MODEL.test(name)) return { error: 'A model name starts with a letter or a digit and has only letters, digits and . _ : / @ -' };
  return { name };
}

/** Check a base URL as typed, far enough to name its host ('' = the default). Returns {url, host} or {error}. */
export function checkBaseUrl(input) {
  const url = String(input == null ? '' : input).trim();
  if (!url) return { url: '', host: '' };
  if (!/^https?:\/\//i.test(url)) return { error: 'A base URL starts with https:// (http:// only for this machine or a private address).' };
  const host = hostOf(url);
  if (!host) return { error: 'That is not a URL. It looks like https://gateway.example.com.' };
  return { url, host };
}

/** PATCH the endpoint and put the server's answer in the store. Throws with the server's reason when refused. */
export async function patchEndpoint(patch) {
  const s = await api.patchSettings({ endpoint: patch });
  if (!s || !s.endpoint) throw new Error('The server did not confirm the change.');
  actions.setSettings(s);
  return s;
}

/** Ask the server to read Claude Code's settings file again; returns the fresh Settings. */
export async function rereadClaude() {
  const s = await api.reloadEndpoint();
  if (!s || !s.endpoint) throw new Error('The server did not answer.');
  actions.setSettings(s);
  return s;
}

/** Where model calls go, for a sentence: "Anthropic’s API" or the host. */
export function destination(ep) {
  return ep.base_url_source === 'default' ? 'Anthropic’s API' : (hostOf(ep.effective_base_url) || ep.effective_base_url);
}

/** What Claude Code's file holds, from the names in it: {baseUrl: bool, models: n, variables: n}. */
export function fileContents(cs, ep) {
  const modelVars = Object.values(ep.model_name_variables || {});
  const names = cs.names || [];
  const models = names.filter((n) => modelVars.includes(n)).length;
  const baseUrl = names.includes('ANTHROPIC_BASE_URL');
  return { baseUrl, models, variables: names.length - models - (baseUrl ? 1 : 0) };
}
