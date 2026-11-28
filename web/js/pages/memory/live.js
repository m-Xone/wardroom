// Small hooks shared by the memory, lineage and network views.
import { useEffect, useRef, useState } from '../../lib/preact.js';
import { useStore } from '../../store.js';

/**
 * Follow a value that can change in bursts (a counter bumped by live events), at most once per `ms`.
 * The first change after a quiet spell passes at once; the last of a burst always arrives.
 */
export function useThrottled(value, ms = 400) {
  const [seen, setSeen] = useState(value);
  const last = useRef(0);
  useEffect(() => {
    if (Object.is(value, seen)) return undefined;
    const wait = Math.max(0, ms - (Date.now() - last.current));
    const t = setTimeout(() => { last.current = Date.now(); setSeen(value); }, wait);
    return () => clearTimeout(t);
  }, [value, ms]);
  return seen;
}

/** A thread's title by id, from what the app already knows. */
export function useThreadTitles() {
  const threads = useStore((s) => s.threads);
  return (id) => (threads[id] ? threads[id].title || 'Untitled thread' : null);
}

/**
 * A string that changes when an agent is born, retires or changes status: what "live on agent.created and
 * agent.updated" needs, without refetching on every activity tick. `role` narrows it to one family.
 */
export function useAgentsSignature(role) {
  return useStore((s) => {
    let n = 0;
    let retired = 0;
    let stamp = '';
    for (const a of Object.values(s.agents)) {
      if (role && a.role !== role) continue;
      n++;
      if (a.status === 'retired') retired++;
      if (role) stamp += `${a.id}:${a.status}:${a.turns || 0};`;
    }
    return `${n}:${retired}:${stamp}`;
  });
}
