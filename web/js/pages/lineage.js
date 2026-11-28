// Lineage: families of agents across threads and time.
//   #/lineage          one row per family (pages/lineage/index.js)
//   #/lineage/<role>   the family's tree and what it knows (pages/lineage/family.js)   ?thread=
import { html } from '../lib/preact.js';
import { LineageIndex } from './lineage/index.js';
import { FamilyPage } from './lineage/family.js';

export function LineagePage({ role, query }) {
  return role ? html`<${FamilyPage} key=${role} role=${role} query=${query || {}} />` : html`<${LineageIndex} />`;
}
