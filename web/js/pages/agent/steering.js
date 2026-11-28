// Steering: tell the agent something, stop it, stop it and send it somewhere else, change what it runs on, or
// have it hand its seat to a successor. Docked under the stream. Says truthfully what each action will do now.
import { html, useEffect, useState } from '../../lib/preact.js';
import { Icon } from '../../lib/icons.js';
import { useAutoGrow, useNow } from '../../lib/hooks.js';
import { lsGet, lsSet } from '../../lib/storage.js';
import { ago } from '../../lib/time.js';
import { api } from '../../api.js';
import { actions, state, useStore } from '../../store.js';
import { AgentLink, Button, Field, IconButton, Select, Spinner, cx } from '../../components/ui.js';
import { Modal, attempt, confirmDialog, openMenu } from '../../components/overlays.js';
import { deliveryWords, gist, handOver, kindWords, systemName } from './words.js';

/** Resolve once `test()` holds, or after `ms` whatever happened. */
function waitUntil(test, ms) {
  return new Promise((resolve) => {
    const started = Date.now();
    const tick = () => {
      if (test() || Date.now() - started > ms) resolve();
      else setTimeout(tick, 120);
    };
    tick();
  });
}

function TuneDialog({ agent, onClose }) {
  const settings = useStore((s) => s.settings);
  const [model, setModel] = useState(agent.model);
  const [effort, setEffort] = useState(agent.effort);
  const [busy, setBusy] = useState(false);
  const models = ((settings && settings.models) || []).map((m) => ({ value: m.id, label: m.label }));
  const efforts = ((settings && settings.efforts) || []).map((e) => ({ value: e, label: e }));
  const body = {};
  if (model !== agent.model) body.model = model;
  if (effort !== agent.effort) body.effort = effort;
  const changed = Object.keys(body).length > 0;
  const save = async (e) => {
    e.preventDefault();
    if (!changed || busy) return;
    setBusy(true);
    const out = await attempt(() => api.patchAgent(agent.id, body), `Changed. ${agent.name} uses it from its next model call.`);
    setBusy(false);
    if (out && out.id) {
      actions.upsertAgent(out);
      onClose();
    }
  };
  return html`<${Modal} title=${`What ${agent.name} runs on`} size="sm" onClose=${onClose}>
    <form class="dialog-form" onSubmit=${save}>
      <${Field} label="Model"><${Select} value=${model} onChange=${setModel} options=${models} data-autofocus /><//>
      <${Field} label="Effort" hint="How hard the model thinks before it answers."><${Select} value=${effort} onChange=${setEffort} options=${efforts} /><//>
      <p class="dialog-text">The change applies from its next model call; a call already under way finishes on the old setting.
        ${agent.role === 'lead' ? ' For a lead this is the thread’s own setting, so the conversation notes the change.' : ' Only this agent changes: the rest of the crew keeps what it has.'}</p>
      <div class="dialog-actions">
        <${Button} variant="ghost" onClick=${onClose}>Cancel<//>
        <${Button} variant="primary" type="submit" busy=${busy} disabled=${!changed}>Change<//>
      </div>
    </form>
  <//>`;
}

/** Messages still sitting in the agent's queue: shown until it has read them. */
function Waiting({ items, now }) {
  if (!items.length) return null;
  const shown = items.slice(0, 3);
  return html`<div class="steer-queue" role="status">
    <span class="steer-queue-label">${items.length === 1 ? 'Waiting in its queue' : `${items.length} waiting in its queue`}</span>
    <ul>
      ${shown.map((i) => html`<li key=${i.id} class="truncate">
        <span class="steer-queue-kind">${kindWords(i.kind, i.peer.kind, 'in')}${i.peer.kind === 'agent'
          ? html` from <${AgentLink} id=${i.peer.agent_id} name=${i.peer.name} />`
          : i.peer.kind === 'system' && i.peer.name !== 'system' ? ` from ${systemName(i.peer.name)}` : ''}</span>
        <span class="steer-queue-gist">${gist(i.body, 110)}</span>
        <span class="time">${ago(i.ts, now)}</span>
      </li>`)}
      ${items.length > shown.length ? html`<li class="muted">and ${items.length - shown.length} more</li>` : null}
    </ul>
  </div>`;
}

export function Steering({ ctx, traffic, compact }) {
  const { agent, heir } = ctx;
  const id = agent.id;
  const name = agent.name || 'this agent';
  const draftKey = 'draft.agent.' + id;
  const [text, setText] = useState(() => lsGet(draftKey, ''));
  const [busy, setBusy] = useState('');
  const [tuning, setTuning] = useState(false);
  const input = useAutoGrow(text, 180);
  const now = useNow(15000);

  useEffect(() => { setText(lsGet(draftKey, '')); }, [draftKey]);

  if (agent.status === 'retired') {
    return html`<div class="steer is-retired">
      <p>${name} has retired, so it can no longer be told anything or stopped.
        ${heir ? html` <${AgentLink} agent=${heir} class="role-text" /> took over its seat${heir.status === 'retired' ? ' and has since retired too' : ': steer that agent instead'}.`
          : ' Nobody holds its seat now.'}</p>
    </div>`;
  }

  const update = (v) => { setText(v); lsSet(draftKey, v); };
  const running = agent.status === 'running';
  const content = text.trim();
  const waiting = ((traffic && traffic.items) || []).filter((i) => i.direction === 'in' && !i.delivered_at).reverse();

  const send = async () => {
    if (!content || busy) return;
    setBusy('send');
    const ok = await attempt(() => api.messageAgent(id, content), running ? `Sent. ${name} reads it at its next step.` : `Sent to ${name}.`);
    setBusy('');
    if (ok) update('');
    if (input.current) input.current.focus();
  };
  const stop = async () => {
    if (busy) return;
    setBusy('stop');
    await attempt(() => api.interruptAgent(id), `${name} was asked to stop`);
    setBusy('');
  };
  const redirect = async () => {
    if (!content || busy) return;
    setBusy('redirect');
    const asked = await attempt(() => api.interruptAgent(id));
    if (asked) {
      // The message must arrive after the turn has ended, or it is read alongside the stop and not acted on.
      await waitUntil(() => { const a = state.agents[id]; return !a || a.status !== 'running'; }, 20000);
      const ok = await attempt(() => api.messageAgent(id, content), `${name} stopped and was given the new instruction`);
      if (ok) update('');
    }
    setBusy('');
  };
  const retire = async () => {
    const ok = await confirmDialog({
      title: `Hand ${name}'s seat to a successor?`, confirmLabel: 'Hand over',
      body: html`<p><strong>${name}</strong> is asked to write a testament: what it was doing, what has been decided and what is
        still open. A fresh agent then takes over its seat with that note, its work and its queue, and an empty context.</p>
        <p>${name} retires for good. Its transcript stays readable.</p>`,
    });
    if (ok) await attempt(() => api.retireAgent(id), `${name} was asked to hand over`);
  };
  const more = (e) => {
    const ho = handOver(agent, ctx);
    openMenu(e.currentTarget, [
      { label: 'Change model or effort…', icon: 'settings', onSelect: () => setTuning(true) },
      { label: ho.ok ? 'Hand over to a successor…' : `Can’t hand over: ${ho.why}`, icon: 'lineage', disabled: !ho.ok, onSelect: retire },
    ]);
  };
  const onKey = (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      send();
    }
  };

  const stopTitle = running ? `Stop: ${name} ends the turn it is in at the next safe point. It keeps what it has done and sleeps until something wakes it.`
    : `${name} is not running, so there is nothing to stop.`;
  const redirectTitle = !running ? `${name} is not running: just send your message.`
    : !content ? 'Type the new instruction first.'
    : `Stop and redirect: ends the turn ${name} is in, then sends what you typed, so it wakes with the new instruction instead of carrying on.`;

  return html`<div class=${cx('steer', compact && 'is-compact')}>
    <${Waiting} items=${waiting} now=${now} />
    <div class=${cx('composer-box', busy === 'send' && 'is-sending')}>
      <textarea ref=${input} class="composer-input" rows="1" placeholder=${`Tell ${name} something`} aria-label=${`Tell ${name} something`}
        value=${text} disabled=${busy === 'send'} onInput=${(e) => update(e.target.value)} onKeyDown=${onKey}></textarea>
      <div class="composer-actions">
        <button type="button" class="composer-btn composer-send" disabled=${!content || !!busy} onClick=${send}
          aria-label=${`Send to ${name}`} title="Send (Enter)">
          ${busy === 'send' ? html`<${Spinner} size=${14} />` : html`<${Icon} name="send" size=${16} />`}
        </button>
      </div>
    </div>
    <div class="steer-row">
      <p class="steer-hint">${busy === 'redirect' ? `Waiting for ${name} to stop, then sending your instruction…` : deliveryWords(agent)}</p>
      <div class="steer-actions">
        ${compact ? null : html`<${Button} size="sm" busy=${busy === 'redirect'} disabled=${!running || !content || !!busy} onClick=${redirect}
          title=${redirectTitle}>Stop and redirect<//>`}
        <${Button} size="sm" variant="danger" icon="stop" busy=${busy === 'stop'} disabled=${!running || !!busy} onClick=${stop} title=${stopTitle}>Stop<//>
        ${compact ? null : html`<${IconButton} icon="more" label="More ways to steer" onClick=${more} />`}
      </div>
    </div>
  </div>
  ${tuning ? html`<${TuneDialog} agent=${agent} onClose=${() => setTuning(false)} />` : null}`;
}
