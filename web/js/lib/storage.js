// localStorage wrapped so private windows / blocked storage never break the app.
const PREFIX = 'wardroom.';

export function lsGet(key, fallback) {
  try {
    const raw = localStorage.getItem(PREFIX + key);
    return raw == null ? fallback : JSON.parse(raw);
  } catch (e) {
    return fallback;
  }
}

/** What somebody had begun to write is not left for whoever uses this browser next. Preferences stay. */
export function forgetDrafts() {
  try {
    for (const k of Object.keys(localStorage)) if (/^wardroom\.(feed\.)?draft\./.test(k)) localStorage.removeItem(k);
  } catch (e) { /* storage unavailable */ }
}

export function lsSet(key, value) {
  try {
    localStorage.setItem(PREFIX + key, JSON.stringify(value));
  } catch (e) { /* storage unavailable: preference just won't persist */ }
}
