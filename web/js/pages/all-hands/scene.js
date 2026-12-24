// The room drawn with three.js. Knows nothing about the store: it is given seats and tables, and told what passes
// between whom. Everything it allocates is released by dispose(). How things look is in look.js.
import * as THREE from '../../../vendor/three.js';
import { OrbitControls } from '../../../vendor/orbit-controls.js';
import { roleHue } from '../../lib/format.js';
import { Chart, NIGHT, POOLS, beamMaterial, glow, planks, sea, sky, softDot } from './look.js';
import { DECK, YOU } from './model.js';

const MAX_FLIGHTS = 80;
const MAX_LABELS = 40;
const KIND_COLOR = { message: 0x8fe6d6, talk: 0xffffff, work: 0xffb765 };
const STATUS_COLOR = { running: 0x6fe3a8, queued: 0xe0a640, waiting: 0x7fb4ff, error: 0xff6b5e };
const ARC = 44;                    // pieces of the line a message leaves

export function createRoom(host, labelHost, { reduced = false, onPick = () => {}, onLost = () => {} } = {}) {
  const renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: 'high-performance' });
  let sharp = Math.min(window.devicePixelRatio || 1, 2);
  renderer.setPixelRatio(sharp);
  renderer.toneMapping = THREE.ACESFilmicToneMapping;             // for where there is no glow
  const canvas = renderer.domElement;
  canvas.tabIndex = 0;
  canvas.className = 'ah-canvas';
  canvas.setAttribute('role', 'application');
  canvas.setAttribute('aria-label', '3D room of agents. Arrow keys move, Shift and arrow keys turn, plus and minus zoom.');
  host.appendChild(canvas);

  const scene = new THREE.Scene();
  scene.fog = new THREE.Fog(0x12303f, 60, 180);
  const camera = new THREE.PerspectiveCamera(42, 1, 0.1, 2000);
  camera.position.set(0, 14, 24);
  const controls = new OrbitControls(camera, canvas);
  controls.enableDamping = !reduced;
  controls.dampingFactor = 0.07;
  controls.maxPolarAngle = Math.PI / 2 - 0.07;      // never under the water
  controls.minDistance = 4;
  controls.keyPanSpeed = 22;
  controls.screenSpacePanning = false;              // panning slides along the water
  controls.listenToKeyEvents(canvas);
  controls.autoRotateSpeed = 0.22;                  // the view drifts until you take it

  scene.add(new THREE.HemisphereLight(0xb9cfdc, 0x4a3422, 1.05));
  const moon = new THREE.DirectionalLight(0x9fd0f0, 1.35);
  moon.position.set(-18, 16, -22);                  // from behind: a cool edge on everybody
  const lamp = new THREE.DirectionalLight(0xffdcb0, 2.0);
  lamp.position.set(10, 26, 16);
  scene.add(moon, lamp);

  const owned = [];                                 // shared geometries, materials and textures, released at the end
  const own = (x) => { owned.push(x); return x; };
  const water = own(sea());
  const night = own(sky());
  scene.add(water.mesh, night.mesh);
  const light = glow(renderer);
  if (light) own(light);

  const dot = own(softDot());
  const wood = own(planks());
  // A small person: a coat, a round head, two eyes.
  const coat = [[0, 0], [0.42, 0], [0.455, 0.07], [0.44, 0.34], [0.405, 0.68], [0.36, 0.94], [0.27, 1.13], [0.13, 1.22], [0, 1.235]].map(([x, y]) => new THREE.Vector2(x, y));
  const geo = {
    body: own(new THREE.LatheGeometry(new THREE.SplineCurve(coat).getPoints(26), 28)),
    head: own(new THREE.SphereGeometry(0.365, 32, 24)),
    eye: own(new THREE.SphereGeometry(0.05, 12, 10)),
    collar: own(new THREE.TorusGeometry(0.235, 0.045, 10, 28)),
    cap: own(new THREE.CylinderGeometry(0.37, 0.31, 0.115, 32)),
    peak: own(new THREE.CylinderGeometry(0.34, 0.36, 0.03, 32, 1, false, -Math.PI / 3, Math.PI / 1.5)),
    flat: own(new THREE.PlaneGeometry(1, 1)),
    ring: own(new THREE.RingGeometry(0.62, 0.69, 48)),
    mote: own(new THREE.SphereGeometry(0.05, 8, 6)),
    spark: own(new THREE.SphereGeometry(0.11, 14, 10)),
    parcel: own(new THREE.OctahedronGeometry(0.17)),
    deck: own(new THREE.CylinderGeometry(1, 0.965, 0.42, 72)),
    top: own(new THREE.CircleGeometry(1, 72)),
    band: own(new THREE.CylinderGeometry(0.318, 0.318, 0.06, 32)),
    edge: own(new THREE.TorusGeometry(1, 0.0125, 8, 128)),
    table: own(new THREE.CylinderGeometry(1, 0.93, 0.13, 72)),
    foot: own(new THREE.CylinderGeometry(0.2, 0.46, 1, 28)),
    beam: own(new THREE.CylinderGeometry(0.07, 1, 1, 40, 1, true)),
    lamp: own(new THREE.SphereGeometry(0.16, 18, 14)),
  };
  const mats = {
    hull: own(new THREE.MeshStandardMaterial({ color: 0x1b2a33, roughness: 0.6, metalness: 0.25 })),
    deck: own(new THREE.MeshStandardMaterial({ map: wood, roughness: 0.72 })),
    brass: own(new THREE.MeshStandardMaterial({ color: NIGHT.brass, roughness: 0.55, metalness: 0.5, emissive: 0xff9d45, emissiveIntensity: 0.8 })),
    table: own(new THREE.MeshStandardMaterial({ color: 0x4a2f20, roughness: 0.45 })),
    eye: own(new THREE.MeshStandardMaterial({ color: 0x0a1016, roughness: 0.15 })),
    white: own(new THREE.MeshStandardMaterial({ color: NIGHT.chalk, roughness: 0.6, emissive: NIGHT.chalk, emissiveIntensity: 0.10 })),
    navy: own(new THREE.MeshStandardMaterial({ color: 0x14202c, roughness: 0.5 })),
    lamp: own(new THREE.MeshBasicMaterial({ color: new THREE.Color(NIGHT.lamp).multiplyScalar(3.2) })),
    dark: own(new THREE.MeshBasicMaterial({ map: dot, color: 0x000000, transparent: true, opacity: 0.6, depthWrite: false })),
    mote: own(new THREE.MeshBasicMaterial({ color: new THREE.Color(NIGHT.lamp).multiplyScalar(2) })),
  };

  const people = new Map();                         // id -> {group, mat, ring, to, face, agent, label, ...}
  const tables = new Map();                         // thread id -> {group, to, r, label, chart, ...}
  let flights = [];
  let trails = [];                                  // lines that a message left glowing
  let selected = null;
  let hovered = null;
  let extent = 10;
  const middle = new THREE.Vector3();               // of everybody, which is not always where you stand
  let across = 10;
  let placed = false;
  let steered = false;                              // you have moved the camera
  let framed = 0;                                   // the extent the overview was last set for
  let goal = null;                                  // a camera move under way: {pos, target}

  // ---- labels: real buttons over the canvas, so they are crisp and can be reached from the keyboard
  function makeLabel(cls, onClick) {
    const el = document.createElement(onClick ? 'button' : 'div');
    el.className = cls;
    if (onClick) { el.type = 'button'; el.addEventListener('click', onClick); }
    el.style.display = 'none';
    labelHost.appendChild(el);
    return el;
  }

  const lying = (mesh, y) => { mesh.rotation.x = -Math.PI / 2; mesh.position.y = y; return mesh; };

  function makePerson(id, role) {
    const you = id === YOU;
    const group = new THREE.Group();
    const mat = new THREE.MeshStandardMaterial({ roughness: 0.62 });
    mat.color.set(you ? NIGHT.chalk : new THREE.Color().setHSL(roleHue(role) / 360, 0.62, 0.54));
    const skin = new THREE.MeshStandardMaterial({ roughness: 0.55 });
    skin.color.set(0xf0cfa2).offsetHSL(0, 0, ((String(id).charCodeAt(String(id).length - 1) % 7) - 3) * 0.012);      // turned from maple, like a peg doll
    const figure = new THREE.Group();
    const body = new THREE.Mesh(geo.body, mat);
    const head = new THREE.Group();
    head.position.y = 1.49;
    const skull = new THREE.Mesh(geo.head, skin);
    const eyes = [-0.115, 0.115].map((x) => { const e = new THREE.Mesh(geo.eye, mats.eye); e.position.set(x, 0.02, 0.338); e.scale.z = 0.5; return e; });
    head.add(skull, ...eyes);
    if (you || role === 'director') {                // whoever commands wears a cap
      const cap = new THREE.Group();
      const crown = new THREE.Mesh(geo.cap, mats.white);
      crown.position.y = 0.075;
      const band = new THREE.Mesh(geo.band, mats.navy);
      const peak = new THREE.Mesh(geo.peak, mats.navy);
      peak.position.set(0, -0.025, 0.09);
      peak.rotation.x = 0.22;
      const badge = new THREE.Mesh(geo.eye, mats.brass);
      badge.position.set(0, 0.03, 0.335);
      cap.add(crown, band, peak, badge);
      cap.position.set(0, 0.262, -0.01);
      cap.rotation.x = -0.10;
      head.add(cap);
    }
    figure.add(body, head);
    if (you || role === 'lead' || role === 'director') { const collar = lying(new THREE.Mesh(geo.collar, mats.brass), 1.17); figure.add(collar); }
    body.userData.id = skull.userData.id = id;
    const shade = lying(new THREE.Mesh(geo.flat, mats.dark), 0.012);
    shade.scale.set(1.9, 1.9, 1);
    const haloMat = new THREE.MeshBasicMaterial({ map: dot, color: 0xffffff, transparent: true, opacity: 0, depthWrite: false, blending: THREE.AdditiveBlending });
    const halo = lying(new THREE.Mesh(geo.flat, haloMat), 0.02);
    const ringMat = new THREE.MeshBasicMaterial({ color: 0xffffff, transparent: true, opacity: 0, depthWrite: false });
    const ring = lying(new THREE.Mesh(geo.ring, ringMat), 0.03);
    const motes = [0, 1, 2].map(() => { const m = new THREE.Mesh(geo.mote, mats.mote); m.visible = false; return m; });
    group.add(figure, shade, halo, ring, ...motes);
    scene.add(group);
    const label = makeLabel(you ? 'ah-label is-you' : 'ah-label', you ? null : () => onPick(id));
    if (you) label.textContent = 'You';
    return { group, figure, head, eyes, mat, skin, halo, haloMat, ring, ringMat, motes, hits: [body, skull], to: new THREE.Vector3(), face: 0, table: null, agent: null, label, phase: Math.random() * 6, lit: 0, turn: 0, leaving: false };
  }

  function dropPerson(id, p) {
    scene.remove(p.group);
    p.mat.dispose(); p.skin.dispose(); p.ringMat.dispose(); p.haloMat.dispose();
    p.label.remove();
    people.delete(id);
  }

  /** A round deck on the water, with a lit rim. */
  function makeDeck(group) {
    const hull = new THREE.Mesh(geo.deck, mats.hull);
    hull.position.y = -0.22;
    const top = lying(new THREE.Mesh(geo.top, mats.deck), 0);
    const edge = new THREE.Mesh(geo.edge, mats.brass);
    edge.rotation.x = Math.PI / 2;
    group.add(hull, top, edge);
  }

  const home = new THREE.Group();                   // where you stand
  makeDeck(home);
  home.scale.set(1.9, 1, 1.9);
  home.children[2].scale.z = 2.6;
  scene.add(home);
  const you = makePerson(YOU, null);
  you.group.scale.setScalar(1.16);
  you.haloMat.color.set(NIGHT.lamp);
  people.set(YOU, you);

  function dress(p, agent) {
    const st = agent.status;
    const active = st in STATUS_COLOR;
    p.agent = agent;
    p.on = active ? 1 : 0;
    p.ringMat.color.set(STATUS_COLOR[st] || NIGHT.lamp).multiplyScalar(st === 'running' ? 1.8 : 1.1);
    p.haloMat.color.set(STATUS_COLOR[st] || NIGHT.lamp);
    const said = st === 'running' ? 'working' : st === 'error' ? 'stopped on an error' : st;
    const text = agent.name || 'Agent';
    if (p.label.textContent !== text) p.label.textContent = text;
    p.label.setAttribute('aria-label', `${text}, ${said}`);
    p.label.dataset.status = st;
  }

  function makeTable(t) {
    const group = new THREE.Group();
    const floor = new THREE.Group();
    makeDeck(floor);
    const chart = new Chart();
    const chartMat = new THREE.MeshBasicMaterial({ map: chart.texture });
    const board = new THREE.Group();                // the table itself, as wide as its crew is large
    const slab = new THREE.Mesh(geo.table, mats.table);
    const face = lying(new THREE.Mesh(geo.top, chartMat), 0.071);
    face.scale.set(0.95, 0.95, 1);
    const rim = new THREE.Mesh(geo.edge, mats.brass);
    rim.rotation.x = Math.PI / 2;
    rim.position.y = 0.07;
    rim.scale.set(0.975, 0.975, 1.6);
    board.add(slab, face, rim);
    board.position.y = 0.78;
    const foot = new THREE.Mesh(geo.foot, mats.table);
    foot.position.y = 0.36; foot.scale.set(2, 0.74, 2);
    const beamMat = beamMaterial();
    const beam = new THREE.Mesh(geo.beam, beamMat);
    const bulb = new THREE.Mesh(geo.lamp, mats.lamp);
    const haloMat = new THREE.SpriteMaterial({ map: dot, color: new THREE.Color(NIGHT.lamp), transparent: true, depthWrite: false, blending: THREE.AdditiveBlending });
    const halo = new THREE.Sprite(haloMat);
    halo.scale.setScalar(2.2);
    group.add(floor, board, foot, beam, bulb, halo);
    // the line of light that ties this deck to yours
    const lineMat = new THREE.MeshBasicMaterial({ color: new THREE.Color(NIGHT.lamp).multiplyScalar(0.8), transparent: true, opacity: 0.34, depthWrite: false });
    const line = new THREE.Mesh(new THREE.BufferGeometry(), lineMat);
    scene.add(group, line);
    group.position.set(t.x, 0, t.z);
    return { group, floor, board, beam, bulb, halo, haloMat, chart, chartMat, beamMat, line, lineMat, to: new THREE.Vector3(), r: t.r, busy: 0, lit: reduced ? 1 : 0, phase: (t.x * 1.7 + t.z) % 6, label: makeLabel('ah-table') };
  }

  function dropTable(id, g) {
    scene.remove(g.group, g.line);
    g.line.geometry.dispose(); g.lineMat.dispose(); g.chartMat.dispose(); g.beamMat.dispose(); g.haloMat.dispose(); g.chart.dispose();
    g.label.remove();
    tables.delete(id);
  }

  function update(room) {
    extent = room.extent;
    middle.set(room.middle.x, 0, room.middle.z);
    across = room.across;
    const seen = new Set([YOU]);
    for (const s of room.seats) {
      seen.add(s.id);
      let p = people.get(s.id);
      const fresh = !p;
      if (!p) { p = makePerson(s.id, s.agent.role); people.set(s.id, p); }
      p.leaving = false;
      p.table = s.table;
      p.to.set(s.x, 0, s.z);
      p.face = s.face;
      if (fresh) { p.group.position.copy(p.to); p.group.rotation.y = s.face; p.group.scale.setScalar(placed && !reduced ? 0.01 : 1); }
      dress(p, s.agent);
    }
    for (const [id, p] of people) if (!seen.has(id)) { if (reduced) dropPerson(id, p); else p.leaving = true; }

    const there = new Set();
    for (const t of room.tables) {
      there.add(t.id);
      let g = tables.get(t.id);
      if (!g) { g = makeTable(t); tables.set(t.id, g); }
      if (!g.line.geometry.attributes.position || g.to.x !== t.x || g.to.z !== t.z || g.r !== t.r) {
        const len = Math.hypot(t.x, t.z) || 1;
        const a = new THREE.Vector3((t.x / len) * 1.9, 0.05, (t.z / len) * 1.9);
        const b = new THREE.Vector3(t.x - (t.x / len) * (t.r + DECK), 0.05, t.z - (t.z / len) * (t.r + DECK));
        const mid = a.clone().add(b).multiplyScalar(0.5).setY(-0.3);
        g.line.geometry.dispose();
        g.line.geometry = new THREE.TubeGeometry(new THREE.QuadraticBezierCurve3(a, mid, b), 24, 0.03, 5);
      }
      g.to.set(t.x, 0, t.z);
      g.r = t.r;
      g.busy = t.busy;
      g.chart.draw(t.parts, t.line);
      if (g.label.textContent !== t.title) g.label.textContent = t.title;
    }
    for (const [id, g] of tables) if (!there.has(id)) dropTable(id, g);
    controls.maxDistance = Math.max(44, extent * 3.4);
    scene.fog.near = extent * 1.8;
    scene.fog.far = extent * 7 + 80;
    water.uniforms.reach.value = extent * 1.6 + 26;
    // keep everyone in frame as the room grows, until you take the camera yourself
    if (room.seats.length && (!placed || (!steered && Math.abs(extent - framed) > 0.5))) { overview(!placed); placed = true; }
  }

  function overview(now) {
    framed = extent;
    const d = Math.max(12, across * 1.72) / Math.min(1, Math.max(0.5, camera.aspect));
    const to = new THREE.Vector3(d * 0.14, d * 0.40, d * 1.10).add(middle);
    if (now && !reduced) { camera.position.set(-d * 0.7, d * 0.14, d * 1.6).add(middle); controls.target.copy(middle).setY(across * 0.2); }       // arrive over the water
    move(to, middle.clone().setY(across * 0.10), now && reduced);
  }

  function move(pos, target, now) {
    if (now || reduced) { camera.position.copy(pos); controls.target.copy(target); goal = null; } else goal = { pos, target };
  }

  function flyTo(id) {
    const p = people.get(id);
    if (!p) return;
    steered = true;
    const back = camera.position.clone().sub(controls.target).setY(0);
    if (back.lengthSq() < 0.01) back.set(0, 0, 1);
    back.normalize().multiplyScalar(7);
    const target = p.to.clone().setY(1.2);
    move(target.clone().add(back)
      .setY(4.6), target, false);
  }

  function send({ from, to, kind, text }) {
    const a = people.get(from);
    if (!a) return;
    const single = to.length === 1;
    for (const id of to) {
      const b = people.get(id);
      if (!b || flights.length >= MAX_FLIGHTS) continue;
      const start = a.to.clone().setY(1.95);
      const end = b.to.clone().setY(1.95);
      const mid = start.clone().add(end).multiplyScalar(0.5);
      mid.y += 1.1 + start.distanceTo(end) * 0.24;
      const curve = new THREE.QuadraticBezierCurve3(start, mid, end);
      const color = new THREE.Color(KIND_COLOR[kind] || KIND_COLOR.message);
      const lineGeo = new THREE.TubeGeometry(curve, ARC, 0.028, 6);
      const lineMat = new THREE.MeshBasicMaterial({ color: color.clone().multiplyScalar(1.5), transparent: true, opacity: 0.9, depthWrite: false, blending: THREE.AdditiveBlending });
      const line = new THREE.Mesh(lineGeo, lineMat);
      scene.add(line);
      trails.push({ line, lineGeo, lineMat, age: 0, life: 4.2 });
      const greet = (p, q) => { p.flash = 1; p.look = { at: q.to, left: 2.4 }; };          // they turn to each other
      greet(a, b);
      if (reduced) { greet(b, a); continue; }
      lineGeo.setDrawRange(0, 0);
      const orbMat = new THREE.MeshBasicMaterial({ color: color.clone().multiplyScalar(3.4) });
      const orb = new THREE.Mesh(kind === 'work' ? geo.parcel : geo.spark, orbMat);
      orb.position.copy(start);
      const tailMat = new THREE.SpriteMaterial({ map: dot, color, transparent: true, opacity: 0.9, depthWrite: false, blending: THREE.AdditiveBlending });
      const tail = new THREE.Sprite(tailMat);
      tail.scale.setScalar(1.15);
      orb.add(tail);
      scene.add(orb);
      let label = null;
      // a broadcast says the same thing to everyone, and one bubble to a table is all that can be read
      if (text && (single || id === to[0]) && !flights.some((f) => f.label && f.table === (a.table || b.table))) {
        label = makeLabel(`ah-bubble is-${kind}`);
        label.textContent = text;
      }
      flights.push({ orb, orbMat, tailMat, curve, lineGeo, label, table: a.table || b.table, t: 0, dur: Math.min(3.6, 1.9 + start.distanceTo(end) * 0.05), done: () => greet(b, a) });
    }
  }

  // ---- picking
  const ray = new THREE.Raycaster();
  const at = new THREE.Vector2();
  let down = null;
  function hit(e) {
    const box = canvas.getBoundingClientRect();
    at.set(((e.clientX - box.left) / box.width) * 2 - 1, -((e.clientY - box.top) / box.height) * 2 + 1);
    ray.setFromCamera(at, camera);
    const meshes = [];
    for (const p of people.values()) if (p.agent) meshes.push(...p.hits);
    const first = ray.intersectObjects(meshes, false)[0];
    return first ? first.object.userData.id : null;
  }
  const take = () => { goal = null; steered = true; };
  const onDown = (e) => { down = { x: e.clientX, y: e.clientY }; take(); };
  const onWheel = () => take();
  const onMove = (e) => { if (!e.buttons) { hovered = hit(e); canvas.style.cursor = hovered ? 'pointer' : 'grab'; } };
  const onUp = (e) => {
    if (down && e.button === 0 && Math.hypot(e.clientX - down.x, e.clientY - down.y) < 5) onPick(hit(e));
    down = null;
  };
  const onLeave = () => { hovered = null; };
  const onKey = (e) => {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.key.startsWith('Arrow')) take();
    const zoom = e.key === '+' || e.key === '=' ? 0.85 : e.key === '-' ? 1 / 0.85 : 0;
    if (!zoom) return;
    e.preventDefault();
    take();
    const off = camera.position.clone().sub(controls.target);
    off.setLength(Math.min(controls.maxDistance, Math.max(controls.minDistance, off.length() * zoom)));
    camera.position.copy(controls.target).add(off);
  };
  const onGone = (e) => { e.preventDefault(); onLost(); };
  canvas.addEventListener('pointerdown', onDown);
  canvas.addEventListener('pointermove', onMove);
  canvas.addEventListener('pointerup', onUp);
  canvas.addEventListener('pointerleave', onLeave);
  canvas.addEventListener('wheel', onWheel, { passive: true });
  canvas.addEventListener('keydown', onKey);
  canvas.addEventListener('webglcontextlost', onGone);

  function resize() {
    const w = host.clientWidth || 1;
    const h = host.clientHeight || 1;
    renderer.setPixelRatio(sharp);
    renderer.setSize(w, h);
    if (light) light.size(Math.round(w * sharp), Math.round(h * sharp));
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
  }
  const ro = new ResizeObserver(resize);
  ro.observe(host);
  resize();

  // ---- the loop
  const v = new THREE.Vector3();
  const hide = (el) => { if (el.style.display !== 'none') el.style.display = 'none'; };
  let taken = [];                                   // where labels are already, in this frame
  /** Put a label at a point, unless another is there. `must`: it is shown all the same. */
  function place(el, x, y, z, w, h, must) {
    v.set(x, y, z).project(camera);
    if (v.z > 1 || Math.abs(v.x) > 1.1 || Math.abs(v.y) > 1.1) { hide(el); return false; }
    const px = ((v.x + 1) / 2) * w;
    const py = ((1 - v.y) / 2) * h;
    el.style.display = '';
    if (!el.w || el.said !== el.textContent) { el.w = el.offsetWidth; el.h = el.offsetHeight; el.said = el.textContent; }
    const box = [px - el.w / 2 - 3, py - el.h - 2, px + el.w / 2 + 3, py + 2];
    if (!must && taken.some((b) => box[0] < b[2] && box[2] > b[0] && box[1] < b[3] && box[3] > b[1])) { hide(el); return false; }
    taken.push(box);
    el.style.transform = `translate(-50%, -100%) translate(${px}px, ${py}px)`;
    return true;
  }

  const swell = (phase, clock) => (reduced ? 0 : Math.sin(clock * 0.7 + phase) * 0.05);
  const about = (d) => Math.atan2(Math.sin(d), Math.cos(d));
  let last = performance.now();
  let clock = 0;
  let frame = 0;
  let slow = 0;
  function tick(now) {
    frame = requestAnimationFrame(tick);
    const past = (now - last) / 1000;
    const dt = Math.min(0.05, past);
    last = now;
    clock += dt;
    // a computer that cannot keep up gets a coarser picture, not a jerky one
    slow = past > 0.034 && past < 0.5 ? slow + 1 : Math.max(0, slow - 2);
    if (slow > 50 && sharp > 1) { sharp = Math.max(1, sharp - 0.5); slow = 0; resize(); }
    const ease = reduced ? 1 : 1 - Math.exp(-dt * 5);
    if (goal) {
      const k = 1 - Math.exp(-dt * 1.9);
      camera.position.lerp(goal.pos, k);
      controls.target.lerp(goal.target, k);
      if (camera.position.distanceTo(goal.pos) < 0.08) goal = null;
    }
    controls.autoRotate = !reduced && !steered && !goal && placed;
    // stay over the room: panning cannot lose it
    const reach = extent * 1.4;
    const tx = THREE.MathUtils.clamp(controls.target.x, -reach, reach) - controls.target.x;
    const tz = THREE.MathUtils.clamp(controls.target.z, -reach, reach) - controls.target.z;
    if (tx || tz) { controls.target.x += tx; controls.target.z += tz; camera.position.x += tx; camera.position.z += tz; }
    controls.update();
    water.uniforms.time.value = night.uniforms.time.value = reduced ? 0 : clock;

    home.position.y = swell(0, clock);
    water.pools[0].set(0, 0, 1.9, 0.55);
    let n = 1;
    for (const t of tables.values()) {
      t.group.position.lerp(t.to, ease);
      t.group.position.y = swell(t.phase, clock);
      t.lit += ((t.busy ? 1 : 0.42) - t.lit) * (1 - Math.exp(-dt * 1.1));
      const wide = t.floor.scale.x + (t.r + DECK - t.floor.scale.x) * ease;
      t.floor.scale.set(wide, 1, wide);
      const s = Math.max(0.6, wide - DECK - 0.1);
      t.board.scale.set(s, 1, s);
      const high = 4.4 + s * 0.35;
      t.bulb.position.y = t.halo.position.y = high;
      t.beam.position.y = 0.85 + (high - 0.85) / 2;
      t.beam.scale.set(s * 1.12, high - 0.85, s * 1.12);
      t.beamMat.uniforms.power.value = t.lit * (0.94 + 0.06 * Math.sin(clock * 1.3 + t.phase));
      t.haloMat.opacity = 0.75 * t.lit;
      t.chartMat.color.setScalar(0.45 + t.lit * 0.75);
      t.lineMat.opacity = 0.10 + t.lit * 0.26;
      if (n < POOLS) water.pools[n++].set(t.group.position.x, t.group.position.z, wide, t.lit * 0.95);
    }
    for (; n < POOLS; n++) water.pools[n].w = 0;

    for (const [id, p] of people) {
      const g = p.group;
      const at = p.table ? tables.get(p.table) : null;
      g.position.x += (p.to.x - g.position.x) * ease;
      g.position.z += (p.to.z - g.position.z) * ease;
      g.position.y = at ? at.group.position.y : home.position.y;
      const size = p.leaving ? 0 : id === YOU ? 1.16 : 1;
      g.scale.setScalar(g.scale.x + (size - g.scale.x) * ease);
      if (p.leaving && g.scale.x < 0.04) { dropPerson(id, p); continue; }
      const running = !!p.agent && p.agent.status === 'running';
      p.lit += ((id === YOU || running ? 1 : p.on ? 0.55 : 0) - p.lit) * (1 - Math.exp(-dt * 3));
      p.flash = Math.max(0, (p.flash || 0) - dt * 0.9);
      const picked = id === selected || id === hovered;
      // look at whoever one is talking to, else at the table; you look back at whoever looks at you
      let turn = 0;
      if (p.look) { p.look.left -= dt; turn = about(Math.atan2(p.look.at.x - p.to.x, p.look.at.z - p.to.z) - p.face); if (p.look.left <= 0) p.look = null; }
      if (id === YOU && !p.look) p.face = Math.atan2(camera.position.x, camera.position.z);
      p.turn += about(turn - p.turn) * (reduced ? 1 : 1 - Math.exp(-dt * 6));
      g.rotation.y = p.face + p.turn * 0.75;
      p.head.rotation.y = p.turn * 0.25;
      if (!reduced) {
        const beat = clock * (running ? 3.1 : 1.1) + p.phase;
        p.figure.position.y = running ? Math.abs(Math.sin(beat)) * 0.07 : 0;
        p.figure.scale.y = 1 + Math.sin(beat * (running ? 2 : 1)) * (running ? 0.018 : 0.010);
        p.head.rotation.x = running ? 0.16 + Math.sin(beat * 0.5) * 0.07 : p.on || id === YOU ? 0 : 0.2;        // bent over the chart; nodding off when there is nothing to do
        const blink = (clock * 0.31 + p.phase) % 1 < 0.022 || (p.agent && !p.on);
        for (const e of p.eyes) e.scale.y = blink ? 0.16 : 1.25;
      }
      const shine = p.lit * 0.10 + p.flash * 0.55 + (picked ? 0.22 : 0);
      p.mat.emissive.copy(p.mat.color); p.mat.emissiveIntensity = shine;
      p.skin.emissive.copy(p.skin.color); p.skin.emissiveIntensity = shine * 0.7;
      p.ringMat.opacity = Math.max(p.on ? (running && !reduced ? 0.55 + 0.35 * Math.sin(clock * 2.4 + p.phase) : 0.75) : 0, picked ? 1 : 0, p.flash * 0.8);
      p.ring.scale.setScalar(1 + p.flash * 0.7 + (picked ? 0.12 : 0));
      p.haloMat.opacity = p.lit * (id === YOU ? 0.30 : 0.42) + p.flash * 0.4;
      p.halo.scale.setScalar(2.5 + p.flash * 1.4);
      p.motes.forEach((m, i) => {                   // three sparks going round a head: thinking
        m.visible = running;
        if (!running) return;
        const a = (reduced ? 0 : clock * 1.9) + p.phase + (i * Math.PI * 2) / 3;
        m.position.set(Math.cos(a) * 0.46, 2.04 + Math.sin(a * 1.5) * 0.09, Math.sin(a) * 0.46);
      });
    }
    flights = flights.filter((f) => {
      f.t += dt / f.dur;
      const k = Math.min(1, f.t);
      const e = k * k * (3 - 2 * k);
      f.curve.getPoint(e, f.orb.position);
      f.orb.rotation.y += dt * 4;
      f.lineGeo.setDrawRange(Math.max(0, Math.floor((e - 0.62) * ARC)) * 36, Math.ceil(Math.min(e, 0.62) * ARC) * 36);      // 6 sides, 6 indices each
      if (f.t < 1) return true;
      scene.remove(f.orb);
      f.orbMat.dispose(); f.tailMat.dispose();
      if (f.label) f.label.remove();
      f.done();
      return false;
    });
    trails = trails.filter((l) => {
      l.age += dt;
      l.lineMat.opacity = 0.9 * Math.max(0, 1 - l.age / l.life) ** 1.6;
      if (l.age < l.life) return true;
      scene.remove(l.line);
      l.lineGeo.dispose(); l.lineMat.dispose();
      return false;
    });

    if (light) light.render(scene, camera, clock); else renderer.render(scene, camera);

    const w = host.clientWidth;
    const h = host.clientHeight;
    taken = [];
    for (const f of flights) if (f.label) place(f.label, f.orb.position.x, f.orb.position.y + 0.4, f.orb.position.z, w, h);
    for (const t of tables.values()) place(t.label, t.group.position.x, 5.4 + t.r * 0.35, t.group.position.z, w, h);
    const cand = [];
    for (const [id, p] of people) {
      const d = camera.position.distanceTo(p.group.position);
      const must = id === selected || id === hovered || document.activeElement === p.label;
      const keen = id === YOU || (p.agent && p.agent.status === 'running');
      cand.push({ p, must, rank: must ? -1e6 : keen ? d - 60 : d, show: must || keen || d < 17 });
      p.label.classList.toggle('is-on', id === selected);
    }
    cand.sort((a, b) => a.rank - b.rank);
    cand.forEach((c, i) => {
      if (c.show && i < MAX_LABELS) place(c.p.label, c.p.group.position.x, c.p.group.position.y + 2.35, c.p.group.position.z, w, h, c.must);
      else hide(c.p.label);
    });
  }
  frame = requestAnimationFrame(tick);

  return {
    update, send, flyTo,
    reset: () => { steered = false; overview(false); },
    select: (id) => { selected = id; },
    dispose() {
      cancelAnimationFrame(frame);
      ro.disconnect();
      controls.dispose();
      for (const [id, p] of Array.from(people)) dropPerson(id, p);
      for (const [id, g] of Array.from(tables)) dropTable(id, g);
      for (const f of flights) { f.orbMat.dispose(); f.tailMat.dispose(); if (f.label) f.label.remove(); }
      for (const l of trails) { l.lineGeo.dispose(); l.lineMat.dispose(); }
      for (const x of owned) x.dispose();
      canvas.removeEventListener('webglcontextlost', onGone);      // the forced loss below is not a failure
      renderer.dispose();
      renderer.forceContextLoss();
      canvas.remove();
    },
  };
}
