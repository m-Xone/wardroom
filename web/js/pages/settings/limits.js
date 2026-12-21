// Settings: limits. Two forms over the same `limits` slice, each sending only its own keys:
//   Limits                 how much runs at once and what it may cost
//   Lifespan and lessons   when an agent hands over to a successor, and how much a family keeps
import { html } from '../../lib/preact.js';
import { fmtTokens, roleLabel } from '../../lib/format.js';
import { ErrorBox, Field } from '../../components/ui.js';
import { SaveRow, Section, Switch, useSlice } from './common.js';

const LIMITS = [
  ['max_concurrent_agents', 'Concurrent agents', 'Agents running at the same time, across all threads'],
  ['max_agents_per_mission', 'Agents per mission', 'Agents working at once on one mission; further tasks wait their turn'],
  ['max_concurrent_missions', 'Concurrent missions', 'Missions running at once; the rest wait in the queue'],
  ['max_agents_per_user', 'Agents per person', 'Agents one person can have running at once. 0 for no limit'],
  ['daily_budget_per_user_usd', 'Daily limit per person ($)', 'What one person’s agents may cost in a day, whatever limit they set themselves. 0 for no limit'],
  ['max_apps_per_namespace', 'Apps per namespace', 'Hosted apps one namespace can have. 0 for no limit'],
  ['max_apps_per_user', 'Apps per person', 'Hosted apps one person’s threads can have, in all namespaces together. 0 for no limit'],
  ['max_apps', 'Apps altogether', 'Hosted apps on this Wardroom. 0 for no limit'],
  ['max_apps_running', 'Apps running at a time', 'Those with a server of their own. One that nobody uses makes way for another. 0 for no limit'],
  ['app_memory_mb', 'Memory per app (MB)', 'Counts from the app’s next start'],
  ['app_disk_mb', 'Disk per app (MB)', 'Its releases and its data. An app that goes over it is stopped'],
  ['app_idle_minutes', 'Unused apps stop after (minutes)', 'The next visit starts them again. 0 for never'],
  ['max_review_rounds', 'Review rounds', 'Maximum number of reviews per task'],
  ['mission_budget_usd', 'Mission budget ($)', 'A mission that has spent this much pauses until you raise its budget. 0 for no limit'],
  ['long_mission_budget_usd', 'Long mission budget ($)', 'For missions the lead marks as taking days. 0 to use the mission budget'],
  ['goal_budget_usd', 'Goal budget ($)', 'What all the missions of one new goal may cost together. 0 for no limit'],
  ['daily_budget_usd', 'Daily limit ($)', 'Once this much is spent, your agents pause until tomorrow. 0 for no limit'],
  ['max_inspections', 'Independent checks', 'How many times one report can be checked. Long missions get two more'],
  ['question_reminder_minutes', 'Question reminder (minutes)', 'How long before the lead reminds you, once, of an unanswered question. 0 for never'],
];
// Spending ceilings are dollar amounts (estimated at list prices) and may be 0; the rest are counts of at least 1.
const MONEY = ['mission_budget_usd', 'long_mission_budget_usd', 'goal_budget_usd', 'daily_budget_usd', 'daily_budget_per_user_usd'];
const ZERO_OK = [...MONEY, 'question_reminder_minutes', 'max_agents_per_user', 'max_apps_per_namespace', 'max_apps_per_user', 'max_apps', 'max_apps_running', 'app_idle_minutes'];
// These three have a section of their own (below).
const LINEAGE = ['lifespan_tokens', 'estate_size', 'legacy_reflection'];
// 0 | 1 limits are switches, not number fields.
const SWITCHES = ['acceptance', 'question_defaults'];

const numberOrNull = (text) => (text === '' ? null : Number(text));
const isNumber = (v) => typeof v === 'number' && Number.isFinite(v);

export function LimitsSection({ settings }) {
  const known = LIMITS.map((l) => l[0]);
  // What is the same for everyone is an administrator's to change; other people's forms leave it out.
  const admin = !settings.user || settings.user.role === 'admin';
  const locked = admin ? [] : settings.shared_limits || [];
  const limits = Object.fromEntries(Object.entries(settings.limits || {}).filter(([k]) => !locked.includes(k)));
  // Any other numeric limit the server has (a newer backend) gets a plain field, so it is never hidden.
  const extraKeys = Object.keys(limits).filter((k) => !known.includes(k) && !LINEAGE.includes(k) && !SWITCHES.includes(k) && typeof limits[k] === 'number');
  const switches = SWITCHES.filter((k) => k in limits);
  const numeric = known.filter((k) => k in limits).concat(extraKeys);
  const keys = numeric.concat(switches);
  const labels = { ...Object.fromEntries(LIMITS.map(([k, label]) => [k, label])), acceptance: 'Independent check', question_defaults: 'Default answers' };
  const s = useSlice(settings, 'limits', keys, labels);
  const rows = LIMITS.filter(([k]) => keys.includes(k)).concat(extraKeys.map((k) => [k, roleLabel(k), '']));
  const bad = numeric.filter((k) => !isNumber(s.form[k]) || s.form[k] < (ZERO_OK.includes(k) ? 0 : 1) || (!MONEY.includes(k) && !Number.isInteger(s.form[k])));
  const valid = !bad.length;
  return html`<${Section} id="set-limits" title="Limits" desc="How much work runs at once, what it may cost, and when to remind you. Costs are estimated at list prices.">
    <form class="set-form" onSubmit=${(e) => { e.preventDefault(); if (valid) s.save(); }}>
      <div class="limit-grid">
        ${rows.map(([k, label, hint]) => html`<${Field} key=${k} label=${label} hint=${hint}>
          <input class="input" type="number" min=${ZERO_OK.includes(k) ? '0' : '1'} step=${MONEY.includes(k) ? 'any' : '1'}
            inputmode=${MONEY.includes(k) ? 'decimal' : 'numeric'} value=${s.form[k] == null ? '' : s.form[k]}
            aria-invalid=${bad.includes(k) ? 'true' : null}
            onInput=${(e) => s.patch({ [k]: numberOrNull(e.target.value) })} />
        <//>`)}
      </div>
      ${switches.includes('acceptance') ? html`<${Switch} checked=${s.form.acceptance === 1} label="Check every crew mission independently before its report is delivered"
        hint="An independent inspector checks each crew’s report and can send it back. A report that never passes is delivered, marked as not accepted. Solo orders are never checked."
        onChange=${(on) => s.patch({ acceptance: on ? 1 : 0 })} />` : null}
      ${switches.includes('question_defaults') ? html`<${Switch} checked=${s.form.question_defaults === 1} label="Let the lead go on with a default when you do not answer"
        hint="Only for choices that are easy to undo, and only after the time stated in the question. When off, questions wait for you."
        onChange=${(on) => s.patch({ question_defaults: on ? 1 : 0 })} />` : null}
      ${!valid ? html`<${ErrorBox} error="Every limit needs a value. Counts are whole numbers of 1 or more; the spending limits and the question reminder may be 0." compact />` : null}
      <${SaveRow} s=${{ ...s, dirty: s.dirty && valid }} />
    </form>
  <//>`;
}

const LIFESPAN_MAX = 2000000;
const ESTATE_MIN = 3;
const ESTATE_MAX = 40;

export function LineageSection({ settings }) {
  const have = LINEAGE.filter((k) => k in (settings.limits || {}));
  const s = useSlice(settings, 'limits', have, { lifespan_tokens: 'Agent lifespan', estate_size: 'Lessons kept per family', legacy_reflection: 'Ask agents for lessons' });
  if (!have.length) return null;          // an older backend without lineage
  const life = s.form.lifespan_tokens;
  const estate = s.form.estate_size;
  const problems = [];
  if ('lifespan_tokens' in s.form && !(isNumber(life) && Number.isInteger(life) && life >= 0 && life <= LIFESPAN_MAX)) {
    problems.push(`Agent lifespan is a whole number of tokens from 0 to ${LIFESPAN_MAX.toLocaleString('en-US')}.`);
  }
  if ('estate_size' in s.form && !(isNumber(estate) && Number.isInteger(estate) && estate >= ESTATE_MIN && estate <= ESTATE_MAX)) {
    problems.push(`Lessons kept per family is a whole number from ${ESTATE_MIN} to ${ESTATE_MAX}.`);
  }
  const valid = !problems.length;
  const lifeNote = !isNumber(life) ? '' : life === 0 ? 'Agents never retire of old age.'
    : `Currently ${fmtTokens(life)} tokens. Leads reach this after a long conversation; most specialists never do.`;
  return html`<${Section} id="set-lineage" title="Lifespan and lessons"
    desc="When an agent hands over to a successor, and how many lessons it passes on.">
    <form class="set-form" onSubmit=${(e) => { e.preventDefault(); if (valid) s.save(); }}>
      <div class="field-row">
        ${'lifespan_tokens' in s.form ? html`<${Field} label="Agent lifespan (tokens)"
          hint=${`When an agent’s context grows past this, it writes a handover note (its testament) and a successor takes over. 0 for never. ${lifeNote}`}>
          <input class="input" type="number" min="0" max=${LIFESPAN_MAX} step="1000" inputmode="numeric" value=${life == null ? '' : life}
            aria-invalid=${problems.length && !(isNumber(life) && life >= 0 && life <= LIFESPAN_MAX && Number.isInteger(life)) ? 'true' : null}
            onInput=${(e) => s.patch({ lifespan_tokens: numberOrNull(e.target.value) })} />
        <//>` : null}
        ${'estate_size' in s.form ? html`<${Field} label="Lessons kept per family"
          hint=${`Maximum lessons kept for a role, and shown to each new agent, at each level (${ESTATE_MIN} to ${ESTATE_MAX}). At the limit, a new lesson replaces the lowest-ranked one that is not pinned or locked.`}>
          <input class="input" type="number" min=${ESTATE_MIN} max=${ESTATE_MAX} step="1" inputmode="numeric" value=${estate == null ? '' : estate}
            aria-invalid=${problems.length && !(isNumber(estate) && estate >= ESTATE_MIN && estate <= ESTATE_MAX && Number.isInteger(estate)) ? 'true' : null}
            onInput=${(e) => s.patch({ estate_size: numberOrNull(e.target.value) })} />
        <//>` : null}
      </div>
      ${'legacy_reflection' in s.form ? html`<${Switch} checked=${s.form.legacy_reflection === 1} label="Ask agents for lessons when they finish"
        hint="Each agent is asked once, when its work is done, what to pass on. When off, no new lessons are requested, but existing ones are still inherited."
        onChange=${(on) => s.patch({ legacy_reflection: on ? 1 : 0 })} />` : null}
      ${!valid ? html`<${ErrorBox} error=${problems.join(' ')} compact />` : null}
      <${SaveRow} s=${{ ...s, dirty: s.dirty && valid }} />
    </form>
  <//>`;
}
