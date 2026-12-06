/* Shared doc style: highlights code blocks and gives links, inline code and evidence words their roles, in any doc,
   without the author adding classes. Safe to run twice. */
(function () {
  "use strict";
  var HLJS = "https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.11.1/highlight.min.js";
  var HLJS_SRI = "sha384-RH2xi4eIQ/gjtbs9fUXM68sLSi99C7ZWBRX1vDrVv6GQXRibxXLbwO2NGZB74MbU";
  var AUTO = ["python", "typescript", "javascript", "yaml", "json", "bash", "diff", "xml", "css"];
  var LABEL = { python: "py", typescript: "ts", javascript: "js", bash: "shell", xml: "html", ini: "toml" };
  // A script that edits the doc skips diagrams, the viewer's own nav and popovers, and code.
  var SKIP = "svg,script,style,textarea,pre,code,kbd,samp,#bridge-doc-nav,#bdv-pop,.ds-chip,.mark,.tag,[data-ds-skip]";
  var root = document.documentElement;
  // What <html> carried before this script and the contents bar changed it, so a copy saved from the browser can be
  // given back as it was written.
  if (!root.hasAttribute("data-bridge-root")) {
    root.setAttribute("data-bridge-root", JSON.stringify({ c: root.getAttribute("class"), s: root.getAttribute("style"),
      t: root.getAttribute("data-theme") }));
  }

  // The reader's theme choice, kept for every page on this origin. It runs before the body is parsed, so the page
  // paints in the chosen theme: data-theme for docs that key on it, and the page's own prefers-color-scheme rules
  // rewritten to match, for docs that only follow the system.
  var THEME_KEY = "bridge-theme", OWN_THEME = root.getAttribute("data-theme");
  var SCHEME = /\(\s*prefers-color-scheme\s*:\s*(dark|light)\s*\)/gi;
  var originals = new Map();
  function storedTheme() {
    // Bridge keeps the choice and says it here: a review doc is sandboxed and has no storage of its own.
    var v = window.bridgeTheme;
    if (!v) try { v = localStorage.getItem(THEME_KEY); } catch (e) { /* private window: light */ }
    return knownTheme(v);
  }
  // With no choice made, light: dark text on a light page reads best; Auto, picked, follows the system.
  function knownTheme(v) { return v === "dark" || v === "auto" ? v : "light"; }
  function forceMedia(media, forced) {
    if (!media || !media.mediaText) return;
    var text = originals.has(media) ? originals.get(media) : media.mediaText;
    SCHEME.lastIndex = 0;
    if (!SCHEME.test(text)) return;
    originals.set(media, text);
    media.mediaText = forced ? text.replace(SCHEME, function (_, kind) {
      return kind.toLowerCase() === forced ? "(min-width:0px)" : "(max-width:0.001px)";
    }) : text;
  }
  function forceRules(rules, forced) {
    for (var i = 0; i < rules.length; i++) {
      var rule = rules[i], inner = rule.cssRules;
      forceMedia(rule.media, forced);
      if (!inner && rule.styleSheet) try { inner = rule.styleSheet.cssRules; } catch (e) { /* another origin */ }
      if (inner) forceRules(inner, forced);
    }
  }
  function applyTheme(choice) {
    var forced = choice === "auto" ? null : choice;
    if (forced) root.setAttribute("data-theme", forced);
    else if (OWN_THEME === null) root.removeAttribute("data-theme");
    else root.setAttribute("data-theme", OWN_THEME);
    [].forEach.call(document.styleSheets || [], function (sheet) {
      forceMedia(sheet.media, forced);
      var rules;
      try { rules = sheet.cssRules; } catch (e) { return; }
      if (rules) forceRules(rules, forced);
    });
    // Before the body exists only the root can be read; start() reads again with the body.
    root.classList.remove("ds-cs");
    var own = [root].concat(document.body ? [document.body] : []).some(function (el) {
      return !clear(getComputedStyle(el).backgroundColor);
    });
    if (own) return;
    root.classList.add("ds-cs");
    // Text the page coloured itself must stay readable on the new canvas, or the page keeps the default one.
    if (!document.body) return;
    var dark = forced ? forced === "dark" : !!(window.matchMedia && matchMedia("(prefers-color-scheme: dark)").matches);
    if (luma(getComputedStyle(document.body).color) < 128 === dark) root.classList.remove("ds-cs");
  }
  var chosen = storedTheme();
  applyTheme(chosen);

  var THEMES = [["light", "\u2600\ufe0e", "Light"], ["dark", "\u263e", "Dark"], ["auto", "Auto", "Follow the system"]];
  function themeSwitch() {
    if (document.getElementById("ds-theme")) return;
    var bar = document.createElement("div");
    bar.id = "ds-theme";
    bar.setAttribute("role", "group");
    bar.setAttribute("aria-label", "Theme");
    bar.setAttribute("data-ds-skip", "");
    bar.setAttribute("data-bridge-added", "switch");
    THEMES.forEach(function (t) {
      var b = document.createElement("button");
      b.type = "button";
      b.textContent = t[1];
      b.title = t[2];
      b.setAttribute("aria-label", t[2]);
      b.setAttribute("data-theme-choice", t[0]);
      b.addEventListener("click", function () {
        try { localStorage.setItem(THEME_KEY, t[0]); } catch (e) { /* sandboxed: bridge keeps it */ }
        if (window.fetch && location.protocol.indexOf("http") === 0) {
          fetch("/theme", { method: "POST", mode: "no-cors", credentials: "omit", body: t[0] }).catch(function () {});
        }
        switchTheme(t[0]);
      });
      bar.appendChild(b);
    });
    if (window.bridgeStar) bar.appendChild(starButton(window.bridgeStar));
    // Bridge says where the page's one-file copy is; the copy itself carries no such line, so no link.
    if (window.bridgeDownload) {
      var save = document.createElement("a");
      save.href = window.bridgeDownload;
      save.setAttribute("download", "");
      save.textContent = "\u2913 HTML";
      save.title = "Download HTML: this page as one file to send";
      bar.setAttribute("aria-label", "Theme, download and share");
      bar.appendChild(save);
      var share = document.createElement("a");
      share.href = "/share?page=" + encodeURIComponent(location.pathname);
      share.innerHTML = 'Share<span class="ds-wide"> to Slack</span>';
      share.title = "Send this page to a colleague or a channel in Slack";
      bar.appendChild(share);
    }
    document.body.appendChild(bar);
    pressed(chosen);
  }
  // The same star as in Pinned: bridge says where it is saved and whether it is on, and the click saves it there.
  function starButton(item) {
    var star = document.createElement("button");
    star.id = "ds-star";
    star.type = "button";
    function show(on) {
      star.setAttribute("aria-pressed", String(on));
      star.setAttribute("aria-label", on ? "Unstar" : "Star");
      star.title = on ? "Unstar: take it off Starred in Pinned" : "Star: keep it under Starred in Pinned";
      star.textContent = on ? "\u2605" : "\u2606";
    }
    show(item.starred);
    var saving = false;
    star.addEventListener("click", function () {
      if (saving) return;
      saving = true;
      var next = star.getAttribute("aria-pressed") !== "true";
      // Against the page's own address: a <base> in the page would send the write elsewhere.
      fetch(new URL(item.url, location.href).href, {
        method: "POST",
        headers: { "X-Bridge": "1", "Content-Type": "application/json" },
        body: JSON.stringify({ starred: next }),
      }).then(function (response) {
        if (!response.ok) throw new Error("HTTP " + response.status);
        show(next);
      }).catch(function () {
        star.textContent = "!";
        star.title = "The star was not saved";
      }).then(function () { saving = false; });
    });
    return star;
  }
  function pressed(choice) {
    [].forEach.call(document.querySelectorAll("#ds-theme button[data-theme-choice]"), function (b) {
      b.setAttribute("aria-pressed", String(b.getAttribute("data-theme-choice") === choice));
    });
  }
  function switchTheme(choice) {
    chosen = choice;
    // The palette classes the last reading left would hold the old palette while the page is read again.
    root.classList.remove("ds-light", "ds-dark", "bdv-light", "bdv-dark");
    applyTheme(choice);
    pressed(choice);
    if (!document.body) return;
    theme();
    // The contents bar and the review viewer read the page's colours again.
    document.dispatchEvent(new Event("ds-theme"));
  }

  function clear(c) { return !c || c === "transparent" || /rgba\(.*,\s*0\)$/.test(c); }
  function pageIsDark() {
    var bg = getComputedStyle(document.body).backgroundColor;
    if (clear(bg)) bg = getComputedStyle(root).backgroundColor;
    if (!clear(bg)) return luma(bg) < 128;
    // No background of its own: the canvas is white unless the page opted into a dark colour scheme.
    var scheme = getComputedStyle(root).colorScheme || "";
    return /dark/.test(scheme) && (!/light/.test(scheme) || systemDark());
  }
  function systemDark() { return !!(window.matchMedia && matchMedia("(prefers-color-scheme: dark)").matches); }
  function theme() {
    var wantDark = chosen === "dark" || (chosen === "auto" && systemDark());
    if (turned && !wantDark) turnColours(false);
    if (turned) turnColours(true);
    else if (wantDark && !pageIsDark()) turnColours(true);
    var dark = pageIsDark();
    root.classList.toggle("ds-dark", dark);
    root.classList.toggle("ds-light", !dark);
  }

  // Dark chosen on a page whose own colours stay light: the colours in its stylesheets are turned in place, a light
  // background dark and dark text light, each keeping its hue; light gives them back. Inline styles outside a diagram,
  // SVG attributes and images keep theirs. Bridge's own sheets already have a dark palette.
  var TURNED_PROPS = ["background-color", "color", "fill", "stroke"];
  // A stop may be named (white): every word is tried as a colour, never one inside an image's address.
  var GRADIENT_STOP = /url\([^)]*\)|#[\da-f]{3,8}\b|(?:rgb|hsl)a?\([^)]*\)|\b[a-z]+\b/gi;
  var turned = false, turnedRules = new Map(), colourProbe = null;
  function turnColours(on) {
    if (!on) {
      turnedRules.forEach(function (own, style) {
        Object.keys(own).forEach(function (prop) { style.setProperty(prop, own[prop][0], own[prop][1]); });
      });
      turnedRules.clear();
      giveShapesBack();
    } else {
      colourProbe = document.createElement("i");
      colourProbe.hidden = true;
      colourProbe.style.color = "transparent";
      document.body.appendChild(colourProbe);
      var writes = [];
      [].forEach.call(document.styleSheets || [], function (sheet) {
        var owner = sheet.ownerNode;
        if (owner && owner.closest && owner.closest("[data-bridge-added]")) return;
        try { turnRules(sheet.cssRules, writes); } catch (e) { /* another origin */ }
      });
      // Mermaid writes a diagram's own style lines (style X fill:…) onto its shapes. Their own style is kept on the
      // shape, so a copy saved from the browser can be given back as it was written.
      var shapes = [];
      [].forEach.call(document.querySelectorAll("svg [style]"), function (el) {
        if (!turnedRules.has(el.style) && turnStyle(el.style, writes, function () { return [el]; })) {
          shapes.push([el, el.getAttribute("style")]);
        }
      });
      colourProbe.remove();
      // Read first, then write: a write between two reads would make the browser restyle the whole page each time.
      writes.forEach(function (w) { w[0].setProperty(w[1], w[2], w[3]); });
      shapes.forEach(function (shape) { shape[0].setAttribute("data-ds-turned", shape[1]); });
    }
    turned = on;
    root.classList.toggle("ds-turned", on);
    // A changed text colour decides again whether the page takes the dark canvas.
    applyTheme(chosen);
  }
  function giveShapesBack() {
    [].forEach.call(document.querySelectorAll("[data-ds-turned]"), function (el) {
      el.setAttribute("style", el.getAttribute("data-ds-turned"));
      el.removeAttribute("data-ds-turned");
    });
  }
  function turnRules(rules, writes) {
    for (var i = 0; i < rules.length; i++) {
      var rule = rules[i];
      if (rule.style && !turnedRules.has(rule.style)) turnStyle(rule.style, writes, matcher(rule.selectorText));
      if (rule.cssRules) turnRules(rule.cssRules, writes);
      else if (rule.styleSheet) try { turnRules(rule.styleSheet.cssRules, writes); } catch (e) { /* another origin */ }
    }
  }
  // The elements a rule draws, found only when a colour needs them.
  function matcher(selector) {
    var found = null;
    return function () {
      if (found) return found;
      try { found = selector ? [].slice.call(document.querySelectorAll(selector)) : []; } catch (e) { found = []; }
      return found;
    };
  }
  // A variable is read where the rule applies: a component may set its own.
  function resolveVariables(value, matches) {
    var scope = matches()[0] || root;
    for (var i = 0; i < 5 && /var\(/.test(value); i++) {
      value = value.replace(/var\(\s*(--[\w-]+)\s*(?:,((?:[^()]|\([^()]*\))*))?\)/g, function (_, name, fallback) {
        return getComputedStyle(scope).getPropertyValue(name).trim() || (fallback || "").trim();
      });
    }
    return value;
  }
  var SHAPES = "rect,circle,ellipse,polygon,polyline,path,line";
  // Text, or a group that holds text and no shape, whose text takes the group's fill.
  function isText(el) {
    return /^(text|tspan|textPath)$/.test(el.tagName) ||
      (el.tagName === "g" && !!el.querySelector("text") && !el.querySelector(SHAPES));
  }
  function isTextOrArrow(el) { return isText(el) || !!el.closest("marker"); }
  function turnStyle(style, writes, matches) {
    var own = {};
    TURNED_PROPS.forEach(function (prop) {
      var written = prop, value = style.getPropertyValue(prop);
      // A shorthand that names a variable leaves its longhands empty until the page is drawn.
      if (!value && prop === "background-color") value = style.getPropertyValue(written = "background");
      var rgb = value && colourOf(resolveVariables(value, matches));
      if (!rgb) return;
      var light = luma("rgb(" + rgb + ")"), to = null;
      var grey = Math.max.apply(null, rgb) - Math.min.apply(null, rgb) < 52;
      // Text drawn in a diagram sits on a shape of its own: light text stays light, and only text, arrowheads and
      // lines that are dark grey turn light. A dark shape carries light text of its own and stays.
      var textFill = prop === "fill" && matches().length > 0 && matches().every(isText);
      var lineFill = prop === "fill" && matches().length > 0 && matches().every(isTextOrArrow);
      if ((prop === "background-color" || prop === "fill") && light >= 160 && !textFill) {
        to = turnLightness(rgb, true);
      } else if (light < 128 && (prop === "color" || (grey && (prop === "stroke" || lineFill)))) {
        to = turnLightness(rgb, false);
      }
      if (!to) return;
      own[written] = [value, style.getPropertyPriority(written)];
      writes.push([style, prop, to, own[written][1]]);
    });
    // A light gradient behind turned text would leave that text light on light.
    var imageWritten = "background-image", image = style.getPropertyValue(imageWritten), lightStop = false;
    if (!image) image = style.getPropertyValue(imageWritten = "background");
    var gradient = image && resolveVariables(image, matches);
    if (!/gradient\(/.test(gradient)) gradient = "";
    // The shorthand's gradients only, without its position, size or repeat.
    if (gradient && imageWritten === "background") gradient = gradient.match(/[\w-]*gradient\(.*\)/)[0];
    var turnedImage = gradient && gradient.replace(GRADIENT_STOP, function (stop) {
      var rgb = /^url\(/i.test(stop) ? null : colourOf(stop);
      if (!rgb || luma("rgb(" + rgb + ")") < 160) return stop;
      lightStop = true;
      return turnLightness(rgb, true);
    });
    if (lightStop) {
      own[imageWritten] = [image, style.getPropertyPriority(imageWritten)];
      writes.push([style, "background-image", turnedImage, own[imageWritten][1]]);
    }
    turnedRules.set(style, own);
    return Object.keys(own).length > 0;
  }
  // [r, g, b] of a colour value as the page resolves it (its own variables included); none for one see-through.
  function colourOf(value) {
    if (/currentcolor|inherit|initial|unset|revert/i.test(value)) return null;
    // A background is not inherited: a variable that holds no colour leaves it see-through, never the parent's.
    colourProbe.style.backgroundColor = "";
    colourProbe.style.backgroundColor = value;
    var m = getComputedStyle(colourProbe).backgroundColor.match(/[\d.]+/g);
    if (!m || (m.length > 3 && +m[3] < 0.5)) return null;
    return [+m[0], +m[1], +m[2]];
  }
  // Lightness turned over, hue and saturation kept: a background to a dark one, text to a light one.
  function turnLightness(rgb, background) {
    var r = rgb[0] / 255, g = rgb[1] / 255, b = rgb[2] / 255;
    var max = Math.max(r, g, b), min = Math.min(r, g, b), l = (max + min) / 2, d = max - min, h = 0, s = 0;
    if (d) {
      s = d / (1 - Math.abs(2 * l - 1));
      h = max === r ? ((g - b) / d + 6) % 6 : max === g ? (b - r) / d + 2 : (r - g) / d + 4;
    }
    var to = background ? 0.07 + (1 - l) * 0.6 : 1 - l * 0.85;
    return "hsl(" + Math.round(h * 60) + " " + Math.round(s * 100) + "% " + Math.round(to * 100) + "%)";
  }

  function links() {
    [].forEach.call(document.querySelectorAll("a[href]"), function (a) {
      if (a.closest("#bridge-doc-nav,svg") || a.classList.contains("ds-ext")) return;
      var url;
      try { url = new URL(a.getAttribute("href"), location.href); } catch (e) { return; }
      if (!/^https?:$/.test(url.protocol)) return;
      if (url.host === location.host || /^(127\.0\.0\.1|localhost)(:|$)/.test(url.host)) return;
      a.classList.add("ds-ext");
      if (!a.title) a.title = url.host;
    });
  }

  // Long inline code may wrap at a space, after / and after a dot, and nowhere else: never inside a name such as
  // potential_issues or doc-style. A short one stays on one line.
  var LONG_CODE = 32;
  function codeBreaks() {
    [].forEach.call(document.querySelectorAll("code"), function (c) {
      if (c.closest("pre,svg,[data-ds-skip]") || c.children.length || c.classList.contains("ds-long")) return;
      var t = c.textContent;
      // A path breaks after / only, so a file keeps its extension; a dotted name after each dot. Each part is a span
      // that never wraps: wrapping text may otherwise break after any hyphen.
      var at = c.classList.contains("ds-path") || /\//.test(t) ? /(?<=\/|\s)(?=\S)/ : /(?<=\.|\s)(?=\S)/;
      var parts = t.split(at);
      // One long name may break only outside a table, where nothing else keeps it from stretching the page.
      if (t.length <= LONG_CODE || (parts.length < 2 && c.closest("table"))) return;
      c.textContent = "";
      parts.forEach(function (part, i) {
        var piece = document.createElement("span");
        // The first part keeps a path's icon on its line.
        piece.className = i ? "ds-seg" : "ds-seg ds-head";
        piece.textContent = part;
        if (i) c.appendChild(document.createElement("wbr"));
        c.appendChild(piece);
      });
      c.classList.add("ds-long");
    });
  }

  // A table or diagram wider than its column scrolls sideways in its own box; one that fits keeps a table's sticky
  // header.
  function wideTables() {
    [].forEach.call(document.querySelectorAll("table,svg"), function (t) {
      var box = t.parentElement;
      if (!box || t.closest("[data-ds-skip],#bridge-doc-nav") || (t.tagName !== "TABLE" && box.closest("svg"))) return;
      var cs = getComputedStyle(box);
      if (!box.classList.contains("ds-scroll") && !/auto|scroll/.test(cs.overflowX)) {
        if (outside(t, box) <= 1) return;
        var wrap = document.createElement("div");
        wrap.className = "ds-scroll";
        wrap.setAttribute("data-bridge-wrap", "");
        box.insertBefore(wrap, t);
        wrap.appendChild(t);
        box = wrap;
      }
      widen(box, t);
    });
  }
  // How far the block reaches past its box's content edge (its padding is not room for it).
  function outside(t, box) {
    var cs = getComputedStyle(box);
    return t.getBoundingClientRect().width - (box.clientWidth - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight));
  }
  // A table or diagram wider than its column grows past the container to the window's edges, to the right first, then
  // to the left, never under the side contents bar; only one wider than the window scrolls, inside its own box. A doc's
  // narrow column otherwise left empty space beside a scrolling table.
  function widen(box, t) {
    var table = t.tagName === "TABLE";
    [box, t].forEach(unwiden);
    var over = outside(t, box);
    if (over <= 1 || getComputedStyle(box).direction === "rtl") return;
    // A body that reaches a window edge has the column's edge at its padding there; a centred one leaves the gutter.
    var bs = getComputedStyle(document.body), bb = document.body.getBoundingClientRect();
    var padL = parseFloat(bs.paddingLeft) || GUTTER, padR = parseFloat(bs.paddingRight) || GUTTER;
    var r = box.getBoundingClientRect();
    var lo = bb.left <= 1 ? Math.min(GUTTER, padL) : GUTTER;
    var hi = root.clientWidth - (bb.right >= root.clientWidth - 1 ? Math.min(GUTTER, padR) : GUTTER);
    var nav = document.getElementById("bridge-doc-nav");
    if (nav && nav.classList.contains("bdn-side")) lo = Math.max(lo, nav.getBoundingClientRect().right + GUTTER);
    // Never past an ancestor that clips or scrolls: the table would be cut off or scroll twice.
    for (var a = box.parentElement; a && a !== document.body && a !== root; a = a.parentElement) {
      if (getComputedStyle(a).overflowX !== "visible") {
        var ar = a.getBoundingClientRect();
        lo = Math.max(lo, ar.left);
        hi = Math.min(hi, ar.left + a.clientWidth);
      }
    }
    var width = Math.min(Math.ceil(r.width + over), Math.floor(hi - Math.min(lo, r.left)));
    if (width <= r.width + 1) return;
    var shift = Math.max(0, Math.min(r.left - lo, r.left + width - hi));
    [box, t].forEach(function (el) { el.setAttribute("data-ds-widened", el.getAttribute("style") || ""); });
    box.style.maxWidth = "none";
    box.style.boxSizing = "border-box";
    box.style.width = width + "px";
    if (shift > 0) box.style.marginLeft = (parseFloat(getComputedStyle(box).marginLeft) || 0) - Math.ceil(shift) + "px";
    if (table) t.style.width = "100%";
  }
  // The element's own inline style back, as it was before it was widened.
  function unwiden(el) {
    if (!el.hasAttribute("data-ds-widened")) return;
    var own = el.getAttribute("data-ds-widened");
    if (own) el.setAttribute("style", own); else el.removeAttribute("style");
    el.removeAttribute("data-ds-widened");
  }
  var GUTTER = 24;

  var PATH = /^(?:[\w.@~-]+\/)+(?:[\w@-][\w.@-]*\.\w{1,5}(?::\d+(?:[-–]\d+)?)?)?$|^[\w.-]+\.(?:py|ts|tsx|js|jsx|mjs|json|ya?ml|toml|md|html|css|sh|sql|txt|cfg|ini|lock|tf|go|rs)(?::\d+(?:[-–]\d+)?)?$|^:\d+(?:[-–]\d+)?$/;
  var IDENT = /^[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*(?:\(\.{0,3}\))?$/;
  function inlineCode() {
    [].forEach.call(document.querySelectorAll("code"), function (c) {
      if (c.closest("pre,svg,.ds-band,.band") || c.children.length || c.classList.contains("ds-path") || c.classList.contains("ds-ident")) return;
      var t = c.textContent.trim();
      if ((PATH.test(t) && !/^\//.test(t)) || /^(~|\/(home|Users|tmp|var|etc|opt|private))\/\S+$/.test(t) || (/^\/\S+\.\w{1,5}$/.test(t) && PATH.test(t.slice(1))))
        c.classList.add("ds-path");
      else if (IDENT.test(t) && (/[_.(]|[a-z][A-Z]/.test(t) || /^[A-Z][A-Z0-9_]{2,}$/.test(t))) c.classList.add("ds-ident");
    });
  }

  var KINDS = { "from code": "from-code", "reproduced": "reproduced", "observed": "observed", "not verified": "not-verified",
    "unverified": "not-verified", "decided": "decided", "deferred": "deferred", "accepted": "accepted",
    "needs decision": "needs-decision", "needs-decision": "needs-decision", "fixed here": "fixed-here", "fixed-here": "fixed-here" };
  var WORDS = /\b(FROM CODE|REPRODUCED|OBSERVED|NOT VERIFIED|UNVERIFIED)\b/g;
  function chip(el, kind) { el.classList.add("ds-chip", "ds-" + kind); }
  function chips() {
    // Elements authors already made into a label: .mark (review-doc spec), .tag, or a small element holding only the word.
    [].forEach.call(document.querySelectorAll(".mark,.tag,span,small,em,i,b,strong"), function (el) {
      if (el.classList.contains("ds-chip") || el.children.length || el.closest("svg,pre,#bridge-doc-nav,h1,h2,h3")) return;
      var kind = KINDS[el.textContent.trim().toLowerCase()];
      if (!kind && el.classList.contains("mark")) kind = Object.keys(KINDS).map(function (k) { return KINDS[k]; })
        .filter(function (k) { return el.classList.contains(k); })[0];
      var labelled = el.classList.contains("mark") || el.classList.contains("tag") || /^[A-Z ]+$/.test(el.textContent.trim());
      if (kind && labelled) chip(el, kind);
    });
    // The bare words in running text, upper case only, so prose ("we observed") stays prose.
    var walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, {
      acceptNode: function (n) {
        if (!WORDS.test(n.nodeValue)) return NodeFilter.FILTER_REJECT;
        WORDS.lastIndex = 0;
        return n.parentElement.closest(SKIP + ",h1,h2,h3,a,button") ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT;
      }
    });
    var found = [];
    while (walker.nextNode()) found.push(walker.currentNode);
    found.forEach(function (n) {
      var frag = document.createDocumentFragment(), text = n.nodeValue, at = 0, m;
      WORDS.lastIndex = 0;
      while ((m = WORDS.exec(text))) {
        frag.appendChild(document.createTextNode(text.slice(at, m.index)));
        var s = document.createElement("span");
        s.textContent = m[1];
        chip(s, KINDS[m[1].toLowerCase()]);
        frag.appendChild(s);
        at = m.index + m[1].length;
      }
      frag.appendChild(document.createTextNode(text.slice(at)));
      n.parentNode.replaceChild(frag, n);
    });
  }

  var CALLOUT = /^(risk|warning|caution|danger|decision|decided|recommendation|my pick|note|tip|important|difference from main|fixed|done)\b/i;
  var CALLOUT_KIND = { risk: "risk", warning: "risk", caution: "risk", danger: "risk", decision: "decision",
    decided: "decision", recommendation: "decision", "my pick": "decision", fixed: "ok", done: "ok" };
  function callouts() {
    [].forEach.call(document.querySelectorAll(".callout,.box"), function (el) {
      if (el.closest("svg,.mermaid,figure,.flow")) return;
      var cs = getComputedStyle(el);
      if (!clear(cs.backgroundColor) || (cs.backgroundImage && cs.backgroundImage !== "none")) return;
      el.classList.add("ds-callout");
      ["risk", "decision", "ok", "warn", "info"].forEach(function (k) { if (el.classList.contains(k)) el.classList.add("ds-" + k); });
    });
    [].forEach.call(document.querySelectorAll("p,blockquote>p:first-child"), function (p) {
      if (p.closest("li,td,th,summary,svg,.ds-callout,#bridge-doc-nav")) return;
      var first = p.firstElementChild, lead = p.firstChild;
      while (lead && lead.nodeType === 3 && !lead.nodeValue.trim()) lead = lead.nextSibling;
      if (!first || first !== lead || !/^(B|STRONG)$/.test(first.tagName)) return;
      var m = first.textContent.trim().match(CALLOUT);
      if (!m) return;
      var box = p.parentElement.tagName === "BLOCKQUOTE" ? p.parentElement : p;
      box.classList.add("ds-callout");
      var kind = CALLOUT_KIND[m[1].toLowerCase()];
      if (kind) box.classList.add("ds-" + kind);
    });
  }

  function guess(text) {
    var lines = text.split("\n"), first = lines[0];
    var marked = lines.filter(function (l) { return /^[+-](?![+-]{2} )/.test(l); }).length;
    if (/^(diff --git|@@ |--- |\+\+\+ )/m.test(text) || (marked >= 2 && lines.every(function (l) { return /^[+\- ]|^$/.test(l); })))
      return "diff";
    if (/^\s*(#|\/\/)\s*\S+\.py\b/.test(first)) return "python";
    if (/^\s*\/\/\s*\S+\.tsx?\b/.test(first)) return "typescript";
    if (/^\s*(async def |def |class \w+[:(]|from [\w.]+ import |import [\w.]+$|@[\w.]+(\(|$))/m.test(text) ||
      /^\w+ = [\w.]+\($/m.test(text)) return "python";
    if (/^\s*[\[{]/.test(text)) { try { JSON.parse(text); return "json"; } catch (e) { /* not JSON */ } }
    if (/^\s*\$ |^\s*(git|gh|npm|npx|bridge|kubectl|helm|curl|cd|python3?|uv|aws|docker|pytest) /m.test(first)) return "bash";
    return null;
  }

  function blocks() {
    var list = [].filter.call(document.querySelectorAll("pre"), function (pre) {
      return !pre.closest("svg,[data-ds-skip]") && !pre.classList.contains("mermaid") && !pre.hasAttribute("data-ds-lang");
    });
    if (!list.length) return;
    load(function (hljs) {
      list.forEach(function (pre) {
        var code = pre.querySelector(":scope>code") || pre;
        if (code.children.length || /\bno-?highlight\b/.test(code.className + " " + pre.className)) return;
        var named = (code.className + " " + pre.className).match(/\b(?:language|lang)-([\w+-]+)/);
        var text = code.textContent, lang = named && hljs.getLanguage(named[1]) ? named[1] : guess(text), result;
        try {
          result = lang ? hljs.highlight(text, { language: lang, ignoreIllegals: true }) : hljs.highlightAuto(text, AUTO);
        } catch (e) { return; }
        if (!result.language || (!lang && result.relevance < 3)) return;
        code.innerHTML = result.value;
        var name = result.language;
        pre.setAttribute("data-ds-lang", LABEL[name] || name);
        if (name === "diff") pre.classList.add("ds-diff");
      });
    });
  }

  function load(then) {
    if (window.hljs) return then(window.hljs);
    var s = document.createElement("script");
    s.src = HLJS;
    s.integrity = HLJS_SRI;
    s.crossOrigin = "anonymous";
    s.setAttribute("data-bridge-added", "highlighter");
    // Offline or blocked: code stays readable, just not coloured.
    s.onload = function () { if (window.hljs) then(window.hljs); };
    document.head.appendChild(s);
  }

  // Boxes drawn by a border get a background instead; a border-bottom underline under inline text becomes a dotted
  // text underline. The CSS removes every border; this reads them with that rule lifted, in one style pass.
  var BOXLESS = /^(TABLE|THEAD|TBODY|TFOOT|TR|TD|TH|PRE|IMG|IFRAME|VIDEO|CANVAS|INPUT|SELECT|TEXTAREA|HR|BUTTON)$/;
  function opaque(c) { return !clear(c); }
  function luma(c) { var m = c.match(/[\d.]+/g) || [255, 255, 255]; return 0.2126 * m[0] + 0.7152 * m[1] + 0.0722 * m[2]; }
  function behind(el) {
    for (var p = el.parentElement; p; p = p.parentElement) {
      var bg = getComputedStyle(p).backgroundColor;
      if (opaque(bg)) return bg;
    }
    return getComputedStyle(root).backgroundColor;
  }
  function borders() {
    root.classList.add("ds-measure");
    var all = document.body.getElementsByTagName("*"), tint = [], under = [], keep = [];
    for (var i = 0; i < all.length; i++) {
      var el = all[i];
      if (!(el instanceof HTMLElement) || BOXLESS.test(el.tagName) ||
        el.closest("svg,table,#bridge-doc-nav,#bdv-pop,[data-ds-skip]")) continue;
      var cs = getComputedStyle(el), on = ["Top", "Right", "Bottom", "Left"].map(function (s) {
        return cs["border" + s + "Style"] !== "none" && parseFloat(cs["border" + s + "Width"]) > 0;
      });
      if (!(on[0] || on[1] || on[2] || on[3])) continue;
      // An empty element drawn by its borders (a CSS triangle, a connector line) is a picture, not a frame.
      if (!el.firstElementChild && !el.textContent.trim()) keep.push(el);
      else if (on[0] && on[1] && on[2] && on[3]) {
        if (!opaque(cs.backgroundColor) || Math.abs(luma(cs.backgroundColor) - luma(behind(el))) < 10) tint.push(el);
      } else if (on[2] && !on[0] && !on[1] && !on[3] && cs.display === "inline") under.push(el);
    }
    root.classList.remove("ds-measure");
    tint.forEach(function (el) { el.classList.add("ds-tint"); });
    under.forEach(function (el) { el.classList.add("ds-under"); });
    keep.forEach(function (el) { el.classList.add("ds-keep"); });
  }

  // A doc that numbers its own h2s keeps its numbers, without a badge counting beside them.
  function ownNumbers() {
    var own = [].some.call(document.querySelectorAll("h2"), function (h) {
      return /^\s*(\d{1,3}|[IVX]{1,5})[.):]\s/.test(h.textContent) || !!h.querySelector(".ds-num,.num");
    });
    root.classList.toggle("ds-own-num", own);
  }

  function stickyTop() {
    var nav = document.getElementById("bridge-doc-nav");
    // The side bar is fixed too, but full height: only a bar across the top covers table headers.
    var top = nav && /sticky|fixed/.test(getComputedStyle(nav).position) && nav.offsetWidth > root.clientWidth / 2;
    root.style.setProperty("--ds-sticky-top", top ? nav.offsetHeight + "px" : "0px");
  }

  // A body whose own margins are both zero (a reset) would sit at the window's left edge once the container is
  // narrower than the window: it is centred. Margins a page set to make room for something are left alone.
  function centre() {
    var b = document.body, cs = getComputedStyle(b);
    if (parseFloat(cs.marginLeft) === 0 && parseFloat(cs.marginRight) === 0 && b.offsetWidth < root.clientWidth - 1)
      b.classList.add("ds-center");
  }

  // Fields: Expand all and Collapse all, and one open field per card. Expanding drops the shared names first, as a
  // shared name keeps only one open. A section with a script of its own does this itself.
  function fields() {
    document.querySelectorAll("section.fields").forEach(function (section, s) {
      if (section.querySelector("script")) return;
      section.querySelectorAll("details.fields-group").forEach(function (group, g) {
        group.querySelectorAll("details.field").forEach(function (d) { if (!d.name || d.name.indexOf("ds-fields-") === 0) d.name = "ds-fields-" + s + "-" + g; });
      });
      var tools = section.querySelector(".fields-tools");
      if (!tools) {
        tools = document.createElement("span");
        tools.className = "fields-tools";
        tools.setAttribute("data-bridge-added", "fields");
        tools.innerHTML = '<button type="button" data-fields-all="open">Expand all</button>' +
          '<button type="button" data-fields-all="close">Collapse all</button>';
        var legend = section.querySelector(".fields-legend");
        if (!legend) {
          legend = document.createElement("div");
          legend.className = "fields-legend";
          legend.setAttribute("data-bridge-added", "fields");
          section.insertBefore(legend, section.firstChild);
        }
        legend.appendChild(tools);
      }
      tools.hidden = false;
      function setAll(open) {
        section.querySelectorAll("details.field").forEach(function (d) {
          if (open && d.name) { d.dataset.name = d.name; d.removeAttribute("name"); }
          d.open = open;
          if (!open && d.dataset.name) d.name = d.dataset.name;
        });
        if (open) section.querySelectorAll("details.fields-group").forEach(function (g) { g.open = true; });
      }
      tools.addEventListener("click", function (e) {
        var b = e.target.closest("[data-fields-all]");
        if (b) setAll(b.getAttribute("data-fields-all") === "open");
      });
      window.addEventListener("beforeprint", function () { setAll(true); });
    });
  }

  function start() {
    // A copy saved from the browser while dark holds its turned shapes and mark, and also the mark that ends start.
    giveShapesBack();
    root.classList.remove("ds-turned");
    if (root.hasAttribute("data-ds-done")) return;
    root.setAttribute("data-ds-done", "");
    applyTheme(chosen);
    centre(); theme(); borders(); ownNumbers(); links(); inlineCode(); codeBreaks(); chips(); callouts(); blocks(); stickyTop();
    wideTables(); themeSwitch(); fields();
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start); else start();
  // Stylesheets that arrived after the first pass get the chosen theme too.
  window.addEventListener("load", function () { applyTheme(chosen); theme(); stickyTop(); });
  window.addEventListener("resize", function () { stickyTop(); wideTables(); });
  // A table in a closed fold has no width until the fold opens.
  window.addEventListener("toggle", function () { wideTables(); }, true);
  // A diagram drawn after load (Mermaid) brings a stylesheet of its own, which a turned page turns too.
  function bringsStyle(node) {
    return node.nodeName.toLowerCase() === "style" || !!(node.querySelector && node.querySelector("style"));
  }
  if (window.MutationObserver) new MutationObserver(function (changes) {
    if (turned && changes.some(function (c) { return [].some.call(c.addedNodes, bringsStyle); })) turnColours(true);
  }).observe(root, { childList: true, subtree: true });
  window.addEventListener("storage", function (e) {
    if (e.key === THEME_KEY) switchTheme(knownTheme(e.newValue));
  });
  var dark = window.matchMedia && matchMedia("(prefers-color-scheme: dark)");
  if (dark && dark.addEventListener) dark.addEventListener("change", function () { setTimeout(theme, 0); });
})();
