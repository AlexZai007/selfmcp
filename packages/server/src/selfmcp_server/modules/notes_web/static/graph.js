// Notes graph (ADR 0097): notes as dots, links as lines, a small force layout drawn in
// SVG. Self-hosted, no library. Wheel zooms, dragging the background pans, a click on a
// dot opens the note. No wording here: texts come from the page's data attributes.
(function () {
  "use strict";
  var NS = "http://www.w3.org/2000/svg";

  function el(name, attrs) {
    var e = document.createElementNS(NS, name);
    Object.keys(attrs).forEach(function (k) { e.setAttribute(k, attrs[k]); });
    return e;
  }

  // Positions by a plain spring model; the cost per step is n^2, so big graphs take fewer
  // steps (a rough picture beats a frozen tab).
  function layout(nodes, links) {
    var n = nodes.length;
    var steps = Math.max(30, Math.min(300, Math.floor(4e6 / Math.max(1, n * n))));
    nodes.forEach(function (d, i) {
      var a = i * 2.399963, r = 12 * Math.sqrt(i + 1);  // sunflower start: no overlaps
      d.x = r * Math.cos(a); d.y = r * Math.sin(a); d.vx = 0; d.vy = 0;
    });
    for (var s = 0; s < steps; s++) {
      var heat = 1 - s / steps;
      for (var i = 0; i < n; i++) {
        var a = nodes[i];
        for (var j = i + 1; j < n; j++) {
          var b = nodes[j], dx = a.x - b.x, dy = a.y - b.y;
          var d2 = dx * dx + dy * dy + 0.01;
          if (d2 > 90000) continue;
          var f = 600 / d2;
          a.vx += dx * f; a.vy += dy * f; b.vx -= dx * f; b.vy -= dy * f;
        }
        a.vx -= a.x * 0.002; a.vy -= a.y * 0.002;  // gentle pull to the middle
      }
      links.forEach(function (l) {
        var a = nodes[l[0]], b = nodes[l[1]], dx = b.x - a.x, dy = b.y - a.y;
        var dist = Math.sqrt(dx * dx + dy * dy) + 0.01, f = (dist - 60) * 0.02 / dist;
        a.vx += dx * f; a.vy += dy * f; b.vx -= dx * f; b.vy -= dy * f;
      });
      nodes.forEach(function (d) {
        var v = Math.sqrt(d.vx * d.vx + d.vy * d.vy), cap = 20 * heat + 0.5;
        if (v > cap) { d.vx *= cap / v; d.vy *= cap / v; }
        d.x += d.vx; d.y += d.vy; d.vx *= 0.5; d.vy *= 0.5;
      });
    }
  }

  function draw(svg, data) {
    var nodes = data.nodes, links = data.links, degree = nodes.map(function () { return 0; });
    links.forEach(function (l) { degree[l[0]]++; degree[l[1]]++; });
    layout(nodes, links);
    var xs = nodes.map(function (d) { return d.x; }), ys = nodes.map(function (d) { return d.y; });
    var pad = 40, minX = Math.min.apply(null, xs) - pad, minY = Math.min.apply(null, ys) - pad;
    var box = { x: minX, y: minY, w: Math.max.apply(null, xs) + pad - minX,
                h: Math.max.apply(null, ys) + pad - minY };
    function view() { svg.setAttribute("viewBox", [box.x, box.y, box.w, box.h].join(" ")); }
    view();
    var gl = el("g", { "class": "links" }), gn = el("g", { "class": "nodes" });
    links.forEach(function (l) {
      var a = nodes[l[0]], b = nodes[l[1]];
      gl.appendChild(el("line", { x1: a.x, y1: a.y, x2: b.x, y2: b.y }));
    });
    var labels = nodes.length <= 200;
    nodes.forEach(function (d, i) {
      var a = el("a", { href: "/notes/view/" + d.id.split("/").map(encodeURIComponent).join("/"),
                        "class": "g" + d.group });
      var c = el("circle", { cx: d.x, cy: d.y, r: 4 + Math.min(8, Math.sqrt(degree[i]) * 2) });
      var title = el("title", {});
      title.textContent = d.id;
      c.appendChild(title);
      a.appendChild(c);
      if (labels) {
        var t = el("text", { x: d.x + 8, y: d.y + 4 });
        t.textContent = d.label;
        a.appendChild(t);
      }
      gn.appendChild(a);
    });
    svg.appendChild(gl);
    svg.appendChild(gn);

    svg.addEventListener("wheel", function (ev) {
      ev.preventDefault();
      var k = ev.deltaY > 0 ? 1.15 : 1 / 1.15, r = svg.getBoundingClientRect();
      var px = box.x + (ev.clientX - r.left) / r.width * box.w;
      var py = box.y + (ev.clientY - r.top) / r.height * box.h;
      box.x = px - (px - box.x) * k; box.y = py - (py - box.y) * k;
      box.w *= k; box.h *= k;
      view();
    }, { passive: false });
    var drag = null;
    svg.addEventListener("pointerdown", function (ev) {
      if (ev.target.closest("a")) return;
      drag = { x: ev.clientX, y: ev.clientY };
      svg.setPointerCapture(ev.pointerId);
    });
    svg.addEventListener("pointermove", function (ev) {
      if (!drag) return;
      var r = svg.getBoundingClientRect();
      box.x -= (ev.clientX - drag.x) / r.width * box.w;
      box.y -= (ev.clientY - drag.y) / r.height * box.h;
      drag = { x: ev.clientX, y: ev.clientY };
      view();
    });
    svg.addEventListener("pointerup", function () { drag = null; });
  }

  function init() {
    var svg = document.getElementById("graph"), status = document.getElementById("graph-status");
    if (!svg || !status) return;
    fetch(svg.dataset.src, { credentials: "same-origin" }).then(function (r) {
      if (!r.ok) throw new Error(String(r.status));
      return r.json();
    }).then(function (data) {
      if (!data.nodes.length) { status.textContent = status.dataset.empty; return; }
      status.textContent = data.truncated ? status.dataset.truncated : "";
      status.hidden = !data.truncated;
      draw(svg, data);
      svg.dataset.ready = String(data.nodes.length);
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
