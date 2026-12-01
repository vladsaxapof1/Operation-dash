/* «Люди → Структура» (templates/v3/_org.html, v3-org.css, opsdash.org).
   Свернуть команду; «Принять» и «Отклонить» связь Claude по одной и все разом; «Редактировать» — перенос плитки
   мышью или пальцем (Pointer Events): на плитку — новый руководитель, в «Ещё не в структуре» — без руководителя,
   в «Вне структуры» — внешний человек. После изменения страница перезагружается на том же месте прокрутки. */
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
  wrap.addEventListener("click", function (e) {
    var b = e.target.closest("[data-fold]");
    if (!b) return;
    e.preventDefault();
    var li = b.closest(".oc-n");
    var on = !li.classList.contains("folded");
    setFold(li, on);
    var id = li.dataset.node;
    folded = folded.filter(function (x) { return x !== id; });
    if (on) folded.push(id);
    store(function () { localStorage.setItem(FOLD, JSON.stringify(folded)); });
  });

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

  // ---------- редактирование: перенос плиток ----------
  var editBtn = document.querySelector("[data-org-edit]");
  var hint = wrap.querySelector(".oc-edit-hint");
  var EDIT = "org_editing";
  function setEdit(on) {
    wrap.classList.toggle("editing", on);
    if (editBtn) {
      editBtn.setAttribute("aria-pressed", on ? "true" : "false");
      var label = editBtn.querySelector("span");
      if (label) label.textContent = on ? "Готово" : "Редактировать";
    }
    if (hint) hint.hidden = !on;
    store(function () { on ? sessionStorage.setItem(EDIT, "1") : sessionStorage.removeItem(EDIT); });
  }
  if (editBtn) editBtn.addEventListener("click", function () { setEdit(!wrap.classList.contains("editing")); });
  if (store(function () { return sessionStorage.getItem(EDIT); })) setEdit(true);

  var drag = null;
  var THRESHOLD = 8;
  var HOLD = 320;  // мс: на сенсорном экране плитку поднимает долгое нажатие, короткий свайп листает страницу

  wrap.addEventListener("pointerdown", function (e) {
    if (!wrap.classList.contains("editing") || e.button > 0) return;
    if (e.target.closest("button, a.help, .help")) return;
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
      try { wrap.setPointerCapture(e.pointerId); } catch (err) { /* без захвата тоже работает */ }
    }
    e.preventDefault();
    // плитка идёт за пальцем 1:1, от точки, за которую взяли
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
    if (e.clientY < edge) window.scrollBy(0, -12);
    else if (e.clientY > window.innerHeight - edge) window.scrollBy(0, 12);
    if (sc) {
      var sr = sc.getBoundingClientRect();
      if (e.clientX < sr.left + edge) sc.scrollLeft -= 12;
      else if (e.clientX > sr.right - edge) sc.scrollLeft += 12;
    }
  }, { passive: false });

  function drop(e) {
    if (!drag || (e && e.pointerId !== drag.pointer)) return;
    var d = drag;
    drag = null;
    clearTimeout(d.timer);
    d.tile.classList.remove("armed");
    if (!d.ghost) {
      // простое нажатие в режиме правки — карточка человека сразу формой: там поле «Руководитель»
      var a = d.tile.querySelector(".oc-main");
      if (a) {
        a.click();
        var dlg = document.getElementById("person-" + d.id);
        var pen = dlg && dlg.querySelector("[data-dlg-edit]");
        if (pen) setTimeout(function () { pen.click(); }, 0);
      }
      return;
    }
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
    var data = { person: d.id };
    var what;
    if (t.hasAttribute("data-org-drop")) {
      var place = t.getAttribute("data-org-drop");
      var wasOut = !!d.tile.closest('[data-org-drop="outside"]');
      data.place = place === "outside" ? "outside" : (wasOut ? "inside" : "loose");
      what = place === "outside" ? d.tile.dataset.name + ": вне структуры" : d.tile.dataset.name + ": без руководителя";
    } else {
      data.manager = t.dataset.person;
      what = d.tile.dataset.name + " → руководитель " + t.dataset.name;
    }
    post("/people/org/move", data).then(function (res) {
      reload(res.ok ? what : "", res.ok ? "" : res.error);
    }).catch(function () { reload("", "PULSE не ответил — попробуйте ещё раз"); });
  }
  window.addEventListener("pointerup", drop);
  window.addEventListener("pointercancel", function (e) {
    if (!drag || e.pointerId !== drag.pointer) return;
    clearTimeout(drag.timer);
    drag.tile.classList.remove("armed");
    if (drag.ghost) drag.ghost.remove();
    if (drag.target) drag.target.classList.remove("target");
    drag.tile.classList.remove("lifted");
    drag = null;
  });
})();
