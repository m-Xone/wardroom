// Inline SVG icon set (24×24 grid, stroked, currentColor). Hand-drawn for Wardroom.
import { html } from './preact.js';

const dot = (cx, cy) => `<circle cx="${cx}" cy="${cy}" r="1.5" fill="currentColor" stroke="none"/>`;

const PATHS = {
  goal: '<path d="M6 21V4M6 4.5c4-2.2 8 2 12.5 0v9c-4.5 2-8.5-2.2-12.5 0"/>',
  threads: '<path d="M4 5h16a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1h-9l-4.5 3.5V17H4a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1z"/>',
  usage: '<path d="M4 20h16M7 16.5v-5M12 16.5v-11M17 16.5v-8"/>',
  activity: '<path d="M3 12h4l3-8 4 16 3-8h4"/>',
  memory: '<path d="M7.5 3.5H18a1 1 0 0 1 1 1v16H7.5A2.5 2.5 0 0 1 5 18V6a2.5 2.5 0 0 1 2.5-2.5z"/><path d="M5 18a2.5 2.5 0 0 1 2.5-2.5H19M9.5 8h5"/>',
  apps: '<rect x="4" y="4" width="6.5" height="6.5" rx="1.5"/><rect x="13.5" y="4" width="6.5" height="6.5" rx="1.5"/><rect x="4" y="13.5" width="6.5" height="6.5" rx="1.5"/><rect x="13.5" y="13.5" width="6.5" height="6.5" rx="1.5"/>',
  settings: '<path d="M4 7h9M19 7h1M4 17h1M11 17h9"/><circle cx="16" cy="7" r="2.5"/><circle cx="8" cy="17" r="2.5"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  search: '<circle cx="11" cy="11" r="6.5"/><path d="M16 16l4.5 4.5"/>',
  x: '<path d="M6 6l12 12M18 6L6 18"/>',
  check: '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
  more: dot(5, 12) + dot(12, 12) + dot(19, 12),
  send: '<path d="M12 19V5M6 11l6-6 6 6"/>',
  stop: '<rect x="6.5" y="6.5" width="11" height="11" rx="2" fill="currentColor"/>',
  trash: '<path d="M4 7h16M9 7V4.5h6V7M6.5 7l1 12.5h9l1-12.5M10 11v5M14 11v5"/>',
  edit: '<path d="M4 20h4L18.5 9.5l-4-4L4 16v4zM13 7l4 4"/>',
  archive: '<path d="M3.5 5h17v4h-17zM5 9v10h14V9M10 13h4"/>',
  'chevron-right': '<path d="M9 5l7 7-7 7"/>',
  'chevron-left': '<path d="M15 5l-7 7 7 7"/>',
  'chevron-down': '<path d="M5 9l7 7 7-7"/>',
  'chevron-up': '<path d="M5 15l7-7 7 7"/>',
  'arrow-down': '<path d="M12 5v14M6 13l6 6 6-6"/>',
  'arrow-right': '<path d="M5 12h14M13 6l6 6-6 6"/>',
  'arrow-left': '<path d="M19 12H5M11 6l-6 6 6 6"/>',
  panel: '<rect x="3.5" y="4.5" width="17" height="15" rx="2"/><path d="M14.5 4.5v15"/>',
  menu: '<path d="M4 7h16M4 12h16M4 17h16"/>',
  external: '<path d="M14 5h5v5M19 5l-8 8M11 6H6a1 1 0 0 0-1 1v11a1 1 0 0 0 1 1h11a1 1 0 0 0 1-1v-5"/>',
  copy: '<rect x="8.5" y="8.5" width="11" height="11" rx="2"/><path d="M15.5 8.5V6a1.5 1.5 0 0 0-1.5-1.5H6A1.5 1.5 0 0 0 4.5 6v8A1.5 1.5 0 0 0 6 15.5h2.5"/>',
  pin: '<path d="M9 4h6l-1 6 3.5 3.5h-11L10 10 9 4zM12 13.5V20"/>',
  file: '<path d="M7 3.5h7l4.5 4.5v11.5a1 1 0 0 1-1 1h-10.5a1 1 0 0 1-1-1v-15a1 1 0 0 1 1-1z"/><path d="M14 3.5V8h4.5"/>',
  folder: '<path d="M3.5 7a1.5 1.5 0 0 1 1.5-1.5h4.5l2 2.5H19A1.5 1.5 0 0 1 20.5 9.5v8A1.5 1.5 0 0 1 19 19H5a1.5 1.5 0 0 1-1.5-1.5V7z"/>',
  terminal: '<rect x="3" y="4.5" width="18" height="15" rx="2"/><path d="M7 9.5l3 2.5-3 2.5M12.5 15h4.5"/>',
  sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2.5v2.5M12 19v2.5M2.5 12H5M19 12h2.5M5.3 5.3L7 7M17 17l1.7 1.7M18.7 5.3L17 7M7 17l-1.7 1.7"/>',
  moon: '<path d="M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5z"/>',
  refresh: '<path d="M20 12a8 8 0 1 1-2.5-5.8M20 4v4.5h-4.5"/>',
  download: '<path d="M12 4v11M7 10.5l5 5 5-5M5 19.5h14"/>',
  play: '<path d="M8 5.5v13l10.5-6.5L8 5.5z" fill="currentColor"/>',
  undo: '<path d="M9 7L4.5 11.5 9 16M4.5 11.5H14a5.5 5.5 0 0 1 0 11h-1" transform="translate(0 -2.5)"/>',
  clock: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/>',
  key: '<circle cx="8" cy="15" r="4"/><path d="M11 12l8.5-8.5M16 7l2.5 2.5M13.5 9.5l2 2"/>',
  alert: '<path d="M10.7 4.3L2.9 17.8a1.5 1.5 0 0 0 1.3 2.2h15.6a1.5 1.5 0 0 0 1.3-2.2L13.3 4.3a1.5 1.5 0 0 0-2.6 0z"/><path d="M12 9v3.5"/><circle cx="12" cy="16.3" r="1.2" fill="currentColor" stroke="none"/>',
  info: '<circle cx="12" cy="12" r="8.5"/><path d="M12 11v5.5"/>' + dot(12, 8),
  target: '<circle cx="12" cy="12" r="8.5"/><circle cx="12" cy="12" r="4.5"/>' + dot(12, 12),
  agents: '<circle cx="9" cy="9" r="3.5"/><path d="M2.5 19.5c.6-3.4 3.2-5.5 6.5-5.5s5.900 2.100 6.500 5.500"/><path d="M15.500 5.800a3.500 3.500 0 0 1 0 6.400M18.500 14.500c1.700.900 2.700 2.600 3 5"/>',
  board: '<rect x="3.500" y="4.500" width="4.500" height="15" rx="1"/><rect x="9.750" y="4.500" width="4.500" height="10" rx="1"/><rect x="16" y="4.500" width="4.500" height="12.500" rx="1"/>',
  bus: '<path d="M4 6.500h11a1 1 0 0 1 1 1v6a1 1 0 0 1-1 1H9l-3 2.500v-2.500H4a1 1 0 0 1-1-1v-6a1 1 0 0 1 1-1z"/><path d="M18.500 10h1.500a1 1 0 0 1 1 1v6a1 1 0 0 1-1 1h-1v2l-2.500-2H12"/>',
  box: '<path d="M12 3.500l8 4.250v8.500l-8 4.250-8-4.250v-8.500l8-4.250z"/><path d="M4 7.750l8 4.250 8-4.250M12 12v8.500"/>',
  orbit: '<circle cx="12" cy="12" r="3"/><ellipse cx="12" cy="12" rx="9" ry="3.8"/><ellipse cx="12" cy="12" rx="3.8" ry="9"/>',
  list: '<path d="M9 7h11M9 12h11M9 17h11"/>' + dot(4.5, 7) + dot(4.5, 12) + dot(4.5, 17),
  filter: '<path d="M4 6h16l-6 7.500v5l-4 1.500v-6.500L4 6z"/>',
  logs: '<path d="M5 6h14M5 10h14M5 14h9M5 18h6"/>',
  globe: '<circle cx="12" cy="12" r="8.500"/><path d="M3.500 12h17M12 3.500c2.500 2.300 3.800 5.100 3.800 8.500s-1.300 6.200-3.800 8.500c-2.500-2.300-3.800-5.100-3.800-8.500s1.300-6.200 3.800-8.500z"/>',
  wrench: '<path d="M14.500 5a4.500 4.500 0 0 0-4.300 5.900L4 17.100V20h2.900l6.200-6.200A4.500 4.500 0 0 0 19 9.500l-2.800 2.800-2.500-.500-.500-2.500L16 6.500A4.500 4.500 0 0 0 14.500 5z"/>',
  brain: '<path d="M9.500 4.500a3 3 0 0 0-3 3 3.200 3.200 0 0 0-2 3 3.200 3.200 0 0 0 1.300 2.600A3.200 3.200 0 0 0 7 17.500a2.800 2.800 0 0 0 5 1.200V6.500a2.500 2.500 0 0 0-2.500-2z"/><path d="M14.500 4.500a3 3 0 0 1 3 3 3.200 3.200 0 0 1 2 3 3.200 3.200 0 0 1-1.300 2.600 3.200 3.200 0 0 1-1.200 4.400 2.800 2.800 0 0 1-5 1.200"/>',
  inbox: '<path d="M4 13l2.500-7.500h11L20 13v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1v-5z"/><path d="M4 13h4.500l1 2.500h5l1-2.500H20"/>',
  user: '<circle cx="12" cy="8.500" r="3.800"/><path d="M4.500 20c.8-3.800 3.700-6 7.500-6s6.700 2.200 7.500 6"/>',
  restart: '<path d="M4 12a8 8 0 1 0 2.500-5.800M4 4v4.500h4.500"/>',
  system: '<rect x="4" y="5" width="16" height="11" rx="1.500"/><path d="M9 20h6M12 16v4"/>',
  eye: '<path d="M2.500 12S6 5.500 12 5.500 21.500 12 21.500 12 18 18.500 12 18.500 2.500 12 2.500 12z"/><circle cx="12" cy="12" r="2.800"/>',
  link: '<path d="M10 14a4 4 0 0 0 5.700 0l3-3a4 4 0 0 0-5.700-5.700l-1 1"/><path d="M14 10a4 4 0 0 0-5.700 0l-3 3a4 4 0 0 0 5.700 5.700l1-1"/>',
  feed: '<circle cx="5.5" cy="7" r="2"/><circle cx="5.5" cy="17" r="2"/><path d="M11 5.5h9.5M11 9h6M11 15.5h9.5M11 19h6"/>',
  lineage: '<circle cx="12" cy="5.5" r="2.3"/><circle cx="6" cy="18.5" r="2.3"/><circle cx="18" cy="18.5" r="2.3"/><path d="M12 7.800v4.200M6 16.200V14a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v2.200"/>',
  mesh: '<circle cx="12" cy="5" r="2.200"/><circle cx="5" cy="17" r="2.200"/><circle cx="19" cy="17" r="2.200"/><path d="M10.900 6.900L6.100 15.100M13.100 6.900l4.800 8.200M7.200 17h9.600"/>',
  lock: '<rect x="5.500" y="10.500" width="13" height="9.500" rx="2"/><path d="M8.500 10.500V8a3.500 3.500 0 0 1 7 0v2.500"/>',
  reply: '<path d="M10 6L4.500 11.500 10 17M4.500 11.500H14a5.500 5.500 0 0 1 5.500 5.500v1.500"/>',
  bookmark: '<path d="M7 4.500h10a1 1 0 0 1 1 1V20l-6-4-6 4V5.500a1 1 0 0 1 1-1z"/>',
  shield: '<path d="M12 3.500l7.500 2.800v5.200c0 4.300-2.900 7.500-7.500 9-4.600-1.500-7.500-4.700-7.500-9V6.300L12 3.500z"/>',
};

/** <Icon name="plus" size=16 /> — decorative by default (aria-hidden). */
export function Icon({ name, size = 16, class: cls = '', label }) {
  const body = PATHS[name] || PATHS.info;
  return html`<svg class=${'icon ' + cls} width=${size} height=${size} viewBox="0 0 24 24" fill="none"
    stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"
    aria-hidden=${label ? null : 'true'} role=${label ? 'img' : null} aria-label=${label || null}
    focusable="false" dangerouslySetInnerHTML=${{ __html: body }} />`;
}
