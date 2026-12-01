/* «Люди»: выбор руководителя с поиском (templates/v3/people.html, _org.html, v3-know.css).
   Список людей лежит на странице (#people-data). В карточке человека поле «Руководитель» раскрывается под собой,
   на плитке «Структуры» (кнопка ⇄) — окном рядом с плиткой. Самого человека и его команду список не предлагает:
   получился бы круг. Поиск — по имени и роли, «е» и «ё» не различаются. */
(function () {
  "use strict";
  var raw = document.getElementById("people-data");
  if (!raw) return;
  var people = [];
  try { people = JSON.parse(raw.textContent || "[]"); } catch (e) { return; }
  var byId = {};
  people.forEach(function (p) { byId[p.id] = p; });

  function norm(s) { return String(s || "").toLowerCase().replace(/ё/g, "е"); }

  // сам человек и все, кто под ним (по подтверждённым связям), — руководителем им быть нельзя
  function team(selfId) {
    var out = {}, stack = [selfId];
    out[selfId] = true;
    while (stack.length) {
      var cur = stack.pop();
      people.forEach(function (p) {
        if (p.manager === cur && !out[p.id]) { out[p.id] = true; stack.push(p.id); }
      });
    }
    return out;
  }

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }

  /* Панель выбора: поле поиска и список. opts: selfId, current ("" — нет руководителя, "outside", id),
     onPick(value, label), onClose(). Стрелки — по списку, Enter — выбрать, Escape — закрыть. */
  function panel(opts) {
    var box = el("div", "pk-pop");
    box.setAttribute("role", "dialog");
    box.setAttribute("aria-label", "Выбрать руководителя");
    var input = el("input", "pk-q");
    input.type = "search";
    input.placeholder = "Имя или роль";
    input.setAttribute("aria-label", "Поиск руководителя");
    input.autocomplete = "off";
    var list = el("div", "pk-list");
    list.setAttribute("role", "listbox");
    box.appendChild(input);
    box.appendChild(list);
    var banned = team(opts.selfId);
    var active = 0, items = [];

    function render() {
      var q = norm(input.value).trim();
      list.innerHTML = "";
      items = [];
      var fixed = [{ value: "", label: "Нет руководителя", hint: "верх структуры или ещё не решили" },
                   { value: "outside", label: "Вне структуры", hint: "внешний человек: консультант, партнёр" }];
      fixed.forEach(function (o) { if (!q || norm(o.label).indexOf(q) >= 0) items.push(o); });
      people.forEach(function (p) {
        if (banned[p.id] || p.out) return;
        if (q && norm(p.name + " " + (p.role || "")).indexOf(q) < 0) return;
        items.push({ value: String(p.id), label: p.name, hint: p.role || "" });
      });
      if (!items.length) {
        list.appendChild(el("p", "pk-none", "Никого не нашлось"));
        return;
      }
      if (active >= items.length) active = items.length - 1;
      items.forEach(function (o, i) {
        var b = el("button", "pk-opt" + (o.value === "" || o.value === "outside" ? " pk-fixed" : ""));
        b.type = "button";
        b.setAttribute("role", "option");
        b.setAttribute("aria-selected", i === active ? "true" : "false");
        if (String(opts.current) === o.value) b.classList.add("cur");
        b.appendChild(el("b", "", o.label));
        if (o.hint) b.appendChild(el("span", "", o.hint));
        b.addEventListener("mousedown", function (e) { e.preventDefault(); });  // фокус остаётся в поиске
        b.addEventListener("click", function () { opts.onPick(o.value, o.label); });
        b.addEventListener("mousemove", function () { if (active !== i) { active = i; mark(); } });
        list.appendChild(b);
      });
    }
    function mark() {
      Array.prototype.forEach.call(list.children, function (c, i) {
        if (c.setAttribute) c.setAttribute("aria-selected", i === active ? "true" : "false");
      });
      var cur = list.children[active];
      if (cur && cur.scrollIntoView) cur.scrollIntoView({ block: "nearest" });
    }
    input.addEventListener("input", function () { active = 0; render(); });
    input.addEventListener("keydown", function (e) {
      if (e.key === "ArrowDown") { e.preventDefault(); active = Math.min(active + 1, items.length - 1); mark(); }
      else if (e.key === "ArrowUp") { e.preventDefault(); active = Math.max(active - 1, 0); mark(); }
      else if (e.key === "Enter") { e.preventDefault(); if (items[active]) opts.onPick(items[active].value, items[active].label); }
      else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); opts.onClose(); }
    });
    render();
    return { box: box, input: input };
  }

  function labelOf(value) {
    if (value === "outside") return "Вне структуры";
    var p = byId[value];
    return p ? p.name + (p.role ? " · " + p.role : "") : "Нет руководителя";
  }

  // ---------- поле «Руководитель» в карточке человека ----------
  document.querySelectorAll("[data-person-pick]").forEach(function (wrap) {
    var hidden = wrap.querySelector("input[type=hidden]");
    var btn = wrap.querySelector(".pk-btn");
    var open = null;
    function close() {
      if (!open) return;
      open.box.remove();
      open = null;
      btn.setAttribute("aria-expanded", "false");
    }
    btn.addEventListener("click", function () {
      if (open) return close();
      open = panel({
        selfId: Number(wrap.dataset.self), current: hidden.value,
        onPick: function (value) {
          hidden.value = value;
          btn.querySelector("span").textContent = labelOf(value);
          close();
          btn.focus();
        },
        onClose: function () { close(); btn.focus(); }
      });
      open.box.classList.add("inline");
      wrap.appendChild(open.box);
      btn.setAttribute("aria-expanded", "true");
      open.input.focus();
    });
    document.addEventListener("pointerdown", function (e) { if (open && !wrap.contains(e.target)) close(); });
  });

  // ---------- окно выбора у плитки «Структуры» ----------
  var floating = null;
  function closeFloating() {
    if (!floating) return;
    floating.box.remove();
    if (floating.anchor) floating.anchor.setAttribute("aria-expanded", "false");
    floating = null;
  }
  /* anchor — кнопка на плитке; onPick(value, label) сохраняет сразу */
  window.PulsePick = {
    open: function (anchor, selfId, current, onPick) {
      closeFloating();
      var f = panel({ selfId: selfId, current: current,
                      onPick: function (v, l) { closeFloating(); onPick(v, l); },
                      onClose: function () { closeFloating(); anchor.focus(); } });
      f.box.classList.add("floating");
      document.body.appendChild(f.box);
      var r = anchor.getBoundingClientRect(), w = Math.min(320, window.innerWidth - 24);
      f.box.style.width = w + "px";
      var left = Math.max(12, Math.min(r.right - w, window.innerWidth - w - 12));
      var below = window.innerHeight - r.bottom > 340 || r.top < 340;
      f.box.style.left = left + "px";
      f.box.style.top = (below ? r.bottom + 6 : Math.max(12, r.top - 6 - Math.min(380, f.box.offsetHeight))) + "px";
      anchor.setAttribute("aria-expanded", "true");
      floating = { box: f.box, anchor: anchor };
      f.input.focus();
    },
    close: closeFloating,
    label: labelOf
  };
  document.addEventListener("pointerdown", function (e) {
    if (floating && !floating.box.contains(e.target) && e.target !== floating.anchor && !floating.anchor.contains(e.target)) closeFloating();
  });
  window.addEventListener("resize", closeFloating);
  document.addEventListener("scroll", function (e) {
    if (floating && !floating.box.contains(e.target)) closeFloating();
  }, true);
})();
