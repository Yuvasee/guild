/* Bridge adds this to /p pages and review docs: each large diagram or image gets a button that opens it full-window,
   to drag, wheel or pinch-zoom; double-click fits it again, ‹ › or ← → show the page's other ones, Esc closes. The
   page's author adds nothing. */
(function () {
  "use strict";
  if (window.bridgeDiagramZoom) return;
  window.bridgeDiagramZoom = true;
  var MIN_SIDE = 300;
  var MARK = "data-bridge-added";
  var buttons = new Map();
  var isOpen = false;
  var updateOpenView = null;

  var css = document.createElement("style");
  css.setAttribute(MARK, "zoom");
  css.textContent =
    ".bdz-btn{position:absolute;z-index:2147482000;width:30px;height:30px;margin:0;padding:0;border:1px solid " +
    "rgba(0,0,0,.25);border-radius:6px;background:rgba(255,255,255,.92);color:#1a1a1a;font:18px/1 system-ui,sans-serif;" +
    "cursor:zoom-in;opacity:0;transition:opacity .12s;box-shadow:0 1px 4px rgba(0,0,0,.2)}" +
    ".bdz-btn.bdz-show,.bdz-btn:hover,.bdz-btn:focus-visible{opacity:1}" +
    "@media (hover:none){.bdz-btn{opacity:1}}" +
    ".bdz-btn:focus-visible{outline:2px solid #2563eb;outline-offset:2px}" +
    ".bdz-overlay{position:fixed;inset:0;z-index:2147483640;overflow:hidden;touch-action:none;cursor:grab}" +
    ".bdz-overlay.bdz-drag{cursor:grabbing}" +
    ".bdz-stage{position:absolute;left:0;top:0;transform-origin:0 0}" +
    ".bdz-stage>*{display:block;max-width:none!important;max-height:none!important;margin:0!important}" +
    ".bdz-close{position:absolute;top:12px;right:12px;width:36px;height:36px;border:1px solid rgba(0,0,0,.25);" +
    "border-radius:8px;background:rgba(255,255,255,.95);color:#1a1a1a;font:22px/1 system-ui,sans-serif;cursor:pointer}" +
    ".bdz-prev,.bdz-next{position:absolute;top:50%;margin-top:-18px;width:36px;height:36px;border:1px solid " +
    "rgba(0,0,0,.25);border-radius:8px;background:rgba(255,255,255,.95);color:#1a1a1a;font:22px/1 system-ui,sans-serif;" +
    "cursor:pointer}" +
    ".bdz-prev{left:12px}.bdz-next{right:12px}.bdz-prev:disabled,.bdz-next:disabled{opacity:.35;cursor:default}" +
    ".bdz-prev[hidden],.bdz-next[hidden]{display:none}" +
    ".bdz-close:focus-visible,.bdz-prev:focus-visible,.bdz-next:focus-visible{outline:2px solid #2563eb;" +
    "outline-offset:2px}" +
    ".bdz-hint{position:absolute;left:50%;bottom:12px;transform:translateX(-50%);width:max-content;max-width:" +
    "calc(100% - 24px);box-sizing:border-box;text-align:center;padding:4px 10px;border-radius:6px;" +
    "background:rgba(0,0,0,.6);color:#fff;font:13px system-ui,sans-serif;pointer-events:none}" +
    "@media print{.bdz-btn,.bdz-overlay{display:none}}";
  (document.head || document.documentElement).appendChild(css);

  function isCandidate(el) {
    if (el.closest("[" + MARK + "],button,[data-ds-skip]")) return false;
    if (el.tagName.toLowerCase() === "svg" && el.parentElement && el.parentElement.closest("svg")) return false;
    var r = el.getBoundingClientRect();
    return r.width >= MIN_SIDE || r.height >= MIN_SIDE;
  }

  // Measured for every button first, then written, so a pass costs one layout however many buttons there are.
  function measure(el, btn) {
    var at = btn.getBoundingClientRect(), r = el.getBoundingClientRect();
    var originLeft = at.left - parseFloat(btn.style.left), originTop = at.top - parseFloat(btn.style.top);
    // A diagram wider than its scroll box: the button stays at the box's visible edge.
    var right = Math.min(r.right, (el.parentElement || el).getBoundingClientRect().right);
    return [btn, right - at.width - 8 - originLeft + "px", r.top + 8 - originTop + "px"];
  }
  function move(spot) {
    spot[0].style.left = spot[1];
    spot[0].style.top = spot[2];
  }
  function place(el, btn) { move(measure(el, btn)); }
  function placeAll() {
    var spots = [];
    buttons.forEach(function (btn, el) { if (!btn.hidden) spots.push(measure(el, btn)); });
    spots.forEach(move);
  }

  function addButton(el) {
    var btn = document.createElement("button");
    btn.style.left = "0px";
    btn.style.top = "0px";
    btn.type = "button";
    btn.className = "bdz-btn";
    btn.setAttribute(MARK, "zoom");
    btn.setAttribute("data-ds-skip", "");
    btn.setAttribute("aria-label", "Maximize diagram");
    btn.title = "Maximize (drag to pan, wheel to zoom, Esc to close)";
    btn.textContent = "⤢";
    var show = function () { place(el, btn); btn.classList.add("bdz-show"); };
    var hide = function () { btn.classList.remove("bdz-show"); };
    el.addEventListener("pointerenter", show);
    el.addEventListener("pointerleave", hide);
    btn.addEventListener("focus", function () { place(el, btn); });
    btn.addEventListener("click", function (e) {
      e.preventDefault();
      e.stopPropagation();
      openOverlay(el, btn);
    });
    el.insertAdjacentElement("afterend", btn);
    buttons.set(el, btn);
  }

  function scan() {
    // Mermaid draws in a scratch element and copies its HTML into the page, our button with it: the copy has no
    // handlers and covers the real one.
    var ours = new Set(buttons.values());
    document.querySelectorAll(".bdz-btn").forEach(function (b) { if (!ours.has(b)) b.remove(); });
    buttons.forEach(function (btn, el) {
      if (!el.isConnected) {
        btn.remove();
        buttons.delete(el);
        return;
      }
      // A hidden diagram (a closed fold) keeps its button, hidden so Tab skips it, until it shows again.
      var r = el.getBoundingClientRect();
      btn.hidden = !r.width && !r.height;
    });
    var found = document.querySelectorAll("svg,img");
    for (var i = 0; i < found.length; i++) {
      var el = found[i];
      if (!buttons.has(el) && isCandidate(el)) addButton(el);
    }
    // Content above may have moved the diagrams: an opened fold, a loaded image.
    placeAll();
    if (updateOpenView) updateOpenView();
  }

  var pending = 0;
  function scanSoon() {
    if (!pending) pending = setTimeout(function () { pending = 0; scan(); }, 150);
  }

  function backgroundOf(el) {
    for (var at = el; at && at.nodeType === 1; at = at.parentElement) {
      var bg = getComputedStyle(at).backgroundColor;
      // Only an opaque one: a figure's light tint would let the page show through the view.
      if (/^rgb\(/.test(bg)) return bg;
    }
    return "Canvas";
  }

  // The copy leaves the page's ancestors, so rules like ".figure rect" or a variable set on a container would no
  // longer reach it: each part keeps the look it has on the page.
  var KEPT = ["fill", "fill-opacity", "stroke", "stroke-width", "stroke-dasharray", "stroke-opacity", "opacity",
    "color", "background-color", "font-family", "font-size", "font-weight", "font-style", "visibility",
    "marker-start", "marker-mid", "marker-end", "text-anchor", "dominant-baseline", "transform", "display"];
  function copyRenderedStyle(from, to) {
    var shown = getComputedStyle(from);
    for (var i = 0; i < KEPT.length; i++) to.style.setProperty(KEPT[i], shown.getPropertyValue(KEPT[i]));
    for (var c = 0; c < from.children.length; c++) copyRenderedStyle(from.children[c], to.children[c]);
  }

  function listShownDiagrams() {
    return Array.from(document.querySelectorAll("svg,img")).filter(function (el) {
      var r = el.getBoundingClientRect();
      // Chrome keeps the size of what a closed fold holds, and an invisible diagram has one too.
      return buttons.has(el) && r.width && r.height &&
        (!el.checkVisibility || el.checkVisibility({ visibilityProperty: true, opacityProperty: true }));
    });
  }

  function openOverlay(el, btn, cameBy) {
    if (isOpen) return;
    var r = el.getBoundingClientRect();
    var isImg = el.tagName.toLowerCase() === "img";
    var w = (isImg && el.naturalWidth) || r.width, h = (isImg && el.naturalHeight) || r.height;
    if (!w || !h) return;
    var copy = el.cloneNode(true);
    if (!isImg) {
      copyRenderedStyle(el, copy);
      copy.style.display = "block";
    }
    // A native image drag would cancel the pan.
    else copy.draggable = false;
    copy.style.width = w + "px";
    copy.style.height = h + "px";
    var overlay = document.createElement("div");
    overlay.className = "bdz-overlay";
    overlay.setAttribute(MARK, "zoom");
    overlay.setAttribute("data-ds-skip", "");
    overlay.setAttribute("role", "dialog");
    overlay.setAttribute("aria-modal", "true");
    overlay.setAttribute("aria-label", "Diagram, full window");
    overlay.style.background = backgroundOf(el.parentElement || el);
    var parentStyle = getComputedStyle(el.parentElement || el);
    var stage = document.createElement("div");
    stage.className = "bdz-stage";
    stage.style.color = parentStyle.color;
    stage.style.font = parentStyle.font;
    stage.appendChild(copy);
    var closeButton = document.createElement("button");
    closeButton.type = "button";
    closeButton.className = "bdz-close";
    closeButton.setAttribute("aria-label", "Close");
    closeButton.textContent = "×";
    var hint = document.createElement("div");
    hint.className = "bdz-hint";
    overlay.appendChild(stage);
    overlay.appendChild(closeButton);
    var stepButtons = {};
    [-1, 1].forEach(function (by) {
      var button = stepButtons[by] = document.createElement("button");
      button.type = "button";
      button.className = by < 0 ? "bdz-prev" : "bdz-next";
      button.setAttribute("aria-label", by < 0 ? "Previous diagram" : "Next diagram");
      button.textContent = by < 0 ? "‹" : "›";
      button.addEventListener("click", function () { step(by); });
      overlay.appendChild(button);
    });
    overlay.appendChild(hint);
    var many = false;
    // Again after every page scan: an image may load, or a diagram be drawn, while the view is open.
    function showPosition() {
      var shown = listShownDiagrams(), at = shown.indexOf(el);
      many = at >= 0 && shown.length > 1;
      hint.textContent = (many ? at + 1 + " / " + shown.length + " · ← → previous, next · " : "") +
        "Drag to pan · wheel or pinch to zoom · double-click to fit · Esc to close";
      [-1, 1].forEach(function (by) {
        stepButtons[by].hidden = !many;
        stepButtons[by].disabled = !shown[at + by];
      });
    }
    showPosition();

    var view = { x: 0, y: 0, s: 1 };
    function draw() {
      stage.style.transform = "translate(" + view.x + "px," + view.y + "px) scale(" + view.s + ")";
    }
    function fit() {
      var W = overlay.clientWidth || window.innerWidth, H = overlay.clientHeight || window.innerHeight;
      view.s = Math.min((W - (many ? 120 : 48)) / w, (H - 72) / h) || 1;
      view.x = (W - w * view.s) / 2;
      view.y = (H - h * view.s) / 2;
      draw();
    }
    // The point under (fromX, fromY) ends under (toX, toY): the same point for a wheel, the moving midpoint for a pinch.
    function zoomMove(fromX, fromY, toX, toY, factor) {
      var s = Math.min(Math.max(view.s * factor, 0.05), 40);
      view.x = toX - (fromX - view.x) * (s / view.s);
      view.y = toY - (fromY - view.y) * (s / view.s);
      view.s = s;
      draw();
    }

    var pointers = new Map(), pinch = null;
    function measurePinch() {
      var p = Array.from(pointers.values());
      return { d: Math.hypot(p[0].x - p[1].x, p[0].y - p[1].y), x: (p[0].x + p[1].x) / 2, y: (p[0].y + p[1].y) / 2 };
    }
    overlay.addEventListener("pointerdown", function (e) {
      if (e.target.closest("button")) return;
      overlay.setPointerCapture(e.pointerId);
      pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (pointers.size === 2) pinch = measurePinch();
      overlay.classList.add("bdz-drag");
    });
    overlay.addEventListener("pointermove", function (e) {
      var last = pointers.get(e.pointerId);
      if (!last) return;
      if (pointers.size === 1) {
        view.x += e.clientX - last.x;
        view.y += e.clientY - last.y;
        draw();
      }
      last.x = e.clientX;
      last.y = e.clientY;
      if (pointers.size === 2) {
        var now = measurePinch();
        if (pinch) zoomMove(pinch.x, pinch.y, now.x, now.y, now.d / pinch.d);
        pinch = now;
      }
    });
    function endPointer(e) {
      pointers.delete(e.pointerId);
      pinch = null;
      if (!pointers.size) overlay.classList.remove("bdz-drag");
    }
    overlay.addEventListener("pointerup", endPointer);
    overlay.addEventListener("pointercancel", endPointer);
    overlay.addEventListener("wheel", function (e) {
      e.preventDefault();
      // A trackpad pinch arrives as a wheel with ctrlKey and small steps.
      var step = e.ctrlKey ? 0.01 : 0.0015;
      var dy = e.deltaMode === 1 ? e.deltaY * 16 : e.deltaY;
      zoomMove(e.clientX, e.clientY, e.clientX, e.clientY, Math.exp(-dy * step));
    }, { passive: false });
    overlay.addEventListener("dblclick", fit);
    overlay.addEventListener("dragstart", function (e) { e.preventDefault(); });

    function removeView() {
      document.removeEventListener("keydown", onKey, true);
      window.removeEventListener("resize", fit);
      overlay.remove();
      isOpen = false;
      updateOpenView = null;
    }
    function closeView() {
      removeView();
      btn.focus();
    }
    function step(by) {
      var shown = listShownDiagrams(), at = shown.indexOf(el), to = at >= 0 && shown[at + by];
      if (!to) return;
      removeView();
      openOverlay(to, buttons.get(to), by);
    }
    function onKey(e) {
      if (window.bridgePinpointOpen) return;
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        closeView();
      } else if (e.key === "Tab") {
        e.preventDefault();
        var reachable = [closeButton, stepButtons[-1], stepButtons[1]].filter(function (b) {
          return !b.hidden && !b.disabled;
        });
        var move = e.shiftKey ? reachable.length - 1 : 1;
        reachable[(reachable.indexOf(document.activeElement) + move) % reachable.length].focus();
      } else if (many && (e.key === "ArrowLeft" || e.key === "ArrowRight") &&
          !(e.altKey || e.ctrlKey || e.metaKey || e.shiftKey)) {
        e.preventDefault();
        e.stopPropagation();
        step(e.key === "ArrowLeft" ? -1 : 1);
      }
    }
    closeButton.addEventListener("click", closeView);
    document.addEventListener("keydown", onKey, true);
    window.addEventListener("resize", fit);
    document.body.appendChild(overlay);
    isOpen = true;
    fit();
    var stayOn = stepButtons[cameBy];
    (stayOn && !stayOn.disabled ? stayOn : closeButton).focus();
    updateOpenView = function () {
      var hadMany = many;
      showPosition();
      if (many !== hadMany) fit();
    };
  }

  function start() {
    scan();
    // Our own buttons move and show on hover; only the page's changes can add or reveal a diagram.
    new MutationObserver(function (records) {
      for (var i = 0; i < records.length; i++) {
        var t = records[i].target;
        if (!(t.closest && t.closest("[" + MARK + "]"))) return scanSoon();
      }
    }).observe(document.body, { childList: true, subtree: true, attributes: true,
      attributeFilter: ["open", "class", "style", "hidden"] });
    document.addEventListener("load", scanSoon, true);
    document.addEventListener("toggle", scanSoon, true);
    window.addEventListener("resize", scanSoon);
    // A box scrolled sideways moves its diagrams but changes nothing the observer sees.
    document.addEventListener("scroll", function (e) { if (e.target !== document) scanSoon(); }, true);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
