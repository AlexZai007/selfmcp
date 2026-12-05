// Notes graph (ADR 0097, redrawn in ADR 0099): a live force layout on a canvas, in the
// spirit of Obsidian. Self-hosted, no library, CSP-safe (no inline code or styles).
// Hover a note: its neighbours stay lit, the rest dims. Click: the note opens in the side
// panel. Double click: the note page. Wheel or pinch zooms around the cursor, dragging the
// background pans, dragging a note moves it. Colours by top folder, size by link count,
// labels fade in as you zoom. No wording here: texts come from data attributes.
(function () {
  "use strict";

  var PALETTE = 8;

  function enc(path) { return path.split("/").map(encodeURIComponent).join("/"); }
  function clamp(v, a, b) { return Math.max(a, Math.min(b, v)); }

  function Graph(canvas, data) {
    var self = this;
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    this.nodes = data.nodes.map(function (d, i) {
      var a = i * 2.399963, r = 10 * Math.sqrt(i + 1);  // sunflower start: no overlaps
      return { id: d.id, label: d.label, group: d.group % PALETTE, x: r * Math.cos(a),
               y: r * Math.sin(a), vx: 0, vy: 0, deg: 0, fixed: false };
    });
    this.links = data.links;
    this.adj = this.nodes.map(function () { return []; });
    this.links.forEach(function (l) {
      self.nodes[l[0]].deg++; self.nodes[l[1]].deg++;
      self.adj[l[0]].push(l[1]); self.adj[l[1]].push(l[0]);
    });
    this.nodes.forEach(function (n) { n.r = 3.5 + Math.min(10, Math.sqrt(n.deg) * 1.8); });
    this.byId = {};
    this.nodes.forEach(function (n, i) { self.byId[n.id] = i; });
    this.k = 1; this.tx = 0; this.ty = 0;
    this.alpha = 1;
    this.hover = -1; this.selected = -1; this.matches = null;
    this.dirty = true;
    this.colors();
    this.resize();
    this.bind();
    // settle a little before the first frame so it does not explode on screen
    for (var i = 0; i < 60; i++) this.tick();
    this.fit(false);
    this.loop();
  }

  Graph.prototype.colors = function () {
    var cs = getComputedStyle(this.canvas);
    var get = function (n, d) { return (cs.getPropertyValue(n) || d).trim() || d; };
    this.col = { line: get("--line", "#ddd"), ink: get("--ink", "#222"),
                 muted: get("--muted", "#777"), bg: get("--bg", "#fff"),
                 accent: get("--accent", "#2563eb"), g: [] };
    for (var i = 0; i < PALETTE; i++) this.col.g.push(get("--g" + i, "#888"));
    this.dirty = true;
  };

  Graph.prototype.resize = function () {
    var r = this.canvas.getBoundingClientRect(), dpr = window.devicePixelRatio || 1;
    this.w = Math.max(1, r.width); this.h = Math.max(1, r.height); this.dpr = dpr;
    this.canvas.width = Math.round(this.w * dpr); this.canvas.height = Math.round(this.h * dpr);
    this.dirty = true;
  };

  // ---- physics: grid-limited repulsion (n log n-ish), springs on links, weak centring
  Graph.prototype.tick = function () {
    var nodes = this.nodes, n = nodes.length, a = this.alpha, C = 90, grid = {};
    var i, j, p, q, dx, dy, d2, f, key;
    for (i = 0; i < n; i++) {
      p = nodes[i];
      key = Math.floor(p.x / C) + ":" + Math.floor(p.y / C);
      (grid[key] || (grid[key] = [])).push(i);
    }
    for (i = 0; i < n; i++) {
      p = nodes[i];
      var cx = Math.floor(p.x / C), cy = Math.floor(p.y / C);
      for (var gx = cx - 1; gx <= cx + 1; gx++) {
        for (var gy = cy - 1; gy <= cy + 1; gy++) {
          var cell = grid[gx + ":" + gy];
          if (!cell) continue;
          for (j = 0; j < cell.length; j++) {
            if (cell[j] <= i) continue;
            q = nodes[cell[j]]; dx = p.x - q.x; dy = p.y - q.y;
            d2 = dx * dx + dy * dy + 0.01;
            if (d2 > C * C) continue;
            f = 900 * a / d2;
            p.vx += dx * f; p.vy += dy * f; q.vx -= dx * f; q.vy -= dy * f;
          }
        }
      }
      p.vx -= p.x * 0.008 * a; p.vy -= p.y * 0.008 * a;
    }
    this.links.forEach(function (l) {
      var s = nodes[l[0]], t = nodes[l[1]];
      dx = t.x - s.x; dy = t.y - s.y;
      var dist = Math.sqrt(dx * dx + dy * dy) + 0.01;
      f = (dist - 40) * 0.08 * a / dist;
      s.vx += dx * f; s.vy += dy * f; t.vx -= dx * f; t.vy -= dy * f;
    });
    for (i = 0; i < n; i++) {
      p = nodes[i];
      if (p.fixed) { p.vx = p.vy = 0; continue; }
      p.vx *= 0.6; p.vy *= 0.6;
      var v = Math.sqrt(p.vx * p.vx + p.vy * p.vy);
      if (v > 30) { p.vx *= 30 / v; p.vy *= 30 / v; }
      p.x += p.vx; p.y += p.vy;
    }
    this.alpha = Math.max(0, this.alpha * 0.985);
  };

  Graph.prototype.loop = function () {
    var self = this;
    function frame() {
      if (self.alpha > 0.004) { self.tick(); self.dirty = true; }
      if (self.anim) self.step();
      if (self.dirty) { self.draw(); self.dirty = false; }
      requestAnimationFrame(frame);
    }
    requestAnimationFrame(frame);
  };

  Graph.prototype.reheat = function (to) { this.alpha = Math.max(this.alpha, to); };

  // ---- view
  Graph.prototype.toWorld = function (sx, sy) {
    return { x: (sx - this.tx) / this.k, y: (sy - this.ty) / this.k };
  };

  Graph.prototype.fit = function (animate) {
    var nodes = this.nodes;
    if (!nodes.length) return;
    var minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    nodes.forEach(function (n) {
      minX = Math.min(minX, n.x); maxX = Math.max(maxX, n.x);
      minY = Math.min(minY, n.y); maxY = Math.max(maxY, n.y);
    });
    var pad = 60, k = clamp(Math.min(this.w / (maxX - minX + pad * 2),
                                     this.h / (maxY - minY + pad * 2)), 0.08, 2.5);
    this.go(k, this.w / 2 - (minX + maxX) / 2 * k, this.h / 2 - (minY + maxY) / 2 * k, animate);
  };

  Graph.prototype.center = function (i) {
    var n = this.nodes[i], k = Math.max(this.k, 1.4);
    this.go(k, this.w / 2 - n.x * k, this.h / 2 - n.y * k, true);
  };

  Graph.prototype.go = function (k, tx, ty, animate) {
    if (!animate || matchMedia("(prefers-reduced-motion: reduce)").matches) {
      this.k = k; this.tx = tx; this.ty = ty; this.anim = null; this.dirty = true; return;
    }
    this.anim = { from: [this.k, this.tx, this.ty], to: [k, tx, ty], t0: performance.now() };
  };

  Graph.prototype.step = function () {
    var a = this.anim, t = clamp((performance.now() - a.t0) / 320, 0, 1);
    var e = 1 - Math.pow(1 - t, 3);
    this.k = a.from[0] + (a.to[0] - a.from[0]) * e;
    this.tx = a.from[1] + (a.to[1] - a.from[1]) * e;
    this.ty = a.from[2] + (a.to[2] - a.from[2]) * e;
    if (t >= 1) this.anim = null;
    this.dirty = true;
  };

  Graph.prototype.zoomAt = function (sx, sy, factor) {
    var k = clamp(this.k * factor, 0.05, 6), w = this.toWorld(sx, sy);
    this.anim = null;
    this.k = k; this.tx = sx - w.x * k; this.ty = sy - w.y * k; this.dirty = true;
  };

  Graph.prototype.hit = function (sx, sy) {
    var w = this.toWorld(sx, sy), best = -1, bestD = Infinity, slack = 4 / this.k;
    for (var i = 0; i < this.nodes.length; i++) {
      var n = this.nodes[i], dx = n.x - w.x, dy = n.y - w.y, d = dx * dx + dy * dy;
      var r = n.r + slack;
      if (d < r * r && d < bestD) { best = i; bestD = d; }
    }
    return best;
  };

  // ---- drawing
  Graph.prototype.lit = function () {
    var focus = this.hover >= 0 ? this.hover : this.selected;
    if (focus < 0) return null;
    var set = {};
    set[focus] = 2;
    this.adj[focus].forEach(function (j) { set[j] = 1; });
    return set;
  };

  Graph.prototype.draw = function () {
    var ctx = this.ctx, c = this.col, nodes = this.nodes, k = this.k, self = this;
    var lit = this.lit(), m = this.matches;
    ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
    ctx.clearRect(0, 0, this.w, this.h);
    ctx.setTransform(this.dpr * k, 0, 0, this.dpr * k, this.dpr * this.tx, this.dpr * this.ty);
    // links
    ctx.lineWidth = 1 / k;
    ctx.strokeStyle = c.line;
    ctx.globalAlpha = lit || m ? 0.35 : 1;
    ctx.beginPath();
    this.links.forEach(function (l) {
      if (lit && (lit[l[0]] === 2 || lit[l[1]] === 2)) return;
      var a = nodes[l[0]], b = nodes[l[1]];
      ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y);
    });
    ctx.stroke();
    if (lit) {
      ctx.globalAlpha = 1; ctx.strokeStyle = c.accent; ctx.lineWidth = 1.6 / k;
      ctx.beginPath();
      this.links.forEach(function (l) {
        if (lit[l[0]] !== 2 && lit[l[1]] !== 2) return;
        var a = nodes[l[0]], b = nodes[l[1]];
        ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y);
      });
      ctx.stroke();
    }
    // nodes
    nodes.forEach(function (n, i) {
      var on = lit ? lit[i] : (m ? m[i] : 1);
      ctx.globalAlpha = on ? 1 : 0.15;
      ctx.fillStyle = c.g[n.group];
      ctx.beginPath(); ctx.arc(n.x, n.y, n.r, 0, 6.2832); ctx.fill();
      if (i === self.selected || (lit && lit[i] === 2)) {
        ctx.lineWidth = 2 / k; ctx.strokeStyle = c.ink; ctx.stroke();
      }
    });
    // labels: fade in with zoom; always for the lit ones and search hits
    var fade = clamp((k - 0.7) / 0.6, 0, 1), size = 12 / k;
    ctx.font = "500 " + size + "px -apple-system,BlinkMacSystemFont,system-ui,sans-serif";
    ctx.textAlign = "center"; ctx.textBaseline = "top";
    nodes.forEach(function (n, i) {
      var strong = (lit && lit[i]) || (m && m[i]) || i === self.selected;
      var a = strong ? 1 : (lit || m ? fade * 0.15 : fade * (n.deg > 3 ? 1 : 0.75));
      if (a < 0.05) return;
      ctx.globalAlpha = a;
      if (strong) {  // a halo in the background colour keeps crossing labels readable
        ctx.lineWidth = 3 / k; ctx.strokeStyle = c.bg;
        ctx.strokeText(n.label, n.x, n.y + n.r + 3 / k);
      }
      ctx.fillStyle = strong ? c.ink : c.muted;
      ctx.fillText(n.label, n.x, n.y + n.r + 3 / k);
    });
    ctx.globalAlpha = 1;
  };

  // ---- input
  Graph.prototype.bind = function () {
    var self = this, cv = this.canvas, drag = null, pointers = {}, pinch = null;
    function pos(ev) {
      var r = cv.getBoundingClientRect();
      return { x: ev.clientX - r.left, y: ev.clientY - r.top };
    }
    cv.addEventListener("wheel", function (ev) {
      ev.preventDefault();
      var p = pos(ev), dy = ev.deltaMode === 1 ? ev.deltaY * 16 : ev.deltaY;
      self.zoomAt(p.x, p.y, Math.exp(-dy * (ev.ctrlKey ? 0.01 : 0.0018)));
    }, { passive: false });
    cv.addEventListener("pointerdown", function (ev) {
      var p = pos(ev);
      pointers[ev.pointerId] = p;
      cv.setPointerCapture(ev.pointerId);
      var ids = Object.keys(pointers);
      if (ids.length === 2) {
        var a = pointers[ids[0]], b = pointers[ids[1]];
        pinch = { d: Math.hypot(a.x - b.x, a.y - b.y) }; drag = null; return;
      }
      var i = self.hit(p.x, p.y);
      drag = { x: p.x, y: p.y, node: i, moved: false };
      if (i >= 0) { self.nodes[i].fixed = true; }
    });
    cv.addEventListener("pointermove", function (ev) {
      var p = pos(ev);
      if (pointers[ev.pointerId]) pointers[ev.pointerId] = p;
      if (pinch) {
        var ids = Object.keys(pointers);
        if (ids.length === 2) {
          var a = pointers[ids[0]], b = pointers[ids[1]], d = Math.hypot(a.x - b.x, a.y - b.y);
          self.zoomAt((a.x + b.x) / 2, (a.y + b.y) / 2, d / pinch.d); pinch.d = d;
        }
        return;
      }
      if (drag) {
        if (Math.abs(p.x - drag.x) + Math.abs(p.y - drag.y) > 3) drag.moved = true;
        if (!drag.moved) return;
        if (drag.node >= 0) {
          var w = self.toWorld(p.x, p.y), n = self.nodes[drag.node];
          n.x = w.x; n.y = w.y; self.reheat(0.25);
        } else {
          self.tx += p.x - drag.x; self.ty += p.y - drag.y; drag.x = p.x; drag.y = p.y;
          self.anim = null;
        }
        self.dirty = true;
        return;
      }
      var h = self.hit(p.x, p.y);
      if (h !== self.hover) { self.setHover(h); }
    });
    function up(ev) {
      delete pointers[ev.pointerId];
      if (pinch) { if (Object.keys(pointers).length < 2) pinch = null; return; }
      if (!drag) return;
      if (drag.node >= 0) self.nodes[drag.node].fixed = false;
      if (!drag.moved) self.select(drag.node, true);
      drag = null;
    }
    cv.addEventListener("pointerup", up);
    cv.addEventListener("pointercancel", up);
    cv.addEventListener("pointerleave", function () { if (!drag) self.setHover(-1); });
    cv.addEventListener("dblclick", function (ev) {
      var p = pos(ev), i = self.hit(p.x, p.y);
      if (i >= 0) window.location.href = "/notes/view/" + enc(self.nodes[i].id);
    });
    if (window.ResizeObserver) {
      new ResizeObserver(function () { self.resize(); }).observe(cv);
    }
    window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", function () {
      self.colors();
    });
  };

  Graph.prototype.setHover = function (i) {
    this.hover = i;
    this.canvas.classList.toggle("on-node", i >= 0);
    this.dirty = true;
    if (this.onhover) this.onhover(i);
  };

  Graph.prototype.select = function (i, fromCanvas) {
    this.selected = i;
    this.dirty = true;
    if (this.onselect) this.onselect(i, fromCanvas);
  };

  Graph.prototype.search = function (q) {
    q = q.trim().toLowerCase();
    if (!q) { this.matches = null; this.dirty = true; return -1; }
    var m = {}, first = -1;
    this.nodes.forEach(function (n, i) {
      if (n.id.toLowerCase().indexOf(q) >= 0) { m[i] = 1; if (first < 0) first = i; }
    });
    this.matches = m; this.dirty = true;
    return first;
  };

  // ---- the page around the canvas: file tree, legend, side panel
  function tree(box, g) {
    var root = { dirs: {}, files: [] };
    g.nodes.forEach(function (n, i) {
      var parts = n.id.split("/"), at = root;
      for (var j = 0; j < parts.length - 1; j++) {
        at = at.dirs[parts[j]] || (at.dirs[parts[j]] = { dirs: {}, files: [] });
      }
      at.files.push(i);
    });
    var links = {};
    function render(node, into) {
      Object.keys(node.dirs).sort().forEach(function (name) {
        var d = document.createElement("details"), s = document.createElement("summary");
        d.open = true; s.textContent = name; d.appendChild(s);
        render(node.dirs[name], d); into.appendChild(d);
      });
      node.files.sort(function (a, b) {
        return g.nodes[a].label.localeCompare(g.nodes[b].label);
      }).forEach(function (i) {
        var a = document.createElement("a"), dot = document.createElement("span");
        a.href = "/notes/view/" + enc(g.nodes[i].id);
        a.dataset.path = g.nodes[i].id;
        dot.className = "gdot g" + g.nodes[i].group;
        a.appendChild(dot); a.appendChild(document.createTextNode(g.nodes[i].label));
        a.addEventListener("click", function (ev) {
          if (ev.metaKey || ev.ctrlKey || ev.shiftKey) return;
          ev.preventDefault(); g.select(i, false); g.center(i);
        });
        a.addEventListener("mouseenter", function () { g.hover = i; g.dirty = true; });
        a.addEventListener("mouseleave", function () { g.hover = -1; g.dirty = true; });
        links[i] = a; into.appendChild(a);
      });
    }
    render(root, box);
    return links;
  }

  function legend(box, groups) {
    groups.forEach(function (name, i) {
      var s = document.createElement("span"), dot = document.createElement("span");
      dot.className = "gdot g" + i;
      s.appendChild(dot);
      s.appendChild(document.createTextNode(name || box.dataset.root));
      box.appendChild(s);
    });
  }

  function peek(path, panel, body, app) {
    panel.hidden = false;
    app.classList.add("peeking");
    fetch("/notes/peek/" + enc(path), { credentials: "same-origin" }).then(function (r) {
      if (!r.ok) throw new Error(String(r.status));
      return r.text();
    }).then(function (html) {
      // the fragment is our own server-rendered, sanitized page part
      var doc = new DOMParser().parseFromString(html, "text/html");
      body.replaceChildren.apply(body, Array.prototype.slice.call(doc.body.childNodes));
      body.scrollTop = 0;
      body.dataset.path = path;
    }).catch(function () {
      var p = document.createElement("p");
      p.className = "err"; p.textContent = body.dataset.failed;
      body.replaceChildren(p);
    });
  }

  function init() {
    var cv = document.getElementById("graph"), status = document.getElementById("graph-status");
    if (!cv || !status) return;
    var app = document.getElementById("graph-app"), panel = document.getElementById("graph-peek");
    var body = document.getElementById("graph-peek-body");
    fetch(cv.dataset.src, { credentials: "same-origin" }).then(function (r) {
      if (!r.ok) throw new Error(String(r.status));
      return r.json();
    }).then(function (data) {
      if (!data.nodes.length) { status.textContent = status.dataset.empty; return; }
      status.textContent = data.truncated ? status.dataset.truncated : "";
      status.hidden = !data.truncated;
      var g = new Graph(cv, data), files = tree(document.getElementById("graph-files"), g);
      legend(document.getElementById("graph-legend"), data.groups || []);
      var current = null;
      g.onselect = function (i) {
        if (current) current.removeAttribute("aria-current");
        current = files[i] || null;
        if (i < 0) { panel.hidden = true; app.classList.remove("peeking"); return; }
        if (current) { current.setAttribute("aria-current", "true"); current.scrollIntoView({ block: "nearest" }); }
        peek(g.nodes[i].id, panel, body, app);
      };
      body.addEventListener("click", function (ev) {
        var a = ev.target.closest("a[data-peek]");
        if (!a || ev.metaKey || ev.ctrlKey) return;
        var i = g.byId[a.dataset.peek];
        if (i === undefined) return;
        ev.preventDefault(); g.select(i, false); g.center(i);
      });
      document.getElementById("graph-close").addEventListener("click", function () {
        g.select(-1, false);
      });
      document.getElementById("graph-fit").addEventListener("click", function () {
        g.fit(true);
      });
      var search = document.getElementById("graph-search");
      search.addEventListener("input", function () {
        var q = search.value.trim().toLowerCase();
        g.search(q);
        Object.keys(files).forEach(function (i) {
          files[i].hidden = !!q && g.nodes[i].id.toLowerCase().indexOf(q) < 0;
        });
      });
      search.addEventListener("keydown", function (ev) {
        if (ev.key !== "Enter") return;
        ev.preventDefault();
        var i = g.search(search.value);
        if (i >= 0) { g.select(i, false); g.center(i); }
      });
      document.addEventListener("keydown", function (ev) {
        if (ev.key === "Escape" && !panel.hidden) g.select(-1, false);
      });
      cv.dataset.ready = String(data.nodes.length);
      cv.dataset.links = String(data.links.length);
      window.selfmcpGraph = g;  // for the browser test
    }).catch(function () {
      status.textContent = status.dataset.failed;
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
