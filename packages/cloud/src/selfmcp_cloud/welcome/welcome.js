// SelfMCP Cloud: the tester's first owner setup, on the tester's own server (same origin as
// /setup/api, ADR 0071, 0104). The one-time setup token comes in the URL fragment, which
// the browser never sends anywhere; it is kept in sessionStorage only for a reload.
(function () {
  "use strict";
  var KEY = "selfmcp-setup-token";
  var m = /[#&]t=([A-Za-z0-9_-]{20,200})/.exec(location.hash);
  var token = m ? m[1] : (sessionStorage.getItem(KEY) || "");
  if (m) { sessionStorage.setItem(KEY, token); history.replaceState(null, "", location.pathname); }
  var $ = function (id) { return document.getElementById(id); };
  var steps = ["s-loading", "s-password", "s-phrase", "s-totp", "s-codes", "s-stats", "s-done", "s-used"];
  function show(id) { steps.forEach(function (s) { $(s).hidden = s !== id; }); $("err").hidden = true; }
  function fail(msg) { $("err").textContent = msg; $("err").hidden = false; }
  function api(path, body) {
    return fetch("/setup/api/" + path, {
      method: body === undefined ? "GET" : "POST", cache: "no-store", credentials: "omit",
      headers: {"Authorization": "Bearer " + token, "Content-Type": "application/json"},
      body: body === undefined ? undefined : JSON.stringify(body)
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) {
        if (!r.ok) { var e = new Error(j.error || ("HTTP " + r.status)); e.status = r.status; throw e; }
        return j;
      });
    });
  }
  function busy(form, on) { form.querySelectorAll("button").forEach(function (b) { b.disabled = on; }); }
  function next(st) {
    if (!st.owner_exists) return show("s-password");
    if (!st.totp) return startTotp();
    if (st.statistics === null || st.statistics === undefined) return show("s-stats");
    if (!st.backup) return finishBackup();
    done();
  }
  function done() {
    sessionStorage.removeItem(KEY);
    var mcp = location.origin + "/mcp";
    $("l-cc").textContent = "claude mcp add --transport http self " + mcp;
    $("l-ai").textContent = mcp;
    $("l-cx").textContent = "codex mcp add self --url " + mcp;
    $("title").textContent = "Your SelfMCP is ready";
    $("lead").textContent = "Sign in to your panel with your password and an authenticator code.";
    show("s-done");
  }
  function startTotp() {
    api("totp", {}).then(function (j) {
      $("totp-key").textContent = j.secret;
      $("totp-link").href = j.uri;
      show("s-totp");
      $("totp-code").focus();
    }).catch(function (e) { fail(e.message); });
  }
  function finishBackup() {
    api("backup", {kind: "none", settings: {}, secrets: {}}).then(done)
      .catch(function (e) { if (e.status === 409 || e.status === 401) done(); else fail(e.message); });
  }
  document.querySelectorAll("[data-c]").forEach(function (b) {
    b.addEventListener("click", function () { navigator.clipboard && navigator.clipboard.writeText($(b.getAttribute("data-c")).textContent); b.textContent = "Copied"; });
  });
  $("copy-key").addEventListener("click", function () { navigator.clipboard && navigator.clipboard.writeText($("totp-key").textContent); this.textContent = "Copied"; });
  $("s-password").addEventListener("submit", function (ev) {
    ev.preventDefault();
    var f = this;
    if ($("pw1").value !== $("pw2").value) return fail("The two passwords differ.");
    if ($("pw1").value.length < 12) return fail("Use at least 12 characters.");
    busy(f, true);
    api("owner", {password: $("pw1").value}).then(function (j) {
      $("pw1").value = ""; $("pw2").value = "";
      $("phrase").textContent = j.recovery_phrase;
      show("s-phrase");
    }).catch(function (e) { fail(e.message); }).then(function () { busy(f, false); });
  });
  $("phrase-ok").addEventListener("change", function () { $("phrase-next").disabled = !this.checked; });
  $("phrase-next").addEventListener("click", function () { $("phrase").textContent = ""; startTotp(); });
  $("s-totp").addEventListener("submit", function (ev) {
    ev.preventDefault();
    var f = this;
    busy(f, true);
    api("totp/confirm", {code: $("totp-code").value.replace(/\s/g, "")}).then(function (j) {
      if (!j.ok) { fail("That code is wrong. Use the newest one the app shows."); return; }
      $("codes").textContent = (j.recovery_codes || []).join("\n");
      show("s-codes");
    }).catch(function (e) { fail(e.message); }).then(function () { busy(f, false); });
  });
  $("codes-next").addEventListener("click", function () { $("codes").textContent = ""; show("s-stats"); });
  $("s-stats").addEventListener("submit", function (ev) {
    ev.preventDefault();
    var f = this;
    busy(f, true);
    api("statistics", {enabled: $("stats-on").checked}).then(finishBackup)
      .catch(function (e) { if (e.status === 409) finishBackup(); else fail(e.message); })
      .then(function () { busy(f, false); });
  });
  if (!token) { show("s-used"); return; }
  api("status").then(next).catch(function (e) {
    if (e.status === 401) show("s-used"); else { show("s-loading"); fail(e.message); }
  });
})();
