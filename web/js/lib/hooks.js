// Small shared hooks.
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from './preact.js';
import { lsGet, lsSet } from './storage.js';

/** Re-render every `ms` so relative times stay fresh. Returns Date.now(). */
export function useNow(ms = 30000) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), ms);
    return () => clearInterval(t);
  }, [ms]);
  return now;
}

/** useState persisted to localStorage (best effort). */
export function useStored(key, initial) {
  const [value, setValue] = useState(() => lsGet(key, initial));
  const set = useCallback((v) => {
    setValue((prev) => {
      const next = typeof v === 'function' ? v(prev) : v;
      lsSet(key, next);
      return next;
    });
  }, [key]);
  return [value, set];
}

/**
 * Run an async loader when deps change. Returns {data, error, loading, reload, setData}.
 * Stale responses are ignored. `keepData` keeps showing old data while refetching.
 */
export function useAsync(loader, deps, { keepData = true } = {}) {
  const [st, setSt] = useState({ data: undefined, error: null, loading: true });
  const seq = useRef(0);
  const loaderRef = useRef(loader);
  loaderRef.current = loader;
  const run = useCallback(() => {
    const my = ++seq.current;
    setSt((s) => ({ data: keepData ? s.data : undefined, error: null, loading: true }));
    Promise.resolve()
      .then(() => loaderRef.current())
      .then((data) => { if (seq.current === my) setSt({ data, error: null, loading: false }); })
      .catch((e) => {
        if (e && e.name === 'AbortError') return;
        if (seq.current === my) setSt((s) => ({ data: keepData ? s.data : undefined, error: e, loading: false }));
      });
  }, []);
  useEffect(() => {
    run();
    return () => { seq.current++; };
  }, deps);
  const setData = useCallback((fn) => setSt((s) => ({ ...s, data: typeof fn === 'function' ? fn(s.data) : fn })), []);
  return { ...st, reload: run, setData };
}

export function useMediaQuery(query) {
  const [match, setMatch] = useState(() => {
    try { return window.matchMedia(query).matches; } catch (e) { return false; }
  });
  useEffect(() => {
    let mq;
    try { mq = window.matchMedia(query); } catch (e) { return undefined; }
    const on = () => setMatch(mq.matches);
    on();
    if (mq.addEventListener) mq.addEventListener('change', on); else mq.addListener(on);
    return () => { if (mq.removeEventListener) mq.removeEventListener('change', on); else mq.removeListener(on); };
  }, [query]);
  return match;
}

/**
 * Sticky-bottom scrolling for live lists. Attach `ref` to the scroll container and
 * pass a `signal` that changes whenever content grows. The view follows new content
 * only while the user is already at the bottom.
 */
export function useStickyScroll(signal, resetKey) {
  const ref = useRef(null);
  const stick = useRef(true);
  const [atBottom, setAtBottom] = useState(true);

  const onScroll = useCallback(() => {
    const el = ref.current;
    if (!el) return;
    const near = el.scrollHeight - el.scrollTop - el.clientHeight < 48;
    stick.current = near;
    setAtBottom(near);
  }, []);

  const toBottom = useCallback((smooth) => {
    const el = ref.current;
    if (!el) return;
    stick.current = true;
    setAtBottom(true);
    if (smooth && el.scrollTo) el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' });
    else el.scrollTop = el.scrollHeight;
  }, []);

  useLayoutEffect(() => {
    stick.current = true;
    setAtBottom(true);
    const el = ref.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [resetKey]);

  useLayoutEffect(() => {
    const el = ref.current;
    if (el && stick.current) el.scrollTop = el.scrollHeight;
  }, [signal]);

  return { ref, onScroll, atBottom, toBottom };
}

/** Auto-grow a textarea to fit its content up to a max height. */
export function useAutoGrow(value, maxPx = 240) {
  const ref = useRef(null);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = Math.min(el.scrollHeight + 2, maxPx) + 'px';
    el.style.overflowY = el.scrollHeight + 2 > maxPx ? 'auto' : 'hidden';
  }, [value, maxPx]);
  return ref;
}
