// The sandbox network policy, client side: checking a host or port before it is sent, and the two "allow" actions
// (the global list, and one thread's list). The rules mirror docs/API.md §1.7 and core/wardroom/egress.py; the
// server checks again and is the authority.
import { api } from '../../api.js';
import { actions } from '../../store.js';

export const MAX_HOSTS = 200;
export const MAX_PORTS = 20;

// The same pattern the API uses: an optional "*." then dot-separated labels, the last starting with a letter.
const DOMAIN = /^(?:\*\.)?(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
const IPV4 = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/;

/** True for IPv4 addresses that are not on the public internet (private, loopback, link-local, CGNAT, reserved, multicast). */
function ipv4NotPublic(o) {
  const [a, b, c] = o;
  return a === 0 || a === 10 || a === 127 || a >= 224
    || (a === 100 && b >= 64 && b <= 127)
    || (a === 169 && b === 254)
    || (a === 172 && b >= 16 && b <= 31)
    || (a === 192 && b === 168)
    || (a === 192 && b === 0 && c === 2)
    || (a === 198 && (b === 18 || b === 19))
    || (a === 198 && b === 51 && c === 100)
    || (a === 203 && b === 0 && c === 113);
}

/**
 * Check one host pattern as the user typed it. Returns {host} (normalised: trimmed, lower case, no trailing dot)
 * or {error: "sentence"}.
 */
export function checkHost(input) {
  let name = String(input == null ? '' : input).trim().toLowerCase();
  if (!name) return { error: 'Type a host name, such as example.com.' };
  if (/\s/.test(name)) return { error: 'A host name has no spaces. Add one site at a time.' };
  if (name.includes('://')) return { error: 'Leave out the scheme (https://): only the host name, such as example.com.' };
  if (name.includes('/')) return { error: 'Leave out the path: only the host name, such as example.com.' };
  if (name.includes('@')) return { error: 'That looks like an address with a user name. Only the host name, such as example.com.' };
  if (name.endsWith('.') && !name.endsWith('..')) name = name.slice(0, -1);
  const v4 = IPV4.exec(name);
  if (v4) {
    const octets = v4.slice(1).map(Number);
    if (octets.some((n) => n > 255)) return { error: 'That is not a valid IP address.' };
    if (ipv4NotPublic(octets)) return { error: 'That is a private, loopback or reserved address. Sandboxes can never reach those, listed or not.' };
    return { host: octets.join('.') };
  }
  const bare = name.startsWith('[') && name.endsWith(']') ? name.slice(1, -1) : name;
  if (bare.includes(':')) {
    if (/^[0-9a-f:.]+$/.test(bare) && bare.split(':').length > 2) {
      if (bare === '::1' || bare === '::' || /^f[cd]/.test(bare) || /^fe[89ab]/.test(bare) || /^ff/.test(bare)) {
        return { error: 'That is a private, loopback or reserved address. Sandboxes can never reach those, listed or not.' };
      }
      return { host: bare };          // an IPv6 address: the server normalises it and has the final say
    }
    return { error: 'Leave out the port: only the host name. Ports are set separately, in Settings.' };
  }
  if (!name.includes('.') || /^\*\.[^.]+$/.test(name)) {
    return { error: 'A bare top-level name (localhost, *.com) is not accepted. Use a full host name, such as example.com.' };
  }
  if (name.includes('*') && !name.startsWith('*.')) return { error: 'A wildcard goes at the front only: *.example.com covers every subdomain of example.com.' };
  if (!DOMAIN.test(name)) return { error: 'That is not a host name this list accepts. Use a name like example.com, or *.example.com for its subdomains.' };
  return { host: name };
}

/** Check one port as typed. Returns {port} or {error}. */
export function checkPort(input) {
  const text = String(input == null ? '' : input).trim();
  if (!/^\d{1,5}$/.test(text)) return { error: 'A port is a whole number from 1 to 65535.' };
  const port = Number(text);
  if (port < 1 || port > 65535) return { error: 'A port is a whole number from 1 to 65535.' };
  return { port };
}

/** The proxy's matching rule: is this host covered by a list of patterns? */
export function hostListed(host, allow) {
  const h = String(host || '').toLowerCase().replace(/\.$/, '');
  return (allow || []).some((entry) => h === entry || (entry.startsWith('*.') && h.endsWith(entry.slice(1))));
}

/** PATCH the global policy and put the server's answer in the store. Throws with the server's reason on refusal. */
export async function patchEgress(patch) {
  const s = await api.patchSettings({ egress: patch });
  if (s && s.egress) actions.setSettings(s);
  return s;
}

/**
 * Add a host to the user's GLOBAL list. The list is read fresh from the server first, so a list this page last
 * saw a while ago is never what gets written back. Returns {settings, added: bool}.
 */
export async function allowHostEverywhere(host) {
  const checked = checkHost(host);
  if (checked.error) throw new Error(checked.error);
  const fresh = await api.settings();
  const allow = (fresh.egress && fresh.egress.allow) || [];
  if (allow.includes(checked.host)) { actions.setSettings(fresh); return { settings: fresh, added: false }; }
  if (allow.length >= MAX_HOSTS) throw new Error(`The list is full (${MAX_HOSTS} sites). Remove one first.`);
  const settings = await patchEgress({ allow: allow.concat(checked.host) });
  return { settings, added: true };
}

/** Add a host to ONE thread's extra list (its `egress_allow`), read fresh first. Returns {thread, added}. */
export async function allowHostForThread(threadId, host) {
  const checked = checkHost(host);
  if (checked.error) throw new Error(checked.error);
  const fresh = await api.thread(threadId);
  const allow = (fresh.settings && fresh.settings.egress_allow) || [];
  if (allow.includes(checked.host)) { actions.upsertThread(fresh); return { thread: fresh, added: false }; }
  if (allow.length >= MAX_HOSTS) throw new Error(`This thread’s list is full (${MAX_HOSTS} sites). Remove one first.`);
  const thread = await api.patchThread(threadId, { settings: { egress_allow: allow.concat(checked.host) } });
  if (thread && thread.id) actions.upsertThread(thread);
  return { thread, added: true };
}

/** Take a host off the user's GLOBAL list, read fresh first. */
export async function removeHostEverywhere(host) {
  const fresh = await api.settings();
  const allow = (fresh.egress && fresh.egress.allow) || [];
  if (!allow.includes(host)) { actions.setSettings(fresh); return { settings: fresh, removed: false }; }
  const settings = await patchEgress({ allow: allow.filter((h) => h !== host) });
  return { settings, removed: true };
}

/** Take a host off ONE thread's extra list, read fresh first. */
export async function removeHostForThread(threadId, host) {
  const fresh = await api.thread(threadId);
  const allow = (fresh.settings && fresh.settings.egress_allow) || [];
  if (!allow.includes(host)) { actions.upsertThread(fresh); return { thread: fresh, removed: false }; }
  const thread = await api.patchThread(threadId, { settings: { egress_allow: allow.filter((h) => h !== host) } });
  if (thread && thread.id) actions.upsertThread(thread);
  return { thread, removed: true };
}

/** Close a port in the global policy, read fresh first. The last port cannot be closed. */
export async function removePort(port) {
  const fresh = await api.settings();
  const ports = (fresh.egress && fresh.egress.ports) || [];
  if (!ports.includes(port)) { actions.setSettings(fresh); return { settings: fresh, removed: false }; }
  if (ports.length <= 1) throw new Error('At least one port must stay open. Add another before removing this one.');
  const settings = await patchEgress({ ports: ports.filter((p) => p !== port) });
  return { settings, removed: true };
}

/** Everything a thread's sandboxes may reach in allowlist mode: the built-in sites (if on), your list, the thread's list. */
export function effectiveAllow(egress, thread) {
  const e = egress || {};
  return (e.use_defaults === false ? [] : (e.defaults || [])).concat(e.allow || [], (thread && thread.settings && thread.settings.egress_allow) || []);
}

/** Open one more port in the global policy, read fresh first. */
export async function allowPort(port) {
  const fresh = await api.settings();
  const ports = (fresh.egress && fresh.egress.ports) || [];
  if (ports.includes(port)) { actions.setSettings(fresh); return { settings: fresh, added: false }; }
  if (ports.length >= MAX_PORTS) throw new Error(`The port list is full (${MAX_PORTS} ports). Remove one first.`);
  const settings = await patchEgress({ ports: ports.concat(port).sort((a, b) => a - b) });
  return { settings, added: true };
}

const FIXABLE = ['host not on the allowlist', 'ip address not listed'];

/**
 * What a refusal means and what, if anything, the user can do about it.
 * Returns {why: sentence, fix: 'host' | 'port' | null}.
 */
export function explainRefusal(reason, port) {
  const r = String(reason || '');
  if (FIXABLE.includes(r)) return { why: r === 'ip address not listed' ? 'a bare IP address is refused unless that exact address is listed' : 'not on the allowlist', fix: 'host' };
  if (r === 'port not allowed') return { why: `port ${port} is not open`, fix: 'port' };
  if (r === 'private address') return { why: 'it is, or resolves to, a private address, which sandboxes can never reach', fix: null };
  if (r === 'unknown client') return { why: 'a request from an unrecognised sandbox is refused whatever it asks for', fix: null };
  if (r === 'no policy') return { why: 'the proxy had no policy to read, so it refused everything', fix: null };
  if (r === 'invalid host' || r === 'invalid port') return { why: `the request named an ${r}`, fix: null };
  return { why: r || 'no reason was recorded', fix: null };
}
