/* «Люди → Структура» (templates/v3/_org.html, v3-org.css, opsdash.org).
   Свернуть команду; «Принять» и «Отклонить» связь Claude по одной и все разом; перенос плитки мышью или пальцем
   (Pointer Events, без отдельного режима): на плитку — новый руководитель, в «Ещё не в структуре» — без
   руководителя, в «Вне структуры» — внешний человек; кнопка у плитки — список с поиском (static/people.js).
   После изменения страница перезагружается на том же месте прокрутки и предлагает «Отменить». */
(function () {
  "use strict";
  var wrap = document.querySelector("[data-org]");
  if (!wrap) return;
  var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var SPOT = "org_scroll";

  function store(fn) { try { return fn(); } catch (e) { return null; } }

  // прокрутка переживает перезагрузку после изменения
  var saved = store(function () { return JSON.parse(sessionStorage.getItem(SPOT) || "null"); });
  var sc0 = wrap.querySelector("[data-org-scroll]");
  if (saved) {
    store(function () { sessionStorage.removeItem(SPOT); });
    window.scrollTo(0, saved.y || 0);
  }
  if (saved && saved.x && sc0) {
    sc0.scrollLeft = saved.x;
  } else if (sc0 && sc0.scrollWidth > sc0.clientWidth) {
    // широкое дерево — верхняя плитка посередине экрана
    var top = sc0.querySelector(".oc-root > .oc-n > .oc-t");
    if (top) {
      var tr = top.getBoundingClientRect(), sr = sc0.getBoundingClientRect();
      sc0.scrollLeft = tr.left - sr.left + tr.width / 2 - sc0.clientWidth / 2;
    }
  }

  function reload(msg, err) {
    var sc = wrap.querySelector("[data-org-scroll]");
    store(function () { sessionStorage.setItem(SPOT, JSON.stringify({ y: window.scrollY, x: sc ? sc.scrollLeft : 0 })); });
    var q = "?view=org" + (msg ? "&msg=" + encodeURIComponent(msg) : "") + (err ? "&err=" + encodeURIComponent(err) : "");
    window.location.href = "/people" + q;
  }

  function post(url, data) {
    var body = new URLSearchParams();
    Object.keys(data).forEach(function (k) { body.append(k, data[k]); });
    return fetch(url, { method: "POST", body: body, headers: { Accept: "application/json" }, credentials: "same-origin" })
      .then(function (r) { return r.json(); });
  }

  // ---------- свернуть команду ----------
  var FOLD = "org_folded";
  var folded = store(function () { return JSON.parse(localStorage.getItem(FOLD) || "[]"); }) || [];
  folded.forEach(function (id) {
    var li = wrap.querySelector('.oc-n[data-node="' + id + '"]');
    if (li) setFold(li, true);
  });
  function setFold(li, on) {
    li.classList.toggle("folded", on);
    var b = li.querySelector(":scope > .oc-t [data-fold]");
    if (b) {
      b.setAttribute("aria-expanded", on ? "false" : "true");
      b.title = on ? "Развернуть команду" : "Свернуть команду";
    }
  }
  function saveFolds() {
    folded = Array.prototype.map.call(wrap.querySelectorAll(".oc-n.folded"), function (li) { return li.dataset.node; });
    store(function () { localStorage.setItem(FOLD, JSON.stringify(folded)); });
    syncAll();
  }
  wrap.addEventListener("click", function (e) {
    var b = e.target.closest("[data-fold]");
    if (!b) return;
    e.preventDefault();
    var li = b.closest(".oc-n");
    setFold(li, !li.classList.contains("folded"));
    saveFolds();
  });

  // «Свернуть всё»: на схеме остаются первое лицо и его прямые подчинённые (СЕО и СЕО-1), их команды свёрнуты
  var allBtn = document.querySelector("[data-org-fold-all]");
  function second() {  // СЕО-1, у кого есть своя команда
    return Array.prototype.filter.call(wrap.querySelectorAll(".oc-root > .oc-n > .oc-k > .oc-n"),
                                       function (li) { return li.querySelector(":scope > .oc-k"); });
  }
  function collapsed() {
    var top = second();
    return top.length > 0 && top.every(function (li) { return li.classList.contains("folded"); }) &&
      !wrap.querySelector(".oc-root > .oc-n.folded");
  }
  function syncAll() {
    if (!allBtn) return;
    if (!second().length) { allBtn.hidden = true; return; }
    var on = collapsed();
    allBtn.setAttribute("aria-pressed", on ? "true" : "false");
    allBtn.querySelector("span").textContent = on ? "Развернуть всё" : "Свернуть всё";
    allBtn.title = on ? "Показать всю структуру" : "Оставить на схеме только первое лицо и его прямых подчинённых, команды ниже свернуть";
  }
  function centerTop() {
    var sc = wrap.querySelector("[data-org-scroll]");
    var t = sc && sc.querySelector(".oc-root > .oc-n > .oc-t");
    if (!t) return;
    var tr = t.getBoundingClientRect(), sr = sc.getBoundingClientRect();
    sc.scrollLeft += tr.left - sr.left + tr.width / 2 - sc.clientWidth / 2;
  }
  if (allBtn) allBtn.addEventListener("click", function () {
    var fold = !collapsed();
    Array.prototype.forEach.call(wrap.querySelectorAll(".oc-n.folded"), function (li) { setFold(li, false); });
    if (fold) second().forEach(function (li) { setFold(li, true); });
    saveFolds();
    centerTop();
  });
  syncAll();

  // ---------- предложения Claude ----------
  var banner = wrap.querySelector("[data-org-banner]");

  function settle(tile) {
    // принятая связь: пунктир становится линией, плитка — обычной. Перемещённым плиткам нужна перезагрузка
    var li = tile.closest(".oc-n");
    var moved = !tile.classList.contains("sug");
    tile.classList.remove("sug", "oc-ask");
    var q = tile.querySelector(".oc-q");
    if (q) {
      // видно, что нажатие сработало: вместо причины — «Принято», через секунду полоса уходит
      q.classList.add("done");
      q.innerHTML = '<p class="oc-qt">Принято</p>';
      setTimeout(function () { q.remove(); }, reduce ? 600 : 1200);
    }
    if (li) {
      li.classList.remove("sug");
      li.classList.add("settle");
    }
    return moved;
  }

  function count() {
    var left = wrap.querySelectorAll(".oc-q:not(.done)").length;
    if (!banner) return;
    if (!left) { banner.remove(); banner = null; return; }
    var b = banner.querySelector("b");
    var n10 = left % 10, n100 = left % 100;
    var word = n10 === 1 && n100 !== 11 ? "связь" : (n10 >= 2 && n10 <= 4 && (n100 < 12 || n100 > 14) ? "связи" : "связей");
    if (b) b.textContent = "Claude предлагает " + left + " " + word;
  }

  // ✓ и ✕ — формы (без скрипта они уходят обычной отправкой); здесь — без перезагрузки страницы
  wrap.addEventListener("submit", function (e) {
    var form = e.target;
    var yes = form.matches("[data-org-accept]") ? form : null;
    var no = form.matches("[data-org-reject]") ? form : null;
    if (!yes && !no) return;
    e.preventDefault();
    var pid = form.getAttribute(yes ? "data-org-accept" : "data-org-reject");
    var tile = form.closest(".oc-t");
    var btn = form.querySelector("button");
    if (btn) btn.disabled = true;
    post(yes ? "/people/org/accept" : "/people/org/reject", { pid: pid }).then(function (res) {
      if (no) return reload();
      if (!res.ok) return reload("", (res.failed[0] || {}).error || "Не получилось");
      if (settle(tile) || !tile.closest(".oc-n")) return setTimeout(reload, reduce ? 0 : 350);
      count();
    }).catch(function () { reload("", "PULSE не ответил — попробуйте ещё раз"); });
  });

  var all = wrap.querySelector("[data-org-accept-all]");
  if (all) all.addEventListener("click", function () {
    all.disabled = true;
    post("/people/org/accept", { all: 1 }).then(function (res) {
      // по дереву сверху вниз, с небольшой задержкой: связи «проявляются» от верха к исполнителям
      var tiles = Array.prototype.slice.call(wrap.querySelectorAll(".oc-t.sug, .oc-t.oc-ask"));
      var needReload = !res.ok || tiles.some(function (t) { return !t.classList.contains("sug") || !t.closest(".oc-n"); });
      tiles.forEach(function (t, i) { setTimeout(function () { settle(t); }, reduce ? 0 : i * 45); });
      var wait = reduce ? 0 : tiles.length * 45 + 600;
      setTimeout(function () {
        if (needReload) return reload(res.ok ? "Связи приняты" : "", res.ok ? "" : "Часть связей не принялась: " + res.failed.map(function (f) { return f.title; }).join(", "));
        count();
      }, wait);
    }).catch(function () { reload("", "PULSE не ответил — попробуйте ещё раз"); });
  });
  var none = wrap.querySelector("[data-org-reject-all]");
  if (none) none.addEventListener("click", function () {
    if (!window.confirm("Отклонить все предложения Claude по структуре?")) return;
    none.disabled = true;
    post("/people/org/reject", { all: 1 }).then(function () { reload("Предложения отклонены"); });
  });

  // ---------- карту тянут мышью за пустое место ----------
  var pan = null;
  if (sc0) {
    sc0.addEventListener("pointerdown", function (e) {
      if (e.pointerType === "touch" || e.button !== 0 || e.target.closest(".oc-t")) return;
      pan = { x: e.clientX, y: e.clientY, left: sc0.scrollLeft, top: window.scrollY, id: e.pointerId, moved: false };
    });
    window.addEventListener("pointermove", function (e) {
      if (!pan || e.pointerId !== pan.id) return;
      var dx = e.clientX - pan.x, dy = e.clientY - pan.y;
      if (!pan.moved && Math.abs(dx) + Math.abs(dy) < 4) return;
      if (!pan.moved) { pan.moved = true; sc0.classList.add("panning"); }
      sc0.scrollLeft = pan.left - dx;
      window.scrollTo(window.scrollX, pan.top - dy);
      e.preventDefault();
    });
    var endPan = function (e) {
      if (!pan || (e && e.pointerId !== pan.id)) return;
      pan = null;
      sc0.classList.remove("panning");
    };
    window.addEventListener("pointerup", endPan);
    window.addEventListener("pointercancel", endPan);
  }

  // Claude собирает структуру: заглядываем раз в 20 секунд, пока не закончит
  if (wrap.hasAttribute("data-org-busy")) setTimeout(function () { reload(); }, 20000);

  // ---------- перенос и выбор руководителя: сохраняется сразу, после — «Отменить» ----------
  var UNDO = "org_undo";

  // что было до изменения — из базы, а не из картинки: у плитки, поставленной предложением Claude, руководителя ещё нет
  function was(tile) {
    var b = tile.querySelector("[data-org-pick]");
    return b ? b.dataset.current || "" : "";
  }
  function inOutside(tile) { return !!tile.closest('[data-org-drop="outside"]'); }

  /* value: "" — без руководителя, "outside" — вне структуры, иначе номер руководителя */
  function move(person, value, text, undo) {
    var data = { person: person };
    if (value === "outside") data.place = "outside";
    else if (value === "") data.place = undo && undo.prev === "outside" ? "inside" : "loose";
    else data.manager = value;
    return post("/people/org/move", data).then(function (res) {
      if (!res.ok) return reload("", res.error);
      if (undo) store(function () { sessionStorage.setItem(UNDO, JSON.stringify(undo)); });
      reload(undo ? "" : text);
    }).catch(function () { reload("", "PULSE не ответил — попробуйте ещё раз"); });
  }
  function change(tile, value, label) {
    var person = tile.dataset.person, prev = was(tile);
    if (value === prev && !(value === "" && inOutside(tile))) return;
    var text = value === "outside" ? tile.dataset.name + ": вне структуры"
      : value === "" ? tile.dataset.name + ": без руководителя"
      : tile.dataset.name + " → руководитель " + label;
    // из «Вне структуры» в «Ещё не в структуре»: вернуть в структуру без руководителя
    if (value === "" && inOutside(tile)) prev = "outside";
    move(person, value, text, { person: person, prev: prev, text: text });
  }

  // «Отменить» — внизу экрана после перезагрузки, 12 секунд
  var undo = store(function () { return JSON.parse(sessionStorage.getItem(UNDO) || "null"); });
  if (undo) {
    store(function () { sessionStorage.removeItem(UNDO); });
    var bar = document.createElement("div");
    bar.className = "oc-undo";
    bar.setAttribute("role", "status");
    var span = document.createElement("span");
    span.textContent = undo.text;
    var back = document.createElement("button");
    back.type = "button";
    back.className = "btn sm";
    back.textContent = "Отменить";
    var x = document.createElement("button");
    x.type = "button";
    x.className = "oc-undo-x";
    x.setAttribute("aria-label", "Закрыть");
    x.textContent = "×";
    bar.appendChild(span);
    bar.appendChild(back);
    bar.appendChild(x);
    document.body.appendChild(bar);
    var hide = setTimeout(function () { bar.remove(); }, 12000);
    x.addEventListener("click", function () { clearTimeout(hide); bar.remove(); });
    back.addEventListener("click", function () {
      clearTimeout(hide);
      back.disabled = true;
      var prev = undo.prev;
      var data = { person: undo.person };
      if (prev === "outside") data.place = "outside";
      else if (prev === "") data.place = "loose";
      else data.manager = prev;
      post("/people/org/move", data).then(function (res) {
        reload(res.ok ? "Отменено" : "", res.ok ? "" : res.error);
      }).catch(function () { reload("", "PULSE не ответил — попробуйте ещё раз"); });
    });
  }

  // кнопка у плитки — список с поиском (static/people.js)
  wrap.addEventListener("click", function (e) {
    var b = e.target.closest("[data-org-pick]");
    if (!b || !window.PulsePick) return;
    e.preventDefault();
    var tile = b.closest(".oc-t");
    window.PulsePick.open(b, Number(tile.dataset.person), b.dataset.current || "", function (value, label) {
      change(tile, value, label);
    });
  });

  var drag = null, dragged = 0;
  var THRESHOLD = 6;
  var HOLD = 320;  // мс: на сенсорном экране плитку поднимает долгое нажатие, короткий свайп листает страницу

  wrap.addEventListener("dragstart", function (e) { if (e.target.closest && e.target.closest(".oc-t")) e.preventDefault(); });
  wrap.addEventListener("pointerdown", function (e) {
    if (e.button > 0) return;
    if (e.target.closest("button, form, .help, .oc-q")) return;
    var tile = e.target.closest(".oc-t");
    if (!tile) return;
    var r = tile.getBoundingClientRect();
    drag = { tile: tile, id: tile.dataset.person, x0: e.clientX, y0: e.clientY, dx: e.clientX - r.left, dy: e.clientY - r.top,
             rect: r, ghost: null, target: null, pointer: e.pointerId, armed: e.pointerType !== "touch" };
    if (!drag.armed) {
      var d0 = drag;
      d0.timer = setTimeout(function () {
        if (drag !== d0) return;
        d0.armed = true;
        tile.classList.add("armed");
        if (navigator.vibrate) navigator.vibrate(10);
      }, HOLD);
    }
  });
  // поднятую пальцем плитку страница не листает
  wrap.addEventListener("touchmove", function (e) { if (drag && drag.armed && drag.timer !== undefined) e.preventDefault(); },
                        { passive: false });

  window.addEventListener("pointermove", function (e) {
    if (!drag || e.pointerId !== drag.pointer) return;
    if (!drag.ghost) {
      if (Math.abs(e.clientX - drag.x0) + Math.abs(e.clientY - drag.y0) < THRESHOLD) return;
      if (!drag.armed) {  // палец поехал до долгого нажатия — это прокрутка, а не перенос
        clearTimeout(drag.timer);
        drag = null;
        return;
      }
      drag.tile.classList.remove("armed");
      var g = drag.tile.cloneNode(true);
      g.classList.add("oc-ghost");
      g.style.width = drag.rect.width + "px";
      document.body.appendChild(g);
      drag.ghost = g;
      drag.tile.classList.add("lifted");
      wrap.classList.add("dragging");
      if (window.PulsePick) window.PulsePick.close();
      try { wrap.setPointerCapture(e.pointerId); } catch (err) { /* без захвата тоже работает */ }
    }
    e.preventDefault();
    // плитка идёт за курсором 1:1, от точки, за которую взяли
    drag.ghost.style.transform = "translate(" + (e.clientX - drag.dx) + "px," + (e.clientY - drag.dy) + "px) scale(1.03)";
    var hit = document.elementFromPoint(e.clientX, e.clientY);
    var t = hit && (hit.closest(".oc-t:not(.oc-ghost)") || hit.closest("[data-org-drop]"));
    if (t && t.classList.contains("oc-t") && (t === drag.tile || drag.tile.closest(".oc-n") && drag.tile.closest(".oc-n").contains(t))) {
      t = null;  // на себя и на свою команду не кладём: получится круг
    }
    if (t && t.hasAttribute("data-org-drop") && drag.tile.closest("[data-org-drop]") === t) t = null;  // уже там
    if (t !== drag.target) {
      if (drag.target) drag.target.classList.remove("target");
      drag.target = t;
      if (t) t.classList.add("target");
    }
    // у края окна — прокрутка, чтобы дотянуться до дальней плитки
    var edge = 60, sc = wrap.querySelector("[data-org-scroll]");
    if (e.clientY < edge) window.scrollBy(0, -14);
    else if (e.clientY > window.innerHeight - edge) window.scrollBy(0, 14);
    if (sc) {
      var sr = sc.getBoundingClientRect();
      if (e.clientX < sr.left + edge) sc.scrollLeft -= 14;
      else if (e.clientX > sr.right - edge) sc.scrollLeft += 14;
    }
  }, { passive: false });

  function drop(e) {
    if (!drag || (e && e.pointerId !== drag.pointer)) return;
    var d = drag;
    drag = null;
    clearTimeout(d.timer);
    d.tile.classList.remove("armed");
    wrap.classList.remove("dragging");
    if (!d.ghost) return;  // простое нажатие — обычная ссылка: откроется карточка
    dragged = Date.now();
    var t = d.target;
    if (t) t.classList.remove("target");
    if (!t) {
      // некуда положить — плитка возвращается на место
      var r = d.tile.getBoundingClientRect();
      d.ghost.classList.add("back");
      d.ghost.style.transform = "translate(" + r.left + "px," + r.top + "px)";
      setTimeout(function () { d.ghost.remove(); d.tile.classList.remove("lifted"); }, reduce ? 150 : 320);
      return;
    }
    if (t.hasAttribute("data-org-drop")) change(d.tile, t.getAttribute("data-org-drop") === "outside" ? "outside" : "", "");
    else change(d.tile, t.dataset.person, t.dataset.name);
  }
  window.addEventListener("pointerup", drop);
  window.addEventListener("pointercancel", function (e) {
    if (!drag || e.pointerId !== drag.pointer) return;
    clearTimeout(drag.timer);
    drag.tile.classList.remove("armed", "lifted");
    wrap.classList.remove("dragging");
    if (drag.ghost) drag.ghost.remove();
    if (drag.target) drag.target.classList.remove("target");
    drag = null;
  });
  // щелчок сразу после переноса карточку не открывает
  wrap.addEventListener("click", function (e) {
    if (Date.now() - dragged < 400 && e.target.closest(".oc-t")) { e.preventDefault(); e.stopPropagation(); }
  }, true);
})();
