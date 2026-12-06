// SelfMCP panel behaviour. Every text shown to the owner comes from data attributes that
// the server filled from the strings table; this file holds no wording.
(function () {
  "use strict";

  function b64urlToBytes(s) {
    var pad = "=".repeat((4 - (s.length % 4)) % 4);
    var raw = atob((s + pad).replace(/-/g, "+").replace(/_/g, "/"));
    var out = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
    return out;
  }

  function bytesToB64url(buf) {
    var bytes = new Uint8Array(buf), s = "";
    for (var i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
    return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }

  function requestOptions(json) {
    if (window.PublicKeyCredential && PublicKeyCredential.parseRequestOptionsFromJSON) {
      return PublicKeyCredential.parseRequestOptionsFromJSON(json);
    }
    var o = Object.assign({}, json, { challenge: b64urlToBytes(json.challenge) });
    o.allowCredentials = (json.allowCredentials || []).map(function (c) {
      return Object.assign({}, c, { id: b64urlToBytes(c.id) });
    });
    return o;
  }

  function credentialJSON(cred) {
    if (cred.toJSON) return cred.toJSON();
    var r = cred.response;
    return {
      id: cred.id, rawId: bytesToB64url(cred.rawId), type: cred.type,
      response: {
        clientDataJSON: bytesToB64url(r.clientDataJSON),
        authenticatorData: bytesToB64url(r.authenticatorData),
        signature: bytesToB64url(r.signature),
        userHandle: r.userHandle ? bytesToB64url(r.userHandle) : null
      },
      clientExtensionResults: cred.getClientExtensionResults()
    };
  }

  // ---- approval step: passkey assertion for exactly the challenge on this page
  function passkey() {
    var form = document.getElementById("passkey-form");
    var button = document.getElementById("passkey-button");
    if (!form || !button) return;
    var error = document.getElementById("passkey-error");
    button.addEventListener("click", function () {
      button.disabled = true;
      error.hidden = true;
      var options;
      try {
        options = requestOptions(JSON.parse(form.dataset.options));
      } catch (e) {
        options = null;
      }
      if (!options || !navigator.credentials) {
        error.textContent = form.dataset.failed;
        error.hidden = false;
        button.disabled = false;
        return;
      }
      navigator.credentials.get({ publicKey: options }).then(function (cred) {
        form.elements.credential.value = JSON.stringify(credentialJSON(cred));
        form.submit();
      }).catch(function () {
        error.textContent = form.dataset.failed;
        error.hidden = false;
        button.disabled = false;
      });
    });
  }

  function creationOptions(json) {
    if (window.PublicKeyCredential && PublicKeyCredential.parseCreationOptionsFromJSON) {
      return PublicKeyCredential.parseCreationOptionsFromJSON(json);
    }
    var o = Object.assign({}, json, { challenge: b64urlToBytes(json.challenge) });
    o.user = Object.assign({}, json.user, { id: b64urlToBytes(json.user.id) });
    o.excludeCredentials = (json.excludeCredentials || []).map(function (c) {
      return Object.assign({}, c, { id: b64urlToBytes(c.id) });
    });
    return o;
  }

  function attestationJSON(cred) {
    if (cred.toJSON) return cred.toJSON();
    var r = cred.response;
    return {
      id: cred.id, rawId: bytesToB64url(cred.rawId), type: cred.type,
      response: {
        clientDataJSON: bytesToB64url(r.clientDataJSON),
        attestationObject: bytesToB64url(r.attestationObject),
        transports: r.getTransports ? r.getTransports() : []
      },
      clientExtensionResults: cred.getClientExtensionResults()
    };
  }

  // ---- Security screen: create a passkey for this server (ADR 0095)
  function passkeyCreate() {
    var form = document.getElementById("passkey-create-form");
    var button = document.getElementById("passkey-create-button");
    if (!form || !button) return;
    var error = document.getElementById("passkey-create-error");
    button.addEventListener("click", function () {
      if (!form.reportValidity()) return;
      button.disabled = true;
      error.hidden = true;
      var options;
      try {
        options = creationOptions(JSON.parse(form.dataset.options));
      } catch (e) {
        options = null;
      }
      if (!options || !navigator.credentials || !navigator.credentials.create) {
        error.textContent = form.dataset.failed;
        error.hidden = false;
        button.disabled = false;
        return;
      }
      navigator.credentials.create({ publicKey: options }).then(function (cred) {
        form.elements.credential.value = JSON.stringify(attestationJSON(cred));
        form.submit();
      }).catch(function () {
        error.textContent = form.dataset.failed;
        error.hidden = false;
        button.disabled = false;
      });
    });
  }

  // ---- "are you sure" on buttons that revoke something
  function confirms() {
    document.addEventListener("click", function (ev) {
      var el = ev.target.closest ? ev.target.closest("[data-confirm]") : null;
      if (el && !window.confirm(el.dataset.confirm)) ev.preventDefault();
    });
  }

  // ---- Web Push: subscribe this browser
  function push() {
    var button = document.getElementById("push-enable");
    if (!button) return;
    var status = document.getElementById("push-status");
    function say(text) {
      status.textContent = text;
      status.hidden = false;
    }
    if (!("serviceWorker" in navigator) || !("PushManager" in window)) {
      button.disabled = true;
      return;
    }
    button.addEventListener("click", function () {
      button.disabled = true;
      Notification.requestPermission().then(function (perm) {
        if (perm !== "granted") throw new Error("denied");
        return navigator.serviceWorker.register("/panel/sw.js", { scope: "/panel/" });
      }).then(function () {
        return navigator.serviceWorker.ready;
      }).then(function (reg) {
        return reg.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: b64urlToBytes(button.dataset.key)
        });
      }).then(function (sub) {
        return fetch("/panel/push/subscribe", {
          method: "POST", credentials: "same-origin",
          headers: {
            "Content-Type": "application/json",
            "X-CSRF-Token": document.body.dataset.csrf || ""
          },
          body: JSON.stringify({ subscription: sub.toJSON() })
        });
      }).then(function (resp) {
        if (!resp.ok) throw new Error("refused");
        return resp.json();
      }).then(function (reply) {
        // nothing is stored yet: the server asks for the passkey or a code first
        if (!reply.confirm || reply.confirm.indexOf("/panel/confirm/") !== 0) {
          throw new Error("refused");
        }
        window.location.assign(reply.confirm);
      }).catch(function () {
        say(button.dataset.failed);
        button.disabled = false;
      });
    });
  }

  // ---- "Copy" next to a share link or a mini-prompt (Share screen)
  function copies() {
    document.addEventListener("click", function (ev) {
      var el = ev.target.closest ? ev.target.closest("[data-copy]") : null;
      if (!el || !navigator.clipboard) return;
      var src = document.getElementById(el.dataset.copy);
      if (!src) return;
      navigator.clipboard.writeText(src.textContent).then(function () {
        if (el.dataset.ok) el.textContent = el.dataset.ok;
      });
    });
  }

  // ---- a search box that filters rows by their text (MCP tools, ADR 0098)
  function filters() {
    document.addEventListener("input", function (ev) {
      var box = ev.target;
      if (!box.dataset || !box.dataset.filter) return;
      var q = box.value.trim().toLowerCase();
      var scope = box.closest("section") || document;
      var shown = 0;
      scope.querySelectorAll("." + box.dataset.filter).forEach(function (row) {
        row.hidden = q !== "" && row.textContent.toLowerCase().indexOf(q) < 0;
        if (!row.hidden) shown++;
      });
      scope.querySelectorAll("details.more").forEach(function (d) { d.open = q !== ""; });
      scope.querySelectorAll("[data-nomatch-for]").forEach(function (el) {
        el.hidden = shown > 0 || q === "";
      });
    });
    document.querySelectorAll("input[data-filter]").forEach(function (box) {
      if (box.value) box.dispatchEvent(new Event("input", { bubbles: true }));
    });
  }

  // ---- Skills editor (ADR 0111): unsaved-changes guard, Ctrl/Cmd+S, a live character
  // count, and a Write / Preview switch whose HTML the server renders and sanitizes
  function skillEditor() {
    var dirty = null;
    document.querySelectorAll("form[data-guard]").forEach(function (form) {
      var note = form.querySelector("[data-dirty]");
      form.addEventListener("input", function () {
        dirty = form;
        if (note) note.hidden = false;
      });
      form.addEventListener("submit", function () { dirty = null; });
    });
    window.addEventListener("beforeunload", function (ev) {
      if (!dirty) return;
      ev.preventDefault();
      ev.returnValue = "";
    });
    document.addEventListener("keydown", function (ev) {
      if (!(ev.ctrlKey || ev.metaKey) || ev.key !== "s") return;
      var form = document.activeElement && document.activeElement.form;
      if (!form || !form.hasAttribute("data-guard")) return;
      ev.preventDefault();
      if (form.reportValidity()) { dirty = null; form.submit(); }
    });
    document.querySelectorAll("[data-count]").forEach(function (box) {
      var out = document.getElementById(box.dataset.count);
      if (!out) return;
      function show() { out.textContent = box.value.length + " / " + (out.dataset.max || ""); }
      box.addEventListener("input", show);
      show();
    });
    document.querySelectorAll("[data-md-tabs]").forEach(function (tabs) {
      var wrap = document.getElementById(tabs.dataset.mdTabs);
      if (!wrap) return;
      var src = wrap.querySelector("[data-md-src]");
      var out = wrap.querySelector("[data-md-out]");
      tabs.addEventListener("click", function (ev) {
        var b = ev.target.closest ? ev.target.closest("[data-md-tab]") : null;
        if (!b) return;
        var preview = b.dataset.mdTab === "preview";
        tabs.querySelectorAll("[data-md-tab]").forEach(function (x) {
          x.setAttribute("aria-current", x === b ? "true" : "false");
        });
        if (!preview) {
          out.hidden = true;
          src.hidden = false;
          src.focus();
          return;
        }
        out.style.height = src.offsetHeight ? src.offsetHeight + "px" : "";
        src.hidden = true;
        out.hidden = false;
        var body = new URLSearchParams();
        body.set("text", src.value);
        fetch("/panel/skills/+preview", {
          method: "POST", credentials: "same-origin",
          headers: { "X-CSRF-Token": document.body.dataset.csrf || "" },
          body: body
        }).then(function (resp) {
          if (!resp.ok) throw new Error("refused");
          return resp.text();
        }).then(function (html) {
          out.innerHTML = html;  // sanitized by the server (nh3, no raw HTML)
        }).catch(function () {
          out.textContent = out.dataset.failed;
        });
      });
    });
  }

  // ---- forms that save on change (access toggles, ADR 0099)
  function autosubmit() {
    document.documentElement.classList.add("js");
    document.addEventListener("change", function (ev) {
      var form = ev.target.form;
      if (form && form.hasAttribute("data-autosubmit")) form.submit();
    });
  }

  // ---- "Upload" next to a file's text box: the file is read here and put into the box,
  // so the form stays a plain text form (ADR 0100); works without script by pasting
  function uploads() {
    document.addEventListener("change", function (ev) {
      var input = ev.target;
      if (!input.dataset || !input.dataset.into || !input.files || !input.files[0]) return;
      var box = document.getElementById(input.dataset.into);
      if (!box) return;
      var file = input.files[0];
      input.setCustomValidity("");
      if (file.size > 65536) {
        input.value = "";
        input.setCustomValidity(input.dataset.big || "");
        input.reportValidity();
        return;
      }
      file.text().then(function (text) {
        box.value = text;
        var path = input.dataset.path ? document.getElementById(input.dataset.path) : null;
        if (path && !path.value) path.value = "/config/" + file.name.replace(/[^A-Za-z0-9_.-]+/g, "_");
      });
    });
  }

  // ---- charts (ADR 0101): a crosshair that snaps to the nearest day and one tooltip
  // listing every series; arrow keys move it when the chart has focus. The SVG is
  // complete without this layer; labels go in through textContent only.
  function charts() {
    document.querySelectorAll(".chart-box[data-chart]").forEach(function (box) {
      var data;
      try { data = JSON.parse(box.dataset.chart); } catch (e) { return; }
      var svg = box.querySelector("svg.tchart");
      var tip = box.querySelector(".tip");
      var cross = svg && svg.querySelector(".cross");
      var hot = svg ? svg.querySelectorAll(".hot") : [];
      if (!svg || !tip || !cross || !data.points || !data.points.length) return;
      var current = -1;
      function show(i) {
        var p = data.points[i];
        if (!p) return;
        current = i;
        cross.setAttribute("x1", p.x);
        cross.setAttribute("x2", p.x);
        cross.setAttribute("visibility", "visible");
        hot.forEach(function (c, k) {
          c.setAttribute("cx", p.x);
          c.setAttribute("cy", p.y[k]);
          c.setAttribute("visibility", "visible");
        });
        while (tip.firstChild) tip.removeChild(tip.firstChild);
        var h = document.createElement("div");
        h.className = "tip-h";
        h.textContent = p.label;
        tip.appendChild(h);
        data.names.forEach(function (name, k) {
          var r = document.createElement("div");
          r.className = "tip-r";
          var key = document.createElement("span");
          key.className = "key k-" + data.kinds[k];
          key.textContent = name;
          var b = document.createElement("b");
          b.textContent = p.v[k];
          r.appendChild(b);
          r.appendChild(key);
          tip.appendChild(r);
        });
        tip.hidden = false;
        var vb = svg.viewBox.baseVal;
        var scale = svg.clientWidth / vb.width;
        var left = p.x * scale + 12;
        if (left + tip.offsetWidth > box.clientWidth) left = p.x * scale - tip.offsetWidth - 12;
        tip.style.left = Math.max(0, left) + "px";
        tip.style.top = "8px";
      }
      function hide() {
        current = -1;
        tip.hidden = true;
        cross.setAttribute("visibility", "hidden");
        hot.forEach(function (c) { c.setAttribute("visibility", "hidden"); });
      }
      function nearest(ev) {
        var pt = svg.createSVGPoint();
        pt.x = ev.clientX;
        pt.y = ev.clientY;
        var ctm = svg.getScreenCTM();
        if (!ctm) return -1;
        var x = pt.matrixTransform(ctm.inverse()).x, best = 0, dist = Infinity;
        data.points.forEach(function (p, i) {
          var d = Math.abs(p.x - x);
          if (d < dist) { dist = d; best = i; }
        });
        return best;
      }
      svg.addEventListener("pointermove", function (ev) { show(nearest(ev)); });
      svg.addEventListener("pointerleave", hide);
      svg.addEventListener("blur", hide);
      svg.addEventListener("keydown", function (ev) {
        if (ev.key !== "ArrowLeft" && ev.key !== "ArrowRight") return;
        ev.preventDefault();
        var n = data.points.length;
        var i = current < 0 ? n - 1 : current + (ev.key === "ArrowLeft" ? -1 : 1);
        show(Math.max(0, Math.min(n - 1, i)));
      });
    });
  }

  // ---- Vault "Copy" (ADR 0101): the value goes from the server to the clipboard and is
  // never put into the page. The server answers only when the owner's Permissions let
  // values show without a factor; otherwise the button says to use Show.
  function vaultCopy() {
    document.addEventListener("click", function (ev) {
      var el = ev.target.closest ? ev.target.closest("[data-vault-copy]") : null;
      if (!el || !navigator.clipboard) return;
      ev.preventDefault();
      var body = new URLSearchParams();
      body.set("field", el.dataset.vaultCopy);
      fetch("/panel/vault/" + encodeURIComponent(el.dataset.item) + "/copy", {
        method: "POST", credentials: "same-origin",
        headers: { "X-CSRF-Token": document.body.dataset.csrf || "" },
        body: body
      }).then(function (resp) {
        return resp.json();
      }).then(function (reply) {
        if (!reply.ok) throw new Error("refused");
        return navigator.clipboard.writeText(reply.value);
      }).then(function () {
        el.textContent = el.dataset.ok;
      }).catch(function () {
        el.textContent = el.dataset.failed;
      });
    });
  }

  function init() {
    skillEditor();
    vaultCopy();
    charts();
    uploads();
    autosubmit();
    filters();
    passkey();
    passkeyCreate();
    confirms();
    push();
    copies();
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
