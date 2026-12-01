// Голосовой режим «Спросить» (templates/_voice_overlay.html, opsdash/tts.py): разговор вслух, как в ChatGPT.
// Слушаем микрофон и режем речь по паузе → фраза уходит в Whisper на этом компьютере (/api/ask/voice) → вопрос
// с пометкой «голосом» уходит в тот же «Спросить» (/api/ask/voice/turn) → ответ Claude читаем по ходу
// (/api/ask/<чат>/live) и озвучиваем по готовым предложениям (/api/ask/speak, Silero) → снова слушаем.
// Звук играем через Web Audio, а не <audio>: политика безопасности страницы не пускает blob: в media-src.
// Шар из частиц (voice-orb.js, WebGL) грузится при первом открытии; нет WebGL или он потерян — остаётся простой круг.
// Реплики появляются перебором символов «01·-_/», как в голосовом интервьюере codos.
(function () {
  "use strict";
  var VER = ((document.currentScript && document.currentScript.src) || "").split("?v=")[1] || "";
  var openBtn = document.querySelector("[data-voice-open]");
  var box = document.querySelector("[data-voice-mode]");
  if (!openBtn || !box) return;

  var $ = function (sel) { return box.querySelector(sel); };
  var orb = $("[data-voice-orb]"), core = $("[data-voice-core]"), stateEl = $("[data-voice-state]"),
      stepEl = $("[data-voice-step]"), qEl = $("[data-voice-q]"), aEl = $("[data-voice-a]"), hint = $("[data-voice-hint]");
  var PRE_ROLL = 0.3, PAUSE = 0.9, MAX_PHRASE = 30, MIN_SPEECH = 0.3, POLL = 350;  // секунды и миллисекунды
  var LABELS = { listen: "Слушаю", hear: "Распознаю", think: "Думаю", speak: "Говорю" };
  var reduced = window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;
  var vm = null;  // текущий разговор

  // ---------- текст перебором символов ----------
  // Открытые буквы стоят на месте, следующие за ними (не больше AHEAD) мигают символами GLYPHS. Новый текст
  // раскрывается за DUR мс; ответ приходит кусками — каждый кусок дописывается за те же DUR мс, не ломая уже открытое
  var GLYPHS = "01·-_/", AHEAD = 16, DUR = 900;
  var Scramble = function (el) {
    this.el = el; this.text = ""; this.shown = 0; this.rate = 0; this.raf = 0;
    this.done = document.createTextNode(""); this.noise = document.createElement("span");
    this.noise.className = "vm-noise";
    this.noise.setAttribute("aria-hidden", "true");
  };
  Scramble.prototype.set = function (text, dur) {
    text = text || "";
    if (text === this.text) return;
    var keep = this.text && text.indexOf(this.text.slice(0, Math.floor(this.shown))) === 0;
    if (!keep) this.shown = 0;
    this.text = text;
    if (reduced || !text) { this.shown = text.length; this.paint(0); return; }
    this.rate = Math.max(0.03, (text.length - this.shown) / (dur || DUR));  // букв в мс, не медленнее 30 в секунду
    if (this.el.firstChild !== this.done) { this.el.textContent = ""; this.el.appendChild(this.done); this.el.appendChild(this.noise); }
    if (!this.raf) { var self = this; this.last = performance.now(); this.raf = requestAnimationFrame(function (t) { self.step(t); }); }
  };
  Scramble.prototype.step = function (now) {
    var self = this;
    this.shown = Math.min(this.text.length, this.shown + (now - this.last) * this.rate);
    this.last = now;
    this.paint(now);
    this.raf = this.shown < this.text.length ? requestAnimationFrame(function (t) { self.step(t); }) : 0;
  };
  Scramble.prototype.paint = function (now) {
    var n = Math.floor(this.shown), t = this.text;
    if (n >= t.length) { cancelAnimationFrame(this.raf); this.raf = 0; this.el.textContent = t; return; }
    var tail = "", end = Math.min(t.length, n + AHEAD);
    for (var i = n; i < end; i++) {
      var c = t[i];
      tail += /\s/.test(c) ? c : GLYPHS[Math.floor(now / 40 * (i + 1)) % GLYPHS.length];
    }
    this.done.data = t.slice(0, n);
    this.noise.textContent = tail;
    this.el.setAttribute("aria-label", t);
  };
  Scramble.prototype.clear = function () {
    cancelAnimationFrame(this.raf); this.raf = 0; this.text = ""; this.shown = 0; this.el.textContent = "";
    this.el.removeAttribute("aria-label");
  };
  var stateTx = new Scramble(stateEl), qTx = new Scramble(qEl), aTx = new Scramble(aEl);

  // ---------- шар из частиц ----------
  // два вида на выбор (переключатель в углу окна, выбор помнит браузер): «Шар» — частицы на WebGL (voice-orb.js),
  // «Сеть» — узлы и импульсы, как память PULSE (voice-net.js, canvas 2D). Интерфейс у обоих один: theme, reset, frame, destroy
  var VIEWS = { orb: "/static/voice-orb.js", net: "/static/voice-net.js" };
  var viewBtns = box.querySelectorAll("[data-voice-view]");
  var view = "orb";
  try { if (VIEWS[localStorage.getItem("pulse-voice-view")]) view = localStorage.getItem("pulse-voice-view"); } catch (e) { /* без хранилища */ }
  var orbJob = null, orbObj = null, glDead = false;
  var orbDark = function () {  // тёмная ли страница — по яркости фона: на тёмной шар светлый, на светлой тёмный
    var m = (getComputedStyle(document.body).backgroundColor || "").match(/\d+(\.\d+)?/g) || [255, 255, 255];
    return (0.299 * m[0] + 0.587 * m[1] + 0.114 * m[2]) < 128;
  };
  var orbDrop = function () {
    box.classList.remove("gl");
    if (orbObj) { try { orbObj.destroy(); } catch (e) { /* уже */ } }
    orbObj = null;
    orbJob = null;
  };
  var orbFallback = function () {  // WebGL потерян: до перезагрузки страницы шар не рисуем — простой круг
    glDead = true;
    orbDrop();
  };
  var orbLoad = function () {
    if (orbJob) return orbJob;
    if (view === "orb" && glDead) return Promise.resolve(null);
    var want = view;
    orbJob = import(VIEWS[want] + "?v=" + VER).then(function (mod) {
      if (want !== view) return null;
      orbObj = mod.createOrb(orb, { reduced: reduced, onLost: orbFallback });
      return orbObj;
    }).catch(function () { orbObj = null; return null; });
    return orbJob;
  };
  var orbShow = function (d) {  // загрузить вид и показать, если разговор ещё открыт
    orbLoad().then(function (o) {
      if (!o || vm !== d || orbObj !== o) return;
      o.theme(orbDark());
      o.reset();
      box.classList.add("gl");
    });
  };
  var markView = function () {
    for (var i = 0; i < viewBtns.length; i++) viewBtns[i].setAttribute("aria-pressed", viewBtns[i].dataset.voiceView === view ? "true" : "false");
  };
  markView();
  for (var vi = 0; vi < viewBtns.length; vi++) viewBtns[vi].addEventListener("click", function (e) {
    var next = e.currentTarget.dataset.voiceView;
    if (next === view || !VIEWS[next]) return;
    view = next;
    try { localStorage.setItem("pulse-voice-view", view); } catch (err) { /* без хранилища */ }
    markView();
    orbDrop();
    if (vm) orbShow(vm);
  });

  var rms = function (an, buf) {
    an.getFloatTimeDomainData(buf);
    var sum = 0;
    for (var i = 0; i < buf.length; i++) sum += buf[i] * buf[i];
    return Math.sqrt(sum / buf.length);
  };

  var setState = function (s, step) {
    vm.state = s;
    box.dataset.state = s;
    stateTx.set(LABELS[s], 420);
    stepEl.textContent = step || "";
    if (s === "listen") hint.textContent = "Говорите. Нажмите на круг, чтобы перебить ответ";
    hint.classList.remove("bad");
  };
  var fail = function (text) { hint.textContent = text; hint.classList.add("bad"); };

  var post = function (url, data, binary) {
    var fd = new FormData();
    Object.keys(data || {}).forEach(function (k) { fd.append(k, data[k]); });
    return fetch(url, { method: "POST", body: fd }).then(function (r) {
      if (!r.ok) return r.json().catch(function () { return {}; }).then(function (j) { throw new Error(j.error || ("Ошибка " + r.status)); });
      return binary ? r.arrayBuffer() : r.json();
    });
  };

  var wavBlob = function (chunks, rate) {
    var n = chunks.reduce(function (s, c) { return s + c.length; }, 0);
    var view = new DataView(new ArrayBuffer(44 + n * 2)), off = 44;
    var str = function (o, s) { for (var i = 0; i < s.length; i++) view.setUint8(o + i, s.charCodeAt(i)); };
    str(0, "RIFF"); view.setUint32(4, 36 + n * 2, true); str(8, "WAVEfmt "); view.setUint32(16, 16, true);
    view.setUint16(20, 1, true); view.setUint16(22, 1, true); view.setUint32(24, rate, true);
    view.setUint32(28, rate * 2, true); view.setUint16(32, 2, true); view.setUint16(34, 16, true);
    str(36, "data"); view.setUint32(40, n * 2, true);
    chunks.forEach(function (c) {
      for (var i = 0; i < c.length; i++, off += 2) view.setInt16(off, Math.max(-1, Math.min(1, c[i])) * 0x7fff, true);
    });
    return new Blob([view], { type: "audio/wav" });
  };

  // ---------- шар и круг: громкость каждый кадр ----------
  // input — голос директора (AnalyserNode на микрофоне, за вычетом шума комнаты), output — голос ответа
  // (AnalyserNode на озвучке), thinking — ждём распознавание или ответ Claude
  var tick = function (now) {
    if (!vm) return;
    var input = 0, output = 0;
    if (vm.state === "listen" && vm.micAn) input = Math.min(1, Math.max(0, rms(vm.micAn, vm.mbuf) - vm.floor * 2) * 6);
    if (vm.state === "speak") output = Math.min(1, rms(vm.analyser, vm.abuf) * 4);
    var target = Math.max(Math.min(1, input * 1.5), output);
    vm.lvl += (target - vm.lvl) * (target > vm.lvl ? 0.35 : 0.12);  // быстро вверх, мягко вниз
    if (orbObj) {
      try { orbObj.frame(now, { input: input, output: output, thinking: vm.state === "think" ? 1 : vm.state === "hear" ? 0.6 : 0 }); }
      catch (e) { orbFallback(); }
    } else if (!reduced) core.style.setProperty("--lvl", vm.lvl.toFixed(3));
    vm.frame = requestAnimationFrame(tick);
  };

  // ---------- слушаем: фраза до паузы ----------
  var onFrame = function (frame) {
    var d = vm;
    if (!d || d.closing) return;
    var sec = frame.length / d.rate, sum = 0;
    for (var i = 0; i < frame.length; i++) sum += frame[i] * frame[i];
    var level = Math.sqrt(sum / frame.length);
    d.micLevel = d.state === "listen" ? level : 0;
    if (d.state !== "listen") { d.phrase = null; return; }  // пока думает и говорит — себя не слушаем
    var loud = level > Math.max(0.012, d.floor * 3);
    if (!loud) d.floor = d.floor * 0.995 + level * 0.005;
    d.preroll.push(frame);
    d.prerollSec += sec;
    while (d.prerollSec - d.preroll[0].length / d.rate > PRE_ROLL) d.prerollSec -= d.preroll.shift().length / d.rate;
    if (loud) {
      if (!d.phrase) d.phrase = { chunks: d.preroll.slice(0, -1), len: d.prerollSec - sec, speech: 0, quiet: 0 };
      d.phrase.speech += sec;
      d.phrase.quiet = 0;
    } else if (d.phrase) {
      d.phrase.quiet += sec;
    }
    if (d.phrase) {
      d.phrase.chunks.push(frame);
      d.phrase.len += sec;
      if (d.phrase.quiet >= PAUSE || d.phrase.len >= MAX_PHRASE) {
        var p = d.phrase;
        d.phrase = null;
        if (p.speech >= MIN_SPEECH) recognize(p.chunks);
      }
    }
  };

  var recognize = function (chunks) {
    var d = vm;
    setState("hear");
    var fd = new FormData();
    fd.append("audio", wavBlob(chunks, d.rate), "phrase.wav");
    fd.append("prompt", "Вопрос:");
    fetch("/api/ask/voice", { method: "POST", body: fd }).then(function (r) { return r.json(); }).then(function (res) {
      if (vm !== d || d.closing) return;
      var text = (res.text || "").trim();
      if (res.error) { setState("listen"); fail(res.error); return; }
      if (!text) { setState("listen"); return; }
      ask(text);
    }).catch(function () { if (vm === d) { setState("listen"); fail("Не получилось распознать фразу"); } });
  };

  // ---------- спрашиваем и читаем ответ по ходу ----------
  var ask = function (text) {
    var d = vm, turn = { id: ++d.turns, said: 0, prefix: "", done: false, spoke: false, filler: false };
    d.turn = turn;
    qTx.set(text);
    aTx.clear();
    setState("think");
    post("/api/ask/voice/turn", { text: text, chat_id: d.chat || "" }).then(function (res) {
      if (vm !== d || d.turn !== turn) return;
      d.chat = res.chat_id;
      turn.message = res.message_id;
      poll(turn);
    }).catch(function (e) { if (vm === d) { setState("listen"); fail(e.message); } });
  };

  var SENT = /[^.!?…]*[.!?…]+["»)]*(\s+|$)/g;
  var poll = function (turn) {
    var d = vm;
    if (!d || d.turn !== turn || d.closing) return;
    fetch("/api/ask/" + d.chat + "/live", { cache: "no-store" }).then(function (r) { return r.json(); }).then(function (res) {
      if (vm !== d || d.turn !== turn) return;
      if (res.id && turn.message && res.id !== turn.message) { turn.timer = setTimeout(function () { poll(turn); }, POLL); return; }
      var text = res.text || "", steps = res.steps || [];
      if (res.running && steps.length && d.state === "think") stepEl.textContent = steps[steps.length - 1];
      // новый абзац ответа (после поиска Claude пишет заново) — читаем его с начала
      if (turn.prefix && text.indexOf(turn.prefix) !== 0) { turn.said = 0; }
      // Claude ушёл искать, ничего не сказав, — скажем сами, чтобы не было тишины
      if (res.running && steps.length && !text.trim() && !turn.spoke && !turn.filler) { turn.filler = true; say("Секунду, смотрю."); }
      var rest = text.slice(turn.said), m, last = 0;
      SENT.lastIndex = 0;
      while ((m = SENT.exec(rest)) && m[0]) {
        if (!res.running || /\s$/.test(m[0])) { say(m[0]); last = SENT.lastIndex; } else break;
      }
      if (!res.running && rest.slice(last).trim()) { say(rest.slice(last)); last = rest.length; }
      turn.said += last;
      turn.prefix = text.slice(0, turn.said);
      if (text.trim()) {
        var pinned = aEl.scrollHeight - aEl.scrollTop - aEl.clientHeight < 24;  // читатель не листал вверх — держим низ
        aTx.set(text);
        if (pinned) aEl.scrollTop = aEl.scrollHeight;
      }
      if (res.running) { turn.timer = setTimeout(function () { poll(turn); }, POLL); return; }
      turn.done = true;
      if (res.status === "failed") { say("Не получилось ответить."); fail("Ответ не получился. Подробности в чате"); }
      if (!d.queue.length && !d.playing) afterTurn();
    }).catch(function () { if (vm === d && d.turn === turn) turn.timer = setTimeout(function () { poll(turn); }, POLL * 3); });
  };

  // очередь фраз: звук для следующей готовится, пока звучит текущая
  var say = function (text) {
    var d = vm;
    text = text.trim();
    if (!text || !d) return;
    d.turn.spoke = true;
    var item = { audio: post("/api/ask/speak", { text: text }, true).then(function (buf) {
      return buf.byteLength > 44 ? d.out.decodeAudioData(buf) : null;
    }) };
    item.audio.catch(function () {});
    d.queue.push(item);
    if (!d.playing) playNext();
  };

  var playNext = function () {
    var d = vm;
    if (!d || d.closing) return;
    var item = d.queue.shift();
    if (!item) { d.playing = false; if (d.turn && d.turn.done) afterTurn(); return; }
    d.playing = true;
    item.audio.then(function (buffer) {
      if (vm !== d || d.closing || !d.playing) return;
      if (!buffer) { playNext(); return; }
      setState("speak");
      var src = d.out.createBufferSource();
      src.buffer = buffer;
      src.connect(d.analyser);
      src.onended = function () { if (d.source === src) { d.source = null; playNext(); } };
      d.source = src;
      src.start();
    }).catch(function (e) { if (vm === d) { fail(e.message || "Не получилось озвучить"); playNext(); } });
  };

  var afterTurn = function () {
    if (!vm || vm.closing) return;
    vm.turn = null;
    setState("listen");
  };

  // перебить: замолчать, остановить Claude, если он ещё пишет, и снова слушать
  var interrupt = function () {
    var d = vm;
    if (!d || d.state === "listen") return;
    var turn = d.turn;
    if (turn) { clearTimeout(turn.timer); if (!turn.done && d.chat) fetch("/ask/" + d.chat + "/stop", { method: "POST", body: new FormData() }); }
    d.turn = null;
    d.queue = [];
    d.playing = false;
    if (d.source) { var s = d.source; d.source = null; try { s.stop(); } catch (e) { /* уже закончился */ } }
    setState("listen");
  };

  // ---------- открыть и закрыть ----------
  var open = function () {
    if (vm) return;
    if (!navigator.mediaDevices || !window.AudioContext || !window.AudioWorkletNode && !AudioContext.prototype.createScriptProcessor) {
      alert("Этот браузер не умеет записывать звук");
      return;
    }
    fetch("/api/ask/speak/warm", { method: "POST" });  // Whisper и голос загрузятся, пока звучит первая фраза
    var out = new AudioContext();  // создаём по нажатию: иначе браузер не даст играть звук
    var analyser = out.createAnalyser();
    analyser.fftSize = 1024;
    analyser.connect(out.destination);
    vm = { chat: box.dataset.chat || "", out: out, analyser: analyser, abuf: new Float32Array(analyser.fftSize), queue: [],
           playing: false, source: null, lvl: 0, micLevel: 0, turns: 0, turn: null, closing: false,
           floor: 0.005, preroll: [], prerollSec: 0, phrase: null };
    if (box.showModal) box.showModal(); else box.setAttribute("open", "");
    qTx.clear(); aTx.clear();
    setState("listen");
    stateTx.set("Включаю микрофон", 420);
    requestAnimationFrame(function () { box.classList.add("in"); });
    vm.frame = requestAnimationFrame(tick);
    var d = vm;
    orbShow(d);
    navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } }).then(function (stream) {
      if (vm !== d || d.closing) { stream.getTracks().forEach(function (t) { t.stop(); }); return; }
      var ctx, source;
      try { ctx = new AudioContext({ sampleRate: 16000 }); source = ctx.createMediaStreamSource(stream); }
      catch (e) { if (ctx) ctx.close(); ctx = new AudioContext(); source = ctx.createMediaStreamSource(stream); }
      if (ctx.state === "suspended") ctx.resume();
      d.stream = stream; d.ctx = ctx; d.rate = ctx.sampleRate;
      d.micAn = ctx.createAnalyser();
      d.micAn.fftSize = 1024;
      d.mbuf = new Float32Array(d.micAn.fftSize);
      source.connect(d.micAn);
      setState("listen");
      var connect = function (node) { source.connect(node); node.connect(ctx.destination); };
      var legacy = function () {
        var proc = ctx.createScriptProcessor(4096, 1, 1);
        proc.onaudioprocess = function (e) { onFrame(e.inputBuffer.getChannelData(0).slice(0)); };
        connect(proc);
      };
      if (!ctx.audioWorklet) { legacy(); return; }
      ctx.audioWorklet.addModule("/static/mic-worklet.js").then(function () {
        var node = new AudioWorkletNode(ctx, "pulse-mic");
        node.port.onmessage = function (e) { onFrame(e.data); };
        connect(node);
      }).catch(legacy);
    }).catch(function () { fail("Нет доступа к микрофону: разрешите его в браузере"); stateTx.set("Микрофон выключен", 420); });
  };

  var close = function (leaving) {
    var d = vm;
    if (!d || d.closing) return;
    d.closing = true;
    if (d.turn) clearTimeout(d.turn.timer);
    if (d.source) { try { d.source.stop(); } catch (e) { /* уже */ } }
    if (d.stream) d.stream.getTracks().forEach(function (t) { t.stop(); });
    if (d.ctx) d.ctx.close();
    d.out.close();
    cancelAnimationFrame(d.frame);
    box.classList.remove("in");
    box.classList.add("out");
    setTimeout(function () {
      if (box.close) box.close(); else box.removeAttribute("open");
      box.classList.remove("out");
      vm = null;
      // разговор записан в чат текстом: открываем его (или обновляем, если он уже открыт)
      if (d.turns && d.chat && leaving !== true) {
        var url = "/ask/" + d.chat + "#end";
        if (location.pathname === "/ask/" + d.chat) window.pulseReload(); else window.pulseGo(url);
      }
    }, 200);
  };

  // ---------- голос ещё не установлен: окно с установкой прямо здесь ----------
  var setup = document.querySelector("[data-voice-setup]");
  var ready = openBtn.dataset.voiceReady === "1";
  var S = setup && {
    title: setup.querySelector("[data-vms-title]"), text: setup.querySelector("[data-vms-text]"),
    prog: setup.querySelector("[data-vms-prog]"), fill: setup.querySelector("[data-vms-fill]"), st: setup.querySelector("[data-vms-st]"),
    note: setup.querySelector("[data-vms-note]"), later: setup.querySelector("[data-vms-later]"), go: setup.querySelector("[data-vms-go]"),
    intro: setup.querySelector("[data-vms-text]").textContent, ai: setup.dataset.ai || "Claude", timer: null
  };
  var render = function (st) {
    var state = st.state || "absent";
    setup.dataset.state = state;
    S.note.classList.remove("bad");
    S.prog.hidden = state !== "installing";
    S.go.disabled = state === "installing";
    S.later.textContent = state === "installing" ? "Свернуть" : state === "ready" ? "Закрыть" : "Не сейчас";
    S.title.textContent = state === "ready" ? "Голосовой режим готов" : "Разговор голосом";
    S.text.textContent = state === "ready"
      ? "Нажмите «Начать разговор» и задайте вопрос вслух: " + S.ai + " ответит голосом. Нажатие на круг перебивает ответ."
      : S.intro;
    if (state === "ready") { S.note.textContent = ""; S.go.textContent = "Начать разговор"; return; }
    if (state === "installing") {
      var p = st.progress || {};
      S.fill.parentNode.classList.toggle("busy", p.percent == null);
      S.fill.style.width = p.percent == null ? "" : p.percent + "%";
      S.st.textContent = p.label || "Устанавливаю";
      S.note.textContent = "Окно можно закрыть: установка продолжится, а PULSE работает как обычно.";
      S.go.textContent = "Устанавливаю…";
      return;
    }
    if (state === "failed") {
      S.note.textContent = "Не установилось: " + (st.why || "неизвестная ошибка") + ".";
      S.note.classList.add("bad");
      S.go.textContent = "Попробовать снова";
    } else if (state === "outdated") {
      S.note.textContent = "Голос устарел после обновления PULSE. Поставьте его заново: скачается около " + st.size + ".";
      S.go.textContent = "Обновить";
    } else {
      S.note.textContent = "Нужно один раз скачать голос, около " + st.size + ". Перезапускать PULSE не нужно, установка займёт пару минут.";
      S.go.textContent = "Установить";
    }
  };
  var watch = function () {
    clearTimeout(S.timer);
    if (!setup.open) return;
    fetch("/api/ask/voice/status", { cache: "no-store" }).then(function (r) { return r.json(); }).then(function (st) {
      if (st.state === "ready") { ready = true; openBtn.dataset.voiceReady = "1"; }
      render(st);
      if (st.state === "installing") S.timer = setTimeout(watch, 700);
    }).catch(function () { S.timer = setTimeout(watch, 2000); });
  };
  if (setup) {
    S.later.addEventListener("click", function () { setup.close(); });
    setup.addEventListener("close", function () { clearTimeout(S.timer); });
    S.go.addEventListener("click", function () {
      if (setup.dataset.state === "ready") { setup.close(); open(); return; }
      S.go.disabled = true;
      fetch("/api/ask/voice/install", { method: "POST", body: new FormData() }).then(function (r) { return r.json(); })
        .then(function (st) { render(st); watch(); })
        .catch(function () { S.go.disabled = false; S.note.textContent = "Не получилось начать установку. Попробуйте ещё раз."; S.note.classList.add("bad"); });
    });
  }

  openBtn.addEventListener("click", function () {
    if (ready || !setup) { open(); return; }
    setup.dataset.state = "";
    setup.showModal();
    watch();
  });
  $("[data-voice-close]").addEventListener("click", function () { close(); });
  orb.addEventListener("click", interrupt);
  box.addEventListener("cancel", function (e) { e.preventDefault(); close(); });  // Esc у диалога
  document.addEventListener("keydown", function (e) {
    if (!vm) return;
    if (e.key === "Escape") { e.preventDefault(); close(); }
    else if (e.key === " " && e.target === document.body) { e.preventDefault(); interrupt(); }
  });
  window.addEventListener("pagehide", function () { close(true); });
})();

// «Послушать» в настройках голосового режима: фраза выбранным голосом, темпом и высотой — ещё до «Сохранить»
(function () {
  "use strict";
  var btn = document.querySelector("[data-tts-try]");
  if (!btn || !window.AudioContext) return;
  var form = btn.closest("form"), status = form.querySelector("[data-tts-try-status]"), playing = null;
  btn.addEventListener("click", function () {
    var ctx = new AudioContext();  // по нажатию: иначе браузер не даст играть звук
    if (playing) { try { playing.stop(); } catch (e) { /* уже */ } }
    var fd = new FormData();
    fd.append("text", btn.dataset.text);
    ["voice", "rate", "pitch"].forEach(function (k) { fd.append(k, form.elements[k].value); });
    status.textContent = "Озвучиваю…";
    btn.disabled = true;
    fetch("/api/ask/speak", { method: "POST", body: fd }).then(function (r) {
      if (!r.ok) return r.json().then(function (j) { throw new Error(j.error || "Ошибка " + r.status); });
      return r.arrayBuffer();
    }).then(function (buf) { return ctx.decodeAudioData(buf); }).then(function (audio) {
      var src = ctx.createBufferSource();
      src.buffer = audio;
      src.connect(ctx.destination);
      src.onended = function () { ctx.close(); if (playing === src) playing = null; };
      playing = src;
      src.start();
      status.textContent = "";
    }).catch(function (e) { status.textContent = e.message || "Не получилось озвучить"; ctx.close(); })
      .then(function () { btn.disabled = false; });
  });
})();
