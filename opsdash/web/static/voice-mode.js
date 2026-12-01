// Голосовой режим «Спросить» (templates/_voice_overlay.html, opsdash/tts.py): разговор вслух, как в ChatGPT.
// Слушаем микрофон и режем речь по паузе → фраза уходит в Whisper на этом компьютере (/api/ask/voice) → вопрос
// с пометкой «голосом» уходит в тот же «Спросить» (/api/ask/voice/turn) → ответ Claude читаем по ходу
// (/api/ask/<чат>/live) и озвучиваем по готовым предложениям (/api/ask/speak, Silero) → снова слушаем.
// Звук играем через Web Audio, а не <audio>: политика безопасности страницы не пускает blob: в media-src.
(function () {
  "use strict";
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

  var setState = function (s, step) {
    vm.state = s;
    box.dataset.state = s;
    stateEl.textContent = LABELS[s];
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

  // ---------- круг: громкость → размер, сглаженно (без рывков, но без запаздывания) ----------
  var tick = function () {
    if (!vm) return;
    var target = 0;
    if (vm.state === "listen" || vm.state === "hear") target = Math.min(1, vm.micLevel * 9);
    else if (vm.state === "speak" && vm.analyser) {
      vm.analyser.getFloatTimeDomainData(vm.abuf);
      var sum = 0;
      for (var i = 0; i < vm.abuf.length; i++) sum += vm.abuf[i] * vm.abuf[i];
      target = Math.min(1, Math.sqrt(sum / vm.abuf.length) * 5);
    }
    vm.lvl += (target - vm.lvl) * (target > vm.lvl ? 0.35 : 0.12);  // быстро вверх, мягко вниз
    if (!reduced) core.style.setProperty("--lvl", vm.lvl.toFixed(3));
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
    qEl.textContent = text;
    aEl.textContent = "";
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
      if (text.trim()) aEl.textContent = text;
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
    qEl.textContent = ""; aEl.textContent = "";
    setState("listen");
    stateEl.textContent = "Включаю микрофон";
    requestAnimationFrame(function () { box.classList.add("in"); });
    vm.frame = requestAnimationFrame(tick);
    var d = vm;
    navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } }).then(function (stream) {
      if (vm !== d || d.closing) { stream.getTracks().forEach(function (t) { t.stop(); }); return; }
      var ctx, source;
      try { ctx = new AudioContext({ sampleRate: 16000 }); source = ctx.createMediaStreamSource(stream); }
      catch (e) { if (ctx) ctx.close(); ctx = new AudioContext(); source = ctx.createMediaStreamSource(stream); }
      if (ctx.state === "suspended") ctx.resume();
      d.stream = stream; d.ctx = ctx; d.rate = ctx.sampleRate;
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
    }).catch(function () { fail("Нет доступа к микрофону: разрешите его в браузере"); stateEl.textContent = "Микрофон выключен"; });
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
