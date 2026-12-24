// How the room looks: a fleet at night. Every thread's crew has a lamplit deck of its own on dark water, and you stand on the one in the
// middle. This file has the water, the sky, the glow, and what is drawn on things. Who is where is scene.js's business.
import * as THREE from '../../../vendor/three.js';

export const NIGHT = { deep: 0x050d16, sea: 0x0a1c2b, horizon: 0x1c3d4f, lamp: 0xffc98a, brass: 0xe2ab63, chalk: 0xf6efe2, glass: 0x7fd8c9 };
export const POOLS = 24;                  // how many lights the water can mirror

const css = (hex) => `#${hex.toString(16).padStart(6, '0')}`;

/** A soft round light, for halos, shadows and sparks. */
export function softDot() {
  const c = document.createElement('canvas');
  c.width = c.height = 128;
  const g = c.getContext('2d');
  const r = g.createRadialGradient(64, 64, 0, 64, 64, 64);
  r.addColorStop(0, 'rgba(255,255,255,1)');
  r.addColorStop(0.25, 'rgba(255,255,255,0.55)');
  r.addColorStop(0.6, 'rgba(255,255,255,0.12)');
  r.addColorStop(1, 'rgba(255,255,255,0)');
  g.fillStyle = r;
  g.fillRect(0, 0, 128, 128);
  const t = new THREE.CanvasTexture(c);
  t.colorSpace = THREE.SRGBColorSpace;
  return t;
}

/** The planks of a deck, seen from above. */
export function planks() {
  const n = 512;
  const c = document.createElement('canvas');
  c.width = c.height = n;
  const g = c.getContext('2d');
  g.fillStyle = '#3a2b22';
  g.fillRect(0, 0, n, n);
  let seed = 7;
  const rnd = () => { seed = (seed * 16807) % 2147483647; return seed / 2147483647; };
  const w = 26;
  for (let x = 0, i = 0; x < n; x += w, i++) {
    for (let y = -rnd() * 160; y < n;) {
      const h = 130 + rnd() * 150;
      g.fillStyle = `hsl(${24 + rnd() * 8} ${26 + rnd() * 10}% ${17 + rnd() * 9}%)`;
      g.fillRect(x + 1, y + 1, w - 2, h - 2);
      g.globalAlpha = 0.16;
      for (let k = 0; k < 5; k++) { g.fillStyle = rnd() > 0.5 ? '#000' : '#c79a6b'; g.fillRect(x + 2 + rnd() * (w - 4), y + 3, 1, h - 6); }
      g.globalAlpha = 1;
      y += h;
    }
  }
  const t = new THREE.CanvasTexture(c);
  t.colorSpace = THREE.SRGBColorSpace;
  t.anisotropy = 8;
  return t;
}

const PART = { done: css(NIGHT.glass), running: css(NIGHT.lamp), waiting: 'rgba(246,239,226,0.20)', failed: '#ff7a66' };

/** A table top: a chart with one part of its ring for each task of the mission, lit as the work is done. Redrawn only when that changes. */
export class Chart {
  constructor() {
    this.canvas = document.createElement('canvas');
    this.canvas.width = this.canvas.height = 512;
    this.texture = new THREE.CanvasTexture(this.canvas);
    this.texture.colorSpace = THREE.SRGBColorSpace;
    this.texture.anisotropy = 8;
    this.key = null;
  }

  draw(parts, line) {
    const key = parts.join() + line;
    if (key === this.key) return;
    this.key = key;
    const g = this.canvas.getContext('2d');
    const c = 256;
    g.clearRect(0, 0, 512, 512);
    const bg = g.createRadialGradient(c, c, 20, c, c, 256);
    bg.addColorStop(0, '#24505c');
    bg.addColorStop(0.7, '#153743');
    bg.addColorStop(1, '#0d2631');
    g.fillStyle = bg;
    g.fillRect(0, 0, 512, 512);
    // depth lines and a compass, as on a sea chart
    g.lineWidth = 1.5;
    for (let k = 0; k < 6; k++) {
      g.strokeStyle = `rgba(190,232,226,${0.20 - k * 0.022})`;
      g.beginPath();
      for (let a = 0; a <= 64; a++) {
        const t = (a / 64) * Math.PI * 2;
        const r = 52 + k * 24 + Math.sin(t * 3 + k * 0.9) * (5 + k) + Math.sin(t * 5 - k) * 3;
        g.lineTo(c + Math.cos(t) * r, c + Math.sin(t) * r);
      }
      g.stroke();
    }
    g.strokeStyle = 'rgba(246,239,226,0.16)';
    for (let k = 0; k < 16; k++) {
      const t = (k / 16) * Math.PI * 2;
      g.beginPath();
      g.moveTo(c + Math.cos(t) * 44, c + Math.sin(t) * 44);
      g.lineTo(c + Math.cos(t) * (k % 4 ? 176 : 192), c + Math.sin(t) * (k % 4 ? 176 : 192));
      g.stroke();
    }
    if (parts.length) {
      const gap = parts.length > 1 ? Math.min(0.09, 0.8 / parts.length) : 0;
      g.lineWidth = 26;
      parts.forEach((p, i) => {
        const a = -Math.PI / 2 + (i / parts.length) * Math.PI * 2 + gap / 2;
        const b = -Math.PI / 2 + ((i + 1) / parts.length) * Math.PI * 2 - gap / 2;
        g.strokeStyle = PART[p] || PART.waiting;
        g.beginPath();
        g.arc(c, c, 222, a, b);
        g.stroke();
      });
    }
    if (line) {
      g.fillStyle = 'rgba(9,28,38,0.78)';
      g.beginPath(); g.arc(c, c, 66, 0, Math.PI * 2); g.fill();
      g.fillStyle = css(NIGHT.chalk);
      g.textAlign = 'center';
      g.textBaseline = 'middle';
      g.font = '600 52px ui-sans-serif, system-ui, sans-serif';
      g.fillText(line, c, c + 3);
    }
    this.texture.needsUpdate = true;
  }

  dispose() { this.texture.dispose(); }
}

const DUSK = `
vec3 dusk(vec3 low, float y, float side){ return low * 0.50 + vec3(0.26, 0.135, 0.06) * exp(-y * 16.0) * (0.12 + 0.88 * smoothstep(-0.3, 1.0, side)); }`;

const NOISE = `
float hash(vec2 p){ p = fract(p * vec2(123.34, 456.21)); p += dot(p, p + 45.32); return fract(p.x * p.y); }
float noise(vec2 p){ vec2 i = floor(p), f = fract(p); f = f*f*(3.0-2.0*f);
  return mix(mix(hash(i), hash(i+vec2(1,0)), f.x), mix(hash(i+vec2(0,1)), hash(i+vec2(1,1)), f.x), f.y); }`;

/** The water. It mirrors the decks' lights in long broken streaks towards whoever looks, as real water does. */
export function sea() {
  const pools = Array.from({ length: POOLS }, () => new THREE.Vector4(0, 0, 0, 0));       // x, z, radius, brightness
  const mat = new THREE.ShaderMaterial({
    uniforms: { time: { value: 0 }, pools: { value: pools }, deep: { value: new THREE.Color(NIGHT.deep) }, body: { value: new THREE.Color(NIGHT.sea) },
      far: { value: new THREE.Color(NIGHT.horizon) }, lamp: { value: new THREE.Color(NIGHT.lamp) }, reach: { value: 60 } },
    vertexShader: 'varying vec3 at; void main(){ vec4 w = modelMatrix * vec4(position, 1.0); at = w.xyz; gl_Position = projectionMatrix * viewMatrix * w; }',
    fragmentShader: `
      varying vec3 at; uniform float time, reach; uniform vec4 pools[${POOLS}]; uniform vec3 deep, body, far, lamp; ${NOISE} ${DUSK}
      float swell(vec2 p){ return noise(p*0.35 + time*0.09)*0.55 + noise(p*0.9 - time*0.13)*0.3 + noise(p*2.3 + time*0.2)*0.15; }
      void main(){
        vec2 p = at.xz; vec3 see = cameraPosition - at; float away = length(see); see /= away;
        float calm = 1.0 / (1.0 + away * 0.018);
        float h = swell(p), hx = swell(p + vec2(0.18, 0.0)) - h, hz = swell(p + vec2(0.0, 0.18)) - h;
        vec3 n = normalize(vec3(-hx * 2.6 * calm, 1.0, -hz * 2.6 * calm));
        float glance = pow(1.0 - max(dot(n, see), 0.0), 4.0);
        vec3 c = mix(deep, body, 0.35 + h * 0.5);
        c = mix(c, far, glance * 0.55);
        vec2 look = normalize(see.xz + 1e-4);
        for (int i = 0; i < ${POOLS}; i++) {
          vec4 q = pools[i]; if (q.w <= 0.0) continue;
          vec2 d = p - q.xy; float edge = length(d) - q.z;
          float halo = exp(-max(edge, 0.0) * 0.55);                              // light that falls on the water beside the deck
          float along = dot(d, look), across = abs(dot(d, vec2(-look.y, look.x)));   // and its mirror image, drawn out towards the eye
          float streak = smoothstep(q.z * 0.95, 0.0, across + (h - 0.5) * 3.2) * exp(-max(along - q.z, 0.0) * 0.16) * step(0.0, along);
          vec2 chop = vec2(across * 1.1, along * 4.6 - time * 0.7) + n.xz * 9.0;
          float broken = smoothstep(0.50, 0.86, noise(chop) * 0.62 + noise(chop * 2.3 + 11.0) * 0.38);
          c += lamp * q.w * (halo * 0.085 + streak * (0.018 + broken * 0.42));
        }
        vec2 cell = floor(p * 2.2); float r = hash(cell);                          // stars, mirrored now and then
        float spark = step(0.965, r) * smoothstep(0.085, 0.0, length((fract(p * 2.2) - vec2(hash(cell + 2.3), hash(cell + 5.9)) * 0.7 - 0.15) * vec2(1.0, 1.0))) * pow(max(0.0, sin(time * (0.5 + r) + r * 80.0)), 6.0);
        c += vec3(0.62, 0.85, 0.95) * spark * calm * 0.8;
        c = mix(c, dusk(far, 0.0, -see.x) * 0.9, smoothstep(reach * 1.1, reach * 6.0, away));
        gl_FragColor = vec4(c, 1.0);
      }` });
  const mesh = new THREE.Mesh(new THREE.CircleGeometry(900, 48), mat);
  mesh.rotation.x = -Math.PI / 2;
  mesh.position.y = -0.42;
  return { mesh, uniforms: mat.uniforms, pools, dispose() { mesh.geometry.dispose(); mat.dispose(); } };
}

/** The night above: last light at the horizon, and stars. */
export function sky() {
  const mat = new THREE.ShaderMaterial({
    side: THREE.BackSide, depthWrite: false,
    uniforms: { time: { value: 0 }, top: { value: new THREE.Color(0x03070f) }, mid: { value: new THREE.Color(0x0b2033) }, low: { value: new THREE.Color(NIGHT.horizon) } },
    vertexShader: 'varying vec3 dir; void main(){ dir = normalize(position); vec4 p = projectionMatrix * mat4(mat3(viewMatrix)) * vec4(position, 1.0); gl_Position = p.xyww; }',
    fragmentShader: `
      varying vec3 dir; uniform float time; uniform vec3 top, mid, low; ${NOISE} ${DUSK}
      void main(){
        vec3 d = normalize(dir); float y = max(d.y, 0.0);
        vec3 c = mix(dusk(low, y, d.x), mid, smoothstep(0.02, 0.26, y)); c = mix(c, top, smoothstep(0.14, 0.7, y));
        vec2 g = vec2(atan(d.z, d.x) * 40.0, d.y * 60.0); vec2 id = floor(g); float r = hash(id);
        float star = step(0.90, r) * smoothstep(0.10 + 0.08 * hash(id + 1.7), 0.0, length(fract(g) - 0.5 - (vec2(hash(id + 3.1), hash(id + 7.7)) - 0.5) * 0.6));
        c += vec3(0.85, 0.92, 1.0) * star * smoothstep(0.06, 0.22, y) * 1.5 * (0.55 + 0.45 * sin(time * (0.6 + r) + r * 90.0));
        gl_FragColor = vec4(c, 1.0);
      }` });
  const mesh = new THREE.Mesh(new THREE.SphereGeometry(10, 32, 20), mat);
  mesh.frustumCulled = false;
  mesh.renderOrder = -1;
  return { mesh, uniforms: mat.uniforms, dispose() { mesh.geometry.dispose(); mat.dispose(); } };
}

/** The light of a lamp, falling through the damp air over a table. */
export function beamMaterial() {
  return new THREE.ShaderMaterial({
    transparent: true, depthWrite: false, side: THREE.DoubleSide, blending: THREE.AdditiveBlending,
    uniforms: { color: { value: new THREE.Color(NIGHT.lamp) }, power: { value: 1 } },
    vertexShader: 'varying float up; varying vec3 n, see; void main(){ up = uv.y; vec4 w = modelMatrix * vec4(position, 1.0); n = normalize(mat3(modelMatrix) * normal); see = normalize(cameraPosition - w.xyz); gl_Position = projectionMatrix * viewMatrix * w; }',
    fragmentShader: 'varying float up; varying vec3 n, see; uniform vec3 color; uniform float power; void main(){ float soft = pow(clamp(abs(dot(normalize(n), normalize(see))), 0.0, 1.0), 2.2); float far = clamp(up, 0.0, 1.0); gl_FragColor = vec4(color * soft * (far * far * 0.85 + far * 0.10) * 0.30 * power, 1.0); }' });
}

/** Bright things glow. The picture is drawn into a buffer that can hold more than white, what is brighter than that is spread out, and
 *  both are brought back to what a screen can show. Without such buffers the picture is drawn plainly. */
export function glow(renderer) {
  const gl = renderer.getContext();
  if (!gl.getExtension('EXT_color_buffer_float') && !gl.getExtension('EXT_color_buffer_half_float')) return null;
  const opts = { type: THREE.HalfFloatType, minFilter: THREE.LinearFilter, magFilter: THREE.LinearFilter };
  const main = new THREE.WebGLRenderTarget(4, 4, { ...opts, samples: 4 });
  const steps = [0, 1, 2, 3].map(() => [new THREE.WebGLRenderTarget(4, 4, opts), new THREE.WebGLRenderTarget(4, 4, opts)]);
  const cam = new THREE.OrthographicCamera(-1, 1, 1, -1, 0, 1);
  const quad = new THREE.Mesh(new THREE.PlaneGeometry(2, 2));
  const scene = new THREE.Scene();
  scene.add(quad);
  const vertexShader = 'varying vec2 at; void main(){ at = uv; gl_Position = vec4(position.xy, 0.0, 1.0); }';
  const pass = (uniforms, fragmentShader) => new THREE.ShaderMaterial({ uniforms, vertexShader, fragmentShader, depthTest: false, depthWrite: false });
  const bright = pass({ map: { value: null } }, 'varying vec2 at; uniform sampler2D map; void main(){ vec3 c = min(texture2D(map, at).rgb, vec3(8.0)); float l = max(c.r, max(c.g, c.b)); gl_FragColor = vec4(c * smoothstep(0.75, 1.5, l), 1.0); }');
  const blur = pass({ map: { value: null }, dir: { value: new THREE.Vector2() } }, `varying vec2 at; uniform sampler2D map; uniform vec2 dir; void main(){
    vec3 c = texture2D(map, at).rgb * 0.227; c += (texture2D(map, at + dir * 1.385).rgb + texture2D(map, at - dir * 1.385).rgb) * 0.316; c += (texture2D(map, at + dir * 3.23).rgb + texture2D(map, at - dir * 3.23).rgb) * 0.0703; gl_FragColor = vec4(c, 1.0); }`);
  const last = pass({ map: { value: main.texture }, a: { value: steps[0][0].texture }, b: { value: steps[1][0].texture }, c: { value: steps[2][0].texture }, d: { value: steps[3][0].texture }, time: { value: 0 } }, `
    varying vec2 at; uniform sampler2D map, a, b, c, d; uniform float time;
    vec3 film(vec3 x){ return clamp((x * (2.51 * x + 0.03)) / (x * (2.43 * x + 0.59) + 0.14), 0.0, 1.0); }
    void main(){
      vec3 v = texture2D(map, at).rgb + texture2D(a, at).rgb * 0.35 + texture2D(b, at).rgb * 0.35 + texture2D(c, at).rgb * 0.40 + texture2D(d, at).rgb * 0.45;
      v *= 1.0 - 0.34 * smoothstep(0.35, 0.95, length((at - 0.5) * vec2(1.05, 1.0)));
      v = pow(film(v * 0.92), vec3(1.0 / 2.2));
      v += (fract(sin(dot(at + fract(time), vec2(12.9898, 78.233))) * 43758.5453) - 0.5) * 0.012;
      gl_FragColor = vec4(v, 1.0);
    }`);
  const run = (mat, to) => { quad.material = mat; renderer.setRenderTarget(to); renderer.render(scene, cam); };
  return {
    size(w, h) { main.setSize(w, h); steps.forEach((s, i) => s.forEach((t) => t.setSize(Math.max(2, w >> (i + 1)), Math.max(2, h >> (i + 1))))); },
    render(world, camera, time) {
      renderer.setRenderTarget(main);
      renderer.render(world, camera);
      let from = main.texture;
      steps.forEach(([one, two], i) => {
        bright.uniforms.map.value = from;
        if (i === 0) run(bright, one); else { blur.uniforms.map.value = from; blur.uniforms.dir.value.set(0, 0); run(blur, one); }
        blur.uniforms.map.value = one.texture; blur.uniforms.dir.value.set(1 / one.width, 0); run(blur, two);
        blur.uniforms.map.value = two.texture; blur.uniforms.dir.value.set(0, 1 / one.height); run(blur, one);
        from = one.texture;
      });
      last.uniforms.time.value = time % 1;
      run(last, null);
    },
    dispose() { main.dispose(); steps.flat().forEach((t) => t.dispose()); [bright, blur, last].forEach((m) => m.dispose()); quad.geometry.dispose(); },
  };
}
