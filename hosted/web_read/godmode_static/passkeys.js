// God Mode sign-in and passkey management. The browser and operating system show the fingerprint
// or face prompt; this file only passes the server's challenge in and the signature back.
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var security = $("security");
  var csrf = security ? security.getAttribute("data-csrf") : "";

  var toBytes = function (s) {
    var raw = atob(s.replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from(raw, function (c) { return c.charCodeAt(0); });
  };
  var toText = function (buf) {
    var out = "";
    new Uint8Array(buf).forEach(function (b) { out += String.fromCharCode(b); });
    return btoa(out).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  };
  var say = function (text, bad) {
    var el = $("pk-message");
    el.textContent = text;
    el.className = bad ? "alert" : "callout";
    el.hidden = !text;
  };
  var post = async function (path, body) {
    var r = await fetch("/ops" + path, {
      method: "POST", credentials: "same-origin", cache: "no-store",
      headers: { "content-type": "application/json", "x-csrf": csrf },
      body: JSON.stringify(body || {}),
    });
    var data = await r.json().catch(function () { return {}; });
    if (!r.ok) {
      var e = new Error(data.message || "That didn't work. Try again.");
      e.code = data.error;
      throw e;
    }
    return data;
  };
  var explain = function (e) {
    if (e.name === "NotAllowedError") return "Cancelled or timed out. Try again.";
    if (e.name === "InvalidStateError")
      return "This device already has a passkey here, possibly synced from another device.";
    return e.message || "That didn't work. Try again.";
  };

  var signIn = async function () {
    var o = (await post("/login/options")).publicKey;
    o.challenge = toBytes(o.challenge);
    var c = await navigator.credentials.get({ publicKey: o });
    var done = await post("/login/verify", { credential: {
      id: c.id, rawId: toText(c.rawId), type: c.type,
      response: {
        clientDataJSON: toText(c.response.clientDataJSON),
        authenticatorData: toText(c.response.authenticatorData),
        signature: toText(c.response.signature),
        userHandle: c.response.userHandle ? toText(c.response.userHandle) : null,
      },
    } });
    csrf = done.csrf;
  };
  var register = async function (label, code) {
    var o = (await post("/passkeys/options", { code: code })).publicKey;
    o.challenge = toBytes(o.challenge);
    o.user.id = toBytes(o.user.id);
    (o.excludeCredentials || []).forEach(function (x) { x.id = toBytes(x.id); });
    var c = await navigator.credentials.create({ publicKey: o });
    await post("/passkeys/verify", { code: code, label: label, credential: {
      id: c.id, rawId: toText(c.rawId), type: c.type,
      response: {
        clientDataJSON: toText(c.response.clientDataJSON),
        attestationObject: toText(c.response.attestationObject),
      },
    } });
  };
  // Changes need a recent passkey sign-in: when the server asks for one, prompt and retry once.
  var fresh = async function (action) {
    try { return await action(); } catch (e) {
      if (e.code !== "fresh_sign_in_required") throw e;
      say("Confirm it's you to continue.");
      await signIn();
      return action();
    }
  };
  var run = function (button, action, next) {
    button.addEventListener("click", async function () {
      button.disabled = true;
      say("");
      try { await action(); location.replace(next); } catch (e) {
        say(explain(e), true);
        button.disabled = false;
      }
    });
  };
  var device = function () {
    var ua = navigator.userAgent;
    var names = [["iPhone", /iPhone/], ["iPad", /iPad/], ["Android", /Android/], ["Mac", /Mac/],
      ["Windows PC", /Windows/]];
    for (var i = 0; i < names.length; i++) if (names[i][1].test(ua)) return names[i][0];
    return "Passkey";
  };

  if (!window.PublicKeyCredential) {
    if ($("pk-message")) say("This browser doesn't support passkeys. Use a current Safari, Chrome or Edge.", true);
    return;
  }
  if ($("pk-label")) $("pk-label").value = device();
  if ($("pk-sign-in")) run($("pk-sign-in"), signIn, "/ops/");
  if ($("pk-enroll")) {
    var code = location.hash.slice(1);
    history.replaceState(null, "", location.pathname); // keep the one-time code out of history
    if (!code) {
      say("Open the full one-time link to add a passkey.", true);
      $("pk-enroll").disabled = true;
    }
    run($("pk-enroll"), function () { return register($("pk-label").value, code); }, "/ops/security");
  }
  if (security) {
    var here = "/ops/security";
    if ($("pk-add")) run($("pk-add"), function () {
      return fresh(function () { return register($("pk-label").value); });
    }, here);
    document.querySelectorAll("[data-rename]").forEach(function (b) {
      run(b, async function () {
        var label = prompt("New name for this passkey", b.getAttribute("data-label"));
        if (label) await fresh(function () {
          return post("/passkeys/rename", { id: b.getAttribute("data-rename"), label: label });
        });
      }, here);
    });
    document.querySelectorAll("[data-remove]").forEach(function (b) {
      run(b, async function () {
        if (confirm("Remove “" + b.getAttribute("data-label") + "”? It will stop working at once."))
          await fresh(function () {
            return post("/passkeys/remove", { id: b.getAttribute("data-remove") });
          });
      }, here);
    });
    if ($("end-sessions")) run($("end-sessions"), function () { return post("/sessions/end-all"); }, "/ops/login");
    if ($("disable-secret")) run($("disable-secret"), async function () {
      if (confirm("Turn off the old access secret for good? Only passkeys will work after this."))
        await fresh(function () { return post("/legacy/disable"); });
    }, here);
  }
})();
