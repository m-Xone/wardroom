// Where the user is needed, in words. One vocabulary and one link for each kind of item of GET /attention, used
// by the rail, the thread list, the conversation header and the command palette, so the same thing is called the
// same thing everywhere and always leads to the same place.
import { clip } from './format.js';
import { links } from '../router.js';

const NONE = [];

/**
 * @returns {{label: string, text: string, href: string}}
 *   label  two or three words for a row of a thread ("question for you")
 *   text   one sentence that stands on its own in a list of everything that needs the user
 *   href   where to go to deal with it
 */
export function attentionWords(item) {
  const mission = item.title ? `“${clip(item.title, 70)}”` : 'A mission';
  const inMission = () => links.threadActivity(item.thread_id, { mission: item.mission_id });
  switch (item.kind) {
    case 'question':
      return { label: 'question for you', text: item.detail ? `The lead asks: ${item.detail}` : 'The lead has a question for you.', href: links.thread(item.thread_id) };
    case 'budget':
      return { label: 'paused at its budget', text: `${mission} is paused at its budget (${item.detail || 'nothing was cancelled'}). Raise it to continue.`, href: inMission() };
    case 'stalled':
      return { label: 'gone quiet', text: `${mission} has gone quiet: no agent is active.`, href: inMission() };
    case 'error':
      return { label: 'stopped on an error', text: `${mission} stopped on an error.${item.detail ? ` ${item.detail}` : ''}`, href: inMission() };
    case 'unchecked':
      return { label: item.state === 'unavailable' ? 'report not checked' : 'report not accepted',
        text: item.state === 'unavailable' ? `${mission} was delivered unchecked: the independent check could not be carried out.`
          : `${mission} was delivered without passing its independent check.`, href: inMission() };
    case 'agent_error':
      return { label: 'agent stopped on an error', text: `${item.title || 'An agent'} stopped on an error.${item.detail ? ` ${item.detail}` : ''}`,
        href: item.agent_id ? links.agent(item.agent_id) : links.thread(item.thread_id) };
    case 'blocked':
      return { label: 'site blocked', text: `A sandbox was refused ${item.host || item.title}${item.count > 1 ? ` ${item.count} times` : ''}. Allow it if the work needs it.`,
        href: links.settings('blocked') };
    case 'goal_plan':
      return { label: 'plan to look at', text: `The plan for ${mission} is ready (${item.detail}). Start it when you agree.`, href: links.goals(item.goal_id) };
    case 'goal_budget':
      return { label: 'goal paused at its budget', text: `The goal ${mission} is paused at its budget (${item.detail}). Raise it to continue.`, href: links.goals(item.goal_id) };
    case 'goal_stuck':
      return { label: 'goal is stuck', text: `Nothing is happening on the goal ${mission}. Its lead needs your help.`, href: links.goals(item.goal_id) };
    case 'ownerless':
      return { label: 'has no owner', text: `“${clip(item.thread_title || 'A thread', 70)}” is paused: whoever started it has left. Open it to take it over.`,
        href: links.thread(item.thread_id) };
    case 'unreadable':
      return { label: 'cannot be read', text: item.detail, href: links.home() };
    case 'unknown_apps':
      return { label: 'unknown apps', text: `${item.title}: ${item.detail}`, href: links.apps() };
    case 'own_key':
      return { label: 'waiting for an API key', text: item.detail, href: links.settings('own-key') };
    case 'practice':
      return { label: 'recovery kit', text: item.detail, href: links.settings('people') };
    case 'hold_released':
      return { label: 'hold released', text: item.detail, href: links.settings('people') };
    case 'leaving':
      return { label: 'private data', text: `${item.title}. ${item.detail}`, href: links.settings('people') };
    case 'access_open':
      return { label: 'an administrator can read', text: `${item.title}: ${item.detail}`, href: links.settings('supervised') };
    case 'access_read':
      return { label: 'an administrator read', text: `${item.title}. ${item.detail}`, href: links.settings('supervised') };
    case 'emergency_review':
      return { label: 'emergency unlock', text: `${item.title}. ${item.detail}`, href: '/auth/unlock' };
    case 'security_key':
      return { label: 'security key', text: `${item.title}. ${item.detail}`, href: links.settings('supervised') };
    case 'watch':
      return { label: item.held ? 'agent paused by the watch' : 'agent to look at', text: `${item.title}. ${item.detail}`, href: item.finding_id ? links.watch(item.finding_id) : links.watch() };
    case 'watch_budget':
      return { label: 'watch budget spent', text: `${item.title}. ${item.detail}`, href: links.watch() };
    case 'daily_limit':
      return { label: 'daily limit reached', text: `Today’s spending limit has been reached (${item.detail}). Agents wait until tomorrow, or until you raise it.`,
        href: links.settings('limits') };
    case 'daily_soon':
      return { label: 'close to the daily limit', text: `You are close to today’s spending limit (${item.detail}). Raise it now if the work should not pause.`,
        href: links.settings('limits') };
    default:
      return { label: String(item.kind || 'needs you').replace(/[_-]+/g, ' '), text: item.detail || item.title || 'Something needs you.',
        href: item.thread_id ? links.thread(item.thread_id) : links.activity() };
  }
}

/** The attention items of one thread (stable empty list when there are none). */
export function threadAttention(attention, threadId) {
  if (!attention || !attention.threads || !attention.threads[threadId]) return NONE;
  return attention.items.filter((i) => i.thread_id === threadId);
}

/** "question for you · paused at its budget": what one thread needs, for its row in the thread list. */
export function threadAttentionLine(items) {
  const seen = new Set();
  const out = [];
  for (const i of items) {
    const { label } = attentionWords(i);
    if (!seen.has(label)) { seen.add(label); out.push(label); }
  }
  return out.join(' · ');
}
