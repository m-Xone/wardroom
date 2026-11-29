// The room drawn with three.js. Knows nothing about the store: it is given seats and tables, and told what passes
// between whom. Everything it allocates is released by dispose().
import * as THREE from '../../../vendor/three.js';
import { OrbitControls } from '../../../vendor/orbit-controls.js';
import { roleHue } from '../../lib/format.js';
import { YOU } from './model.js';

const BG = 0x0d1230;
const MAX_FLIGHTS = 80;
const MAX_LABELS = 70;
const KIND_COLOR = { message: 0x9db4ff, talk: 0xffffff, work: 0xffc46b };
const STATUS_COLOR = { running: 0x52c68e, queued: 0xe0a640, waiting: 0x6fa8ff, error: 0xff6b5e };

export function createRoom(host, labelHost, { reduced = false, onPick = () => {}, onLost = () => {} } = {}) {
  const renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: 'high-performance' });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  const canvas = renderer.domElement;
  canvas.tabIndex = 0;
  canvas.className = 'ah-canvas';
  canvas.setAttribute('role', 'application');
  canvas.setAttribute('aria-label', '3D room of agents. Arrow keys move, Shift and arrow keys turn, plus and minus zoom.');
  host.appendChild(canvas);

  const scene = new THREE.Scene();
  scene.background = new THREE.Color(BG);
  scene.fog = new THREE.Fog(BG, 60, 180);
  const camera = new THREE.PerspectiveCamera(50, 1, 0.1, 1000);
  camera.position.set(0, 14, 24);
  const controls = new OrbitControls(camera, canvas);
  controls.enableDamping = !reduced;
  controls.dampingFactor = 0.09;
  controls.maxPolarAngle = Math.PI / 2 - 0.04;      // never under the floor
  controls.minDistance = 4;
  controls.keyPanSpeed = 22;
  controls.screenSpacePanning = false;              // panning slides along the floor
  controls.listenToKeyEvents(canvas);

  scene.add(new THREE.HemisphereLight(0xbfcaff, 0x1a2150, 1.5));
  const sun = new THREE.DirectionalLight(0xffffff, 1.6);
  sun.position.set(12, 30, 18);
  scene.add(sun);

  const owned = [];                                 // shared geometries and materials, released at the end
  const own = (x) => { owned.push(x); return x; };
  const floor = new THREE.Mesh(own(new THREE.CircleGeometry(400, 64)), own(new THREE.MeshBasicMaterial({ color: 0x10173d })));
  floor.rotation.x = -Math.PI / 2;
  floor.position.y = -0.03;
  scene.add(floor);
  const grid = new THREE.GridHelper(400, 160, 0x2c3a86, 0x1b2558);
  own(grid.geometry); own(grid.material);
  scene.add(grid);

  const geo = {
    body: own(new THREE.CapsuleGeometry(0.42, 0.7, 6, 18)),
    head: own(new THREE.SphereGeometry(0.34, 24, 18)),
    ring: own(new THREE.RingGeometry(0.68, 0.82, 40)),
    orb: own(new THREE.SphereGeometry(0.17, 16, 12)),
    box: own(new THREE.BoxGeometry(0.32, 0.32, 0.32)),
    table: own(new THREE.CylinderGeometry(1, 1, 0.16, 64)),
    rim: own(new THREE.TorusGeometry(1, 0.035, 8, 96)),
  };
  const tableMat = own(new THREE.MeshStandardMaterial({ color: 0x26347f, roughness: 0.55 }));
  const rimMat = own(new THREE.MeshBasicMaterial({ color: 0x93a8ff }));

  const people = new Map();                         // id → {group, mats, ring, to, face, agent, label, spin}
  const tables = new Map();                         // thread id → {group, to, r, label}
  let flights = [];
  let threads3 = [];                                // lines that a message left glowing
  let selected = null;
  let hovered = null;
  let extent = 10;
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

  function makePerson(id, hue, you) {
    const group = new THREE.Group();
    const mat = new THREE.MeshStandardMaterial({ roughness: 0.5 });
    mat.color.set(you ? 0xffffff : new THREE.Color().setHSL(hue / 360, 0.62, 0.6));
    const body = new THREE.Mesh(geo.body, mat);
    body.position.y = 0.8;
    const head = new THREE.Mesh(geo.head, mat);
    head.position.y = 1.85;
    body.userData.id = head.userData.id = id;
    const ringMat = new THREE.MeshBasicMaterial({ color: 0xffffff, transparent: true, opacity: 0, side: THREE.DoubleSide, depthWrite: false });
    const ring = new THREE.Mesh(geo.ring, ringMat);
    ring.rotation.x = -Math.PI / 2;
    ring.position.y = 0.02;
    group.add(body, head, ring);
    scene.add(group);
    const label = makeLabel(you ? 'ah-label is-you' : 'ah-label', you ? null : () => onPick(id));
    if (you) label.textContent = 'You';
    return { group, mat, ring, ringMat, hits: [body, head], to: new THREE.Vector3(), face: 0, agent: null, label, phase: Math.random() * 6, leaving: false };
  }

  function dropPerson(id, p) {
    scene.remove(p.group);
    p.mat.dispose(); p.ringMat.dispose();
    p.label.remove();
    people.delete(id);
  }

  const you = makePerson(YOU, 0, true);
  you.ringMat.color.set(0xffffff);
  you.ringMat.opacity = 0.7;
  people.set(YOU, you);

  function dress(p, agent) {
    const st = agent.status;
    const active = st in STATUS_COLOR;
    p.agent = agent;
    p.mat.transparent = !active;
    p.mat.opacity = active ? 1 : 0.5;
    p.mat.emissive.copy(p.mat.color);
    p.mat.emissiveIntensity = st === 'running' ? 0.35 : 0.04;
    p.ringMat.color.set(STATUS_COLOR[st] || 0x93a8ff);
    p.ringOn = active ? 0.9 : 0;
    const said = st === 'running' ? 'working' : st === 'error' ? 'stopped on an error' : st;
    const text = agent.name || 'Agent';
    if (p.label.textContent !== text) p.label.textContent = text;
    p.label.setAttribute('aria-label', `${text}, ${said}`);
    p.label.dataset.status = st;
  }

  function update(room) {
    extent = room.extent;
    const seen = new Set([YOU]);
    for (const s of room.seats) {
      seen.add(s.id);
      let p = people.get(s.id);
      const fresh = !p;
      if (!p) { p = makePerson(s.id, roleHue(s.agent.role), false); people.set(s.id, p); }
      p.leaving = false;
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
      if (!g) {
        const group = new THREE.Group();
        const top = new THREE.Mesh(geo.table, tableMat);
        top.position.y = 0.72;
        const rim = new THREE.Mesh(geo.rim, rimMat);
        rim.rotation.x = Math.PI / 2;
        rim.position.y = 0.8;
        group.add(top, rim);
        group.position.set(t.x, 0, t.z);
        scene.add(group);
        g = { group, to: new THREE.Vector3(), r: t.r, label: makeLabel('ah-table') };
        tables.set(t.id, g);
      }
      g.to.set(t.x, 0, t.z);
      g.r = t.r;
      if (g.label.textContent !== t.title) g.label.textContent = t.title;
    }
    for (const [id, g] of tables) if (!there.has(id)) { scene.remove(g.group); g.label.remove(); tables.delete(id); }
    controls.maxDistance = Math.max(40, extent * 3.2);
    scene.fog.near = extent * 2;
    scene.fog.far = extent * 6 + 60;
    // keep everyone in frame as the room grows, until you take the camera yourself
    if (room.seats.length && (!placed || (!steered && Math.abs(extent - framed) > 0.5))) { overview(!placed); placed = true; }
  }

  function overview(now) {
    framed = extent;
    const d = Math.max(12, extent * 1.75) / Math.min(1, Math.max(0.5, camera.aspect));
    move(new THREE.Vector3(0, d * 0.62, d), new THREE.Vector3(0, 0.5, 0), now);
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
    move(target.clone().add(back).setY(7), target, false);
  }

  function send({ from, to, kind, text }) {
    const a = people.get(from);
    if (!a) return;
    const single = to.length === 1;
    for (const id of to) {
      const b = people.get(id);
      if (!b || flights.length >= MAX_FLIGHTS) continue;
      const start = a.to.clone().setY(2.1);
      const end = b.to.clone().setY(2.1);
      const mid = start.clone().add(end).multiplyScalar(0.5);
      mid.y += 1.4 + start.distanceTo(end) * 0.22;
      const curve = new THREE.QuadraticBezierCurve3(start, mid, end);
      const color = KIND_COLOR[kind] || KIND_COLOR.message;
      const lineGeo = new THREE.TubeGeometry(curve, 40, 0.045, 6);
      const lineMat = new THREE.MeshBasicMaterial({ color, transparent: true, opacity: 0.75, depthWrite: false });
      const line = new THREE.Mesh(lineGeo, lineMat);
      scene.add(line);
      threads3.push({ line, lineGeo, lineMat, age: 0, life: 5 });
      const pop = (p) => { p.flash = 1; };
      pop(a);
      if (reduced) { pop(b); continue; }
      lineGeo.setDrawRange(0, 0);
      const orbMat = new THREE.MeshBasicMaterial({ color });
      const orb = new THREE.Mesh(kind === 'work' ? geo.box : geo.orb, orbMat);
      orb.position.copy(start);
      scene.add(orb);
      let label = null;
      // a broadcast says the same thing to everyone: one bubble is enough
      if (text && (single || id === to[0])) {
        label = makeLabel('ah-bubble');
        label.textContent = text;
      }
      flights.push({ orb, orbMat, curve, lineGeo, label, t: 0, dur: Math.min(3.4, 1.6 + start.distanceTo(end) * 0.05), done: () => pop(b) });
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
    renderer.setSize(w, h);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
  }
  const ro = new ResizeObserver(resize);
  ro.observe(host);
  resize();

  // ---- the loop
  const v = new THREE.Vector3();
  function place(el, x, y, z, w, h) {
    v.set(x, y, z).project(camera);
    if (v.z > 1 || Math.abs(v.x) > 1.15 || Math.abs(v.y) > 1.15) { if (el.style.display !== 'none') el.style.display = 'none'; return; }
    el.style.display = '';
    el.style.transform = `translate(-50%, -100%) translate(${((v.x + 1) / 2) * w}px, ${((1 - v.y) / 2) * h}px)`;
  }
  const hide = (el) => { if (el.style.display !== 'none') el.style.display = 'none'; };

  let last = performance.now();
  let clock = 0;
  let frame = 0;
  function tick(now) {
    frame = requestAnimationFrame(tick);
    const dt = Math.min(0.05, (now - last) / 1000);
    last = now;
    clock += dt;
    const ease = reduced ? 1 : 1 - Math.exp(-dt * 5);
    if (goal) {
      const k = 1 - Math.exp(-dt * 4);
      camera.position.lerp(goal.pos, k);
      controls.target.lerp(goal.target, k);
      if (camera.position.distanceTo(goal.pos) < 0.05) goal = null;
    }
    // stay over the room: panning cannot lose it
    const reach = extent * 1.4;
    const tx = THREE.MathUtils.clamp(controls.target.x, -reach, reach) - controls.target.x;
    const tz = THREE.MathUtils.clamp(controls.target.z, -reach, reach) - controls.target.z;
    if (tx || tz) { controls.target.x += tx; controls.target.z += tz; camera.position.x += tx; camera.position.z += tz; }
    controls.update();

    for (const [id, p] of people) {
      const g = p.group;
      g.position.x += (p.to.x - g.position.x) * ease;
      g.position.z += (p.to.z - g.position.z) * ease;
      g.rotation.y = p.face;
      const size = p.leaving ? 0 : 1;
      g.scale.setScalar(g.scale.x + (size - g.scale.x) * ease);
      if (p.leaving && g.scale.x < 0.04) { dropPerson(id, p); continue; }
      const running = p.agent && p.agent.status === 'running';
      g.position.y = running && !reduced ? Math.abs(Math.sin(clock * 2.2 + p.phase)) * 0.16 : 0;
      p.flash = Math.max(0, (p.flash || 0) - dt * 0.9);
      const picked = id === selected || id === hovered;
      if (p.agent) {
        p.mat.emissiveIntensity = (running ? 0.35 : 0.04) + p.flash * 0.8 + (picked ? 0.25 : 0);
        p.ringMat.opacity = Math.max(p.ringOn * (running && !reduced ? 0.6 + 0.4 * Math.sin(clock * 3 + p.phase) : 1), picked ? 1 : 0, p.flash);
      }
      const spread = 1 + p.flash * 0.9 + (picked ? 0.15 : 0);
      p.ring.scale.setScalar(spread);
    }
    for (const t of tables.values()) {
      t.group.position.lerp(t.to, ease);
      const s = t.group.scale.x + (t.r - t.group.scale.x) * ease;
      t.group.scale.set(s, 1, s);
    }
    flights = flights.filter((f) => {
      f.t += dt / f.dur;
      const k = Math.min(1, f.t);
      const e = k * k * (3 - 2 * k);
      f.curve.getPoint(e, f.orb.position);
      f.orb.rotation.y += dt * 4;
      f.lineGeo.setDrawRange(0, Math.ceil(e * 40) * 36);      // 6 sides, 6 indices each
      if (f.t < 1) return true;
      scene.remove(f.orb);
      f.orbMat.dispose();
      if (f.label) f.label.remove();
      f.done();
      return false;
    });
    threads3 = threads3.filter((l) => {
      l.age += dt;
      l.lineMat.opacity = 0.75 * Math.max(0, 1 - l.age / l.life);
      if (l.age < l.life) return true;
      scene.remove(l.line);
      l.lineGeo.dispose(); l.lineMat.dispose();
      return false;
    });

    renderer.render(scene, camera);

    const w = host.clientWidth;
    const h = host.clientHeight;
    const cand = [];
    for (const [id, p] of people) {
      const d = camera.position.distanceTo(p.group.position);
      const must = id === selected || id === hovered || id === YOU || document.activeElement === p.label;
      const keen = p.agent && (p.agent.status === 'running' || p.agent.role === 'lead');
      cand.push({ p, d, rank: must ? -1e6 : keen ? d - 30 : d, show: must || keen || d < 26 });
      p.label.classList.toggle('is-on', id === selected);
    }
    cand.sort((a, b) => a.rank - b.rank);
    cand.forEach((c, i) => {
      if (c.show && i < MAX_LABELS) place(c.p.label, c.p.group.position.x, c.p.group.position.y + 2.45, c.p.group.position.z, w, h);
      else hide(c.p.label);
    });
    for (const t of tables.values()) place(t.label, t.group.position.x, 1.15, t.group.position.z, w, h);
    for (const f of flights) if (f.label) place(f.label, f.orb.position.x, f.orb.position.y + 0.35, f.orb.position.z, w, h);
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
      for (const f of flights) { f.orbMat.dispose(); if (f.label) f.label.remove(); }
      for (const l of threads3) { l.lineGeo.dispose(); l.lineMat.dispose(); }
      for (const t of tables.values()) t.label.remove();
      for (const x of owned) x.dispose();
      canvas.removeEventListener('webglcontextlost', onGone);      // the forced loss below is not a failure
      renderer.dispose();
      renderer.forceContextLoss();
      canvas.remove();
    },
  };
}
