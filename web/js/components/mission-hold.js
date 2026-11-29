// A mission on hold: the sentence that says why, and the one action a budget pause offers.
// Shared by the thread (where the user is told) and mission control (where they look for detail).
import { html, useState } from '../lib/preact.js';
import { fmtCost } from '../lib/format.js';
import { api } from '../api.js';
import { actions } from '../store.js';
import { attempt } from './overlays.js';

/** Why an open mission is not moving, in one sentence; empty when it is not on hold. */
export function holdText(m) {
  const h = m && m.hold;
  if (!h) return '';
  const detail = h.detail ? ` ${h.detail}` : '';
  if (h.reason === 'budget') return `Paused at its budget: ${fmtCost(m.spent_usd)} spent of ${fmtCost(m.budget_usd)}. Nothing was cancelled.`;
  if (h.reason === 'waiting') return `Waiting for an answer.${detail}`;
  if (h.reason === 'paused') return `Paused:${detail || ' you stopped an agent'}. Message them to continue.`;
  if (h.reason === 'error') return `Stopped on an error.${detail}`;
  // A solo order has no director: its one specialist is who to nudge.
  return `Gone quiet: no agent is active. Message ${m.mode === 'solo' || !m.director_agent_id ? 'the agent working on it' : 'the director'} to get it moving, or cancel the mission.`;
}

/** Which holds want the user's attention (a mission waiting for an answer is working as intended). */
export function holdTone(m) {
  const reason = m && m.hold && m.hold.reason;
  return reason === 'error' ? 'err' : reason === 'budget' || reason === 'stalled' ? 'warn' : '';
}

/** Add to a paused mission's budget and let the crew carry on. Renders nothing unless the mission is paused at its budget. */
export function RaiseBudget({ mission: m }) {
  const [amount, setAmount] = useState(() => Math.max(1, Math.round(m.budget_usd || 20)));
  const [busy, setBusy] = useState(false);
  if (!m.hold || m.hold.reason !== 'budget') return null;
  const valid = Number.isFinite(amount) && amount > 0;
  const submit = async (e) => {
    e.preventDefault();
    if (!valid || busy) return;
    setBusy(true);
    const out = await attempt(() => api.setMissionBudget(m.id, { add_usd: amount }), m.mode === 'solo' ? 'Budget raised; the work carries on' : 'Budget raised; the crew is carrying on');
    setBusy(false);
    if (out && out.id) actions.upsertMission(out);
  };
  return html`<form class="raise-budget" onSubmit=${submit}>
    <label class="raise-budget-amount">Add $
      <input class="input" type="number" min="0.01" step="any" inputmode="decimal" value=${Number.isFinite(amount) ? amount : ''}
        aria-label="Dollars to add to this mission's budget" onInput=${(e) => setAmount(e.target.value === '' ? NaN : Number(e.target.value))} />
    </label>
    <button type="submit" class="btn btn-sm btn-primary" disabled=${!valid || busy}>${busy ? 'Raising…' : 'Raise budget and continue'}</button>
  </form>`;
}
