// "Save to memory": keep what a post says where every agent will be shown it. The form starts filled in from
// the post; the saved item cites the post it came from.
import { html, useState } from '../../lib/preact.js';
import { plainSnippet } from '../../lib/markdown.js';
import { api } from '../../api.js';
import { Modal } from '../../components/overlays.js';
import { Button, ErrorBox, Field, Select } from '../../components/ui.js';

export function SaveMemoryDialog({ post, onClose, onSaved }) {
  const said = [post.lead_in, post.body].filter(Boolean).join('\n\n');
  const [title, setTitle] = useState(() => plainSnippet((post.lead_in || post.body || '').split('\n').find((l) => l.trim()) || '', 90));
  const [content, setContent] = useState(said);
  const [scope, setScope] = useState('thread');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const channel = post.thread_title || 'this thread';

  const save = async (e) => {
    e.preventDefault();
    if (!title.trim() || busy) return;
    setBusy(true);
    setError(null);
    try {
      const saved = await api.createMemory({ kind: 'memory', scope, thread_id: scope === 'thread' ? post.thread_id : null,
        title: title.trim(), content, source_ref: post.id });
      onSaved(saved);
    } catch (err) {
      setError(err);
      setBusy(false);
    }
  };

  return html`<${Modal} title="Save to memory" onClose=${onClose}>
    <form class="dialog-form" onSubmit=${save}>
      <p class="dialog-text">Agents are shown what is in memory when they start work. Edit this down to what is worth remembering.</p>
      ${error ? html`<${ErrorBox} error=${error} compact />` : null}
      <${Field} label="Title">
        <input class="input" data-autofocus value=${title} maxlength="300" onInput=${(e) => setTitle(e.target.value)} />
      <//>
      <${Field} label="What to remember" hint=${post.truncated ? 'The post was longer than what is shown here; only this much is saved.' : null}>
        <textarea class="input textarea save-memory-text" value=${content} onInput=${(e) => setContent(e.target.value)}></textarea>
      <//>
      <${Field} label="Who should be shown it">
        <${Select} value=${scope} onChange=${setScope} options=${[
          { value: 'thread', label: `Agents in this thread (${channel})` },
          { value: 'global', label: 'Agents in every thread' }]} />
      <//>
      <div class="dialog-actions">
        <${Button} variant="ghost" onClick=${onClose}>Cancel<//>
        <${Button} variant="primary" type="submit" busy=${busy} disabled=${!title.trim()}>Save<//>
      </div>
    </form>
  <//>`;
}
