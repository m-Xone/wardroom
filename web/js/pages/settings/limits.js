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
  ['max_review_rounds', 'Review rounds', 'How many times a task can bounce through review'],
  ['mission_budget_usd', 'Mission budget ($)', 'A mission pauses once its crew has spent this much, until you raise it. 0 for no limit'],
  ['daily_budget_usd', 'Daily limit ($)', 'Every agent pauses for the rest of the day once this much is spent. 0 for no limit'],
  ['question_reminder_minutes', 'Question reminder (minutes)', 'The lead reminds you, once, of a question you have not answered after this long. 0 for never'],
];
// Spending ceilings are dollar amounts (estimated at list prices) and may be 0; the rest are counts of at least 1.
const MONEY = ['mission_budget_usd', 'daily_budget_usd'];
const ZERO_OK = [...MONEY, 'question_reminder_minutes'];
// These three have a section of their own (below).
const LINEAGE = ['lifespan_tokens', 'estate_size', 'legacy_reflection'];
// 0 | 1 limits are switches, not number fields.
const SWITCHES = ['acceptance'];

const numberOrNull = (text) => (text === '' ? null : Number(text));
const isNumber = (v) => typeof v === 'number' && Number.isFinite(v);

export function LimitsSection({ settings }) {
  const known = LIMITS.map((l) => l[0]);
  const limits = settings.limits || {};
  // Any other numeric limit the server has (a newer backend) gets a plain field, so it is never hidden.
  const extraKeys = Object.keys(limits).filter((k) => !known.includes(k) && !LINEAGE.includes(k) && !SWITCHES.includes(k) && typeof limits[k] === 'number');
  const switches = SWITCHES.filter((k) => k in limits);
  const numeric = known.filter((k) => k in limits).concat(extraKeys);
  const keys = numeric.concat(switches);
  const labels = { ...Object.fromEntries(LIMITS.map(([k, label]) => [k, label])), acceptance: 'Independent check' };
  const s = useSlice(settings, 'limits', keys, labels);
  const rows = LIMITS.filter(([k]) => keys.includes(k)).concat(extraKeys.map((k) => [k, roleLabel(k), '']));
  const bad = numeric.filter((k) => !isNumber(s.form[k]) || s.form[k] < (ZERO_OK.includes(k) ? 0 : 1) || (!MONEY.includes(k) && !Number.isInteger(s.form[k])));
  const valid = !bad.length;
  return html`<${Section} id="set-limits" title="Limits" desc="Guard rails on how much work runs at once and what it may cost, and when to be reminded. Costs are estimated at list prices.">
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
        hint="An inspector that took no part in the work checks the result against the brief. It can send the mission back to its director once; a report that still does not pass after the second check is delivered anyway, clearly marked as not accepted. Switched off, reports are delivered as the director wrote them. Solo orders are never checked."
        onChange=${(on) => s.patch({ acceptance: on ? 1 : 0 })} />` : null}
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
    : `Now ${fmtTokens(life)} tokens. A lead reaches this after a long conversation; most specialists never do.`;
  return html`<${Section} id="set-lineage" title="Lifespan and lessons"
    desc="When an agent hands its seat to a successor, and how much each family passes down. See Lineage for the families themselves.">
    <form class="set-form" onSubmit=${(e) => { e.preventDefault(); if (valid) s.save(); }}>
      <div class="field-row">
        ${'lifespan_tokens' in s.form ? html`<${Field} label="Agent lifespan (tokens)"
          hint=${`An agent whose context grows past this writes a testament and hands over to a successor that starts light. 0 means never. ${lifeNote}`}>
          <input class="input" type="number" min="0" max=${LIFESPAN_MAX} step="1000" inputmode="numeric" value=${life == null ? '' : life}
            aria-invalid=${problems.length && !(isNumber(life) && life >= 0 && life <= LIFESPAN_MAX && Number.isInteger(life)) ? 'true' : null}
            onInput=${(e) => s.patch({ lifespan_tokens: numberOrNull(e.target.value) })} />
        <//>` : null}
        ${'estate_size' in s.form ? html`<${Field} label="Lessons kept per family"
          hint=${`The most lessons a role keeps, and a new agent is shown, at each level (${ESTATE_MIN} to ${ESTATE_MAX}). When a family is full, a new lesson displaces the lowest-ranked one that you have not pinned or locked.`}>
          <input class="input" type="number" min=${ESTATE_MIN} max=${ESTATE_MAX} step="1" inputmode="numeric" value=${estate == null ? '' : estate}
            aria-invalid=${problems.length && !(isNumber(estate) && estate >= ESTATE_MIN && estate <= ESTATE_MAX && Number.isInteger(estate)) ? 'true' : null}
            onInput=${(e) => s.patch({ estate_size: numberOrNull(e.target.value) })} />
        <//>` : null}
      </div>
      ${'legacy_reflection' in s.form ? html`<${Switch} checked=${s.form.legacy_reflection === 1} label="Ask agents for lessons when they finish"
        hint="An agent whose work has settled is asked, once, what it would pass on to the next agent of its role. Switched off, families stop learning; existing lessons are still inherited."
        onChange=${(on) => s.patch({ legacy_reflection: on ? 1 : 0 })} />` : null}
      ${!valid ? html`<${ErrorBox} error=${problems.join(' ')} compact />` : null}
      <${SaveRow} s=${{ ...s, dirty: s.dirty && valid }} />
    </form>
  <//>`;
}
