// Вид «Сеть» голосового режима (вариант к шару из voice-orb.js, тот же интерфейс): память PULSE как нейроны.
// Узлы собраны гнёздами, как факты вокруг людей и проектов на карте памяти (memory-map.js), связи — с ближайшими
// соседями и редкие дальние. Сеть медленно поворачивается, по связям бегут импульсы и зажигают узлы:
// input (голос директора) — импульсы из случайных узлов по всей сети, чем громче, тем чаще;
// output (голос ответа) — волна из середины сети наружу; thinking — цепочки, которые расходятся по связям дальше
// обычного, как поиск по памяти. Canvas 2D, без библиотек; цвета — чёрный и серые (на тёмной теме — белый).
const TAU = Math.PI * 2;
const clamp01 = (v) => Number.isFinite(v) ? Math.min(1, Math.max(0, v)) : 0;
const vol = (v) => 1 - Math.exp(-Math.max(0, v) * 9);
const follow = (cur, tgt, dt, up, down) => cur + (tgt - cur) * (1 - Math.exp(-dt / Math.max(tgt > cur ? up : down, .001)));
function rng(seed) {
  let e = seed >>> 0;
  return () => { e = e + 1831565813 | 0; let t = Math.imul(e ^ e >>> 15, 1 | e); t = t + Math.imul(t ^ t >>> 7, 61 | t) ^ t; return ((t ^ t >>> 14) >>> 0) / 4294967296; };
}
const gauss = (r) => { let u = 0; for (let i = 0; i < 4; i++) u += r(); return (u - 2) / .58; };

export function createOrb(host, { reduced = false } = {}) {
  const weak = (navigator.hardwareConcurrency || 8) <= 4 || Math.min(screen.width, screen.height) < 500;
  const R = rng(11);
  const N = weak ? 170 : 260, NEST = 9;

  // узлы: гнёзда на сфере радиуса ~.62, внутри гнезда — облачко; несколько одиночек ближе к центру
  const nests = Array.from({ length: NEST }, () => {
    const z = R() * 2 - 1, a = R() * TAU, s = Math.sqrt(1 - z * z), d = .45 + R() * .25;
    return [s * Math.cos(a) * d, z * d * .9, s * Math.sin(a) * d];
  });
  const nodes = [];
  for (let i = 0; i < N; i++) {
    const c = i < N * .9 ? nests[i % NEST] : [0, 0, 0], spread = i < N * .9 ? .17 : .32;
    let p = [c[0] + gauss(R) * spread, c[1] + gauss(R) * spread, c[2] + gauss(R) * spread];
    const len = Math.hypot(p[0], p[1], p[2]);
    if (len > 1) p = p.map((v) => v / len);
    nodes.push({ p, e: 0, deg: 0, adj: [], sx: 0, sy: 0, sz: 0, k: 1, r: R() });
  }
  // связи: три ближайших соседа плюс редкие дальние (как связи «по смыслу» между разными гнёздами)
  const edges = [], seen = new Set();
  const link = (a, b) => {
    const key = a < b ? a + ":" + b : b + ":" + a;
    if (a === b || seen.has(key)) return;
    seen.add(key);
    const id = edges.length;
    edges.push({ a, b, len: Math.hypot(...nodes[a].p.map((v, k) => v - nodes[b].p[k])) });
    nodes[a].adj.push(id); nodes[b].adj.push(id); nodes[a].deg++; nodes[b].deg++;
  };
  nodes.forEach((n, i) => {
    const near = nodes.map((m, j) => [j, (m.p[0] - n.p[0]) ** 2 + (m.p[1] - n.p[1]) ** 2 + (m.p[2] - n.p[2]) ** 2])
      .sort((x, y) => x[1] - y[1]);
    for (let k = 1; k <= 3; k++) link(i, near[k][0]);
    if (R() < .06) link(i, Math.floor(R() * N));
  });
  const maxDeg = Math.max(...nodes.map((n) => n.deg));
  const core = nodes.map((n, i) => [i, Math.hypot(...n.p)]).sort((a, b) => a[1] - b[1]).slice(0, 12).map((x) => x[0]);

  const canvas = document.createElement("canvas");
  canvas.className = "vm-gl";
  canvas.setAttribute("aria-hidden", "true");
  host.appendChild(canvas);
  const ctx = canvas.getContext("2d");
  let W = 1, H = 1, dpr = 1;
  const resize = () => {
    const r = host.getBoundingClientRect();
    W = Math.max(1, r.width); H = Math.max(1, r.height);
    dpr = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.round(W * dpr); canvas.height = Math.round(H * dpr);
  };
  const ro = new ResizeObserver(resize);
  ro.observe(host);
  resize();

  let fg = [28, 28, 31], dark = false;
  let time = 0, yaw = .6, inS = 0, outS = 0, thS = 0, spin = 1, scl = .85, last = 0, spawnAcc = 0, waveAcc = 0;
  const pulses = [];
  const MAX_PULSES = weak ? 90 : 160;

  // импульс по связи от узла from; hops — сколько ещё раз он может разойтись дальше
  const fire = (from, hops, speed) => {
    const n = nodes[from];
    n.e = Math.min(1, n.e + .7);
    if (pulses.length >= MAX_PULSES || !n.adj.length) return;
    const id = n.adj[Math.floor(R() * n.adj.length)], ed = edges[id];
    pulses.push({ ed, from, to: ed.a === from ? ed.b : ed.a, t: 0, hops, speed });
  };

  return {
    theme(isDark) { dark = !!isDark; fg = dark ? [242, 242, 245] : [28, 28, 31]; },
    reset() { last = 0; scl = .85; inS = outS = thS = 0; spin = 1; pulses.length = 0; nodes.forEach((n) => { n.e = 0; }); },
    frame(now, lv) {
      const dt = last ? Math.min((now - last) / 1000, .05) : 1 / 60;
      last = now; time += dt;
      const ease = (tau) => 1 - Math.exp(-dt / tau);
      inS = follow(inS, vol(lv.input || 0), dt, .12, .45);
      outS = follow(outS, vol(lv.output || 0), dt, .1, .4);
      thS += ((lv.thinking || 0) - thS) * ease(.4);
      spin += ((1 + thS * 1.6 + inS * .5 + outS * .3) - spin) * ease(1.2);
      scl += ((1 + inS * .1 + outS * .05 + Math.sin(time * 1.1) * .01) - scl) * ease(.35);
      if (!reduced) yaw += dt * .16 * spin;

      // новые импульсы: тишина — редкие, голос директора — по всей сети, ответ — волной из середины, «думаю» — цепочки
      spawnAcc += dt * (.8 + inS * 38 + thS * 9);
      while (spawnAcc >= 1) { spawnAcc -= 1; fire(Math.floor(R() * N), thS > .3 ? 4 : inS > .2 ? 1 : 2, 1.1 + inS * 1.4 + thS * 1.2); }
      waveAcc += dt * outS * 26;
      while (waveAcc >= 1) { waveAcc -= 1; fire(core[Math.floor(R() * core.length)], 5, 1.6); }

      for (let i = pulses.length - 1; i >= 0; i--) {
        const q = pulses[i];
        q.t += dt * q.speed / Math.max(.08, q.ed.len);
        if (q.t < 1) continue;
        pulses.splice(i, 1);
        const n = nodes[q.to];
        n.e = Math.min(1, n.e + .85);
        if (q.hops > 0) {
          const branches = R() < .25 + thS * .35 ? 2 : 1;
          for (let b = 0; b < branches; b++) {
            const cand = n.adj.filter((id) => edges[id] !== q.ed);  // не назад по той же связи
            const id = (cand.length ? cand : n.adj)[Math.floor(R() * (cand.length || n.adj.length))];
            const ed = edges[id];
            if (pulses.length < MAX_PULSES) pulses.push({ ed, from: q.to, to: ed.a === q.to ? ed.b : ed.a, t: 0, hops: q.hops - 1, speed: q.speed });
          }
        }
      }

      // проекция: поворот вокруг вертикали, наклон, перспектива
      const cy = Math.cos(yaw), sy = Math.sin(yaw), tilt = .32, ct = Math.cos(tilt), st = Math.sin(tilt);
      const side = Math.min(W, H), unit = side * .43 * scl, camD = 3.2;
      for (const n of nodes) {
        n.e *= Math.exp(-dt / .7);
        let [x, y, z] = n.p;
        const x1 = x * cy - z * sy, z1 = x * sy + z * cy;
        const y2 = y * ct - z1 * st, z2 = y * st + z1 * ct;
        const k = camD / (camD - z2);
        n.sx = W / 2 + x1 * unit * k; n.sy = H / 2 + y2 * unit * k; n.sz = z2; n.k = k;
      }

      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, W, H);
      const col = (a) => `rgba(${fg[0]},${fg[1]},${fg[2]},${a.toFixed(3)})`;
      const depthA = (z) => .35 + .65 * (z + 1) / 2;  // ближние ярче

      // связи: три слоя по глубине одним путём на слой — дёшево даже на слабых машинах
      ctx.lineWidth = 1;
      const base = dark ? .26 : .24;
      for (let layer = 0; layer < 3; layer++) {
        ctx.beginPath();
        for (const ed of edges) {
          const a = nodes[ed.a], b = nodes[ed.b], z = (a.sz + b.sz) / 2;
          if (Math.min(2, Math.floor((z + 1) / 2 * 3)) !== layer) continue;
          ctx.moveTo(a.sx, a.sy); ctx.lineTo(b.sx, b.sy);
        }
        ctx.strokeStyle = col(base * (.45 + layer * .35) * (1 + thS * .5));
        ctx.stroke();
      }
      // связи, по которым только что прошёл импульс, светятся следом от зажжённых узлов
      ctx.lineWidth = 1.2;
      for (const ed of edges) {
        const a = nodes[ed.a], b = nodes[ed.b], e = Math.min(a.e, b.e);
        if (e < .08) continue;
        ctx.strokeStyle = col(e * .55 * depthA((a.sz + b.sz) / 2));
        ctx.beginPath(); ctx.moveTo(a.sx, a.sy); ctx.lineTo(b.sx, b.sy); ctx.stroke();
      }
      // импульсы: короткий яркий отрезок с точкой на конце
      ctx.lineCap = "round";
      for (const q of pulses) {
        const a = nodes[q.from], b = nodes[q.to], t1 = q.t, t0 = Math.max(0, q.t - .35);
        const x0 = a.sx + (b.sx - a.sx) * t0, y0 = a.sy + (b.sy - a.sy) * t0, x1 = a.sx + (b.sx - a.sx) * t1, y1 = a.sy + (b.sy - a.sy) * t1;
        const al = .9 * depthA(a.sz + (b.sz - a.sz) * t1);
        ctx.strokeStyle = col(al); ctx.lineWidth = 1.8;
        ctx.beginPath(); ctx.moveTo(x0, y0); ctx.lineTo(x1, y1); ctx.stroke();
        ctx.fillStyle = col(al);
        ctx.beginPath(); ctx.arc(x1, y1, 1.8, 0, TAU); ctx.fill();
      }
      // узлы: размер — сколько связей, зажжённые крупнее, с ореолом
      for (const n of nodes) {
        const da = depthA(n.sz), r = (1.3 + 2.2 * n.deg / maxDeg) * n.k * (1 + n.e * .9);
        if (n.e > .05) {
          ctx.fillStyle = col(n.e * .14 * da);
          ctx.beginPath(); ctx.arc(n.sx, n.sy, r * 3.2, 0, TAU); ctx.fill();
        }
        ctx.fillStyle = col(Math.min(1, (.5 + n.e * .5) * da));
        ctx.beginPath(); ctx.arc(n.sx, n.sy, r, 0, TAU); ctx.fill();
      }
    },
    destroy() { ro.disconnect(); canvas.remove(); },
  };
}
