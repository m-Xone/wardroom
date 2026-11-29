// The vocabulary of memory: four levels, three kinds, and which combinations exist (docs/API.md §1.4).
// Everything that names a level in the interface, or decides what an editor may offer, reads from here.
import { roleLabel } from '../../lib/format.js';

/** scope → the kinds it holds. The API refuses anything outside this table, so the interface never offers it. */
export const ALLOWED = {
  global: ['memory', 'note'],
  family: ['lesson'],
  thread: ['memory', 'note', 'lesson'],
  mission: ['memory', 'note'],
};

export const KIND_LABEL = { memory: 'Memory', note: 'Note', lesson: 'Lesson' };
const KIND_WORD = { memory: 'memory', note: 'note', lesson: 'lesson' };
export const kindWord = (kind) => KIND_WORD[kind] || 'item';

/** The scopes a kind may live at, in order from widest to narrowest. */
export function scopesFor(kind) {
  return ['global', 'family', 'thread', 'mission'].filter((s) => ALLOWED[s].includes(kind));
}

/** What a scope means for a given kind, in the words the editor and the move dialog use. */
export function scopeChoice(scope, kind) {
  if (scope === 'global') return { label: 'Every thread', hint: kind === 'note' ? 'A document any agent can look up' : 'Something every agent is told about you' };
  if (scope === 'family') return { label: 'Every thread', hint: 'Agents of this role inherit it wherever they work' };
  if (scope === 'thread') {
    return { label: 'One thread', hint: kind === 'lesson' ? 'Only agents of this role in that thread inherit it' : 'Only that thread’s agents see it' };
  }
  return { label: 'One mission', hint: 'Working knowledge for that mission’s crew' };
}

/** The outline's four entries, in reading order. `level` is what the route's ?level= holds. */
export const LEVELS = [
  { level: 'global', title: 'About you', line: 'Facts and preferences every agent is told' },
  { level: 'family', title: 'Role families', line: 'Lessons passed between agents of the same role, in every thread' },
  { level: 'thread', title: 'Threads', line: 'What one thread’s agents know, and its missions’ working notes' },
  { level: 'notes', title: 'Notes', line: 'Longer documents shared by every thread' },
];
export const LEVEL_IDS = LEVELS.map((l) => l.level);

/** Which of the four outline levels an item belongs to. Every item belongs to exactly one. */
export function levelOf(m) {
  if (m.scope === 'global') return m.kind === 'note' ? 'notes' : 'global';
  if (m.scope === 'family') return 'family';
  return 'thread';
}

/** "engineers", "fact-checkers": a role as the people a lesson is for. Unknown roles get the same treatment. */
export function rolePlural(role, roles) {
  const known = (roles || []).find((r) => r.id === role);
  const label = String((known && known.label) || roleLabel(role)).toLowerCase();
  return /s$/.test(label) ? label : label + 's';
}

/** "a writer", "an engineer": a role's label in lower case with its article, for use inside a sentence. */
export function aRole(label) {
  const word = String(label || 'agent').toLowerCase();
  return `${/^[aeiou]/.test(word) ? 'an' : 'a'} ${word}`;
}

export function roleName(role, roles) {
  const known = (roles || []).find((r) => r.id === role);
  return (known && known.label) || roleLabel(role);
}

/** GET /memory parameters for a selection of the outline. A whole-level selection of Threads needs two requests. */
export function queriesFor(sel, status) {
  const base = { status };
  if (sel.q) return [{ ...base, q: sel.q }];
  if (sel.level === 'notes') return [{ ...base, scope: 'global', kind: 'note' }];
  if (sel.level === 'family') return [{ ...base, scope: 'family', role: sel.role || undefined }];
  if (sel.level === 'thread') {
    if (sel.mission) return [{ ...base, mission_id: sel.mission }];
    if (sel.thread) return [{ ...base, thread_id: sel.thread }];
    return [{ ...base, scope: 'thread' }, { ...base, scope: 'mission' }];
  }
  return [{ ...base, scope: 'global', kind: 'memory' }];
}

/** Does an item belong in the list for this selection? Used to drop rows that a live change moved elsewhere. */
export function matches(m, sel, status) {
  if ((m.status || 'active') !== status) return false;
  if (sel.q) return true;
  if (levelOf(m) !== sel.level) return false;
  if (sel.level === 'family') return !sel.role || m.role === sel.role;
  if (sel.level === 'thread') {
    if (sel.mission) return m.mission_id === sel.mission;
    if (sel.thread) return m.thread_id === sel.thread;
  }
  return true;
}

/** Where "New memory / note / lesson" should start from, given where the user is looking. Always a valid combination. */
export function defaultsFor(kind, sel) {
  const d = { kind, scope: kind === 'lesson' ? 'family' : 'global', thread_id: null, mission_id: null, role: null };
  if (sel && sel.level === 'thread' && sel.thread) {
    d.thread_id = sel.thread;
    if (sel.mission && kind !== 'lesson') { d.scope = 'mission'; d.mission_id = sel.mission; } else d.scope = 'thread';
  }
  if (kind === 'lesson' && sel && sel.level === 'family' && sel.role) d.role = sel.role;
  return d;
}

/** A link to the Memory page with a selection (the router's links.memory takes no query). */
export function memoryLink(query) {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(query || {})) if (v !== undefined && v !== null && v !== '') q.set(k, v);
  const s = q.toString();
  return s ? `#/memory?${s}` : '#/memory';
}

const once = (n) => (n === 1 ? 'once' : n === 2 ? 'twice' : `${n} times`);

/** A lesson's track record in words, or the sentence for one nobody has judged yet. */
export function trackRecord(m) {
  const s = m.stats || {};
  const parts = [];
  if (s.kept) parts.push(`kept by ${s.kept} ${s.kept === 1 ? 'successor' : 'successors'}`);
  if (s.revised) parts.push(`revised ${once(s.revised)}`);
  if (s.dropped) parts.push(`dropped ${once(s.dropped)}`);
  return parts.length ? parts.join(', ') : 'new, not yet confirmed by a successor';
}

const RETIRED_WHY = {
  'dropped by successors': 'successors dropped it more often than they kept it',
  'displaced by a newer lesson': 'a newer lesson replaced it when the family was full',
  'retired by the user': 'you retired it',
};
export function retiredWhy(m) {
  return RETIRED_WHY[m.retired_reason] || m.retired_reason || 'no reason was recorded';
}

export const LOCK_EXPLAINED = 'Locked: agents can endorse it, but cannot change or drop it.';
