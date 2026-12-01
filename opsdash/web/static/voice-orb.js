// Шар голосового режима (voice-mode.js грузит этот модуль при первом открытии разговора): облако из частиц на WebGL.
// Приём взят у голосового интервьюера codos (interviewer.codos.ai, 01.12.2026) и подстроен под PULSE:
// 7 облаков по ~3 000 частиц живут по циклу «появилось — держится — рассыпалось — родилось в новом месте»,
// внутри облака частицы гоняет curl noise, камера медленно облетает сцену.
// Гамма чёрно-белая, как весь PULSE: оттенки серого под светлую и тёмную тему. Реакции — контрастом и движением:
// input (голос директора) раздувает шар и сгущает его до чёрного (в тёмной теме — до белого), output (голос ответа)
// высветляет шар до светло-серого и плавно покачивает камеру, thinking (ждём ответ) — ускоряет вращение и перемешивание.
// Частица — свой глиф «0» или «1» (рисуем на canvas): те же символы, что в переборе текста.
// three.js r160 лежит в static/vendor (MIT): PULSE работает без сети, а политика безопасности пускает только свои скрипты.
import * as THREE from "./vendor/three.module.min.js";

const NB = 7;
const P = {
  greyFraction: .1, hotFraction: .12, colorNoiseAmount: .3, haloRadius: 2.5, sceneRadiusFrac: .42,
  burstRadiusFrac: .32, noiseFrequency: .7, timeScale: .22, churnAmplitude: .5, spawnDuration: 1, sceneScale: 1.21,
  aliveMin: 4.5, aliveMax: 7, dissMin: 3.5, dissMax: 5, autoRotateSpeed: .54, colorCycleSpeed: .08, colorFlowScale: .7,
  baseSize: .06, coreSizeMultiplier: 1.7, blurFraction: .2, blurSize: 1.8, glow: .12, fov: 45, cameraTiltDeg: 15,
  fitMargin: 1.04, maxPixelRatio: 1.5, seed: 7,
};
// палитры по теме: base — тишина, hot — говорит директор (контрастнее фона), cool — говорит PULSE (мягче, светлее);
// grey — каждая десятая частица, core — частицы в середине облаков
const THEMES = {
  light: { base: ["#2A2A2E", "#55555B", "#1C1C1F", "#77777E", "#3B3B40", "#8E8E95", "#46464B", "#626268"],
           hot: ["#000000", "#141416", "#0A0A0B", "#232326", "#050506", "#1B1B1D", "#000000", "#2C2C30"],
           cool: ["#8C8C93", "#A6A6AD", "#7A7A81", "#B9B9BF", "#96969D", "#ADADB3", "#84848B", "#C4C4C9"],
           grey: "#B4B4BA", core: "#101012", glow: 0 },
  dark: { base: ["#D9D9DE", "#9E9EA5", "#F2F2F4", "#7C7C83", "#C2C2C8", "#8E8E95", "#E6E6EA", "#AEAEB4"],
          hot: ["#FFFFFF", "#F4F4F6", "#FFFFFF", "#E9E9EC", "#FAFAFB", "#EFEFF2", "#FFFFFF", "#E2E2E6"],
          cool: ["#6E6E75", "#8A8A91", "#5C5C63", "#9C9CA3", "#77777E", "#A8A8AE", "#66666D", "#B2B2B8"],
          grey: "#FFFFFF", core: "#FFFFFF", glow: 1 },
};
const tilt = P.cameraTiltDeg * Math.PI / 180, tanH = Math.tan(P.fov * Math.PI / 360);
const HALO = P.haloRadius, SCENE_R = HALO * P.sceneRadiusFrac, BURST_R = HALO * P.burstRadiusFrac * 1.24;
const FIT = (SCENE_R + BURST_R * 1.45) * 1.06;
const clamp01 = (v) => Number.isFinite(v) ? Math.min(1, Math.max(0, v)) : 0;
const lerp = (a, b, t) => a + (b - a) * t;
const sstep = (a, b, t) => { const n = clamp01((t - a) / (b - a)); return n * n * (3 - 2 * n); };
const vol = (v) => 1 - Math.exp(-Math.max(0, v) * 9);
const follow = (cur, tgt, dt, up, down) => cur + (tgt - cur) * (1 - Math.exp(-dt / Math.max(tgt > cur ? up : down, .001)));
function rng(seed) {
  let e = seed >>> 0;
  return () => { e = e + 1831565813 | 0; let t = Math.imul(e ^ e >>> 15, 1 | e); t = t + Math.imul(t ^ t >>> 7, 61 | t) ^ t; return ((t ^ t >>> 14) >>> 0) / 4294967296; };
}
function unit(r) { const z = r() * 2 - 1, a = r() * Math.PI * 2, s = Math.sqrt(Math.max(0, 1 - z * z)); return new THREE.Vector3(s * Math.cos(a), s * Math.sin(a), z); }
const rgb = (h) => { const n = parseInt(h.slice(1), 16); return [n >> 16 & 255, n >> 8 & 255, n & 255]; };
const lin = (h) => { const c = rgb(h); return new THREE.Color().setRGB(c[0] / 255, c[1] / 255, c[2] / 255, THREE.LinearSRGBColorSpace); };

function paletteData(list, data) {
  const c = list.map(rgb);
  for (let i = 0; i < 256; i++) {
    const f = i / 256 * c.length, a = Math.floor(f) % c.length, b = (a + 1) % c.length, t = f - Math.floor(f);
    for (let k = 0; k < 3; k++) data[i * 4 + k] = Math.round(c[a][k] + (c[b][k] - c[a][k]) * t);
    data[i * 4 + 3] = 255;
  }
}
function paletteTex(list) {
  const tx = new THREE.DataTexture(new Uint8Array(1024), 256, 1, THREE.RGBAFormat);
  paletteData(list, tx.image.data);
  tx.wrapS = THREE.RepeatWrapping; tx.wrapT = THREE.ClampToEdgeWrapping; tx.magFilter = tx.minFilter = THREE.LinearFilter;
  tx.colorSpace = THREE.NoColorSpace; tx.needsUpdate = true;
  return tx;
}
// глифы частиц: «0» (кольцо) и «1» — две ячейки 128×184 рядом
function glyphTexture() {
  const cv = document.createElement("canvas");
  cv.width = 256; cv.height = 184;
  const g = cv.getContext("2d");
  g.strokeStyle = g.fillStyle = "#fff";
  g.lineWidth = 26;
  g.beginPath(); g.ellipse(64, 92, 49, 78, 0, 0, Math.PI * 2); g.stroke();
  g.lineCap = "round"; g.lineJoin = "round"; g.lineWidth = 28;
  g.beginPath(); g.moveTo(152, 48); g.lineTo(196, 16); g.lineTo(196, 168); g.stroke();
  const tx = new THREE.CanvasTexture(cv);
  tx.premultiplyAlpha = true; tx.anisotropy = 4; tx.colorSpace = THREE.NoColorSpace;
  return tx;
}

const NOISE = `
vec3 mod289(vec3 x){return x-floor(x*(1.0/289.0))*289.0;}
vec4 mod289(vec4 x){return x-floor(x*(1.0/289.0))*289.0;}
vec4 permute(vec4 x){return mod289(((x*34.0)+1.0)*x);}
vec4 taylorInvSqrt(vec4 r){return 1.79284291400159-0.85373472095314*r;}
float snoise(vec3 v){
  const vec2 C=vec2(1.0/6.0,1.0/3.0);const vec4 D=vec4(0.0,0.5,1.0,2.0);
  vec3 i=floor(v+dot(v,C.yyy));vec3 x0=v-i+dot(i,C.xxx);
  vec3 g=step(x0.yzx,x0.xyz);vec3 l=1.0-g;vec3 i1=min(g.xyz,l.zxy);vec3 i2=max(g.xyz,l.zxy);
  vec3 x1=x0-i1+C.xxx;vec3 x2=x0-i2+C.yyy;vec3 x3=x0-D.yyy;
  i=mod289(i);
  vec4 p=permute(permute(permute(i.z+vec4(0.0,i1.z,i2.z,1.0))+i.y+vec4(0.0,i1.y,i2.y,1.0))+i.x+vec4(0.0,i1.x,i2.x,1.0));
  float n_=0.142857142857;vec3 ns=n_*D.wyz-D.xzx;
  vec4 j=p-49.0*floor(p*ns.z*ns.z);
  vec4 x_=floor(j*ns.z);vec4 y_=floor(j-7.0*x_);
  vec4 x=x_*ns.x+ns.yyyy;vec4 y=y_*ns.x+ns.yyyy;vec4 h=1.0-abs(x)-abs(y);
  vec4 b0=vec4(x.xy,y.xy);vec4 b1=vec4(x.zw,y.zw);
  vec4 s0=floor(b0)*2.0+1.0;vec4 s1=floor(b1)*2.0+1.0;vec4 sh=-step(h,vec4(0.0));
  vec4 a0=b0.xzyw+s0.xzyw*sh.xxyy;vec4 a1=b1.xzyw+s1.xzyw*sh.zzww;
  vec3 p0=vec3(a0.xy,h.x);vec3 p1=vec3(a0.zw,h.y);vec3 p2=vec3(a1.xy,h.z);vec3 p3=vec3(a1.zw,h.w);
  vec4 norm=taylorInvSqrt(vec4(dot(p0,p0),dot(p1,p1),dot(p2,p2),dot(p3,p3)));
  p0*=norm.x;p1*=norm.y;p2*=norm.z;p3*=norm.w;
  vec4 m=max(0.6-vec4(dot(x0,x0),dot(x1,x1),dot(x2,x2),dot(x3,x3)),0.0);m=m*m;
  return 42.0*dot(m*m,vec4(dot(p0,x0),dot(p1,x1),dot(p2,x2),dot(p3,x3)));
}
vec3 snoiseVec3(vec3 x){return vec3(snoise(x),snoise(vec3(x.y-19.1,x.z+33.4,x.x+47.2)),snoise(vec3(x.z+74.2,x.x-124.5,x.y+99.4)));}
vec3 curlNoise(vec3 p){
  const float e=0.1; vec3 dx=vec3(e,0.0,0.0);vec3 dy=vec3(0.0,e,0.0);vec3 dz=vec3(0.0,0.0,e);
  vec3 px0=snoiseVec3(p-dx),px1=snoiseVec3(p+dx),py0=snoiseVec3(p-dy),py1=snoiseVec3(p+dy),pz0=snoiseVec3(p-dz),pz1=snoiseVec3(p+dz);
  return vec3((py1.z-py0.z)-(pz1.y-pz0.y),(pz1.x-pz0.x)-(px1.z-px0.z),(px1.y-px0.y)-(py1.x-py0.x))*(1.0/(2.0*e));
}`;

const VERT = `
precision highp float;
#define NUM_BURSTS ${NB}
attribute float aBurst,aSize,aOpacity,aRotation,aSeed,aSpawnOrder,aColorRand,aFlags;
uniform vec3 uBurstCenter[NUM_BURSTS];
uniform float uBurstRadius[NUM_BURSTS],uBurstSpawn[NUM_BURSTS],uBurstDiss[NUM_BURSTS],uBurstSeed[NUM_BURSTS];
uniform float uTime,uNoiseFrequency,uTimeScale,uChurnAmp,uColorPhase,uColorScale,uColorNoiseAmt,uWarmSat,uWarmBright;
uniform vec3 uGreyColor,uHotColor;
uniform float uBlurSize,uFocalScale,uMaxPointSize,uHotMix,uCoolMix;
uniform sampler2D uPalette,uHotPalette,uCoolPalette;
varying vec3 vColor; varying float vOpacity,vRotation,vBlur,vGlyph;
${NOISE}
void main(){
  float fBlur=mod(aFlags,2.0); float cat=floor(aFlags*0.5);
  vec3 center=vec3(0.0); float radius=0.0,spawn=0.0,diss=0.0,bseed=0.0;
  for(int i=0;i<NUM_BURSTS;i++){ float m=step(abs(float(i)-aBurst),0.5);
    center+=uBurstCenter[i]*m; radius+=uBurstRadius[i]*m; spawn+=uBurstSpawn[i]*m; diss+=uBurstDiss[i]*m; bseed+=uBurstSeed[i]*m; }
  vec3 unit=position; float rN=length(unit); vec3 home=unit*radius;
  float t=uTime*uTimeScale;
  vec3 coord=(home+bseed*31.7)*uNoiseFrequency+vec3(0.0,-t*0.5,0.0);
  vec3 flow=curlNoise(coord)+0.45*curlNoise(coord*2.1+11.0);
  vec3 displaced=home+flow*(uChurnAmp*radius*(0.35+rN*0.95));
  vec3 outDir=normalize(unit+vec3(1e-4));
  displaced+=outDir*(diss*radius*0.35)+flow*(diss*radius*0.22);
  float bound=radius*(0.95+diss*0.5); float d=length(displaced);
  if(d>bound&&bound>1e-4){ float k=bound*0.86; if(d>k){ float span=bound-k; displaced*=(k+span*(1.0-exp(-(d-k)/span)))/d; } }
  vec4 mv=modelViewMatrix*vec4(center+displaced,1.0);
  gl_Position=projectionMatrix*mv;
  float pix=aSize*uFocalScale/max(-mv.z,0.001)*mix(1.0,uBlurSize,fBlur);
  gl_PointSize=clamp(pix,0.0,uMaxPointSize);
  float smoothHue=snoise(home*(uColorScale+0.8)+vec3(bseed,0.0,uColorPhase));
  float hc=fract(smoothHue*0.5+0.5+aColorRand*uColorNoiseAmt+uColorPhase*0.05);
  vec3 warm=texture2D(uPalette,vec2(hc,0.5)).rgb;
  warm=mix(warm,texture2D(uHotPalette,vec2(hc,0.5)).rgb,uHotMix);
  warm=mix(warm,texture2D(uCoolPalette,vec2(hc,0.5)).rgb,uCoolMix);
  float wl=dot(warm,vec3(0.299,0.587,0.114));
  warm=clamp(mix(vec3(wl),warm,uWarmSat)*uWarmBright,0.0,1.0);
  float isGrey=step(0.5,cat)*step(cat,1.5), isHot=step(1.5,cat), isWarm=1.0-isGrey-isHot;
  vec3 grey=mix(uGreyColor,warm,uCoolMix*0.6), hot=mix(uHotColor,warm,uCoolMix*0.5);
  vColor=(warm*isWarm+grey*isGrey+hot*isHot)*(0.9+aSeed*0.2);
  vRotation=aRotation+t*0.6*(aSeed-0.5); vBlur=fBlur; vGlyph=step(0.62,fract(aSeed*7.13));
  vOpacity=aOpacity*smoothstep(aSpawnOrder,aSpawnOrder+0.22,spawn)*pow(1.0-diss,1.7)*(1.0-smoothstep(0.9,1.0,rN)*0.35);
}`;

const FRAG = `
precision highp float;
uniform sampler2D uSprite; uniform float uAspect,uGlow;
varying vec3 vColor; varying float vOpacity,vRotation,vBlur,vGlyph;
void main(){
  vec2 pc=gl_PointCoord-0.5; float c=cos(vRotation),s=sin(vRotation);
  vec2 p=mat2(c,-s,s,c)*pc; p.x/=uAspect; vec2 uv=p+0.5;
  float glyph=0.0; if(uv.x>=0.0&&uv.x<=1.0&&uv.y>=0.0&&uv.y<=1.0) glyph=texture2D(uSprite,vec2((uv.x+vGlyph)*0.5,uv.y)).a;
  float blob=1.0-smoothstep(0.0,1.0,length(pc)*2.0); blob*=blob;
  float mask=mix(glyph,blob,vBlur); if(mask<0.004) discard;
  float alpha=mask*vOpacity*mix(1.0,0.72,vBlur);
  gl_FragColor=vec4((vColor+vColor*uGlow*mask)*alpha,alpha);
}`;

/** Шар в host (элемент с размерами). Бросает ошибку, если WebGL нет. onLost — WebGL потерян, пора показать простой круг.
 *  Кадр рисует вызывающий: orb.frame(now, {input, output, thinking}) — все три 0..1. */
export function createOrb(host, { reduced = false, onLost } = {}) {
  const weak = (navigator.hardwareConcurrency || 8) <= 4 || Math.min(screen.width, screen.height) < 500;
  const count = NB * (weak ? 1800 : 3000);
  const R = rng(P.seed);
  const newBurst = () => {
    const spawnDur = P.spawnDuration * (.8 + R() * .5), aliveDur = lerp(P.aliveMin, P.aliveMax, R()), dissDur = lerp(P.dissMin, P.dissMax, R());
    const center = unit(R).multiplyScalar(SCENE_R * (.45 + .55 * Math.cbrt(R())));
    return { center, radius: HALO * P.burstRadiusFrac * (.82 + R() * .42), seed: R() * 100, age: 0, spawnDur, aliveDur, dissDur,
             total: spawnDur + aliveDur + dissDur };
  };

  const renderer = new THREE.WebGLRenderer({ antialias: !weak, alpha: true, premultipliedAlpha: true, powerPreference: "low-power" });
  renderer.setClearColor(0x000000, 0);
  const canvas = renderer.domElement;
  canvas.className = "vm-gl";
  canvas.setAttribute("aria-hidden", "true");
  host.appendChild(canvas);
  canvas.addEventListener("webglcontextlost", (e) => { e.preventDefault(); if (onLost) onLost(); });

  const scene = new THREE.Scene(), camera = new THREE.PerspectiveCamera(P.fov, 1, .1, 100);
  const centers = Array.from({ length: NB }, () => new THREE.Vector3());
  const radii = new Float32Array(NB), spawns = new Float32Array(NB), disses = new Float32Array(NB), seeds = new Float32Array(NB);
  const U = {
    uBurstCenter: { value: centers }, uBurstRadius: { value: radii }, uBurstSpawn: { value: spawns }, uBurstDiss: { value: disses },
    uBurstSeed: { value: seeds }, uTime: { value: 0 }, uNoiseFrequency: { value: P.noiseFrequency }, uTimeScale: { value: P.timeScale },
    uChurnAmp: { value: P.churnAmplitude }, uColorPhase: { value: 0 }, uColorScale: { value: P.colorFlowScale },
    uColorNoiseAmt: { value: P.colorNoiseAmount }, uWarmSat: { value: 1 }, uWarmBright: { value: 1 },
    uGreyColor: { value: lin(THEMES.light.grey) }, uHotColor: { value: lin(THEMES.light.core) }, uBlurSize: { value: P.blurSize },
    uFocalScale: { value: 1000 }, uMaxPointSize: { value: 256 },
    uPalette: { value: paletteTex(THEMES.light.base) }, uHotPalette: { value: paletteTex(THEMES.light.hot) }, uHotMix: { value: 0 },
    uCoolPalette: { value: paletteTex(THEMES.light.cool) }, uCoolMix: { value: 0 },
    uSprite: { value: glyphTexture() }, uAspect: { value: 128 / 184 }, uGlow: { value: P.glow },
  };
  let glowK = 1;

  // геометрия: count точек, по облаку на каждую седьмую часть
  const per = count / NB, pos = new Float32Array(count * 3);
  const A = { aBurst: 0, aSize: 0, aOpacity: 0, aRotation: 0, aSeed: 0, aSpawnOrder: 0, aColorRand: 0, aFlags: 0 };
  for (const k in A) A[k] = new Float32Array(count);
  for (let i = 0; i < count; i++) {
    A.aBurst[i] = Math.min(NB - 1, Math.floor(i / per));
    const d = unit(R), r = R() < .07 ? 1 - .12 * R() : Math.cbrt(R());
    pos[i * 3] = d.x * r; pos[i * 3 + 1] = d.y * r; pos[i * 3 + 2] = d.z * r;
    let cat = R() < P.greyFraction ? 1 : 0;
    if (cat === 0 && R() < P.hotFraction * (1 - r)) cat = 2;
    A.aSize[i] = P.baseSize * lerp(P.coreSizeMultiplier, .85, sstep(0, 1, r)) * (.6 + R() * .8) * (weak ? 1.15 : 1);
    A.aOpacity[i] = clamp01(cat !== 1 ? lerp(.98, .84, sstep(0, 1, r)) * (.9 + R() * .1) : .94 * (.88 + R() * .12));
    A.aRotation[i] = R() * Math.PI * 2; A.aSeed[i] = R(); A.aSpawnOrder[i] = R(); A.aColorRand[i] = R();
    A.aFlags[i] = (R() < P.blurFraction ? 1 : 0) + cat * 2;
  }
  const geo = new THREE.BufferGeometry();
  geo.setAttribute("position", new THREE.BufferAttribute(pos, 3));
  for (const k in A) geo.setAttribute(k, new THREE.BufferAttribute(A[k], 1));
  const mat = new THREE.ShaderMaterial({ uniforms: U, vertexShader: VERT, fragmentShader: FRAG, transparent: true,
    depthWrite: false, depthTest: false, blending: THREE.CustomBlending, blendSrc: THREE.OneFactor,
    blendDst: THREE.OneMinusSrcAlphaFactor, blendEquation: THREE.AddEquation });
  const group = new THREE.Group();
  group.scale.setScalar(P.sceneScale);
  const pts = new THREE.Points(geo, mat);
  pts.frustumCulled = false;
  group.add(pts);
  scene.add(group);
  const bursts = Array.from({ length: NB }, () => { const b = newBurst(); b.age = R() * b.total; return b; });

  let W = 1, H = 1, dpr = 1;
  const resize = () => {
    const r = host.getBoundingClientRect();
    W = Math.max(1, r.width); H = Math.max(1, r.height);
    dpr = Math.min(window.devicePixelRatio || 1, P.maxPixelRatio);
    renderer.setPixelRatio(dpr);
    renderer.setSize(W, H, false);
    camera.aspect = W / H;
    camera.updateProjectionMatrix();
  };
  const ro = new ResizeObserver(resize);
  ro.observe(host);
  resize();

  let time = 0, yaw = 0, inS = 0, outS = 0, churn = 1, glow = 1, spin = 1, scl = .82, hot = 0, cool = 0, sway = 0, last = 0;

  return {
    /** Тема PULSE: на тёмной странице шар светлый, на светлой — тёмный */
    theme(dark) {
      const t = dark ? THEMES.dark : THEMES.light;
      [[U.uPalette, t.base], [U.uHotPalette, t.hot], [U.uCoolPalette, t.cool]].forEach(([u, list]) => {
        paletteData(list, u.value.image.data); u.value.needsUpdate = true;
      });
      U.uGreyColor.value = lin(t.grey); U.uHotColor.value = lin(t.core);
      glowK = t.glow;
    },
    /** Шар «проявляется» из меньшего размера при каждом открытии разговора */
    reset() { last = 0; scl = .82; inS = outS = hot = cool = sway = 0; spin = 1; },
    frame(now, lv) {
      const dt = last ? Math.min((now - last) / 1000, .05) : 1 / 60;
      last = now; time += dt;
      const vin = lv.input || 0, vout = lv.output || 0, th = lv.thinking || 0;
      // громкость скачет по слогам: сглаживаем так, чтобы шар дышал фразой, а не каждым слогом. Вращение и цвет —
      // ещё медленнее (около секунды): скорость облёта, которая меняется на каждом слоге, читается как рывки
      inS = follow(inS, vol(vin), dt, .12, .45);
      outS = follow(outS, vol(vout), dt, .1, .4);
      const tChurn = 1 + th * .55 + inS * .9 + outS * .3, tGlow = 1 + th * .2 + inS * 2 + outS * .5;
      const tSpin = 1 + inS * .6 + outS * .15 + th * 1.2;
      const tScale = 1 + inS * .12 - outS * .04 - th * .03 + Math.sin(time * 1.1) * .008;
      const ease = (tau) => 1 - Math.exp(-dt / tau);
      churn += (tChurn - churn) * ease(.3); glow += (tGlow - glow) * ease(.3); spin += (tSpin - spin) * ease(1.2);
      scl += (tScale - scl) * ease(.3);
      hot += (clamp01(inS * 1.8) - hot) * ease(.5);
      cool += (clamp01(outS * 2.2) * .9 - cool) * ease(.6);
      // голос ответа — плавное покачивание камеры (около 0,3 Гц), его сила тоже сглажена
      sway += (outS - sway) * ease(.8);

      for (let i = 0; i < NB; i++) {
        let b = bursts[i];
        b.age += dt;
        if (b.age >= b.total) b = bursts[i] = newBurst();
        const a = b.age;
        let sp = 1, ds = 0;
        if (a < b.spawnDur) sp = a / b.spawnDur;
        else if (a >= b.spawnDur + b.aliveDur) ds = (a - b.spawnDur - b.aliveDur) / b.dissDur;
        centers[i].copy(b.center); radii[i] = b.radius; spawns[i] = sp; disses[i] = clamp01(ds); seeds[i] = b.seed;
      }
      U.uTime.value = time;
      U.uColorPhase.value = time * P.colorCycleSpeed;
      U.uChurnAmp.value = P.churnAmplitude * churn;
      U.uGlow.value = P.glow * glow * glowK;
      U.uHotMix.value = hot; U.uCoolMix.value = cool;
      U.uFocalScale.value = H * dpr / (2 * tanH);
      group.scale.setScalar(P.sceneScale * scl);

      const aspect = W / Math.max(1, H), dist = Math.max(FIT / (P.fitMargin * tanH), FIT / (P.fitMargin * tanH * aspect));
      if (!reduced) yaw += dt * P.autoRotateSpeed * spin;
      const ang = yaw + (reduced ? 0 : sway * Math.sin(time * 1.9) * .12), flat = dist * Math.cos(tilt);
      camera.position.set(Math.cos(ang) * flat, dist * Math.sin(tilt), Math.sin(ang) * flat);
      camera.lookAt(0, 0, 0);
      renderer.render(scene, camera);
    },
    destroy() {
      ro.disconnect();
      geo.dispose(); mat.dispose();
      [U.uPalette, U.uHotPalette, U.uCoolPalette, U.uSprite].forEach((u) => u.value.dispose());
      renderer.dispose();
      canvas.remove();
    },
  };
}
