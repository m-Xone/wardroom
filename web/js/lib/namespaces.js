// Namespaces: who works together. The private one is not worth naming anywhere: a thread says which namespace it is in only
// when that is a shared one.
import { useStore } from '../store.js';

const NONE = [];

export const sharedNamespaces = (s) => (s.namespaces || NONE).filter((n) => n.kind === 'shared');

/** The shared namespace a thread or a memory item is in, or null. */
export function useSharedNamespace(id) {
  return useStore((s) => sharedNamespaces(s).find((n) => n.id === id) || null);
}

/** The id of whoever is signed in. */
export const useMe = () => useStore((s) => (s.settings && s.settings.user ? s.settings.user.id : null));

/** Who wrote a message: a name, or '' when it was you (or there is only you). */
export const writerName = (by, me) => (by && by.id !== me ? by.name || 'Somebody' : '');
