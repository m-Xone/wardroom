// A question the lead put to the user with ask_user: the choices as one-click rows, and always a box for any
// other answer. It stays open until it is answered here or by a message typed in the conversation.
import { html, useState } from '../lib/preact.js';
import { clock, fullTime } from '../lib/time.js';
import { api } from '../api.js';
import { actions } from '../store.js';
import { attempt } from './overlays.js';
import { Markdown, cx } from './ui.js';

export function Question({ message: m, author }) {
  const meta = m.meta || {};
  const options = meta.options || [];
  const open = meta.status === 'open';
  const answer = meta.answer || null;
  const [busy, setBusy] = useState(false);
  const [other, setOther] = useState('');

  const send = async (body) => {
    if (busy || !open) return;
    setBusy(true);
    const out = await attempt(() => api.answerQuestion(m.id, body));
    setBusy(false);
    if (out && out.question) {
      actions.updateMessage(out.question);
      actions.addMessage(out.message);
    }
  };
  const sendOther = (e) => {
    e.preventDefault();
    if (other.trim()) send({ text: other.trim() });
  };

  return html`<div class=${cx('msg msg-agent question', open ? 'is-open' : 'is-answered')}>
    <div class="msg-head">
      ${author}
      <span class="question-kicker">${open ? 'needs your answer' : 'answered'}</span>
      <time class="time" title=${fullTime(m.created_at)}>${clock(m.created_at)}</time>
    </div>
    <${Markdown} text=${m.content} />
    ${options.length ? html`<ul class="question-options" aria-label="Answers to choose from">
      ${options.map((o) => {
        const picked = answer && answer.option === o.label;
        const body = html`<span class="question-label">${picked ? '✓ ' : ''}${o.label}</span>
          ${o.description ? html`<span class="question-desc">${o.description}</span>` : null}`;
        return html`<li key=${o.label} class=${cx(picked && 'is-picked')}>
          ${open ? html`<button type="button" class="question-option" disabled=${busy} onClick=${() => send({ option: o.label })}>${body}</button>`
            : html`<div class="question-option">${body}</div>`}
        </li>`;
      })}
    </ul>` : null}
    ${open ? html`<form class="question-other" onSubmit=${sendOther}>
      <input class="input" type="text" value=${other} disabled=${busy} onInput=${(e) => setOther(e.target.value)}
        placeholder=${options.length ? 'Something else…' : 'Your answer…'} aria-label=${options.length ? 'Another answer' : 'Your answer'} />
      <button type="submit" class="btn btn-sm" disabled=${busy || !other.trim()}>Answer</button>
    </form>` : answer && answer.via === 'default' ? html`<p class="question-note">No answer in time. The lead went on with ${answer.option}.</p>`
      : answer && answer.via === 'message' ? html`<p class="question-note">Answered in the conversation.</p>` : null}
  </div>`;
}
