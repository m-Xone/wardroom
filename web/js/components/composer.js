// Multiline message composer: Enter sends, Shift+Enter inserts a newline.
import { html, useEffect, useState } from '../lib/preact.js';
import { Icon } from '../lib/icons.js';
import { useAutoGrow } from '../lib/hooks.js';
import { lsGet, lsSet } from '../lib/storage.js';
import { Spinner, cx } from './ui.js';

export function Composer({ draftKey, placeholder, sending, onSend, working, onInterrupt, interrupting, autoFocus, hint, seed }) {
  const [text, setText] = useState(() => (draftKey ? lsGet('draft.' + draftKey, '') : ''));
  const ref = useAutoGrow(text, 260);

  useEffect(() => {
    setText(draftKey ? lsGet('draft.' + draftKey, '') : '');
    if (autoFocus && ref.current && window.matchMedia('(min-width: 701px)').matches) ref.current.focus();
  }, [draftKey]);

  const update = (v) => {
    setText(v);
    if (draftKey) lsSet('draft.' + draftKey, v);
  };

  // `seed` = {text, n}: put a suggested message in the box (a new `n` each time) for the user to edit and send.
  const seedN = seed ? seed.n : 0;
  useEffect(() => {
    if (!seedN) return;
    update(seed.text);
    if (ref.current) { ref.current.focus(); ref.current.setSelectionRange(seed.text.length, seed.text.length); }
  }, [seedN]);

  const submit = async () => {
    const content = text.trim();
    if (!content || sending) return;
    update('');
    const ok = await onSend(content);
    if (ok === false) update(content); // give the text back if the send failed outright
    if (ref.current) ref.current.focus();
  };

  const onKey = (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      submit();
    } else if (e.key === 'Escape' && !e.defaultPrevented) {
      // Leave the box (what was typed stays): single-letter shortcuts only act while nothing is being typed.
      e.target.blur();
      const main = document.getElementById('main');
      if (main) main.focus({ preventScroll: true });
    }
  };

  return html`<div class="composer">
    <div class=${cx('composer-box', sending && 'is-sending')}>
      <textarea ref=${ref} class="composer-input" rows="1" placeholder=${placeholder || 'Message'} aria-label=${placeholder || 'Message'}
        value=${text} disabled=${!!sending} onInput=${(e) => update(e.target.value)} onKeyDown=${onKey}></textarea>
      <div class="composer-actions">
        ${working && onInterrupt ? html`<button type="button" class="composer-btn composer-stop" disabled=${!!interrupting}
          onClick=${onInterrupt} aria-label="Interrupt all running agents in this thread" title="Interrupt running agents">
          ${interrupting ? html`<${Spinner} size=${13} />` : html`<${Icon} name="stop" size=${15} />`}<span>Interrupt</span>
        </button>` : null}
        <button type="button" class="composer-btn composer-send" disabled=${!text.trim() || !!sending} onClick=${submit}
          aria-label="Send message" title="Send (Enter)">
          ${sending ? html`<${Spinner} size=${14} />` : html`<${Icon} name="send" size=${16} />`}
        </button>
      </div>
    </div>
    <div class="composer-hint">${hint || html`<span class="kbd">Enter</span> to send · <span class="kbd">Shift</span>+<span class="kbd">Enter</span> for a new line`}</div>
  </div>`;
}
