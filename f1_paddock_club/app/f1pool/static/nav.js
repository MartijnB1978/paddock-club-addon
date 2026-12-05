/* App navigation: swipe left/right between the main pages (the order of the tabs), the tab you are
   swiping to lights up while you drag; a short slide animation when the next page opens. */
(function () {
  var body = document.body, main = document.getElementById("page");
  if (!main) return;
  var pages = (body.dataset.pages || "").split(" ").filter(Boolean).map(function (p) {
    var a = p.split("|"); return {href: a[0], group: a[1]};
  });
  var hrefs = pages.map(function (p) { return p.href; });
  var idx = hrefs.indexOf(body.dataset.page || "");
  var reduce = window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;

  function store(v) { try { if (v === undefined) return sessionStorage.getItem("pcSlide");
    if (v === null) sessionStorage.removeItem("pcSlide"); else sessionStorage.setItem("pcSlide", v); } catch (e) {} return null; }

  // arrival animation: from the side the user swiped (or tapped) towards
  var dir = store();
  store(null);
  if (dir && !reduce) {
    main.classList.add(dir === "next" ? "enter-next" : "enter-prev");
    setTimeout(function () { main.classList.remove("enter-next", "enter-prev"); }, 400);
  }

  // tapping a tab: slide in the direction of that tab
  document.addEventListener("click", function (e) {
    var a = e.target.closest && e.target.closest("a[data-tab]");
    if (!a || idx < 0) return;
    var to = hrefs.indexOf(a.getAttribute("data-tab"));
    if (to >= 0 && to !== idx) store(to > idx ? "next" : "prev");
  });

  if (idx < 0) return;          // detail pages (a race, admin...) have no swipe

  var peeked = null, prefetched = {};
  function peek(t) {
    if (peeked === t) return;
    peeked = t;
    document.querySelectorAll(".peek").forEach(function (el) { el.classList.remove("peek"); });
    body.classList.toggle("swiping", !!t);
    if (!t) return;
    document.querySelectorAll('.segs a[data-tab="' + t.href + '"], .tabbar a[data-group="' + t.group + '"]')
      .forEach(function (el) { el.classList.add("peek"); });
    if (!prefetched[t.href]) {
      prefetched[t.href] = 1;
      var l = document.createElement("link"); l.rel = "prefetch"; l.href = t.href; document.head.appendChild(l);
    }
  }

  function blocked(el) {
    for (; el && el !== document.body; el = el.parentElement) {
      if (el.matches("input, textarea, select, [contenteditable], [data-noswipe], dialog")) return true;
      if (el.matches("svg, canvas, video") && !el.closest(".stage")) return true;
      if (el.scrollWidth > el.clientWidth + 2) {
        var ox = getComputedStyle(el).overflowX;
        if (ox === "auto" || ox === "scroll") return true;
      }
    }
    return false;
  }

  var sx = 0, sy = 0, st = 0, dx = 0, mode = null, target = null;
  document.addEventListener("touchstart", function (e) {
    mode = null; dx = 0;
    if (e.touches.length !== 1) return;
    var t = e.touches[0];
    if (t.clientX < 24 || t.clientX > innerWidth - 24) return;   // leave the edges to the browser's back gesture
    if (blocked(e.target) || (window.getSelection && String(getSelection()))) return;
    sx = t.clientX; sy = t.clientY; st = Date.now(); mode = "wait";
  }, {passive: true});

  document.addEventListener("touchmove", function (e) {
    if (!mode || mode === "no") return;
    var t = e.touches[0], mx = t.clientX - sx, my = t.clientY - sy;
    if (mode === "wait") {
      if (Math.abs(mx) < 10 && Math.abs(my) < 10) return;
      if (Math.abs(mx) < Math.abs(my) * 1.4) { mode = "no"; return; }
      mode = "swipe";
      main.style.transition = "none";
    }
    dx = mx;
    var to = idx + (dx < 0 ? 1 : -1);
    target = to >= 0 && to < pages.length ? pages[to] : null;
    var shift = target ? dx * 0.6 : dx * 0.15;                    // rubber band at the first/last tab
    main.style.transform = "translateX(" + shift + "px)";
    main.style.opacity = target ? String(1 - Math.min(Math.abs(dx) / innerWidth, 1) * 0.5) : "";
    peek(target && Math.abs(dx) > 40 ? target : null);
  }, {passive: true});

  function end() {
    if (mode !== "swipe") { mode = null; return; }
    mode = null;
    var fast = Math.abs(dx) / Math.max(Date.now() - st, 1) > 0.5 && Math.abs(dx) > 50;
    main.style.transition = "transform .2s ease-out, opacity .2s ease-out";
    if (target && (Math.abs(dx) > innerWidth * 0.28 || fast)) {
      peek(target);
      store(dx < 0 ? "next" : "prev");
      main.style.transform = "translateX(" + (dx < 0 ? -1 : 1) * innerWidth * 0.6 + "px)";
      main.style.opacity = "0";
      var go = target.href;
      setTimeout(function () { location.href = go; }, reduce ? 0 : 160);
    } else {
      main.style.transform = ""; main.style.opacity = "";
      peek(null);
    }
  }
  document.addEventListener("touchend", end);
  document.addEventListener("touchcancel", end);

  // back/forward cache: show the page as it should be
  addEventListener("pageshow", function (e) {
    if (e.persisted) { main.style.transition = "none"; main.style.transform = ""; main.style.opacity = ""; peek(null); }
  });
})();
