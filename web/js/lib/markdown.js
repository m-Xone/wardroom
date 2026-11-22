// Markdown rendering for everything written by agents or the user:
// marked (GFM) → DOMPurify. Nothing reaches the DOM unsanitised.
import { Marked } from '../../vendor/marked.js';
import DOMPurify from '../../vendor/purify.js';

const ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
export const escapeHtml = (s) => String(s).replace(/[&<>"']/g, (c) => ESC[c]);

const md = new Marked({ gfm: true, breaks: true });

md.use({
  renderer: {
    // Fenced code gets a header bar with the language and a copy button.
    code(code, infostring, escaped) {
      const lang = (infostring || '').trim().split(/\s+/)[0] || '';
      const body = escaped ? code : escapeHtml(code);
      return '<div class="codeblock"><div class="codeblock-bar">'
        + `<span class="codeblock-lang">${escapeHtml(lang || 'text')}</span>`
        + '<button type="button" class="codeblock-copy" data-copy-code>Copy</button></div>'
        + `<pre><code>${body.replace(/\n$/, '')}</code></pre></div>\n`;
    },
    // Task-list boxes are drawn as inert spans (form controls are stripped by the sanitiser).
    checkbox(checked) {
      return `<span class="md-check${checked ? ' is-checked' : ''}" role="img" aria-label="${checked ? 'done' : 'not done'}"></span> `;
    },
    // Wide tables scroll inside their own box instead of stretching the page.
    table(header, body) {
      return `<div class="table-wrap"><table><thead>${header}</thead>${body ? `<tbody>${body}</tbody>` : ''}</table></div>\n`;
    },
  },
});

const purify = DOMPurify;

function isLocalImage(src) {
  if (!src) return false;
  if (/^data:image\/(png|jpe?g|gif|webp|avif);/i.test(src)) return true;
  if (/^(https?:)?\/\//i.test(src)) {
    try { return new URL(src, location.href).origin === location.origin; } catch (e) { return false; }
  }
  return !/^[a-z][a-z0-9+.-]*:/i.test(src); // relative path
}

purify.addHook('afterSanitizeAttributes', (node) => {
  if (node.tagName === 'A') {
    if (node.getAttribute('href')) {
      node.setAttribute('target', '_blank');
      node.setAttribute('rel', 'noopener noreferrer');
    }
  } else if (node.tagName === 'IMG') {
    // Remote images would hit the network without the user asking (and can be
    // used to exfiltrate data via a prompt-injected agent), so they become links.
    const src = node.getAttribute('src') || '';
    if (!isLocalImage(src)) {
      const a = node.ownerDocument.createElement('a');
      if (/^https?:\/\//i.test(src)) {
        a.setAttribute('href', src);
        a.setAttribute('target', '_blank');
        a.setAttribute('rel', 'noopener noreferrer');
      }
      a.className = 'md-remote-image';
      a.textContent = `Image: ${node.getAttribute('alt') || src || 'untitled'}`;
      if (node.parentNode) node.parentNode.replaceChild(a, node);
    } else {
      node.setAttribute('loading', 'lazy');
    }
  }
});

const PURIFY_CONFIG = {
  USE_PROFILES: { html: true },
  FORBID_TAGS: ['style', 'form', 'input', 'textarea', 'select', 'option', 'iframe', 'frame', 'object', 'embed',
    'video', 'audio', 'source', 'link', 'meta', 'base', 'dialog'],
  FORBID_ATTR: ['style', 'srcset', 'action', 'formaction', 'name', 'id'],
  ADD_ATTR: ['target'],
};

const cache = new Map();
const CACHE_MAX = 400;

/** Markdown source → sanitised HTML string. */
export function renderMarkdown(src) {
  src = src == null ? '' : String(src);
  if (!src) return '';
  const cacheable = src.length < 20000;
  if (cacheable) {
    const hit = cache.get(src);
    if (hit !== undefined) {
      cache.delete(src);
      cache.set(src, hit);
      return hit;
    }
  }
  let out;
  try {
    out = purify.sanitize(md.parse(src), PURIFY_CONFIG);
  } catch (e) {
    out = `<pre>${escapeHtml(src)}</pre>`;
  }
  if (cacheable) {
    cache.set(src, out);
    if (cache.size > CACHE_MAX) cache.delete(cache.keys().next().value);
  }
  return out;
}

/** First line of markdown reduced to plain text, for previews and snippets. */
export function plainSnippet(src, max = 160) {
  let s = String(src || '')
    .replace(/```[\s\S]*?```/g, ' [code] ')
    .replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    .replace(/^[#>\-*+\s]+/gm, '')
    .replace(/[*_`~]/g, '')
    .replace(/\s+/g, ' ')
    .trim();
  return s.length > max ? s.slice(0, max - 1) + '…' : s;
}

export async function copyText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch (e) { /* fall through to the legacy path */ }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    return ok;
  } catch (e) {
    return false;
  }
}

let installed = false;
/** One delegated listener serves every rendered code block's copy button. */
export function installCopyHandler() {
  if (installed) return;
  installed = true;
  document.addEventListener('click', async (ev) => {
    const btn = ev.target && ev.target.closest && ev.target.closest('[data-copy-code]');
    if (!btn) return;
    const block = btn.closest('.codeblock');
    const code = block && block.querySelector('pre');
    if (!code) return;
    const ok = await copyText(code.textContent || '');
    btn.textContent = ok ? 'Copied' : 'Copy failed';
    btn.classList.toggle('is-done', ok);
    setTimeout(() => { btn.textContent = 'Copy'; btn.classList.remove('is-done'); }, 1400);
  });
}
