// Pieces every Settings section shares: the section frame, the save-one-slice form state, and a switch.
import { html, useEffect, useState } from '../../lib/preact.js';
import { api } from '../../api.js';
import { actions } from '../../store.js';
import { Button, cx } from '../../components/ui.js';
import { toast } from '../../components/overlays.js';

export function Section({ id, title, desc, children }) {
  return html`<section class="set-section card" id=${id || null} aria-label=${title}>
    <header class="set-head"><h2 class="set-title">${title}</h2>${desc ? html`<p class="set-desc">${desc}</p>` : null}</header>
    <div class="set-body">${children}</div>
  </section>`;
}

const pick = (obj, keys) => {
  const out = {};
  for (const k of keys) if (obj && k in obj) out[k] = obj[k];
  return out;
};

/** JSON with object keys in a fixed order, so two equal values always compare equal. */
function canon(v) {
  if (Array.isArray(v)) return `[${v.map(canon).join(',')}]`;
  if (v && typeof v === 'object') return `{${Object.keys(v).sort().map((k) => JSON.stringify(k) + ':' + canon(v[k])).join(',')}}`;
  return JSON.stringify(v === undefined ? null : v);
}

/**
 * Form state for part of one top-level slice of Settings, saved with PATCH /settings.
 * `keys` (optional) limits the form to those keys: only they are sent, and a change to another key of the same
 * slice (saved from another section) does not reset what is being typed here.
 * After a save the form shows what the server stored. If that differs from what was sent (limits are clamped to
 * their range, not refused), the user is told which values were adjusted instead of a bare "saved".
 */
export function useSlice(settings, key, keys, labels) {
  const current = keys ? pick(settings[key], keys) : (settings[key] || {});
  const base = canon(current);
  const [form, setForm] = useState(current);
  const [busy, setBusy] = useState(false);
  useEffect(() => { setForm(JSON.parse(base)); }, [base]);
  const dirty = canon(form) !== base;
  const save = async (e) => {
    if (e) e.preventDefault();
    if (busy) return;
    setBusy(true);
    try {
      const sent = form;
      const s = await api.patchSettings({ [key]: sent });
      if (!s || !s.llm) throw new Error('The server did not confirm the change.');
      actions.setSettings(s);
      const stored = s[key] || {};
      const adjusted = Object.keys(sent).filter((k) => canon(stored[k]) !== canon(sent[k]));
      if (adjusted.length) {
        setForm(keys ? pick(stored, keys) : stored);
        toast(`Saved, but ${adjusted.map((k) => `${(labels && labels[k]) || k.replace(/_/g, ' ')} was stored as ${JSON.stringify(stored[k])}`).join('; ')}.`, 'info');
      } else {
        toast('Settings saved', 'ok');
      }
    } catch (err) {
      toast(err && err.message ? err.message : 'The settings could not be saved', 'error');
    } finally {
      setBusy(false);
    }
  };
  const patch = (p) => setForm((f) => ({ ...f, ...p }));
  const reset = () => setForm(JSON.parse(base));
  return { form, patch, setForm, dirty, busy, save, reset };
}

export function SaveRow({ s }) {
  return html`<div class="row set-save">
    <${Button} variant="primary" type="submit" busy=${s.busy} disabled=${!s.dirty}>Save<//>
    <${Button} variant="ghost" disabled=${!s.dirty || s.busy} onClick=${s.reset}>Reset<//>
    ${s.dirty ? html`<span class="muted">Unsaved changes</span>` : null}
  </div>`;
}

/** An on/off switch with its label and an optional sentence under it. */
export function Switch({ checked, onChange, label, hint, disabled, busy }) {
  return html`<label class=${cx('switch', disabled && 'is-disabled', busy && 'is-busy')}>
    <input type="checkbox" role="switch" checked=${!!checked} disabled=${!!disabled || !!busy} aria-checked=${String(!!checked)}
      onChange=${(e) => onChange(e.target.checked)} />
    <span class="switch-track" aria-hidden="true"></span>
    <span class="switch-text"><span class="switch-label">${label}</span>${hint ? html`<span class="switch-hint">${hint}</span>` : null}</span>
  </label>`;
}
