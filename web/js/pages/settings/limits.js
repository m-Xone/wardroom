// Settings: limits. Two forms over the same `limits` slice, each sending only its own keys:
//   Limits                 how much runs at once and what it may cost
//   Memory and lessons     when a long session is summarised, when its agent hands over, and how much a family keeps
import { html } from '../../lib/preact.js';
import { roleLabel } from '../../lib/format.js';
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
  ['workspace_history_mb', 'File history per thread (MB)', 'Earlier versions of a thread’s files. Over this, the oldest are deleted for good. 0 for no limit'],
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
const ZERO_OK = [...MONEY, 'question_reminder_minutes', 'max_agents_per_user', 'max_apps_per_namespace', 'max_apps_per_user', 'max_apps', 'max_apps_running', 'app_idle_minutes', 'workspace_history_mb'];
// These have a section of their own (below).
const LINEAGE = ['compact_at_tokens', 'rest_compact_at_tokens', 'keep_recent_tokens', 'compactions_before_handover', 'lifespan_tokens', 'estate_size', 'legacy_reflection'];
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

// [limit, name, lowest, highest, step, what it means]
const COUNTS = [
  ['compact_at_tokens', 'Summarise a session at (tokens)', 100000, 900000, 10000,
    'When an agent’s session grows past this, its earlier part is replaced by a summary. The full history is kept, and agents can search it. '
    + 'Each step costs little while a large session is in the model’s cache, but waking an agent after an hour or more reads all of it again at full price: about $7 at 900,000 tokens with Opus.'],
  ['rest_compact_at_tokens', 'Summarise early at rest at (tokens)', 0, 900000, 10000,
    'An agent that has been quiet for most of an hour is summarised from this size on, so that waking it later costs little. Lower saves money and loses detail. 0 for never.'],
  ['keep_recent_tokens', 'Kept word for word (tokens)', 5000, 200000, 5000,
    'How much of the latest part stays as it is when the rest is summarised, at most. It can be less, where that lets the summary be made from what is in the model’s cache. Never more than a quarter of the size above, but the latest answer always stays.'],
  ['compactions_before_handover', 'Summaries before handing over', 0, 50, 1,
    'After this many, the agent writes a handover note (its testament) and a successor takes over. 0 for never.'],
  ['lifespan_tokens', 'Hand over at (tokens)', 0, 2000000, 1000,
    'Optional: hand over as soon as a session reaches this size, summarised or not. 0 to leave it to the number of summaries.'],
  ['estate_size', 'Lessons kept per family', 3, 40, 1,
    'Maximum lessons kept for a role, and shown to each new agent, at each level. At the limit, a new lesson replaces the lowest-ranked one that is not pinned or locked.'],
];

export function LineageSection({ settings }) {
  const have = LINEAGE.filter((k) => k in (settings.limits || {}));
  const s = useSlice(settings, 'limits', have, { ...Object.fromEntries(COUNTS.map(([k, label]) => [k, label])), legacy_reflection: 'Ask agents for lessons' });
  if (!have.length) return null;          // an older backend without lineage
  const fits = ([k, , lo, hi]) => Number.isInteger(s.form[k]) && s.form[k] >= lo && s.form[k] <= hi;
  const counts = COUNTS.filter(([k]) => k in s.form);
  const problems = counts.filter((c) => !fits(c)).map(([, label, lo, hi]) =>
    `${label}: a whole number from ${lo.toLocaleString('en-US')} to ${hi.toLocaleString('en-US')}.`);
  const valid = !problems.length;
  return html`<${Section} id="set-lineage" title="Memory and lessons"
    desc="How long an agent’s session may get, when it hands over to a successor, and how many lessons it passes on.">
    <form class="set-form" onSubmit=${(e) => { e.preventDefault(); if (valid) s.save(); }}>
      <div class="limit-grid">
        ${counts.map((c) => { const [k, label, lo, hi, step, hint] = c; return html`<${Field} key=${k} label=${label} hint=${hint}>
          <input class="input" type="number" min=${lo} max=${hi} step=${step} inputmode="numeric" value=${s.form[k] == null ? '' : s.form[k]}
            aria-invalid=${fits(c) ? null : 'true'}
            onInput=${(e) => s.patch({ [k]: numberOrNull(e.target.value) })} />
        <//>`; })}
      </div>
      ${'legacy_reflection' in s.form ? html`<${Switch} checked=${s.form.legacy_reflection === 1} label="Ask agents for lessons when they finish"
        hint="Each agent is asked once, when its work is done, what to pass on. When off, no new lessons are requested, but existing ones are still inherited."
        onChange=${(on) => s.patch({ legacy_reflection: on ? 1 : 0 })} />` : null}
      ${!valid ? html`<${ErrorBox} error=${problems.join(' ')} compact />` : null}
      <${SaveRow} s=${{ ...s, dirty: s.dirty && valid }} />
    </form>
  <//>`;
}
