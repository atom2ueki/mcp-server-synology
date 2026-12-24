"use strict";
// Every value reaches the page as a text node or a property, never as HTML.

const app = document.getElementById("app");
let data = null;

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key in node && key !== "list") node[key] = value;
    else node.setAttribute(key, value === true ? "" : value);
  }
  node.append(...children.flat().filter((child) => child !== null && child !== undefined && child !== false));
  return node;
}

class Failure extends Error {
  constructor(status, body) {
    super(body.error || "The server did not answer as expected.");
    this.status = status;
    this.body = body;
  }
}

async function api(method, path, body) {
  let response;
  try {
    response = await fetch("/portal/api/" + path, {
      method,
      headers: method === "GET" ? {} : { "Content-Type": "application/json" },
      body: method === "GET" ? undefined : JSON.stringify(body || {}),
    });
  } catch {
    throw new Failure(0, { error: "The server cannot be reached." });
  }
  const answer = await response.json().catch(() => ({}));
  if (response.status === 401) { start(); }
  if (!response.ok) throw new Failure(response.status, answer);
  return answer;
}

let toastTimer;
function toast(message, seconds = 4) {
  const node = document.getElementById("toast");
  node.textContent = message;
  node.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => node.classList.remove("show"), seconds * 1000);
}

// ---- forms

function field(label, name, props = {}, hint) {
  const tag = props.tag || "input";
  const { tag: _, ...rest } = props;
  const input = el(tag, { name, id: "f-" + name, "aria-describedby": hint ? "h-" + name : null, ...(tag === "input" ? { type: "text" } : {}), ...rest });
  return el("div", { className: "field" }, el("label", { htmlFor: input.id }, label), input,
    hint && el("span", { className: "hint", id: "h-" + name }, hint));
}

function check(label, name, checked, hint) {
  return el("label", { className: "check" },
    el("input", { type: "checkbox", name, checked }),
    el("span", {}, label, hint && [el("br"), el("span", { className: "hint" }, hint)]));
}

// Runs `send` with the button disabled, and shows a refusal inside the form.
function form(children, submitLabel, send, cancel) {
  const error = el("p", { className: "error", role: "alert", hidden: true });
  const submit = el("button", { className: "main", type: "submit" }, submitLabel);
  const node = el("form", {
    noValidate: true,
    onsubmit: async (event) => {
      event.preventDefault();
      const missing = [...node.elements].find((item) => item.required && !item.value.trim());
      if (missing) {
        error.textContent = "Fill in “" + (missing.labels[0] || {}).textContent + "”.";
        error.hidden = false;
        missing.focus();
        return;
      }
      submit.disabled = true;
      submit.textContent = "Working…";
      error.hidden = true;
      try {
        await send(node.elements, node);
      } catch (failure) {
        error.textContent = failure.message;
        error.hidden = false;
      }
      submit.disabled = false;
      submit.textContent = submitLabel;
    },
  }, children, error, el("div", { className: "buttons" },
    cancel && el("button", { type: "button", onclick: cancel }, "Cancel"), submit));
  return node;
}

function dialog(title, sub, build) {
  const box = el("dialog", { "aria-labelledby": "dialog-title" });
  const close = () => { box.close(); };
  box.addEventListener("close", () => box.remove());
  box.append(el("h2", { id: "dialog-title" }, title), sub ? el("p", { className: "sub" }, sub) : "", build(close, box));
  document.body.append(box);
  box.showModal();
  return box;
}

function confirmDialog(title, text, action, run) {
  dialog(title, text, (close) => {
    const node = form([], action, async () => { await run(); close(); }, close);
    return node;
  });
}

async function changed(message, answer) {
  await load();
  toast((answer && answer.warning) || message, answer && answer.warning ? 10 : 4);
}

// ---- signing in

function brand() {
  return el("div", { className: "brand" }, el("img", { src: "/portal/icon.svg", alt: "" }), "Synology MCP");
}

function gate(title, sub, node) {
  document.title = title + " · Synology MCP";
  app.replaceChildren(el("div", { className: "gate" }, brand(), el("h1", {}, title), el("p", { className: "sub" }, sub), node));
  const first = node.querySelector("input");
  if (first) first.focus();
}

function setupPage() {
  gate("Create the portal account",
    "This account manages the server. It is separate from your NAS accounts.",
    form([
      field("Setup code", "code", { required: true, autocomplete: "off", spellcheck: false }, "Run “python main.py portal setup-code” on the server to get it."),
      field("User name", "username", { required: true, autocomplete: "username" }),
      field("Password", "password", { type: "password", required: true, autocomplete: "new-password" }, "At least 10 characters."),
      field("Repeat the password", "again", { type: "password", required: true, autocomplete: "new-password" }),
    ], "Create account", async (f) => {
      if (f.password.value !== f.again.value) throw new Error("The two passwords are different.");
      await api("POST", "setup", { code: f.code.value, username: f.username.value, password: f.password.value });
      await start();
    }));
}

function loginPage() {
  gate("Sign in", "Manage the NAS units and API keys of this server.",
    form([
      field("User name", "username", { required: true, autocomplete: "username" }),
      field("Password", "password", { type: "password", required: true, autocomplete: "current-password" }),
    ], "Sign in", async (f) => {
      await api("POST", "login", { username: f.username.value, password: f.password.value });
      await start();
    }));
}

// ---- NAS units

function sourceText(nas) {
  if (nas.source === "env") return "From the environment (.env). Its password is stored there unencrypted.";
  if (nas.source === "settings.json") return "From settings.json.";
  if (nas.source === "unused") return "Stored but not in use. Connect it, or remove it if its password can no longer be decrypted.";
  return "";
}

function nasForm(nas) {
  const stored = Boolean(nas);
  nas = nas || { name: "", url: "", username: "", verify_ssl: data.verify_ssl, write_paths: [], note: "" };
  dialog(stored ? "Edit " + nas.name : "Add a NAS",
    stored ? null : "Use a DSM account made only for this server, not your own or an administrator.",
    (close) => {
      const otp = field("2FA code", "otp", { inputMode: "numeric", autocomplete: "one-time-code" }, "From your authenticator app. Needed once; the server then counts as a trusted device.");
      otp.hidden = true;
      return form([
        !stored && field("Name", "name", { required: true, placeholder: "home", autocomplete: "off", spellcheck: false }, "Clients use it to say which NAS they mean."),
        field("Address", "url", { type: "url", required: true, value: nas.url, placeholder: "https://192.168.1.10:5001", autocomplete: "off", spellcheck: false }),
        el("div", { className: "pair" },
          field("DSM user name", "username", { required: true, value: nas.username, placeholder: "mcp-service", autocomplete: "off", spellcheck: false }),
          field("Password", "password", { type: "password", required: !stored, autocomplete: "new-password" }, stored ? "Leave empty to keep it." : null)),
        otp,
        check("Check the NAS certificate", "verify_ssl", nas.verify_ssl, "Turn on if it has a valid one, for example from Let’s Encrypt."),
        el("details", { open: Boolean(nas.write_paths.length || nas.note) }, el("summary", {}, "Limits and notes"), el("div", {},
          field("Allow writing only below", "write_paths", { tag: "textarea", value: nas.write_paths.join("\n"), placeholder: "/media\n/backups", spellcheck: false }, "One folder per line. Empty allows every folder the account can write to."),
          field("Note", "note", { value: nas.note }))),
      ], stored ? "Check and save" : "Check and add", async (f) => {
        const body = {
          url: f.url.value, username: f.username.value, password: f.password.value, otp: f.otp.value,
          verify_ssl: f.verify_ssl.checked, note: f.note.value.trim(),
          write_paths: f.write_paths.value.split("\n").map((line) => line.trim()).filter(Boolean),
        };
        let answer;
        try {
          answer = stored
            ? await api("PUT", "nas/" + encodeURIComponent(nas.name), body)
            : await api("POST", "nas", { ...body, name: f.name.value });
        } catch (failure) {
          if (failure.body && failure.body.otp_required) { otp.hidden = false; f.otp.focus(); }
          throw failure;
        }
        close();
        await changed(stored ? "Saved" : "Added and connected", answer);
      }, close);
    });
}

function importNas(nas) {
  const fromEnv = nas.source === "env";
  dialog("Move this NAS into the portal",
    fromEnv
      ? "The server keeps the account encrypted. API keys limited to “default” follow the new name."
      : "The server keeps the account encrypted under the same name.",
    (close) => form([
      fromEnv && field("Name", "name", { required: true, placeholder: "home", autocomplete: "off", spellcheck: false }, "Clients use it to say which NAS they mean."),
    ], "Import", async (f) => {
      const answer = await api("POST", "nas/import", { name: nas.name, new_name: fromEnv ? f.name.value : nas.name });
      close();
      await changed("Imported. Now delete the password from " + (fromEnv ? ".env" : "settings.json") + ".", answer);
    }, close));
}

function nasRow(nas) {
  const meta = [nas.url, "signs in as " + nas.username, nas.connected ? "connected" : "not connected"].join(" · ");
  const limits = nas.write_paths.length ? "Writes only below " + nas.write_paths.join(", ") : "";
  return el("li", { className: "row" },
    el("span", { className: "led" + (nas.connected ? " on" : ""), "aria-hidden": "true" }),
    el("div", {},
      el("p", { className: "name" }, nas.name),
      el("p", { className: "meta" }, meta),
      [limits, nas.note, sourceText(nas)].filter(Boolean).map((line) => el("p", { className: "meta" }, line))),
    el("div", { className: "actions" },
      !nas.connected && el("button", { className: "quiet", onclick: async (event) => {
        event.target.disabled = true;
        try { await api("POST", "nas/" + encodeURIComponent(nas.name) + "/connect"); await changed("Connected"); }
        catch (failure) { toast(failure.message, 8); event.target.disabled = false; }
      } }, "Connect"),
      nas.source === "stored" || nas.source === "unused"
        ? [nas.source === "stored" && el("button", { className: "quiet", onclick: () => nasForm(nas) }, "Edit"),
          el("button", { className: "quiet danger", onclick: () => confirmDialog("Remove " + nas.name + "?",
            "Clients lose access to it at once. Nothing on the NAS changes.", "Remove NAS", async () => {
              const answer = await api("DELETE", "nas/" + encodeURIComponent(nas.name));
              await changed("Removed", answer);
            }) }, "Remove")]
        : el("button", { onclick: () => importNas(nas) }, "Import")));
}

function nasPage() {
  const fromEnv = data.nas.some((nas) => nas.source === "env");
  const add = el("button", { className: "main", onclick: () => nasForm() }, "Add a NAS");
  if (!data.nas.length) {
    return [el("div", { className: "title" }, el("div", {}, el("h1", {}, "NAS units"))),
      el("div", { className: "panel empty" }, el("h2", {}, "No NAS yet"),
        el("p", { className: "sub" }, "Add the first one with a DSM account made only for this server. Clients can use it right away."), add)];
  }
  return [
    el("div", { className: "title" },
      el("div", {}, el("h1", {}, "NAS units"), el("p", { className: "sub" }, "Passwords are stored encrypted. Changes apply at once.")),
      !fromEnv && add),
    fromEnv && el("div", { className: "note" }, el("p", {}, el("strong", {}, "Import this NAS before adding another. "),
      "The one from the environment is switched off as soon as a named NAS exists.")),
    el("ul", { className: "panel" }, data.nas.map(nasRow)),
  ];
}

// ---- API keys

const PROFILES = {
  full: ["Everything", "Deleting and overwriting still ask for confirmation."],
  no_destructive: ["No deleting or overwriting", "Can read, create folders and upload new files."],
  read_only: ["Read only", "Cannot change anything."],
};

function copyBox(text, label) {
  const code = el("code", {}, text);
  return el("div", { className: "secret" }, code, el("button", { type: "button", onclick: async (event) => {
    try {
      await navigator.clipboard.writeText(text);
      event.target.textContent = "Copied";
    } catch {
      // Browsers offer the clipboard only over HTTPS; select it instead.
      getSelection().selectAllChildren(code);
      event.target.textContent = "Press ⌘/Ctrl+C";
    }
  }, "aria-label": "Copy " + label }, "Copy"));
}

function keyForm() {
  const usable = data.nas.filter((nas) => nas.source !== "unused");
  dialog("Create an API key", "Make one for each client, so you can revoke one without touching the others.", (close, box) => {
    const units = el("div", { hidden: true, className: "units" }, usable.map((nas) => check(nas.name, "nas-" + nas.name, false)));
    return form([
      field("Client", "name", { required: true, placeholder: "Claude on my Mac", autocomplete: "off" }, "Shown in the audit trail."),
      el("fieldset", {}, el("legend", {}, "It may do"),
        ["no_destructive", "read_only", "full"].map((profile, index) => el("label", { className: "check" },
          el("input", { type: "radio", name: "profile", value: profile, checked: index === 0 }),
          el("span", {}, PROFILES[profile][0], el("br"), el("span", { className: "hint" }, PROFILES[profile][1]))))),
      usable.length > 1 && el("fieldset", {}, el("legend", {}, "It may use"),
        el("label", { className: "check" }, el("input", { type: "checkbox", name: "every", checked: true, onchange: (event) => { units.hidden = event.target.checked; } }),
          el("span", {}, "Every NAS, including ones added later")), units),
    ], "Create key", async (f) => {
      const limited = f.every && !f.every.checked;
      const nas = limited ? usable.map((item) => item.name).filter((name) => f["nas-" + name].checked) : null;
      if (limited && !nas.length) throw new Error("Choose at least one NAS.");
      const name = f.name.value.trim();
      const { token } = await api("POST", "keys", { name, profile: f.profile.value, nas });
      // First: the token cannot be shown again if refreshing the page fails.
      showKey(box, close, name, token);
      load().catch(() => {});
    }, close);
  });
}

function showKey(box, close, name, token) {
  const url = location.origin + data.mcp_path;
  box.replaceChildren(
    el("h2", { id: "dialog-title" }, "Key for " + name),
    el("p", { className: "sub" }, "Copy it now. The server keeps only a fingerprint and cannot show it again."),
    el("div", { className: "stack" },
      copyBox(token, "key"),
      el("div", { className: "field" }, el("span", {}, "Server address"), copyBox(url, "address")),
      el("div", { className: "field" }, el("span", {}, "Claude Code"),
        copyBox('claude mcp add --transport http synology ' + url + ' --header "Authorization: Bearer ' + token + '"', "command")),
      el("p", { className: "hint" }, "Other clients: send the header Authorization: Bearer, followed by the key."),
      el("div", { className: "buttons" }, el("button", { className: "main", onclick: close }, "Done"))));
}

function keyRow(key) {
  const reach = key.nas ? "only " + key.nas.join(", ") : "every NAS";
  const created = new Date(key.created_at).toLocaleDateString(undefined, { dateStyle: "medium" });
  return el("li", { className: "row plain" },
    el("div", {}, el("p", { className: "name" }, key.name),
      el("p", { className: "meta" }, [PROFILES[key.profile][0], reach, "created " + created].join(" · "))),
    el("div", { className: "actions" }, el("button", { className: "quiet danger", onclick: () => confirmDialog("Revoke the key for " + key.name + "?",
      "The client loses access at once. This cannot be undone.", "Revoke key", async () => {
        await api("POST", "keys/revoke", { name: key.name });
        await changed("Revoked");
      }) }, "Revoke")));
}

function keysPage() {
  const add = el("button", { className: "main", onclick: keyForm }, "Create a key");
  const setRequired = (required) => async () => {
    await api("POST", "keys/require", { required });
    await changed(required ? "Clients without a key are now refused" : "Clients without a key are accepted again");
  };
  return [
    el("div", { className: "title" },
      el("div", {}, el("h1", {}, "API keys"), el("p", { className: "sub" }, "How clients such as Claude prove who they are.")),
      data.keys.length > 0 && add),
    !data.require && el("div", { className: "note" },
      el("p", {}, el("strong", {}, "This server is open. "), "Any device that can reach it can use every tool without a key."),
      data.keys.length > 0 && el("button", { onclick: () => confirmDialog("Require a key from every client?",
        "Clients that do not send one yet lose access at once.", "Require keys", setRequired(true)) }, "Require keys")),
    data.keys.length
      ? el("ul", { className: "panel" }, data.keys.map(keyRow))
      : el("div", { className: "panel empty" }, el("h2", {}, "No keys yet"),
        el("p", { className: "sub" }, "Create one for each client and add it there. Then require keys, which closes the server to everyone else."), add),
    data.require && el("div", { className: "panel setting" },
      el("div", {}, el("h2", {}, "Keys are required"),
        el("p", { className: "sub" }, data.require_fixed ? "Set by MCP_REQUIRE_API_KEY in the environment." : "Requests without a valid key are refused.")),
      !data.require_fixed && el("button", { onclick: () => confirmDialog("Accept clients without a key?",
        "Any device that can reach the server can then use every tool.", "Stop requiring keys", setRequired(false)) }, "Stop requiring keys")),
  ];
}

// ---- activity

const activity = { changes: true, entries: null, enabled: true };

async function loadActivity() {
  const mine = visit;
  const { changes } = activity;
  const answer = await api("GET", "activity" + (activity.changes ? "?changes=1" : ""));
  if (mine !== visit || changes !== activity.changes) return;
  Object.assign(activity, answer);
  if (location.hash === "#activity") render();
}

const OUTCOMES = { ok: "done", started: "started, no result recorded" };

function activityRow(entry) {
  const time = new Date(entry.ts);
  const who = entry.event === "admin" ? "portal" : entry.client || "client without a key";
  const outcome = OUTCOMES[entry.outcome] || String(entry.outcome);
  return el("li", { className: "row plain" },
    el("div", {}, el("p", { className: "name" }, entry.tool),
      el("p", { className: "meta" }, [who, outcome].concat(entry.target ? String(entry.target) : []).join(" · ")),
      entry.error && el("p", { className: "meta error" }, String(entry.error))),
    el("time", { className: "meta", dateTime: entry.ts, title: time.toLocaleString() },
      time.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })));
}

function activityPage() {
  const list = !activity.entries
    ? el("div", { className: "panel empty" }, el("p", { className: "sub" }, "Loading…"))
    : activity.entries.length
      ? el("ul", { className: "panel" }, activity.entries.map(activityRow))
      : el("div", { className: "panel empty" }, el("h2", {}, activity.enabled ? "Nothing yet" : "The audit trail is off"),
        el("p", { className: "sub" }, activity.enabled ? "Calls that change something appear here." : "Turn it on with MCP_AUDIT."));
  return [
    el("div", { className: "title" },
      el("div", {}, el("h1", {}, "Activity"), el("p", { className: "sub" }, "The latest calls and portal changes, up to 200.")),
      el("button", { onclick: (event) => { event.target.disabled = true; showActivity(); } }, "Refresh")),
    el("label", { className: "check filter" },
      el("input", { type: "checkbox", checked: activity.changes, onchange: (event) => { activity.changes = event.target.checked; showActivity(); } }),
      el("span", {}, "Only calls that can change something")),
    list,
  ];
}

function showActivity() {
  loadActivity().catch((failure) => { toast(failure.message, 8); if (data) render(); });
}

// ---- account

function accountPage() {
  return [
    el("div", { className: "title" }, el("div", {}, el("h1", {}, "Account"), el("p", { className: "sub" }, "Signed in as " + data.user + "."))),
    el("div", { className: "panel narrow" }, form([
      field("Current password", "current", { type: "password", required: true, autocomplete: "current-password" }),
      field("New password", "new", { type: "password", required: true, autocomplete: "new-password" }, "At least 10 characters. Signs out every other browser."),
      field("Repeat the new password", "again", { type: "password", required: true, autocomplete: "new-password" }),
    ], "Change password", async (f, node) => {
      if (f.new.value !== f.again.value) throw new Error("The two new passwords are different.");
      await api("POST", "password", { current: f.current.value, new: f.new.value });
      node.reset();
      toast("Password changed");
    })),
  ];
}

// ---- shell

const PAGES = { nas: ["NAS units", nasPage], keys: ["API keys", keysPage], activity: ["Activity", activityPage], account: ["Account", accountPage] };

function render() {
  const current = PAGES[location.hash.slice(1)] ? location.hash.slice(1) : "nas";
  document.title = PAGES[current][0] + " · Synology MCP";
  app.replaceChildren(
    el("header", {}, el("div", { className: "bar" }, brand(),
      el("nav", { "aria-label": "Portal" }, Object.entries(PAGES).map(([id, [label]]) =>
        el("a", { href: "#" + id, "aria-current": id === current ? "page" : null }, label))),
      el("button", { className: "quiet end", onclick: async () => { await api("POST", "logout"); start(); } }, "Sign out"))),
    el("main", {}, PAGES[current][1]().filter(Boolean)));
}

// Counts sign-ins and sign-outs, so that a late answer cannot bring back a page
// that was left.
let visit = 0;

async function load() {
  const mine = visit;
  const answer = await api("GET", "overview");
  if (mine !== visit) return;
  const first = !data;
  data = answer;
  if (first) openPage();
  else render();
}

async function start() {
  const mine = ++visit;
  data = null;
  document.querySelectorAll("dialog").forEach((box) => box.close());
  try {
    const state = await api("GET", "state");
    if (mine !== visit) return;
    if (state.setup) setupPage();
    else if (!state.user) loginPage();
    else await load();
  } catch (failure) {
    if (mine !== visit) return;
    gate("Something is wrong", failure.message, el("button", { onclick: start }, "Try again"));
  }
}

function openPage() {
  if (!data) return;
  render();
  if (location.hash === "#activity") showActivity();
}

addEventListener("hashchange", openPage);
start();
