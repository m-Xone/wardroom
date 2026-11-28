// One vocabulary for missions, used by every view that names one: the conversation, the thread list, mission
// control, the agent page, global activity and the command palette. A mission is either a crew mission (a
// director plans it and staffs a crew) or a solo order (one specialist does all of it and reports to the lead),
// and a crew mission's report is checked by an independent inspector before it is delivered (docs/API.md §1.1).
import { roleLabel, statusLabel } from './format.js';

export const OPEN_MISSION = ['queued', 'running'];

export function isOpenMission(m) {
  return !!m && OPEN_MISSION.includes(m.status);
}

/** One specialist reporting to the lead, no director. Older missions carry no `mode`: they are crew missions. */
export function isSolo(m) {
  return !!m && m.mode === 'solo';
}

const an = (word) => (/^[aeiou]/i.test(word) ? `an ${word}` : `a ${word}`);

/** "an engineer": the specialist of a solo order, by role, for a sentence. */
export function specialistWords(m) {
  return m && m.role ? an(roleLabel(m.role).toLowerCase()) : 'a specialist';
}

/** "the engineer" for a solo order, "the crew" otherwise: who is doing the work. */
export function workersWords(m) {
  if (!isSolo(m)) return 'the crew';
  return m.role ? `the ${roleLabel(m.role).toLowerCase()}` : 'the specialist';
}

/** What a mission is, in two or three words: "Solo order" or "Crew mission". */
export function missionKind(m) {
  return isSolo(m) ? 'Solo order' : 'Crew mission';
}

/**
 * Where the independent check of a mission's report stands, or null when it has none (a solo order, the check
 * switched off, or no report handed in yet).
 *   words      a clause that completes "It is …" / "The report was …"
 *   tone       '' | 'ok' | 'warn'
 *   attention  true when the report reached the user WITHOUT passing the check: something they should know
 */
export function acceptanceOf(m) {
  const a = m && m.acceptance;
  if (!a || !a.state) return null;
  const again = Number(a.round) > 1;
  const base = { state: a.state, round: Number(a.round) || 0, findings: a.findings || null, tone: '', attention: false };
  switch (a.state) {
    case 'pending':
      return { ...base, words: again ? 'being checked again by an inspector' : 'being checked independently' };
    case 'sent_back':
      return { ...base, words: again ? 'sent back by the inspector a second time' : 'sent back by the inspector' };
    case 'accepted':
      return { ...base, tone: 'ok', words: again ? 'accepted by the inspector on the second check' : 'accepted by the inspector' };
    case 'skipped':
      return { ...base, tone: 'warn', attention: true, words: 'delivered without passing its independent check' };
    case 'unavailable':
      return { ...base, tone: 'warn', attention: true, words: 'delivered unchecked: the independent check could not be carried out' };
    default:
      return { ...base, words: `independent check: ${statusLabel(a.state)}` };
  }
}

/** The clause alone; '' when the mission has no check. */
export function acceptanceWords(m) {
  const a = acceptanceOf(m);
  return a ? a.words : '';
}

/** A full sentence for the two outcomes the user must not miss; '' otherwise. */
export function acceptanceWarning(m) {
  const a = acceptanceOf(m);
  if (!a || !a.attention) return '';
  return a.state === 'skipped'
    ? 'This report was delivered without passing its independent check: the inspector sent it back and the limit of two checks was reached. Read it with that in mind.'
    : 'The independent check could not be carried out, so this report was delivered unchecked.';
}

/** The verdict an inspector gave in one acceptance task, in words. `verdict` is approve | revise | reject | null. */
export function checkVerdictWords(verdict, status) {
  if (verdict === 'approve') return 'accepted it';
  if (verdict === 'revise' || verdict === 'reject') return 'sent it back';
  if (status === 'failed') return 'could not complete the check';
  if (status === 'cancelled') return 'check cancelled';
  return 'checking now';
}

/** A task that a reviewer rejected is `failed`, and its result says so. */
export function rejectedInReview(task) {
  return !!task && task.status === 'failed' && /##\s*Rejected in review/i.test(task.result || '');
}
