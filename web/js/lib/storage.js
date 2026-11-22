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

export function lsSet(key, value) {
  try {
    localStorage.setItem(PREFIX + key, JSON.stringify(value));
  } catch (e) { /* storage unavailable: preference just won't persist */ }
}
