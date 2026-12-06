// SelfMCP Cloud: live provisioning progress and copy buttons. No inline script (CSP).
(function () {
  document.querySelectorAll("[data-copy]").forEach(function (b) {
    b.addEventListener("click", function () {
      var el = document.getElementById(b.getAttribute("data-copy"));
      if (!el || !navigator.clipboard) return;
      navigator.clipboard.writeText(el.textContent.trim()).then(function () {
        var t = b.textContent; b.textContent = "Copied"; setTimeout(function () { b.textContent = t; }, 1500);
      });
    });
  });
  document.querySelectorAll("form[data-confirm]").forEach(function (f) {
    f.addEventListener("submit", function (e) {
      if (!window.confirm(f.getAttribute("data-confirm"))) e.preventDefault();
    });
  });
  var box = document.getElementById("steps");
  if (!box || box.getAttribute("data-live") !== "1") return;
  function draw(steps) {
    if (!steps.length) return;
    box.innerHTML = "";
    steps.forEach(function (s) {
      var li = document.createElement("li");
      var d = document.createElement("span"); d.className = "dot " + s.state;
      var t = document.createElement("div");
      var l = document.createElement("div"); l.textContent = s.label;
      t.appendChild(l);
      if (s.detail) { var m = document.createElement("div"); m.className = "small muted"; m.textContent = s.detail; t.appendChild(m); }
      li.appendChild(d); li.appendChild(t); box.appendChild(li);
    });
  }
  function poll() {
    fetch("/join/status.json", {credentials: "same-origin", cache: "no-store"})
      .then(function (r) { return r.json(); })
      .then(function (j) {
        draw(j.steps || []);
        if (j.reload) { window.location.reload(); return; }
        setTimeout(poll, 1500);
      })
      .catch(function () { setTimeout(poll, 4000); });
  }
  poll();
})();
