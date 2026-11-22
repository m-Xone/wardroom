// Theme preference: 'system' (follow prefers-color-scheme), 'light' or 'dark'.
import { useEffect, useState } from './preact.js';
import { lsGet, lsSet } from './storage.js';

const subs = new Set();
let pref = lsGet('theme', 'system');
if (pref !== 'light' && pref !== 'dark') pref = 'system';

let mq = null;
try { mq = window.matchMedia('(prefers-color-scheme: dark)'); } catch (e) { mq = null; }

export function resolvedTheme() {
  if (pref === 'light' || pref === 'dark') return pref;
  return mq && mq.matches ? 'dark' : 'light';
}

function apply() {
  document.documentElement.setAttribute('data-theme', resolvedTheme());
  for (const s of subs) s();
}

if (mq) {
  const on = () => { if (pref === 'system') apply(); };
  if (mq.addEventListener) mq.addEventListener('change', on); else if (mq.addListener) mq.addListener(on);
}
apply();

export function setThemePref(next) {
  pref = next === 'light' || next === 'dark' ? next : 'system';
  lsSet('theme', pref);
  apply();
}

export function useTheme() {
  const [, force] = useState(0);
  useEffect(() => {
    const s = () => force((x) => x + 1);
    subs.add(s);
    return () => subs.delete(s);
  }, []);
  return { pref, resolved: resolvedTheme(), setPref: setThemePref };
}
