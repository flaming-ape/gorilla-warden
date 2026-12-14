"use strict";
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const SERIES = ["--s1", "--s2", "--s3", "--s4", "--s5", "--s6", "--s7", "--s8"];
const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
// counts with thousands separators, as the Agent Alert System writes them ("1,000", never "1000"; simulation note 5)
const fmtCount = (n) => Number(n || 0).toLocaleString();
const fmtTok = (n) => n >= 1e6 ? (n / 1e6).toFixed(2) + "M" : n >= 1e3 ? (n / 1e3).toFixed(1) + "k" : String(Math.round(n || 0));
// dollars: cents from $1 up; below $1 enough digits that a small limit or spend never reads $0.00 ("$0.002", "$0.017";
// The initech's review 5, note 6: "$0.03 / $0.00 over"), at most 6, trailing zeros past the cents dropped
const fmtUsd = (n) => {
  n = Number(n) || 0;
  const a = Math.abs(n);
  if (a >= 1 || a === 0) return (n < 0 ? "-$" : "$") + a.toFixed(2);
  const d = Math.min(6, Math.max(2, Math.ceil(-Math.log10(a)) + 1));
  return (n < 0 ? "-$" : "$") + a.toFixed(d).replace(/(\.\d\d\d*?)0+$/, "$1");
};
const hhmm = (t) => new Date(t * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
let STATE = null, LIVE = null, timer = null, view = "dashboard";
// agent -> series colour while it has a line on the tokens chart (colour follows the entity, never its rank, and two
// lines never share one: the first-seen order modulo 7 repeated colours as the busiest seven changed; initech, Nov 4)
const colorOf = new Map();

try { const t = localStorage.getItem("gw-theme"); if (t) document.documentElement.dataset.theme = t; } catch (e) {}

const OFFLINE = "Can't reach Gorilla Warden. Is it still running? This page reconnects by itself when it's back.";
function offline(on) {   // a page-wide banner: forms and tiles would otherwise fail or freeze without a word
  const el = $("#offline");
  if (el) { el.textContent = OFFLINE; el.classList.toggle("hidden", !on); }
}
// the session token: kept in localStorage (per origin, port included) and sent in a header, never a cookie, so no
// other program on this computer gets it (browsers send cookies to every port; docs/design-dashboard-signin.md)
const TOKEN_KEY = "gw_token", SESSION_PATHS = ["/api/setup", "/api/login", "/api/password"];
function getToken() { try { return localStorage.getItem(TOKEN_KEY) || ""; } catch (e) { return ""; } }
function setToken(t) { try { if (t) localStorage.setItem(TOKEN_KEY, t); else localStorage.removeItem(TOKEN_KEY); } catch (e) {} }
const authHeader = () => { const t = getToken(); return t ? {"Authorization": "Bearer " + t} : {}; };
async function api(method, path, body) {
  let r;
  const sent = getToken();   // a 401 clears the token only if it's still this one (another tab may have signed in anew)
  try {
    r = await fetch(path, {method, headers: {"Content-Type": "application/json", "X-GW-UI": "1", ...authHeader()},
                           body: body === undefined ? undefined : JSON.stringify(body), credentials: "same-origin"});
  } catch (e) { offline(true); throw new Error(OFFLINE); }   // the browser's own text ("Failed to fetch") says nothing
  offline(false);
  let data = {};
  try { data = await r.json(); } catch (e) {}
  if (r.status === 401 && !path.startsWith("/api/login")) {
    if (getToken() === sent) { setToken(""); showAuth(false); }
    throw new Error("not signed in");
  }
  // a change that loosens protection (audit 2, initech, Nov 24): the server asks for the dashboard password again; ask in
  // GW's own dialog and send the same change again with it (a wrong one asks again; Cancel changes nothing)
  if (r.status === 403 && data.password_needed && body && typeof body === "object") {
    const pw = await promptDlg("Type your dashboard password", data.error, "Confirm", "", true);
    if (pw === null || pw === "") {
      const err = new Error("Nothing was changed. This change needs your dashboard password.");
      err.status = 403; err.cancelled = true; throw err;
    }
    return api(method, path, {...body, confirm_password: pw});
  }
  if (!r.ok) {
    // plain words first; the code only after "Advanced:" (the initech's standing order, Nov 18)
    // a server message may carry its technical details apart ("advanced"): they follow "Advanced:" (Nov 18)
    const err = new Error(data.error ? data.error + (data.advanced ? `\nAdvanced: ${data.advanced}` : "") : (r.status >= 500
      ? `Gorilla Warden ran into a problem. Try again. If it keeps happening, use Report a bug.\nAdvanced: error code ${r.status}.`
      : `That didn't work. Try again, or reload the page.\nAdvanced: error code ${r.status}.`));
    err.status = r.status; err.advanced = data.advanced;
    throw err;
  }
  if (data.token && SESSION_PATHS.includes(path)) setToken(data.token);   // not an agent's token (rotate)
  return data;
}
// signing in or out in one tab follows in the others
addEventListener("storage", (e) => {
  if (e.key !== TOKEN_KEY && e.key !== null) return;
  if (!getToken()) showAuth(false);
  else if (!$("#auth").classList.contains("hidden")) start();
});

// the one-time setup link (<dashboard address>/#setup=<code>): the code is in the fragment so it never reaches the
// server's logs; keep it for this tab and take it out of the address bar
const SETUP_KEY = "gw_setup";
let setupCodeMem = "";
const setupCodeFrom = (v) => { v = String(v || "").trim(); const i = v.indexOf("#setup=");
  return (i >= 0 ? v.slice(i + 7) : v).split("&")[0].trim(); };
function setupCode() { try { return sessionStorage.getItem(SETUP_KEY) || setupCodeMem; } catch (e) { return setupCodeMem; } }
function keepSetupCode(c) { setupCodeMem = c; try { if (c) sessionStorage.setItem(SETUP_KEY, c); else sessionStorage.removeItem(SETUP_KEY); } catch (e) {} }
function takeSetupLink() {
  if (!/^#setup=/.test(location.hash)) return false;
  keepSetupCode(setupCodeFrom(location.hash));
  history.replaceState(null, "", location.pathname + location.search);
  return true;
}
takeSetupLink();
addEventListener("hashchange", () => { if (takeSetupLink() && setupMode) showAuth(true); });   // pasted into this tab

// ---------------------------------------------------------------- auth
let setupMode = false;
let dialogWait = null;
function showAuth(setup, hint, byDialog) {
  // already on this screen (a timer's request refused after sign-out): leave it as the user has it, fold-out and
  // typing included (the initech's Windows check, Nov 21: "Forgot your password?" closed by itself while he read it)
  const again = !$("#auth").classList.contains("hidden") && setupMode === setup;
  setupMode = setup;
  // macOS system install (initech, Nov 18, 3a): the password is chosen in the Mac's own dialog, so no form here; the page
  // turns into Sign in once it's set
  const dialog = !!(setup && byDialog);
  $("#auth-form").classList.toggle("by-dialog", dialog);
  clearInterval(dialogWait); dialogWait = null;
  if (dialog) dialogWait = setInterval(async () => {
    try { const s = await api("GET", "/api/session"); if (!s.setup_needed) { clearInterval(dialogWait); showAuth(false); } } catch (err) {}
  }, 3000);
  clearInterval(timer); flowStop();
  $("#app").classList.add("hidden"); $("#auth").classList.remove("hidden");
  $("#auth-title").textContent = setup ? "Set an admin password" : "Sign in";
  document.title = (setup ? "Set up" : "Sign in") + " · Gorilla Warden";
  $("#auth-sub").textContent = setup ? "First start: choose the password that protects this dashboard and your stored keys."
                                     : "Enter the Gorilla Warden admin password.";
  $("#auth-pw-label").textContent = setup ? "Password (at least 8 characters)" : "Password";  // the rule before typing
  $("#auth-pw").minLength = setup ? 8 : 0;
  if (!again) { $("#auth-show").checked = false; showPw(false); }
  pwHint();
  $("#auth-pw2-wrap").classList.toggle("hidden", !setup);
  $("#auth-scope").classList.toggle("hidden", !setup);    // what it can and can't see (the initech, #21)
  // Initech, Nov 13: a way to reset a forgotten password from the sign-in page. Only on the machine itself (a web reset
  // would let anyone who reaches the page take over), so the page says how; not shown while setting the first one
  $("#auth-forgot").classList.toggle("hidden", setup); if (!again) $("#auth-forgot").open = false;   // open until clicked closed
  // set up without the link's code: where to get one, and a field to paste it (or the whole link)
  const ask = setup && !setupCode();
  $("#auth-hint").textContent = ask ? (hint || "Open the setup link Gorilla Warden made when it was installed.") : "";
  $("#auth-hint").classList.toggle("hidden", !ask);
  $("#auth-code-wrap").classList.toggle("hidden", !ask);
  $("#auth-pw").autocomplete = setup ? "new-password" : "current-password";
  if (dialog) macSetupPage();
  if (!dialog && !again) (ask ? $("#auth-code") : $("#auth-pw")).focus();
}
// macOS system install before setup: the initech's words (Nov 18). The command breaks only between words (each word kept
// whole: "reset-password" must not split at its hyphen), and copies as typed
const MAC_SETUP_CMD = "sudo /Library/GorillaWarden/app/gorilla-warden admin reset-password --type-password";
function macSetupPage() {
  $("#auth-title").textContent = "Set your dashboard password";
  document.title = "Set up · Gorilla Warden";
  $("#auth-sub").textContent = "On a Mac, the password is set outside the browser, so no other program can set it before you.";
  $("#auth-hint").innerHTML = `<ol class="mac-steps"><li>Click the ape icon in the menu bar.</li><li>Choose <b>Set dashboard password</b>.</li>`
    + `<li>Enter your Mac's password when asked, then choose your dashboard password.</li></ol>`
    + `<p class="mac-then">This page turns into Sign in by itself once it's set.</p>`
    + `<p class="mac-adv">Advanced, in Terminal:</p><code class="mac-cmd">`
    + MAC_SETUP_CMD.split(" ").map(w => `<span>${esc(w)}</span>`).join(" ") + `</code>`;
  $("#auth-hint").classList.remove("hidden");
}
// The initech's Oct 19 test: say the rule before typing, count down while typing, and let the password be seen
function showPw(on) { for (const id of ["#auth-pw", "#auth-pw2"]) $(id).type = on ? "text" : "password"; }
function pwHint() {
  const n = $("#auth-pw").value.length, h = $("#auth-pw-hint");
  h.classList.toggle("hidden", !setupMode || n === 0);
  h.textContent = n >= 8 ? "Long enough." : `${8 - n} more character${8 - n === 1 ? "" : "s"} needed.`;
}
$("#auth-show").addEventListener("change", (e) => showPw(e.target.checked));
$("#auth-pw").addEventListener("input", pwHint);
$("#auth-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("#auth-err").textContent = "";
  const pw = $("#auth-pw").value, body = {password: pw};
  if (setupMode && pw !== $("#auth-pw2").value) { $("#auth-err").textContent = "The passwords don't match."; return; }
  if (setupMode) {
    body.setup_token = setupCodeFrom($("#auth-code").value) || setupCode();
    if (!body.setup_token) { $("#auth-err").textContent = "Paste the setup link or code first."; $("#auth-code").focus(); return; }
  }
  try {
    await api("POST", setupMode ? "/api/setup" : "/api/login", body);
    $("#auth-pw").value = $("#auth-pw2").value = $("#auth-code").value = ""; keepSetupCode("");
    $("#auth-show").checked = false; showPw(false); pwHint();
    start();
  } catch (err) {
    $("#auth-err").textContent = err.message;
    if (setupMode && err.status === 403) {   // the code is wrong or a newer link replaced it: ask for another
      keepSetupCode(""); $("#auth-code").value = "";
      $("#auth-hint").classList.add("hidden"); $("#auth-code-wrap").classList.remove("hidden");   // the error has the hint
    }
  }
});
// CSV download: a plain link can't send the header, so it carries a single-use ticket (60 s, for this query only)
async function exportDownload(params) {
  $("#export-err").textContent = "";
  try {
    const {ticket} = await api("POST", "/api/export-ticket", params);
    const dl = document.createElement("a");
    dl.href = "/api/export.csv?" + new URLSearchParams({...params, ticket});
    dl.download = ""; document.body.appendChild(dl); dl.click(); dl.remove();
  } catch (err) { $("#export-err").textContent = err.message; }
}
$$("[data-export]").forEach(a => a.onclick = (e) => { e.preventDefault(); exportDownload({days: a.dataset.export}); });
// "Download usage" opens and closes its options (flight note 12); Escape or a click elsewhere closes them
const exportPanel = (open) => { $("#export-panel").classList.toggle("hidden", !open); $("#export-open").setAttribute("aria-expanded", String(open));
                                 shut("export", open ? () => exportPanel(false) : null, () => view === "usage"); };
$("#export-open").onclick = () => exportPanel($("#export-panel").classList.contains("hidden"));
// "How it's counted" floats over the Usage tab (flight note 10): closed the same ways
const closeHow = () => { const h = $("#savings details[open]"); if (h) h.open = false; };
document.addEventListener("click", (e) => { if (!e.target.closest(".export-wrap")) exportPanel(false);
                                            if (!e.target.closest("#savings details")) closeHow(); });
// The initech's no-load review (Nov 12), item 8: whatever a button or link opens closes when it's pushed again, and Escape
// closes the last thing opened (one per press). Dialogs close themselves on Escape (showModal); the rest register here:
// OPENERS lists them (tests/test_noload_review.py checks each is wired)
const OPENERS = ["details", "export", "expand", "alerts-tile", "light-fleet", "known-limits"];
const OPEN = [];      // [key, close] in the order opened
function shut(key, close, shown) {
  const i = OPEN.findIndex(o => o[0] === key); if (i >= 0) OPEN.splice(i, 1);
  if (close) OPEN.push([key, close, shown || (() => true)]);
}
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape" || document.querySelector("dialog[open]")) return;    // an open dialog takes it itself
  for (let i = OPEN.length - 1; i >= 0; i--) {
    const [key, close, shown] = OPEN[i];
    if (!shown()) continue;                       // on another tab now: left as it is
    // typing in the setup guide's fields: Escape isn't "go back"
    if (key === "known-limits" && e.target.closest && e.target.closest("input, textarea, select")) return;
    OPEN.splice(i, 1); e.preventDefault(); close(); return;
  }
});
// a <details> opened by its summary: closed by its summary again (native) or by Escape
document.addEventListener("toggle", (e) => {
  const d = e.target; if (!(d instanceof HTMLDetailsElement)) return;
  const key = "details:" + (d.id || [...document.querySelectorAll("details")].indexOf(d));
  shut(key, d.open ? () => { d.open = false; } : null, () => d.offsetParent !== null);
}, true);
$("#logout").onclick = async () => {
  flowStop();
  try { await api("POST", "/api/logout", {}); } finally { setToken(""); showAuth(false); }
};
$("#password").onclick = () => {
  $("#dlg-body").innerHTML = `<h2>Change the admin password</h2><p class="sub">Every other browser signed in to this dashboard is signed out.</p>
    <form id="pw-form" class="form">
    <label class="f">Current password <input type="password" name="current" autocomplete="current-password" required></label>
    <label class="f">New password (at least 8 characters) <input type="password" name="new" autocomplete="new-password" minlength="8" required></label>
    <label class="f">New password again <input type="password" name="new2" autocomplete="new-password" required></label>
    <label class="f"><span><input type="checkbox" id="pw-show"> Show passwords</span></label>
    <button class="btn primary" type="submit">Change password</button></form><div class="err" role="alert" id="pw-err"></div>`;
  $("#pw-show").addEventListener("change", (e) => {
    for (const i of $("#pw-form").querySelectorAll("input[autocomplete$=password]")) i.type = e.target.checked ? "text" : "password";
  });
  $("#pw-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = Object.fromEntries(new FormData(e.target));
    if (f.new !== f.new2) { $("#pw-err").textContent = "The new passwords don't match."; return; }
    try { await api("POST", "/api/password", {current: f.current, new: f.new}); $("#dlg-body").innerHTML = "<h2>Password changed</h2><p>Other browsers have been signed out.</p>"; openDlg(); }
    catch (err) { $("#pw-err").textContent = err.message; }
  });
  openDlg();
};
// offered by itself after a crash, a rolled-back update or an update that couldn't be installed: once per event
let OFFER = null;
function renderReportOffer(o) {
  OFFER = o || null;
  $("#report-offer").classList.toggle("hidden", !OFFER);
  if (OFFER) $("#ro-text").textContent = `Something went wrong. ${OFFER.why}`
    + (OFFER.more ? ` (${OFFER.more} other problem${OFFER.more === 1 ? "" : "s"} this week too.)` : "") + " Want to send us a report?";
}
async function reportOfferSeen() {
  try { renderReportOffer((await api("POST", "/api/report/offer-seen", {})).report_offer); } catch (e) {}
}
$("#ro-yes").onclick = () => {
  const why = OFFER ? OFFER.why : "";
  reportOfferSeen(); $("#report").click();
  $("#rp-form [name=what]").value = why ? `Gorilla Warden said: ${why}\n\n` : "";
};
$("#ro-no").onclick = reportOfferSeen;
// Windows set to approve administrator rights without asking (audit 2 item 10, gw/uaccaution.py): once, until "Don't show again"
// (initech, Dec 7, 1.1 review item 6: "Got it" next to the window's own "Close" couldn't be told apart; now named for what it does)
let UAC = null;
function renderUacCaution(u) {
  UAC = u || null;
  $("#uac-caution").classList.toggle("hidden", !UAC);
}
async function uacCautionSeen() {
  try { renderUacCaution((await api("POST", "/api/uac-caution/seen", {})).uac_caution); } catch (e) {}
}
$("#uc-ok").onclick = uacCautionSeen;
$("#uc-how").onclick = () => {
  const adv = UAC && UAC.reason === "off" ? "User Account Control is off (EnableLUA = 0)."
    : "Administrators are approved without a prompt (ConsentPromptBehaviorAdmin = 0).";
  $("#dlg-body").innerHTML = `<h2>Turn the Windows administrator prompt back on</h2>
    <p class="sub">Gorilla Warden relies on Windows asking before a program gets administrator rights. Right now Windows doesn't ask, so an agent running on an administrator account could change Gorilla Warden's settings or stop it.</p>
    <ol style="margin:8px 0 8px 18px;padding:0;line-height:1.6">
      <li>Open the Start menu and type <b>UAC</b>.</li>
      <li>Click <b>Change User Account Control settings</b>.</li>
      <li>Move the slider to any setting except <b>Never notify</b>, then click <b>OK</b>.</li>
      <li>Restart the computer if Windows asks you to.</li></ol>
    <p class="muted">If the slider can't be moved, your organization manages this setting: ask your IT team.</p>
    <p class="muted" style="font-size:12px">Advanced: ${adv}</p>
    <div class="row"><button class="btn" id="uc-dlg-ok">Don't show again</button></div>`;
  $("#uc-dlg-ok").onclick = () => { uacCautionSeen(); $("#dlg").close(); };
  openDlg();
};
// report a bug (plan 10, the initech's Oct 16 notice): built by the dashboard, shown in full and editable; it only leaves this
// computer when the user saves it or sends it from their own mail program. Nothing is sent by Gorilla Warden itself.
$("#report").onclick = () => {
  $("#dlg-body").innerHTML = `<h2>Report a bug</h2>
    <p class="sub">You'll see the whole report before it goes anywhere, and you can change or delete any line.</p>
    <form id="rp-form" class="form">
    <label class="f">What happened? <textarea name="what" rows="4" maxlength="8000" placeholder="What you did, what you expected, what happened instead"></textarea></label>
    <label class="f">Your email, if you'd like a reply (optional) <input type="email" name="email" maxlength="200" autocomplete="email"></label>
    <button class="btn primary" type="submit">Show the report</button></form><div class="err" role="alert" id="rp-err"></div>
    <div id="rp-out" hidden><label class="f">The report (edit or delete anything) <textarea id="rp-text" rows="14" spellcheck="false" style="font-family:monospace;font-size:12px"></textarea></label>
    <p class="muted" id="rp-removed"></p>
    <details id="rp-logs"><summary>Read the log lines in full (as first built, before your edits)</summary><div id="rp-loglist"></div></details>
    <div class="card" style="margin:10px 0;padding:10px 14px"><b>Before you send</b>
      <p style="margin:6px 0">This report includes only what we need to find and fix the problem:</p>
      <ul style="margin:0 0 6px 18px;padding:0"><li>Your Gorilla Warden version and operating system</li><li>Recent errors and blocked requests, with the reason for each</li><li>Your settings, with all API keys removed</li></ul>
      <p style="margin:6px 0">It never includes your API keys, your prompts or responses, or personal information.<br>You can review everything below before sending. Nothing is sent until you click Send report.</p>
      <label style="display:flex;gap:8px;align-items:flex-start"><input type="checkbox" id="rp-consent"> I agree to send this report to Flaming Ape LLC to help fix the problem.</label></div>
    <div class="row"><button class="btn primary" id="rp-mail" disabled>Send report</button><button class="btn" id="rp-save">Save a copy</button></div>
    <p class="muted" id="rp-note" role="status"></p></div>`;
  let rep = null;
  $("#rp-consent").onchange = (e) => { $("#rp-mail").disabled = !e.target.checked; };
  $("#rp-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = Object.fromEntries(new FormData(e.target));
    try { rep = await api("POST", "/api/report", {what: f.what, email: f.email}); }
    catch (err) { $("#rp-err").textContent = err.message; return; }
    $("#rp-text").value = rep.text;
    const n = Object.values(rep.removed || {}).reduce((a, b) => a + b, 0);
    $("#rp-removed").textContent = n ? `${n} item${n === 1 ? " was" : "s were"} removed automatically (they looked like keys, sign-in details or prompt text).` : "Nothing needed removing.";
    // each log line folded to its start, unfolded to read it in full (as it is in the report)
    const logs = rep.log_lines || [];
    $("#rp-logs").hidden = !logs.length;
    $("#rp-loglist").innerHTML = logs.map(l => l.length > 140
      ? `<details style="margin:4px 0"><summary style="font-family:monospace;font-size:12px">${esc(l.slice(0, 140))}…</summary><pre style="white-space:pre-wrap;font-size:12px;margin:4px 0">${esc(l)}</pre></details>`
      : `<div style="font-family:monospace;font-size:12px;margin:4px 0">${esc(l)}</div>`).join("");
    $("#rp-out").hidden = false;
  });
  const saveCopy = () => {
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([$("#rp-text").value], {type: "text/plain"}));
    a.download = rep.file_name; document.body.appendChild(a); a.click(); a.remove();
  };
  $("#rp-save").onclick = () => { saveCopy(); $("#rp-note").textContent = `Saved a copy (${rep.file_name}) for your records.`; };
  // Send report (initech, Oct 16: email): the user's mail program opens with the report addressed to support; the
  // user presses send there. Too long for a mail link: saved as a file to attach, and the mail says so.
  $("#rp-mail").onclick = () => {
    if (!$("#rp-consent").checked) return;
    const text = $("#rp-text").value, subject = encodeURIComponent("Gorilla Warden bug report");
    let body = text, long = false;
    if (encodeURIComponent(text).length > 1800) {   // mail programs cut long mailto: links
      long = true; saveCopy();
      body = `The report is in the file ${rep.file_name} (saved where your browser saves downloads). Please attach it to this email.`;
    }
    location.href = `mailto:${encodeURIComponent(rep.email_to)}?subject=${subject}&body=${encodeURIComponent(body)}`;
    $("#rp-note").textContent = `Your mail program opens with the report addressed to ${rep.email_to}; press send there.`
      + (long ? ` The report is too long for the email itself, so it was saved as ${rep.file_name}: attach that file.` : "");
  };
  openDlg();
};
$("#theme").onclick = () => {
  const dark = matchMedia("(prefers-color-scheme: dark)").matches;
  const cur = document.documentElement.dataset.theme || (dark ? "dark" : "light");
  const next = cur === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  try { localStorage.setItem("gw-theme", next); } catch (e) {}
  if (LIVE) renderLive();
  renderFlowWindow();
};

// ---------------------------------------------------------------- navigation
$$("nav button").forEach(b => b.onclick = () => { shut("known-limits", null); AGENT_FILTER = null; AGENT_FOCUS = null; EVENT_FILTER = null; go(b.dataset.view); });
$$("#v-team .subtabs button").forEach(b => b.onclick = () => go("team", b.dataset.team));
$$("#v-settings .subtabs button").forEach(b => b.onclick = () => go("settings", b.dataset.settingsTab));
$$("#v-connections .subtabs button").forEach(b => b.onclick = () => go("connections", b.dataset.addTab));
$$("#v-limits .subtabs button").forEach(b => b.onclick = () => go("limits", b.dataset.limitsTab));
// Paid Tier Tools (beta list item 3; one tab with sub-tabs since the initech's Nov 10 flight note 3): planned paid features, a summary each and a link to the interest form. Showing one
// makes no request; the link opens in the browser only when clicked and carries no data (no query string).
// Summaries are drafts until the initech approves them; no dates or prices.
const TEAM_INTEREST_URL = "mailto:support@flamingape.ai";   // the website's interest form, once the initech gives its address
const TEAM = {
  installs: ["Central view of all installs", "See every Gorilla Warden in your company in one place: the agents, spend, limits and alerts of each computer, live, from one dashboard."],
  policies: ["Company-wide rules", "Set limits, allowed models and loop stops once and apply them to every computer, instead of changing each one by hand."],
  budgets: ["Company-wide budgets & reports", "One budget for a team or the whole company across all its computers, and spend reports by team, agent and project."],
  history: ["Admin change history", "A record of who changed which setting, limit or key, on which computer, and when."],
  alerts: ["Slack/Teams alerts", "Limit warnings, loop stops and blocked agents posted to a Slack or Microsoft Teams channel, as well as the desktop and email alerts you have today."],
  support: ["Support", "Contracted support from the people who build Gorilla Warden. The free version has community help in GitHub issues."],
};
// the live views (the initech's round 2: one pane each, no page scroll): all fed by the same 2.5 s poll
const LIVE_VIEWS = new Set(["dashboard", "usage", "limits", "events"]);
let TEAM_SUB = "installs";   // the Paid Tier Tools sub-tab last shown
let SETTINGS_SUB = "alerts";  // the Settings sub-tab last shown
let ADD_SUB = "add";          // the Add/Remove AI Agent sub-tab last shown
let LIMITS_SUB = "agents";    // the Limits sub-tab last shown
function subtab(sec, attr, cur) {
  $$(`#v-${sec} .subtabs button`).forEach(b => b.setAttribute("aria-selected", String(b.dataset[attr + "Tab"] === cur)));
  $$(`#v-${sec} [data-${attr}]`).forEach(c => c.classList.toggle("hidden", c.dataset[attr] !== cur));
}
function go(v, team) {
  view = v;
  $$("nav button").forEach(b => b.dataset.view === v ? b.setAttribute("aria-current", "page") : b.removeAttribute("aria-current"));
  if (v === "team") {
    if (TEAM[team]) TEAM_SUB = team;
    team = TEAM_SUB;
    $$("#v-team .subtabs button").forEach(b => b.setAttribute("aria-selected", String(b.dataset.team === team)));
  }
  if (v === "settings") {
    if (["alerts", "updates", "history", "known", "look"].includes(team) || (team === "subs" && (STATE.subscriptions || {}).available)) SETTINGS_SUB = team;
    subtab("settings", "settings", SETTINGS_SUB);
  }
  if (v === "connections") { if (["add", "programs", "remove"].includes(team)) ADD_SUB = team; subtab("connections", "add", ADD_SUB); }
  if (v === "limits") { if (["agents", "all"].includes(team)) LIMITS_SUB = team; subtab("limits", "limits", LIMITS_SUB); if (STATE) renderAllLimits(); }
  const t = v === "team" ? TEAM[team] : null;
  document.title = (t ? t[0] : {dashboard: "Dashboard", usage: "Usage", limits: "Limits", events: "Limit events",
                                 agents: "Active AI Agents", providers: "Add/Remove Provider", connections: "Add/Remove AI Agent",
                                 settings: "Settings"}[v]) + " · Gorilla Warden";
  ["dashboard", "usage", "limits", "events", "agents", "providers", "connections", "settings", "team"].forEach(x => $("#v-" + x).classList.toggle("hidden", x !== v));
  if (t) { $("#team-title").textContent = t[0]; $("#team-summary").textContent = t[1]; $("#team-interest").href = TEAM_INTEREST_URL; }
  else if (v === "dashboard") flowRefresh();
  else if (LIVE_VIEWS.has(v)) { poll(); if (v === "usage") flowRefresh(); }
  else loadState();
  if (v === "agents") { agentsTick = 0; agentsFlow(); }
  if (v === "events" && EVENT_FILTER) loadEventFilter();
  if (v === "connections" && ADD_SUB === "add" && STATE && !$("#add-flow").innerHTML) addFlow(1);
}
// the Agents tab's "no price" notes come with the data-flow figures, refreshed on the Dashboard only: once here,
// ...and the limits' % used with the Limits tab's meters (Active AI Agents, the initech's Nov 12 spec): fetched together
// While the tab is open it is refreshed every 5 s (the initech's walkthrough note 4: "active" follows the agent's work), the
// meters every third time; only the lines that changed are redrawn
let agentsTimer = null, agentsTick = 0;
async function agentsFlow() {
  clearTimeout(agentsTimer); agentsTimer = null;
  try {
    const live = agentsTick++ % 3 === 0 || !LIVE;
    const [f, l] = await Promise.all([api("GET", "/api/flow?models=1"), live ? api("GET", "/api/live").catch(() => null) : null]);
    FLOW.data = f; FLOW.startsSince = []; FLOW.answeredSince = []; if (l) { LIVE = l; meterBase(f); }
    if (STATE) renderAgents();
  } catch (e) {}
  if (view === "agents") agentsTimer = setTimeout(() => { if (view === "agents" && !document.hidden) agentsFlow(); else agentsTimer = null; }, 5000);
}
document.addEventListener("visibilitychange", () => { if (!document.hidden && view === "agents" && !agentsTimer) agentsFlow(); });

// ---------------------------------------------------------------- mode switch
const MODE_TIP = "Armed: Gorilla Warden stops any agent that hits a limit or gets stuck in a loop. Disarmed: Gorilla Warden keeps watching, counting and alerting, but stops nothing.";
function renderMode(mode) {
  const on = mode === "on";
  $("#mode").setAttribute("aria-checked", String(on));
  // The initech's no-load review (Nov 12): Armed / Disarmed, not "guardrails"
  $("#mode-label").textContent = on ? "Armed · Protection Enabled" : "Disarmed · Watch only";
}
// Watch only watches and alerts, never reacts (the initech's review 8, note 6)
const DISARM_TEXT = "It will keep watching, counting and alerting you, but won't stop any agent or change any request until you arm it again.";
$("#mode").onclick = async () => {
  const on = $("#mode").getAttribute("aria-checked") === "true";
  // GW's own dialog, as Resume and Release (the initech's review 7, note 4); not the browser's ("127.0.0.1:48980 says")
  if (on && !await confirmDlg("Disarm Gorilla Warden?", DISARM_TEXT + " " + LOOSEN_TEXT, "Disarm")) return;
  let r;
  try { r = await api("POST", "/api/mode", {mode: on ? "off" : "on"}); }
  catch (e) { if (!e.cancelled) await alertDlg("Not changed: " + e.message); return; }
  renderMode(r.mode);
};

// ---------------------------------------------------------------- dashboard
function slots(agents) {
  const named = agents.filter(a => a !== "Other"), used = new Set();
  for (const [a, c] of [...colorOf]) { if (named.includes(a)) used.add(c); else colorOf.delete(a); }  // freed when its line goes
  for (const a of named) if (!colorOf.has(a)) {
    const c = SERIES.slice(0, 7).find(x => !used.has(x));      // --s8 is red, kept for "blocked"
    colorOf.set(a, c); used.add(c);
  }
  return (a) => a === "Other" ? "--neutral-bar" : colorOf.get(a);
}
async function poll() {
  if (!LIVE_VIEWS.has(view) || document.hidden) return;
  const asked = performance.now();
  try { LIVE = await api("GET", "/api/live"); renderMode(LIVE.mode); renderReportOffer(LIVE.report_offer); renderLight(LIVE.light, asked); renderLive(); } catch (e) {}
  if (view === "events" && EVENT_FILTER) loadEventFilter();
}
// a field's ↺ (initech, Nov 4, round 2), shown on hover: after a confirm the field counts from then on and says
// "since HH:MM". Display only: the server keeps the field's value at the reset and shows the difference; usage
// records, the spend limits count and the limits themselves are untouched (gw/fieldresets.py)
const resetIco = (field, label) => `<button class="reset-ico" data-field-reset="${field}" title="Reset this count" aria-label="Reset ${esc(label)}">↺</button>`;
const sinceWord = (ts) => ts ? `since ${hhmm(ts)}` : "";
function alertsTile() {
  // the boxes' own numbers, from the same snapshot (the initech's load review, note 12); "N warnings" shows only the stopped
  // box, "N cautions" only the caution box (review 4, note 5), the rest of the tile both
  const f = (FLOW.data || {}).fleet, k = (f && f.counts) || {};
  const w = k.warnings || 0, c = k.cautions || 0, since = f && f.since ? ` since the last Reset All (${hhmm(f.since)})` : "";
  const words = `${fmtCount(w)} warning${w === 1 ? "" : "s"} · ${fmtCount(c)} caution${c === 1 ? "" : "s"}`;
  return `<div class="card tile alerts" id="tile-alerts"><button class="tmain" data-alerts-tile title="Agent Alert System entries${since}, acknowledged or not: ${esc(words)}. Click to see them all."
    aria-label="Warning/Caution Summary: ${f ? fmtCount(w + c) : "not loaded yet"}, ${esc(words)}. Show the Agent Alert System"><span class="label">Warning/Caution Summary</span>
    <span class="value">${f ? fmtCount(w + c) : "…"}</span></button><div class="note"><button class="w" data-alerts-box="red" title="Show only the warnings (stopped agents)"><span data-count="warnings">${fmtCount(w)}</span> warning${w === 1 ? "" : "s"}</button> · <button class="c" data-alerts-box="yellow" title="Show only the cautions"><span data-count="cautions">${fmtCount(c)}</span> caution${c === 1 ? "" : "s"}</button></div></div>`;
}
document.addEventListener("click", async (e) => {
  const t = e.target.closest("[data-alerts-tile], [data-alerts-box]"); if (!t) return;
  const want = t.dataset.alertsBox || null;
  if (FLEET.force && FLEET.expand === want) {      // pushed again: closed (item 8)
    FLEET.force = false; FLEET.expand = null; FLEET.all = null; shut("alerts-tile", null); renderFlowWindow(); return;
  }
  FLEET.force = true;
  if (FLEET.expand !== want) { FLEET.expand = null; if (want) await fleetExpand(want); else renderFlowWindow(); }
  shut("alerts-tile", () => { FLEET.force = false; FLEET.expand = null; FLEET.all = null; renderFlowWindow(); }, () => view === "dashboard");
  $("#flow").scrollIntoView({behavior: "smooth", block: "nearest"});
});
function renderLive() {
  const t = LIVE.tiles, since = t.since || {}, today = (k, word) => since[k] ? sinceWord(since[k]) : word;
  const tiles = [
    // the same total as the Agent Alert System's "N AGENTS MONITORED" (initech, Nov 5: numbers add up); the 30-day
    // active count is the note, worded so it can't read as a second total
    // the notes are short enough for the tile (the initech's Nov 10 flight note 7); the full wording on hover
    // the 30 days also count agents removed since (and helpers not seen today): "0 · 1 active" read as a
    // contradiction, "used" said it is history (the initech, re-flight note 5); "1,000 used in 30 days" was cut off at 1366
    // wide (simulation finding 3), so the note is shorter and the hover says "sent requests ... including any removed"
    // no "Total Agents" tile (the initech's load review, note 14): the Agent Alert System's lines count the agents
    ["Tokens", fmtTok(t.tokens), today("tokens", "today, all agents"), "tokens"],
    ["API spend", fmtUsdFine(t.api_usd), today("api_usd", "today"), "api_usd", since.api_usd ? "" : "billed per token, today"],
    // a build without subscription pass-through (every beta build) has no subscription use to show, and a build
    // with it only once it's switched on (the initech's review 7, note 1: subscriptions are off for the beta)
    !(t.subscriptions && (STATE.subscriptions || {}).on) ? null
      : t.plan ? ["Subscription plan", Math.round(t.plan.used * 100) + "%", `of the ${t.plan.label}, as reported by the provider`]
      : ["Subscription use", fmtTok(t.sub_tokens) + " tokens", today("sub_tokens", "today"), "sub_tokens", since.sub_tokens ? "" : "today; plan use shows after the first reply"],
    ["Requests", fmtCount(t.requests), today("requests", "today"), "requests"],
    // the Agent Alert System's own totals, WARNING + CAUTION (initech, Nov 12, note B: "Warnings 0" sat under a red
    // "WARNING: 9"); a button that opens its list, acknowledged ones included
    {html: alertsTile()},
    ["Blocked", fmtCount(t.blocks), since.blocks ? sinceWord(since.blocks) : "requests refused", "blocks"],
    ["Loops stopped", fmtCount(t.loops), since.loops ? sinceWord(since.loops) : "runaways halted", "loops", since.loops ? "" : "runaway agents halted"],
    // "(est.)" in the note: the label was cut to "Bloat removed (e..." at every window size (simulation note 8)
    ["Bloat removed", fmtUsdFine(t.saved_usd), (since.saved_usd ? sinceWord(since.saved_usd) : "today") + " (est.)", "saved_usd", "estimated: " + (since.saved_usd ? sinceWord(since.saved_usd) : t.saved_note || "trimming repeated text and reusing identical answers, today")],
  ];
  const html = tiles.filter(Boolean).map((x) => x.html !== undefined ? x.html : ((l, v, n, k, full) => `<div class="card tile${k && since[k] ? " since" : ""}"${k === "api_usd" ? ` data-money="api_spend" data-v="${t.api_usd || 0}"` : ""}>${k ? resetIco("tile." + k, l) : ""}<div class="label" title="${esc(l)}">${esc(l)}</div><div class="value">${esc(v)}</div><div class="note" title="${esc(full || n)}">${esc(n)}</div></div>`)(...x)).join("");
  // redrawn only when changed: a redraw under the pointer would hide the ↺ it is about to click
  if ($("#tiles").dataset.html !== html) { $("#tiles").innerHTML = html; $("#tiles").dataset.html = html; }
  renderTokChart(); renderReqChart(); renderMeters(); renderEvents(); renderWaiting(); loadSavings(); browserAlerts(LIVE.alerts || [], LIVE.alerts_boot);
}
// savings box (plan D, #18): by source, with "How it's counted"; fetched at most every 30 s or on a period change
let SV = {days: 1, at: 0, busy: false, again: false};
async function loadSavings(force) {
  if (SV.busy) { SV.again = SV.again || force; return; }      // a period change while loading: fetch again after
  if (!force && Date.now() - SV.at < 30000) return;
  SV.busy = true;
  const days = SV.days;
  try { const d = await api("GET", "/api/savings?days=" + days); if (days === SV.days) renderSavings(d); }
  catch (e) {} finally {
    SV.busy = false; SV.at = Date.now();                        // a failed fetch waits too, not every 2.5 s
    if (SV.again || days !== SV.days) { SV.again = false; loadSavings(true); }
  }
}
function renderSavings(d) {
  const usd = n => (n < 0 ? "−" : "") + "$" + Math.abs(n || 0).toFixed(Math.abs(n || 0) < 1 ? 4 : 2);
  const a = d.api, rows = a.sources;
  const table = !a.requests ? `<p class="muted">No answered API-key requests in this period.</p>`
    : `<table><tr><th>Source</th><th class="num">Requests</th><th class="num">List price</th><th class="num">Billed</th><th class="num">Saved</th></tr>` +
      rows.map(x => `<tr><td>${esc(x.label)}</td><td class="num">${x.requests}</td><td class="num">${usd(x.list_usd)}</td><td class="num">${usd(x.billed_usd)}</td><td class="num">${usd(x.saved_usd)}</td></tr>`).join("") +
      `<tr><td><b>All answered API requests</b></td><td class="num">${a.requests}</td><td class="num">${usd(a.list_usd)}</td><td class="num">${usd(a.billed_usd)}</td><td class="num"><b>${usd(a.saved_usd)}</b>${a.pct != null ? ` (${a.pct}%)` : ""}</td></tr></table>`;
  const av = d.avoided, sub = d.subscription;
  const extra = [
    (av.loops || av.blocks) ? `Spend avoided (est., not in the savings above): ${usd(av.usd)} by ${av.loops} loop stop${av.loops === 1 ? "" : "s"} and ${av.blocks} block${av.blocks === 1 ? "" : "s"}.` : "",
    sub.requests && subsOn() ? `Subscription traffic: monitored and guarded, not modified (${sub.requests} request${sub.requests === 1 ? "" : "s"}, ${fmtTok(sub.tokens)} tokens, ${sub.loops} loop${sub.loops === 1 ? "" : "s"} stopped, ${sub.blocks} blocked).` : "",
  ].filter(Boolean).map(x => `<p class="muted" style="margin:6px 0">${esc(x)}</p>`).join("");
  const how = `<details><summary>How it's counted</summary><ul>` +
    d.how.map(x => `<li>${esc(x)}</li>`).join("") +
    a.sources.map(x => `<li><b>${esc(x.label)}:</b> ${esc(x.how)}</li>`).join("") +
    `<li><b>Spend avoided:</b> ${esc(av.how)}</li>${subsOn() ? `<li><b>Subscriptions:</b> ${esc(sub.how)}</li>` : ""}</ul></details>`;
  // Initech, Nov 11: "not in their face, but not completely hidden"; only when there's something saved
  const coffee = (STATE.support || {}).show && a.saved_usd > 0 ? `<p class="muted" id="savings-support" style="margin:6px 0">If Gorilla Warden saved you some money, consider <a href="${esc(STATE.support.url)}" target="_blank" rel="noopener noreferrer">buying us a coffee</a> with a little of it.</p>` : "";
  const el = $("#savings"), html = table + extra + coffee + how;
  if (html === SV.html) return;                  // unchanged: keep the details as the user left them
  const open = el.querySelector("details")?.open;
  el.innerHTML = SV.html = html;
  if (open) el.querySelector("details").open = true;
}
document.querySelectorAll("[data-sv]").forEach(b => b.onclick = () => {
  SV.days = +b.dataset.sv;
  $("#savings").innerHTML = `<p class="muted">Loading…</p>`; SV.html = null;   // a month on a busy machine takes seconds
  document.querySelectorAll("[data-sv]").forEach(x => x.setAttribute("aria-pressed", String(x === b)));
  loadSavings(true);
});
// after connecting programs (gw/connect.py): "Waiting for your agents...", then a green check on the first answered
// request from each. Shown until every program has answered and the user hides it, or a day after the last connect.
function progressLine(p) {
  if (p.user) p = {...p, label: `${p.label} (${p.user})`};     // Windows: connected by this user's tray
  const at = ts => new Date(ts * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
  if (p.ok_ts) return {ok: true, message: `${p.label}: first request answered at ${at(p.ok_ts)}${p.model ? ` (${p.model})` : ""}.`};
  if (p.failed_ts) return {ok: false, message: `${p.label} reached Gorilla Warden at ${at(p.failed_ts)}, but its request failed: ${p.problem}`};
  return {ok: null, message: `${p.label}: waiting for its first request. ` + (p.restart
    ? p.restart_how || RESTART_TEXT
    : "Start it (or send one prompt); no restart needed.")};
}
function renderWaiting() {
  const el = $("#waiting-card"), ps = LIVE.connected || [];
  // hidden until the next connect (the newest connect time), not until any change: a Disconnect mustn't bring it back
  const key = "gw-waiting-hidden", id = String(Math.max(0, ...ps.map(p => p.since)));
  const waiting = ps.some(p => !p.ok_ts), recent = ps.some(p => LIVE.now - p.since < 86400);
  const show = recent && (waiting || localStorage.getItem(key) !== id);
  el.classList.toggle("hidden", !show);
  if (!show) { el.dataset.sig = ""; return; }
  // rebuilt only when a line changes: a rebuild every poll closed "Advanced" and could swallow a click on Hide
  const lines = ps.map((p, i) => [String(i), progressLine(p)]), sig = JSON.stringify([waiting, lines]);
  if (el.dataset.sig === sig) return;
  el.dataset.sig = sig;
  const open = !!el.querySelector("details[open]");
  el.innerHTML = `<div class="row"><h2 style="margin:0">${waiting ? "Waiting for your agents…" : "Your agents are connected"}</h2>
      <span class="spacer"></span>${waiting ? "" : `<button class="btn" id="waiting-hide">Hide</button>`}</div>` +
    lines.map(([i]) => `<div class="check" data-wait="${i}"></div>`).join("") +
    `<details style="margin-top:8px"><summary class="muted">Advanced</summary><p class="sub" style="margin:6px 0 0">Claude Code, Codex CLI and other programs with their own settings file read the address each time they start: no computer restart needed. Python apps read it from your environment variables, which terminals and editors that are already open keep until they restart. If something goes wrong, Disconnect all (Add/Remove AI Agent, Programs on this computer) sends every program straight to its provider again.</p></details>`;
  lines.forEach(([kind, line]) => checkLine(el.querySelector(`[data-wait="${CSS.escape(kind)}"]`), line));
  if (open) el.querySelector("details").open = true;
  if ($("#waiting-hide")) $("#waiting-hide").onclick = () => { localStorage.setItem(key, id); el.classList.add("hidden"); el.dataset.sig = ""; };
}


function lineChart(el, legendEl, tableEl, series, minutes, opts) {
  const W = 560, H = opts.h || 140, L = 46, R = 10, T = 10, B = opts.noX ? 6 : 26;
  // stacked bars: the scale must fit each minute's total, not just its largest part
  const all = series;
  if (opts.draw) series = series.slice(0, opts.draw);     // the rest in the table and the tooltip only
  const max = Math.max(1, ...(opts.bars ? series[0].values.map((_, i) => series.reduce((t, sr) => t + (sr.values[i] || 0), 0))
                                        : series.flatMap(s => s.values)));
  // four equal gridline steps of a round size (whole numbers for counts)
  const step = (() => { const raw = max / 4, p = Math.pow(10, Math.floor(Math.log10(raw)));
    const ks = opts.integer ? [1, 2, 5, 10] : [1, 2, 2.5, 5, 10];
    return Math.max(opts.integer ? 1 : 0, ks.map(k => k * p).find(v => v >= raw)); })();
  const top = step * 4, x = (i) => L + i * (W - L - R) / 59, y = (v) => T + (H - T - B) * (1 - v / top);
  let s = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(opts.label)}">`;
  for (let k = 0; k <= 4; k += opts.h ? 2 : 1) {
    const v = top * k / 4, yy = y(v);
    s += `<line x1="${L}" x2="${W - R}" y1="${yy}" y2="${yy}" stroke="${css(k ? "--grid" : "--axis")}" stroke-width="1"/>`;
    s += `<text x="${L - 6}" y="${yy + 4}" text-anchor="end" font-size="11" fill="${css("--muted")}">${esc(opts.fmt(v))}</text>`;
  }
  if (!opts.noX) [0, 15, 30, 45, 59].forEach(i => s += `<text x="${x(i)}" y="${H - 6}" text-anchor="middle" font-size="11" fill="${css("--muted")}">${i === 59 ? "now" : esc(hhmm(minutes[i]))}</text>`);
  if (opts.bars) {
    const bw = (W - L - R) / 60 - 2;
    series.forEach((sr, si) => sr.values.forEach((v, i) => {
      if (!v) return;
      const base = series.slice(0, si).reduce((t, p) => t + (p.values[i] || 0), 0), y0 = y(base), y1 = y(base + v);
      s += `<rect x="${x(i) - bw / 2}" y="${y1 + (si ? 2 : 0)}" width="${bw}" height="${Math.max(0, y0 - y1 - (si ? 2 : 0))}" rx="2" fill="${css(sr.color)}"/>`;
    }));
  } else {
    series.forEach(sr => {
      const pts = sr.values.map((v, i) => `${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(" ");
      s += `<polyline points="${pts}" fill="none" stroke="${css(sr.color)}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`;
    });
  }
  s += `<line class="xh" x1="0" x2="0" y1="${T}" y2="${H - B}" stroke="${css("--axis")}" stroke-width="1" visibility="hidden"/>`;
  s += `<rect class="hit" x="${L}" y="${T}" width="${W - L - R}" height="${H - T - B}" fill="transparent"/></svg><div class="tip"></div>`;
  el.innerHTML = s;
  legendEl.innerHTML = series.length > 1 ? series.map(sr => `<span><i class="sw" style="background:${css(sr.color)}"></i>${esc(sr.name)}</span>`).join("") : "";
  const svg = $("svg", el), tip = $(".tip", el), xh = $(".xh", el);
  $(".hit", el).addEventListener("mousemove", (ev) => {
    const r = svg.getBoundingClientRect(), px = (ev.clientX - r.left) * W / r.width;
    const i = Math.max(0, Math.min(59, Math.round((px - L) / ((W - L - R) / 59))));
    xh.setAttribute("x1", x(i)); xh.setAttribute("x2", x(i)); xh.setAttribute("visibility", "visible");
    tip.innerHTML = `<div class="muted">${esc(hhmm(minutes[i]))}</div>` + all.map(sr =>
      `<div class="tr"><span><i class="sw" style="background:${css(sr.color)}"></i>${esc(sr.name)}</span><b>${esc(opts.fmt(sr.values[i]))}</b></div>`).join("");
    tip.style.display = "block";
    const left = (x(i) / W) * r.width;
    tip.style.left = Math.min(left + 12, r.width - tip.offsetWidth) + "px"; tip.style.top = "8px";
  });
  $(".hit", el).addEventListener("mouseleave", () => { tip.style.display = "none"; xh.setAttribute("visibility", "hidden"); });
  const rows = [];
  for (let i = 59; i >= 50; i--) rows.push(`<tr><td>${esc(hhmm(minutes[i]))}</td>${all.map(sr => `<td class="num">${esc(opts.fmt(sr.values[i]))}</td>`).join("")}</tr>`);
  tableEl.innerHTML = `<table><tr><th>Minute</th>${all.map(sr => `<th class="num">${esc(sr.name)}</th>`).join("")}</tr>${rows.join("")}</table>`;
}
// two forms (initech, Nov 4, round 2 #9): in the Agent Alert System's view three small charts, WARNING, CAUTION and
// running normally, each on its own scale with its number now written on it (on one scale the busy normal total
// flattened the other two to zero), and "Show as table" lists every agent, busiest first; in the per-agent view one
// line per agent for the seven busiest (the rest as Other), each in its own colour
const TOK_GROUPS = [["red", "WARNING", "--critical"], ["yellow", "CAUTION", "--warning"], ["green", "Running normally", "--good"]];
function renderTokChart() {
  const aas = fleetOn(FLOW.data) && LIVE.groups;
  $("#tok-mode").textContent = aas ? "Agent Alert System view" : "";
  const el = $("#tok-chart");
  if (aas) {
    if (el.dataset.form !== "aas") {
      el.innerHTML = TOK_GROUPS.map(([g]) => `<div class="smc" data-g="${g}"><div class="smh"></div><div class="chart-wrap smw"></div><div hidden></div></div>`).join("");
      el.dataset.form = "aas"; $("#tok-legend").innerHTML = "";
    }
    for (const [g, label, color] of TOK_GROUPS) {
      const last = g === "green";      // the time axis once, under the last chart
      const vals = LIVE.groups[g] || new Array(60).fill(0), box = el.querySelector(`[data-g="${g}"]`);
      box.querySelector(".smh").innerHTML = `<b>${esc(label)}</b> <span class="muted">${esc(fmtTok(vals[59] || 0))} tokens/min now · ${esc(fmtTok(vals.reduce((t, v) => t + v, 0)))} in 60 min</span>`;
      lineChart(box.querySelector(".smw"), document.createElement("div"), box.querySelector("[hidden]"),
                [{name: label, values: vals, color}], LIVE.minutes, {label: `${label}: tokens per minute`, fmt: fmtTok, integer: true, h: last ? 92 : 70, noX: !last});
    }
    if ($("#tok-details").open) usageTable();
    return;
  }
  if (el.dataset.form === "aas") { el.innerHTML = ""; el.dataset.form = ""; }
  const color = slots(LIVE.series.map(s => s.agent));
  // the rest of the agents' total isn't drawn: on the same scale it flattened every agent's line to zero (the initech,
  // Nov 4, #9); it stays in the table and is named under the legend
  const named = LIVE.series.filter(s => s.agent !== "Other"), other = LIVE.series.find(s => s.agent === "Other");
  const series = named.length ? named.map(s => ({name: s.agent, values: s.tokens, color: color(s.agent)}))
                              : [{name: "All agents", values: (other || {}).tokens || new Array(60).fill(0), color: "--s1"}];
  lineChart(el, $("#tok-legend"), $("#tok-table"), named.length && other ? [...series, {name: "Other agents", values: other.tokens, color: "--neutral-bar"}] : series,
            LIVE.minutes, {label: "Tokens per minute by agent", fmt: fmtTok, integer: true, draw: series.length});   // whole-number ticks (#6: 1,1,1,0,0)
  if (named.length && other) $("#tok-legend").insertAdjacentHTML("beforeend", `<span class="muted">Other agents: in the table, not drawn</span>`);
}
// the AAS view's table: every agent, busiest first (fetched while it is open, at most every 10 s)
const UT = {at: 0, busy: false};
async function usageTable(force) {
  if (UT.busy || (!force && Date.now() - UT.at < 10000)) return;
  UT.busy = true;
  try {
    const rows = (await api("GET", "/api/usage/agents")).rows, word = {red: "WARNING", yellow: "CAUTION", green: "normal"};
    if (fleetOn(FLOW.data)) $("#tok-table").innerHTML = rows.length ? `<table><tr><th>Agent</th><th>Box</th><th class="num">Tokens, last 60 min</th><th class="num">Last 60 s</th></tr>`
      + rows.map(r => `<tr><td title="${esc(r.key)}">${esc(r.name)}</td><td>${word[r.box]}</td><td class="num">${esc(fmtTok(r.tokens_60m))}</td><td class="num">${esc(fmtTok(r.last_min))}</td></tr>`).join("") + "</table>"
      : `<p class="muted">No requests in the last 60 minutes.</p>`;
  } catch (e) {} finally { UT.busy = false; UT.at = Date.now(); }
}
document.addEventListener("toggle", (e) => { if (e.target.id === "tok-details" && e.target.open && fleetOn(FLOW.data)) usageTable(true); }, true);
function renderReqChart() {
  lineChart($("#req-chart"), $("#req-legend"), $("#req-table"),
            [{name: "Allowed", values: LIVE.requests.ok, color: "--s1"}, {name: "⛔ Blocked or stopped", values: LIVE.requests.blocked, color: "--critical"}, {name: "Failed at the provider", values: LIVE.requests.failed || [], color: "--warning"}],
            LIVE.minutes, {label: "Requests per minute", fmt: (v) => String(Math.round(v)), bars: true, integer: true});
}
// one block per agent, redrawn only where it changed: with 1,000 agents the whole list (23,000 elements) was rebuilt
// every 2.5 s poll, most of it "no limits set" again (probe round 34a)
function renderMeters() {
  const m = LIVE.meters, box = $("#meters");
  if (!m.length) { box.innerHTML = `<p class="muted">No agents yet. Add one on the Add/Remove AI Agent tab.</p>`; box.dataset.keys = ""; return; }
  const parts = m.map(meterHtml), keys = JSON.stringify(m.map(a => a.agent)), prev = box._parts;
  if (box.dataset.keys !== keys || !prev || box.children.length !== parts.length) {
    box.innerHTML = parts.join(""); box.dataset.keys = keys;
  } else parts.forEach((h, i) => { if (h !== prev[i]) box.children[i].outerHTML = h; });
  box._parts = parts;
}
function meterHtml(a) {
    const lims = a.limits.length ? a.limits.map(l => {
      const pct = Math.min(100, l.pct), over = l.pct >= 100, near = l.pct >= 80;
      // over a warn-only limit is a caution: the AAS Caution box's amber, not salmon (the initech's review 5, note 7)
      const col = over ? (a.mode === "block" || a.total ? "--critical" : "--warning") : near ? "--warning" : "--good";
      const status = over ? (a.total ? "⛔ reached: agents set to stop are stopped" : a.mode === "block" ? "⛔ blocking" : "⚠ over (warn only)") : near ? "⚠ near limit" : "";
      const used = l.label.startsWith("usd") ? fmtUsd(l.used) + " / " + fmtUsd(l.limit) : fmtTok(l.used) + " / " + fmtTok(l.limit);
      return `<div class="meter"><span class="muted">${esc(l.label.replace("usd", "$").replace("tokens", "tokens"))}</span>
        <div class="bar" role="meter" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(l.pct)}" aria-label="${esc(a.agent + " " + l.label)}"><i style="width:${pct}%;background:${css(col)}"></i></div>
        <span style="font-variant-numeric:tabular-nums">${esc(used)} ${esc(status)}</span></div>`;
    }).join("") : `<div class="muted" style="font-size:12.5px">no limits set</div>`;
    return `<div style="margin-bottom:12px"><div class="row"><b>${esc(a.agent)}</b>
      <span class="pill">${a.total ? "each agent's own setting: stop or warn" : a.mode === "block" ? "stops at limit" : "warns at limit"}</span>${a.enabled ? "" : '<span class="pill">disabled</span>'}</div>${lims}</div>`;
}
// opened from an Agent Alert System entry (the initech's walkthrough notes 7 and 13): one agent's events, with its provider
// errors when that was the reason, under a heading with a way back; null: the latest of every agent's
// "My actions" (initech, Nov 12 evening): only a person's Resume, Release, Reset All and Acknowledge; at 1,000 busy
// agents they left the latest 200 within seconds
let EVENT_FILTER = null;   // {agent: "tenant/name" | null, errors: bool, mine: bool, rows: [...] | null}
async function loadEventFilter() {
  const f = EVENT_FILTER; if (!f) return;
  try {
    const q = new URLSearchParams({...(f.agent ? {agent: f.agent} : {}), ...(f.errors ? {errors: "1"} : {}),
                                   ...(f.mine ? {mine: "1"} : {})});
    const r = await api("GET", "/api/events?" + q);
    if (EVENT_FILTER === f) { f.rows = r.rows; renderEvents(); }
  } catch (e) {}
}
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-events-agent], [data-events-errors]"); if (!b) return;
  EVENT_FILTER = {agent: b.dataset.eventsAgent || null, errors: b.dataset.eventsErrors === "1", rows: null};
  go("events");
});
document.addEventListener("click", (e) => { if (e.target.id === "events-filter-clear") { EVENT_FILTER = null; renderEvents(); } });
document.addEventListener("click", (e) => {
  if (e.target.id !== "events-mine") return;
  EVENT_FILTER = EVENT_FILTER && EVENT_FILTER.mine ? null : {agent: null, errors: false, mine: true, rows: null};
  renderEvents(); loadEventFilter();
});
// "Pause live feed" (the initech's review 6, note 2): the list stays as it was, still scrolling, while the count of events
// since goes on; Resume brings it up to date. A different list (My actions, one agent's) ends the pause.
let EVENTS_PAUSE = null;   // {filter: the EVENT_FILTER paused, newest: the newest time shown}
document.addEventListener("click", (e) => {
  if (e.target.id !== "events-pause") return;
  const f = EVENT_FILTER, rows = (f ? f.rows : LIVE && LIVE.events) || [];
  EVENTS_PAUSE = EVENTS_PAUSE ? null : {filter: f, newest: rows.reduce((m, x) => Math.max(m, x.ts || 0), 0), drawn: true};
  renderEvents();
});
function renderEvents() {
  const f = EVENT_FILTER, e = f ? (f.rows || []) : LIVE.events;
  if (EVENTS_PAUSE && EVENTS_PAUSE.filter !== f) EVENTS_PAUSE = null;
  const pb = $("#events-pause"), pl = $("#events-paused"), p = EVENTS_PAUSE;
  if (pb) { pb.textContent = p ? "Resume live feed" : "Pause live feed"; pb.setAttribute("aria-pressed", p ? "true" : "false"); }
  if (pl) {
    // the feed holds the latest 200: when every one is new, there may be more
    const n = p ? (e || []).filter(x => (x.ts || 0) > p.newest).length : 0, more = p && n && n >= (e || []).length && n >= 200 ? "+" : "";
    pl.hidden = !p; pl.textContent = p ? `Paused · ${fmtCount(n)}${more} new event${n === 1 && !more ? "" : "s"}` : "";
  }
  if (p && p.drawn) return;
  if (p) p.drawn = true;
  const mine = $("#events-mine");
  if (mine) mine.setAttribute("aria-pressed", f && f.mine ? "true" : "false");
  const what = f && f.mine ? "My actions" : f && f.agent ? "Events for " + esc(nameWords("", f.agent)) : "Provider errors";
  const head = f ? `<div class="row" style="margin-bottom:8px"><b>${what}${f.agent && f.errors ? ", with its provider errors" : ""}: <span data-count="my_actions" data-n="${e.length}">${fmtCount(e.length)}</span></b>
    <span class="muted">${f.mine ? "Resume, Release, Reset All and Acknowledge, " : ""}last 24 hours${e.length >= 200 ? ", the latest 200" : ""}</span><span class="spacer"></span><button class="btn" id="events-filter-clear">Show all events</button></div>` : "";
  if (!e.length) { $("#events").innerHTML = head + `<p class="muted">${f && !f.rows ? "Loading…" : f && f.mine ? "Nothing you did in the last 24 hours: no Resume, Release, Reset All or Acknowledge." : "Nothing yet: no warnings, blocks or stopped loops."}</p>`; return; }
  // the Dashboard's words and colours (the initech's review 5b, note 6): a stop red (Warning, the Stopped box), a warn-only or
  // other caution amber (the Caution box), what a person did neutral
  const icon = {loop: ["⛔ Warning · loop stopped", "red"], block: ["⛔ Warning · stopped by a limit", "red"],
                watch: ["⚠ Caution · would have stopped (watch only)", "amber"], warn: ["⚠ Caution · over limit (warn only)", "amber"],
                near: ["⚠ Caution · nearing a limit", "amber"], error: ["⚠ Caution · provider error", "amber"],
                resume: ["▶ Resumed", "user"], release: ["▶ Released", "user"], reset: ["↺ Reset All", "user"], ack: ["✓ Acknowledged", "user"],
                password_reset: ["🔑 Password reset (administrator)", "user"]};
  $("#events").innerHTML = head + `<table><tr><th>Time</th><th>Agent</th><th>What</th></tr>` + e.map(x => { const [w, c] = icon[x.kind] || [x.kind, "user"];
    return `<tr class="ev-${c}"><td>${esc(hhmm(x.ts))}</td><td>${x.agent ? esc(x.agent) : '<span class="muted">all agents</span>'}<div class="muted">${esc(x.job)}</div></td><td><b class="evw">${esc(w)}</b><div class="muted">${esc(x.text)}</div></td></tr>`; }).join("") + "</table>";
}

// ---------------------------------------------------------------- live data flow window
const FLOW = {data: null, ctl: null, retry: null, fails: 0, every: 0, inflight: {}, timer: null, startsSince: [], answeredSince: [], reduce: matchMedia("(prefers-reduced-motion: reduce)").matches};
const ago = (t) => { if (!t) return "never"; const s = Math.max(0, Date.now() / 1000 - t);
  return s < 60 ? "just now" : s < 3600 ? Math.round(s / 60) + " min ago" : s < 86400 ? Math.round(s / 3600) + " h ago" : Math.round(s / 86400) + " d ago"; };
const fmtUsdFine = fmtUsd;  // tiny amounts stay visible (fmtUsd itself now does; review 5, note 6)
const dur = (sec) => { sec = Math.max(0, sec); const d = Math.floor(sec / 86400), h = Math.floor(sec % 86400 / 3600), m = Math.floor(sec % 3600 / 60);
  return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m} min`; };

async function flowRefresh() {
  // the Usage tab shows the flow's "Last 24 hours · spend per hour" too
  if ((view !== "dashboard" && view !== "usage") || document.hidden || FLOW.fetching) return;
  FLOW.fetching = true;
  const asked = performance.now();
  try {
    FLOW.data = await api("GET", "/api/flow"); FLOW.startsSince = []; FLOW.answeredSince = [];
    FLOW.byKey = new Map(FLOW.data.agents.map(a => [a.key, a]));
    renderFlowWindow(); admissionWarning(); storageWarning(); renderLight(FLOW.data.light, asked);   // the light and the boxes agree
  } catch (e) {} finally { FLOW.fetching = false; FLOW.refreshedAt = Date.now(); }
}
// a new agent's first request: its row comes with the next snapshot, fetched at most every 2 s (1,000 new agents
// starting at once fetched the whole snapshot once each)
function flowRefreshSoon() {
  if (FLOW.refreshT) return;
  FLOW.refreshT = setTimeout(() => { FLOW.refreshT = null; flowRefresh(); }, Math.max(0, 2000 - (Date.now() - (FLOW.refreshedAt || 0))));
}
// the window is redrawn at most 4 times a second, however many events arrive: each event only updates the numbers
// (with 1,000 agents, ~450 events/s each redrew it and recomputed the page layout, and the page froze; Nov 1 demo)
const FLOW_MIN_MS = 250;
function flowSchedule() {
  if (FLOW.drawT) return;
  FLOW.drawT = setTimeout(() => requestAnimationFrame(() => { FLOW.drawT = null; FLOW.drawnAt = Date.now(); renderFlowWindow(); }),
                          Math.max(0, FLOW_MIN_MS - (Date.now() - (FLOW.drawnAt || 0))));
}
function admissionWarning() {
  const a = (FLOW.data || {}).admission || {}, el = $("#f-adm");
  if (!el) return;
  el.hidden = !(a.configured && !a.up);
  // plain words first (initech, Nov 18); on the fallback each proxy keeps to its own share of the limits and remaining
  // budgets (gw/admission.py), so agents are stopped early, never let past a limit
  if (!el.hidden) el.innerHTML = "⚠ Part of Gorilla Warden isn't answering" +
    (a.since ? " (since " + esc(new Date(a.since * 1000).toLocaleTimeString()) + ")" : "") +
    ". Limits still apply, but agents may be stopped a little early until it's back." +
    `<br><span class="adv-line">Advanced: the admission process is down; each proxy worker keeps to its own share of the limits.</span>`;
}
function storageWarning() {
  const s = (FLOW.data || {}).storage, el = $("#f-store");
  if (!el) return;
  el.hidden = !(s && s.error);
  // the error names the database file: on the Advanced line, not the main one (the initech's standing order, Nov 18)
  if (!el.hidden) el.innerHTML = "⚠ Gorilla Warden can't save usage right now. Agents keep working, and the last " +
    esc(String(s.held || 0)) + ` request${s.held === 1 ? " is" : "s are"} still counted. They're saved once it can write again. If this lasts, check that the disk isn't full.` +
    `<br><span class="adv-line">Advanced: Gorilla Warden ${esc(s.error)}; held in memory until the database is writable.</span>`;
}
function flowPoll(ms) {   // the snapshot's refresh: every 10 s, faster while the live stream is down
  if (FLOW.every === ms) return;
  clearInterval(FLOW.timer); FLOW.timer = setInterval(flowRefresh, ms); FLOW.every = ms;
}
function flowLive(on) { $("#f-live").classList.toggle("down", !on); $("#f-live-label").textContent = on ? "Live" : "Reconnecting…"; }
function flowStart() {
  flowRefresh(); FLOW.every = 0; flowPoll(10000);
  if (FLOW.ctl) return;
  FLOW.fails = 0; flowStream();
}
function flowStop() {
  clearInterval(FLOW.timer); FLOW.every = 0; clearTimeout(FLOW.retry);
  if (FLOW.ctl) { FLOW.ctl.abort(); FLOW.ctl = null; }
}
// live events (Server-Sent Events) read with fetch(), since EventSource can't send the Authorization header
async function flowStream() {
  const ctl = FLOW.ctl = new AbortController(), tok = getToken();
  try {
    const r = await fetch("/api/flow/stream", {headers: authHeader(), signal: ctl.signal, cache: "no-store", credentials: "same-origin"});
    if (r.status === 401) {
      if (tok === getToken()) { FLOW.ctl = null; setToken(""); showAuth(false); return; }   // signed out
      throw new Error("token changed");     // a new token meanwhile (password changed): reconnect with it
    }
    if (!r.ok || !r.body) throw new Error("HTTP " + r.status);
    flowLive(true);
    const rd = r.body.getReader(), dec = new TextDecoder();
    let buf = "", type = "", data = [];
    for (;;) {
      const {value, done} = await rd.read();
      if (done) break;
      buf += dec.decode(value, {stream: true});
      const lines = buf.split("\n"); buf = lines.pop();
      for (let line of lines) {
        if (line.endsWith("\r")) line = line.slice(0, -1);
        if (!line) {      // a blank line ends an event
          if (data.length) flowMessage(type || "message", data.join("\n"));
          type = ""; data = [];
        } else if (line[0] !== ":") {   // ":" lines are comments (keep-alive)
          const i = line.indexOf(":"), field = i < 0 ? line : line.slice(0, i), v = i < 0 ? "" : line.slice(i + 1).replace(/^ /, "");
          if (field === "event") type = v; else if (field === "data") data.push(v);
        }
      }
    }
  } catch (e) {}
  if (ctl.signal.aborted || FLOW.ctl !== ctl) return;   // stopped (signed out, or another tab signed out)
  flowLive(false);
  FLOW.fails = (FLOW.fails || 0) + 1;
  if (FLOW.fails >= 3) flowPoll(3000);   // streaming keeps failing: poll the snapshot instead, and keep retrying
  FLOW.retry = setTimeout(flowStream, Math.min(30000, 1000 * 2 ** Math.min(FLOW.fails, 5)));
}
function flowMessage(type, data) {
  if (type === "hello") { FLOW.fails = 0; flowPoll(10000); }   // connected: back to the slow refresh
  else if (type === "message") { FLOW.fails = 0; try { flowEvent(JSON.parse(data)); } catch (e) {} }
  // "unavailable" (no live events in this setup): the stream ends; the retries back off and the snapshot is polled
}
// the agent's live state, from the shape of its requests only (Warden reads no content): stopped, queued, several
// requests, answering, using tools (the request carries tool results), thinking (waiting for the answer), idle. The initech,
// Oct 19: shown together with the job name the user sets on the agent, e.g. "coding · using tools"
function agentStatus(a) {
  const [cls, st] = agentState(a);
  return [cls, a.job ? `${esc(a.job)} · ${st}` : st];
}
function agentState(a) {
  const live = Object.values(FLOW.inflight).filter(f => f.agent === a.key);
  if (a.problem === "loop") return ["p-block", `⛔ stopped by Warden: loop`];
  // the stop's short head, whole ("Stopped: spend limit"); its numbers on hover (review 4, note 8, as the AAS)
  if (a.problem === "blocked") return ["p-block", a.stop ? `⛔ ${esc(shortStop(a.stop.line))}` : `⛔ blocked: ${esc(a.problem_text || "limit reached")}`];
  // a caution line says why first, also while a request is on its way (self-check 4b: "thinking · …" hid it)
  const why = a.problem === "warn" ? `<span class="wico" aria-hidden="true">⚠</span> Over limit (warn only)`
    : a.problem === "watch" ? `<span class="wico" aria-hidden="true">⚠</span> ${esc(watchLine(a.problem_text))}`
    : a.problem === "near" ? `<span class="wico" aria-hidden="true">⚠</span> Nearing a limit: ${esc(a.problem_text || "80% used")}` : "";
  const warn = why ? "p-warn" : "", w = (doing) => why ? `${why} · ${doing}` : doing;
  if (live.some(f => f.stage === "queued") && !live.some(f => f.stage === "streaming"))
    return [warn, w(`<span class="q">waiting its turn</span> · ${esc(a.connection || "the provider")} is busy`)];
  if (live.length > 1) return [warn, w(`several requests (${live.length}) · ${esc(a.connection || "provider")}`)];
  if (live.some(f => f.stage === "streaming")) return [warn, w("answering")];
  if (live.some(f => f.tools)) return [warn, w(`using tools · ${esc(a.connection || "provider")}`)];
  if (live.length) return [warn, w(`thinking · ${esc(a.connection || "provider")}`)];
  if (why) return ["p-warn", why];
  if (a.problem === "failed") return ["p-warn", `✖ last request failed: ${esc(a.problem_text || "the provider refused it")}`];
  if (a.last_tool && a.last_ts && Date.now() / 1000 - a.last_ts < 120) return ["", `<code>${esc(a.last_tool)}</code> · running tool`];
  if (!a.last_ts) return ["idle", "idle · no activity yet"];
  return ["idle", `idle ${ago(a.last_ts)}${a.last_tokens ? " · last request " + fmtTok(a.last_tokens) + " tokens" : ""}`];
}
// a build without subscription pass-through (every release build: API keys only, per policy) shows no subscription
// option and no subscription words anywhere (initech, Nov 12 evening)
const subsOn = () => !!(STATE && STATE.subscriptions || {}).available;
const SIGNIN_REFUSED = "Sign-in (refused: API keys only)";
function connLine(c) {
  c.inflight = Object.values(FLOW.inflight).filter(f => f.connection === c.name).length;  // live, not the snapshot
  const lim = c.limits || {};
  // the provider reports a subscription's own usage windows (e.g. 5-hour and weekly), made neutral server-side
  const wins = (c.plan || []).map(w => ({label: w.label, pct: w.used, reset: w.reset ? w.reset - Date.now() / 1000 : null}));
  if (c.kind === "subscription" && wins.length) return {windows: wins, asOf: lim.ts};
  if (c.local) return {pct: c.cpu_load ?? 0, col: "--s4", left: c.cpu_load != null ? `processor ${Math.round(c.cpu_load * 100)}% busy` : "on this computer",
                       right: c.inflight ? `${c.inflight} answering now` : "$0 per token",
                       title: c.cpu_load != null ? `This computer's processor (CPU) is ${Math.round(c.cpu_load * 100)}% busy.` : undefined};
  if (c.kind === "subscription" && !subsOn()) return {pct: null, left: "requests refused", right: "this version works with API keys only"};
  if (c.kind === "subscription") return {pct: null, left: `${fmtTok(c.tokens_5h)} tokens · 5 h`, right: "plan use not reported yet"};
  // a monthly budget the user set (initech, Oct 19: "$64.00 left · runway 228h 40m"): what's left, and how long it lasts
  if (c.monthly_budget && c.budget_left != null) {
    const left = c.budget_left;
    return {pct: Math.min(1, Math.max(0, 1 - left / c.monthly_budget)), col: left <= 0 ? "--critical" : left < c.monthly_budget * .2 ? "--warning" : "--good",
            left: left > 0 ? `${fmtUsd(left)} left` : `${fmtUsd(-left)} over budget`,
            right: left <= 0 ? "" : c.runway_h == null ? "no spend in the last 5 h" : `runway ${dur(c.runway_h * 3600)}`,
            title: `Monthly budget ${fmtUsd(c.monthly_budget)}, spent this month ${fmtUsd(c.month_spend)} through Gorilla Warden (est.); runway at the last 5 hours' rate. Spend today ${fmtUsdFine(c.spend_today)}.`};
  }
  // an API key: the provider's own rate-limit headers, the fullest window (as on flamingape.ai: "45% used · resets 1h 47m")
  const rate = (c.rate || []).slice().sort((x, y) => y.used - x.used)[0];
  // only once some of it is used (the initech's 0.6.2 install test, note 12: "0% of requests limit used" read as a limit he
  // had set); under 1% the card shows its plain line
  if (rate && rate.used >= 0.005 && lim.ts && Date.now() / 1000 - lim.ts < 600) {
    const reset = rate.reset ? rate.reset - Date.now() / 1000 : null;
    return {pct: rate.used, col: rate.used > .9 ? "--critical" : rate.used > .7 ? "--warning" : "--good",
            left: `${Math.round(rate.used * 100)}% of ${rate.label} limit used`,
            right: reset > 0 ? `resets in ${reset < 60 ? Math.ceil(reset) + " s" : dur(reset)}` : `${fmtUsdFine(c.spend_today)} today`,
            title: `Reported by the provider ${ago(lim.ts)}: ` + c.rate.map(w => `${w.label} ${Math.round(w.used * 100)}% used`).join(", ")
                   + `. Spend today ${fmtUsdFine(c.spend_today)}.`};
  }
  return {pct: null, left: `${fmtUsdFine(c.spend_today)} today`, right: c.inflight ? `${c.inflight} answering now`
          : c.agents ? `${c.agents} agent${c.agents === 1 ? "" : "s"}` : "Connected · no agents using it yet", n: c.agents};
}
// a provider card's name (the initech's no-load review, Nov 12): the company, from the connection's preset, and whose key;
// an OpenAI-compatible or local server is named by the connection's own name. [title, the user's own name when it
// says something the title doesn't]
const COMPANY = {anthropic: "Anthropic", openai: "OpenAI", xai: "xAI", gemini: "Google", google: "Google"};
function connTitle(c) {
  const co = COMPANY[c.provider];
  const how = c.local ? "local server" : c.kind === "subscription" ? "your subscription" : "your API key";
  // agents with no provider key in Gorilla Warden go to the [upstreams] address in the settings file (the initech's load
  // review, note 13): said so, never as a card named "Default upstream" nobody set up
  if (c.name === "Default upstream") return ["Agents without a provider key", ""];
  if (c.kind === "subscription" && !subsOn()) return [SIGNIN_REFUSED, ""];
  // a provider removed today: its deleted agents' spend today still counts here (the cards add up to API spend)
  if (c.removed) return [`${c.name} · removed`, ""];
  if (!co) return [`${c.name} · ${how}`, ""];
  const implicit = c.name === "Subscription login";
  return [`${co} · ${how}`, implicit ? "" : c.name];
}
const recent = (ts) => ts.filter(t => t > Date.now() / 1000 - 60).length;   // events since the snapshot, last minute
// next to every limit setting (the initech's words, Nov 1)
// audit 2 (the fixer's Q11, initech, Nov 24): on every page that can loosen protection; the server asks (gw/loosen.py)
const LOOSEN_TEXT = "Some changes, like raising a limit or adding a key, ask for your dashboard password. This way an agent on this computer can't change them on its own.";
const LOOSEN_NOTE = `<p class="muted loosen-note" style="font-size:12.5px">${LOOSEN_TEXT}</p>`;
const LIMIT_NOTE = `<p class="muted limit-note" style="font-size:12.5px">Before a request is sent, a stop limit sets aside room for its longest possible answer and refuses the request if that wouldn&#39;t fit. It can still be passed when the provider counts more than estimated, for example a large attached document. <i>Just warn me</i> never stops a request, so usage can go past the limit.</p>`;
// Add an agent (initech, Nov 26, 1.1 list #4): when the agent's daily limit is above the total for all agents (or it has
// none), say the total stops it first. The total is never raised for the user. Only for "Stop": a warn-only agent is
// only warned at the total (guard.check turns every limit into a warning for it).
const TOTAL_NOTE = `<p class="noprice total-note hidden" role="note"></p>`;
function totalNoteText(d) {
  const L = (STATE && STATE.limits) || {}, t = L.total_effective || L.total || {};   // what's enforced (with [machine])
  if ((d.on_limit || "block") !== "block") return "";
  const own = (k) => String(d[k] ?? "").trim() === "" ? null : Number(d[k]);
  const dollars = (n) => Number.isInteger(n) ? "$" + n.toLocaleString() : fmtUsd(n);
  const out = [];
  if (d.max_usd_per_day !== undefined && t.max_usd_per_day != null &&
      (own("max_usd_per_day") === null || own("max_usd_per_day") > t.max_usd_per_day))
    out.push(`Your total for all agents is ${dollars(t.max_usd_per_day)} a day, so this agent will stop at ${dollars(t.max_usd_per_day)}.`);
  if (d.max_tokens_per_day !== undefined && t.max_tokens_per_day != null &&
      (own("max_tokens_per_day") === null || own("max_tokens_per_day") > t.max_tokens_per_day))
    out.push(`Your total for all agents is ${fmtCount(t.max_tokens_per_day)} tokens a day, so this agent will stop at ${fmtCount(t.max_tokens_per_day)} tokens.`);
  return out.length ? out.join(" ") + " Raise it on the Limits tab." : "";
}
function watchTotalNote(form) {
  const p = form.querySelector(".total-note");
  if (!p) return;
  const show = () => { const s = totalNoteText(Object.fromEntries(new FormData(form))); p.textContent = s; p.classList.toggle("hidden", !s); };
  form.addEventListener("input", show); form.addEventListener("change", show); show();
  return show;
}
// the fleet view (initech, Nov 1): above 25 agents (or switched on), a box of stopped agents, one of agents to watch,
// and one summary line for the rest; the server puts each agent in exactly one box (gw/ui.py fleet_summary)
const FLEET_MODE_KEY = "gw-fleet-view";
// Initech, Nov 4: above 25 agents always the Agent Alert System (no switch; the Agents tab lists everyone); at 25 or
// fewer the per-agent rows unless switched to it. The old Auto/On/Off choice: "on" counts as the AAS view
function fleetMode() {
  let m = null;
  try { m = localStorage.getItem(FLEET_MODE_KEY); } catch (e) {}
  return m === "aas" || m === "on" ? "aas" : "agents";
}
function fleetShown(f) {
  return !!f.show || FLEET.force || fleetMode() === "aas";
}
// RED and YELLOW list alert entries until acknowledged, also once over ("cleared HH:MM"); an opened box lists the
// acknowledged ones too (initech, Nov 2, the Agent Alert System; gw/fleetalerts.py; no Recall since review 5b). A
// box's number is its entries since the last Reset (the initech's round 2: acknowledging never lowers it), with the agents in
// that state now beside it (those add up to the total with the green line)
const FLEET_WHAT = {blocked: "blocked", loop: "loop stopped", watch: "would have stopped", warn: "over limit (warn)",
                    near: "nearing limit", errors: "provider errors"};
const FLEET_LONG = {blocked: "was blocked by a limit or rule set to stop", loop: "was stopped by the loop stop",
                    watch: "would have been stopped by an armed Warden (watch only: it kept going)",
                    warn: "passed a limit set to warn (it kept going)", near: "has used 80% of a limit set to stop",
                    errors: "had repeated provider errors"};
const FLEET = {err: "", force: false, expand: null, all: null};
// force: shown by the light; expand: "red" | "yellow" (that box alone, every entry: the initech's walkthrough note 9), all: its rows
// a long name loses its middle, not its end (the initech's walkthrough note 10: "aider/cap" and "grok/cap" both read "cap")
function midName(s, max = 30) {
  s = String(s || "");
  return s.length <= max ? s : s.slice(0, Math.ceil((max - 1) / 2)) + "…" + s.slice(s.length - Math.floor((max - 1) / 2));
}
// one compact line (the initech's round 2): name, short reason, time, Acknowledge; the full sentence on hover. The name opens
// the agent's line on Active AI Agents, the reason its Limit events (walkthrough note 7)
function fleetRow(r, recalled) {
  // a stop still on names its limit with its numbers, with Resume or Release (initech, Nov 12), also once acknowledged
  const st = !r.cleared_ts && (r.kind === "blocked" || r.kind === "loop") ? stopOf(r.key, r.kind) : null;
  // every entry since the last Reset All is listed (the initech's load review, note 17): an acknowledged one says when
  const acked = recalled || !!r.acked_ts, over = !!r.cleared_ts || r.on === false;
  const right = (st ? stopBtn(st, r.name) : "") + (acked ? `<span class="muted ackd">acknowledged ${esc(hhmm(r.acked_ts))}</span>`
    : `<button class="btn ack" data-fleet-ack="${r.id}" aria-label="Acknowledge ${esc(r.name)}">Acknowledge</button>`);
  // the dot shows the entry's box, not the agent's identity colour (a green dot on a STOPPED entry misread)
  const sc = r.kind === "blocked" || r.kind === "loop" ? "var(--critical-ink)" : "var(--warning-ink)";
  const full = `${qn(r.name)}${r.removed ? " (agent removed)" : ""} ${FLEET_LONG[r.kind] || r.kind}${st ? ": " + st.line : r.text ? ": " + r.text : ""}. Since ${hhmm(r.first_ts || r.ts)}`
    + (r.cleared_ts ? `, over at ${hhmm(r.cleared_ts)}` : ", still on") + (acked ? `; acknowledged ${hhmm(r.acked_ts)}.` : "; not acknowledged yet.");
  return `<div class="r${over ? " over" : ""}${acked ? " recalled" : ""}${st ? " stp" : ""}" style="--c:${sc}" title="${esc(full)}"><span class="dot"></span>
      <span class="who">${r.removed ? `<span class="fl rmd" title="${esc(qn(r.name))} has been removed since (kept until Reset All)">${esc(midName(r.name, 18))} <span class="muted">· agent removed</span></span>`
        : `<button class="lnk fl" data-agent-go="${esc(r.key)}" title="${esc(qn(r.name))} (show its line on Active AI Agents)">${esc(midName(r.name))}</button>`}</span><span class="why"><button class="lnk fl" data-events-agent="${esc(r.key)}"${r.kind === "errors" ? ' data-events-errors="1"' : ""}
        title="${esc(st ? st.line : r.text || FLEET_WHAT[r.kind] || r.kind)} (show the events of ${esc(qn(r.name))} on Limit events)">${esc(st ? shortStop(st.line) : r.kind === "watch" ? watchLine(r.text) : FLEET_WHAT[r.kind] || r.kind)}</button>${over
          ? ` · over${r.cleared_ts ? " " + esc(hhmm(r.cleared_ts)) : ""}` : r.kind === "blocked" || r.kind === "loop" ? " · still stopped" : " · still on"}</span>
      <span class="muted tm" title="When it happened">${(r.first_ts || r.ts) ? esc(hhmm(r.first_ts || r.ts)) : ""}</span><span class="fr">${right}</span></div>`;
}
// Resume and Release (initech, Nov 12): the stop holding an agent now, from the snapshot (gw/ui.py _stop_line,
// gw/stops.py), its line naming the limit with its numbers; kind: the alert entry's ("blocked" or "loop")
// a stop line's head ("Stopped: spend limit", "Stopped: loop"): the entry's status, always whole (review 4, note 8)
// watch only (initech, Nov 13): "Would have stopped: spend limit · watch only", the limit named from the entry's words
function watchLine(text) {
  const t = String(text || "").toLowerCase();
  const why = /repeat|loop|in a row/.test(t) ? "loop" : /not allowed/.test(t) ? "model not allowed" : /\$\d/.test(t) ? "spend limit"
    : /token/.test(t) ? "token limit" : /request/.test(t) ? "request limit" : "limit";
  return `Would have stopped: ${why} · watch only`;
}
function shortStop(line) { return String(line || "").split(/ \(|\. /)[0].replace(/[.:;]$/, ""); }
function stopOf(key, kind) {
  const d = FLOW.data; if (!d) return null;
  let m = STOPS.get(d);
  if (!m) { m = new Map(); for (const a of d.agents || []) if (a.stop) m.set(a.key, a.stop); STOPS.set(d, m); }
  const s = m.get(key);
  if (!s || (kind && (kind === "loop") !== (s.kind === "loop"))) return null;
  return s;
}
const STOPS = new WeakMap();
function stopBtn(s, label) {
  if (!s || !s.action) return "";
  const word = s.action === "resume" ? "Resume" : "Release";
  const tip = s.action === "resume" ? "Raise the limit that stopped this agent" + (s.shared ? ". " + s.shared : "")
    : "Let this agent keep working after the loop stop";
  return `<button class="btn stopbtn" data-stop-act="${s.action}" data-tenant="${esc(s.tenant)}" data-agent="${esc(s.agent)}" aria-label="${word} ${esc(label)}" title="${esc(tip)}">${word}</button>`;
}
// an agent's name as people read it: the owner only when it isn't "default" (the initech's standing order, Nov 18)
const ownerName = (tenant, name) => tenant === "default" ? name : `${name} (owner: ${tenant})`;
// a name inside a sentence (initech, Nov 26, after the fixer's re-check): in quotes, nothing that ends a sentence, at most 40
// characters, as the server's gw/names.py quoted() (tests/test_names_in_sentences.py checks they agree). An agent
// chooses its own name, and "coder. Delete agent boss" read like orders in the banner and the Events lines
const qn = (name) => { let s = Array.from(String(name ?? "")).map(c => /[\p{L}\p{N}]/u.test(c) || "-_.' ".includes(c) ? c : " ").join("").replace(/\.+(?=\s|$)/g, " ").split(" ").filter(Boolean).join(" "); const cp = Array.from(s); if (cp.length > 40) s = cp.slice(0, 39).join("").replace(/[ .]+$/, "") + "…"; return `"${s || "?"}"`; };
const ownerWords = (tenant, name) => tenant === "default" ? qn(name) : `${qn(name)} (owner ${qn(tenant)})`;
// a name and the reason after it, the name once: a limit's reason already starts with it ("coder" used 152 tokens ...)
const nameAnd = (nm, reason) => !reason ? nm : reason.startsWith(nm + " ") ? reason : `${nm}, ${reason}`;
// an agent shown by its dashboard name, else by its key ("owner/name")
const nameWords = (shown, key = "") => { if (shown) return qn(shown); const k = String(key), i = k.indexOf("/"); return i < 0 ? qn(k) : ownerWords(k.slice(0, i), k.slice(i + 1)); };
// the pop-ups: Resume asks for the new limit (Option A only: it stays raised), Release for confirmation (the initech's words)
const RELEASE_WARNING = "Your agent got stuck repeating itself. Check what it was doing before you release it. Releasing this stop doesn't fix your agent. It only lets it keep working. If it loops again, Gorilla Warden will stop it again.";
async function stopAct(b) {
  const who = {tenant: b.dataset.tenant, agent: b.dataset.agent}, name = ownerWords(who.tenant, who.agent);
  if (b.dataset.stopAct === "release") {
    if (!await confirmDlg(`Release ${name}?`, RELEASE_WARNING + " " + LOOSEN_TEXT, "Release")) return;
    try { await api("POST", "/api/agents/release", who); }
    catch (e) { await alertDlg("Not released: " + e.message); }
    return stopDone();
  }
  let s;
  try { s = (await api("GET", "/api/agents/stop?" + new URLSearchParams(who))).stop; }
  catch (e) { await alertDlg("Couldn't read the stop: " + e.message); return; }
  if (!s || s.action !== "resume") { await alertDlg(s && s.why_not ? s.why_not : "This agent isn't stopped by a limit now."); return stopDone(); }
  const d = $("#resume-dlg");
  $("#resume-title").textContent = `Resume ${name}`;
  $("#resume-head").textContent = s.popup;
  $("#resume-pre").textContent = s.unit === "usd" ? "$" : "";
  $("#resume-post").textContent = (s.unit === "usd" ? "" : " tokens") + (s.window === "hour" ? " in any hour" : " in any 24 hours") + ".";
  const v = $("#resume-value"); v.value = String(s.prefill); v.setAttribute("aria-label", `New ${s.label}`);
  $("#resume-shared").textContent = s.shared || ""; $("#resume-shared").hidden = !s.shared;
  const err = $("#resume-err"); err.textContent = ""; err.hidden = true;
  return new Promise(res => {
    const done = () => { d.onclose = null; if (d.open) d.close(); res(); stopDone(); };
    $("#resume-ok").onclick = async () => {
      try { await api("POST", "/api/agents/resume", {...who, value: v.value}); done(); }
      catch (e) { err.textContent = e.message; err.hidden = false; v.focus(); }
    };
    $("#resume-cancel").onclick = done; d.onclose = done;
    $("#resume-limits").onclick = (e) => { e.preventDefault(); done(); go("limits"); };
    d.showModal(); v.focus(); v.select();
  });
}
async function stopDone() {
  if (view === "agents") agentsFlow(); else { await flowRefresh(); renderFlowWindow(); if (FLEET.expand) fleetAll(); }
}
document.addEventListener("click", (e) => { const b = e.target.closest("[data-stop-act]"); if (b) { e.preventDefault(); stopAct(b); } });
// Shown (initech, Nov 4), the Agent Alert System takes the live flow's left column instead of the per-agent rows: the
// header, WARNING and CAUTION only when there are any, one green line; Gorilla Warden in the middle, the providers
// on the right, the dots on one lane per box. Returns whether it is shown (renderFlowWindow then draws no rows)
const FLEET_SHOWN = 3, FLEET_SHOWN_BOTH = 2;   // entries listed per box in the flow (one box / WARNING and CAUTION both)
// a short window (index.html's max-height 700px rule: 1366x768 at 100%, or 125% zoom) lists one fewer per box, so the
// whole Dashboard fits one screen (layout pass, Nov 12); the rest stay behind "+N more"
const SHORT_WINDOW = matchMedia("(max-height: 780px)");   // 780: a 768-tall window scrolled by 11 px at 700 (Nov 12 self-check)
SHORT_WINDOW.addEventListener("change", () => { if (FLOW.data) renderFlowWindow(); });
const ROWS_SHORT = matchMedia("(max-height: 860px)");     // 1280x800 (review 4: two-line entries)
ROWS_SHORT.addEventListener("change", () => { if (FLOW.data) renderFlowWindow(); });
function fleetOn(d) { return !!(d && d.fleet && fleetShown(d.fleet)); }
// the summary (the initech's Nov 10 flight note 6): the agents in each state now, worst first; each line opens the agent
// list (sorted the same way) at that group
// the Agent Alert System's status (the initech's load review 4, note 7): a row of tiles, each a round number badge and a label,
// and the boxes below titled with the same numbers, all from the snapshot's one count (f.counts). A tile shows only
// its group's box, opened to its list (again: every box)
const FLEET_GROUPS = {
  red:    {count: "stopped",       one: "Agent Stopped",   many: "Agents Stopped",   box: "Agent Stopped",   boxes: "Agents Stopped",   icon: "⛔"},
  yellow: {count: "caution",       one: "Agent in Caution", many: "Agents in Caution", box: "Agent in Caution", boxes: "Agents in Caution", icon: "⚠"},
  green:  {count: "running",       one: "Agent Running",   many: "Agents Running",   box: "Agent Running Normally and On Budget", boxes: "Agents Running Normally and On Budget", icon: "✓"},
  idle:   {count: "idle",          one: "Agent Idle",      many: "Agents Idle",      box: "Agent Idle",      boxes: "Agents Idle",      icon: '<span class="gdot idle"></span>'},
  grey:   {count: "not_connected", one: "Agent Not Connected", many: "Agents Not Connected", box: "Agent Not Connected", boxes: "Agents Not Connected", icon: '<span class="gdot grey"></span>'}};
const FLEET_ORDER = ["red", "yellow", "green", "idle", "grey"];
function fleetCounts(f) {
  const k = f.counts || {};
  return {red: k.stopped ?? f.red.n ?? 0, yellow: k.caution ?? f.yellow.n ?? 0, green: k.running ?? f.green.n ?? 0,
          idle: k.idle ?? (f.idle || {}).n ?? 0, grey: k.not_connected ?? (f.grey || {}).n ?? 0};
}
function fleetSummary(f) {
  const c = fleetCounts(f), n = (x) => Number(x || 0).toLocaleString();
  return `<div class="agtiles" role="group" aria-label="Agents by status">` + FLEET_ORDER.filter(cls => cls !== "grey" || c.grey > 0).map(cls => {
    const g = FLEET_GROUPS[cls], on = FLEET.expand === cls;
    return `<button class="agtile ${cls}" data-fleet-expand="${cls}" aria-pressed="${on}" title="${on ? "Show every box again" : `Show only the ${esc(c[cls] === 1 ? g.box : g.boxes)}, with the list`}">`
      + `<span class="fbadge" data-count="${g.count}" data-n="${c[cls]}">${n(c[cls])}</span><span class="flbl">${c[cls] === 1 ? g.one : g.many}</span></button>`;
  }).join("") + `</div>`;
}
// one line per agent in the green, idle and grey boxes' lists: its name (the middle shortened, the full name on hover),
// its status in full, when it last sent and its spend today
function groupRow(m, cls) {
  const n = (x) => Number(x || 0).toLocaleString();
  const word = cls === "green" ? `running · ${n(m.req_per_min)} requests a minute`
    : cls === "idle" ? (m.last_ts ? `idle since ${hhmm(m.last_ts)}` : "idle · no activity yet")
    : (m.enabled === false ? "disconnected" : "not connected yet");
  const dot = cls === "green" ? "var(--good)" : cls === "idle" ? "var(--neutral-bar)" : "var(--muted)";
  return `<div class="r grp ${cls}" style="--c:${dot}" title="${esc(m.name)}: ${esc(word)}"><span class="dot"></span>
      <span class="who"><button class="lnk fl" data-agent-go="${esc(m.key)}" title="${esc(m.name)}">${esc(midName(m.name))}</button></span><span class="why">${esc(word)}</span>
      <span class="muted tm">${m.last_ts ? esc(hhmm(m.last_ts)) : ""}</span><span class="fr muted">${fmtUsdFine(m.spend_today || 0)} today</span></div>`;
}
function renderFleet(d) {
  const el = $("#f-agents"); if (!el || !d) return false;
  const f = d.fleet;
  // the switch reads what is shown: with the view forced by the light it says Agent Alert System, so choosing
  // Agents is a change (the same value fires none) and brings the rows back
  // two buttons beside "View" (the initech's load review 4, note 6), the one shown pressed
  const mode = FLEET.force ? "aas" : fleetMode();
  for (const b of document.querySelectorAll("[data-fleet-mode]")) b.setAttribute("aria-pressed", String(b.dataset.fleetMode === mode));
  const sw = $("#f-fleet-switch"); if (sw) sw.hidden = !!(f && f.show);
  // over FLEET_VIEW_FROM agents the buttons go and a hint takes their place (the initech's review 5, note 4)
  const hint = $("#f-fleet-hint"); if (hint) hint.hidden = !(f && f.show);
  const on = fleetOn(d);
  $("#flow").classList.toggle("fleet-on", on); $(".fheads").classList.toggle("fleet-on", on);
  $("#f-heads-agents").textContent = on ? "Agent Alert System" : "Your agents";
  if (!on) { el.dataset.html = ""; return false; }
  const n = (x) => Number(x || 0).toLocaleString();
  // a few rows per box, so the column stays as tall as Gorilla Warden and the providers (the card fits one screen);
  // the rest behind "+N more" (the Agents tab, filtered to the box)
  // The initech's review 5b, note 8: no Recall. Over FLEET_VIEW_FROM agents every box starts folded, its title and summary line
  // only; the box (or its tile) opens its whole list, again folds it. A box's preview rows (10 agents or fewer) are its
  // newest entries not yet acknowledged, never an old acknowledged one, in both boxes alike
  const folded = !!f.show;
  const preview = (b) => b.preview || b.rows.filter(r => !r.acked_ts);
  const both = preview(f.red).length && preview(f.yellow).length;
  // entries take two lines (review 4): a window up to 860 px tall lists one fewer per box, so the closed boxes fit
  const show = Math.max(1, (both ? FLEET_SHOWN_BOTH : FLEET_SHOWN) - (SHORT_WINDOW.matches || ROWS_SHORT.matches ? 1 : 0));
  const ex = FLEET.expand;
  // a box lists every entry since the last Reset All (the initech's load review, note 17): opened, always all of them
  const list = (cls, b) => ex === cls ? (FLEET.all || b.rows) : folded ? [] : preview(b);
  const cnt = (cls, b) => b.count ?? b.total ?? b.rows.length;
  const loading = `<div class="r fload muted">Loading the list…</div>`;
  const rows = (cls, b) => ex === cls
    ? `<div class="fall">${FLEET.all === null && cnt(cls, b) > b.rows.length ? loading : list(cls, b).map(r => fleetRow(r, false)).join("")}</div>`
    : list(cls, b).slice(0, show).map(r => fleetRow(r, false)).join("");
  const hiddenN = (cls, b) => Math.max(0, cnt(cls, b) - Math.min(show, list(cls, b).length));
  // "+N more" opens the box's full list in place (note 7); expanded, a button closes it
  const more = (cls, b) => ex === cls ? `<button class="btn more" data-fleet-expand="${cls}" aria-expanded="true">Show less</button>`
    : !folded && hiddenN(cls, b) ? `<button class="btn more" data-fleet-expand="${cls}" aria-expanded="false">+${n(hiddenN(cls, b))} more</button>` : "";
  const g = f.green, listed = (f.red.listed || 0) + (f.yellow.listed || 0), C = fleetCounts(f);
  const shown = (cls, b) => !!(b.n || b.rows.length || b.count);
  const title = (cls) => { const G = FLEET_GROUPS[cls];
    return `<span data-count="${G.count}" data-n="${C[cls]}">${n(C[cls])}</span> ${C[cls] === 1 ? G.box : G.boxes}`; };
  // the title expands that box alone, every entry (note 9); again: back to both
  // a box's title (its group's count, note 7b) opens that box alone with its whole list, scrolling inside; again: every box
  const box = (cls, b) => shown(cls, b) && (!ex || ex === cls) ? `<div class="fbox ${cls}${ex === cls ? " expanded" : folded ? " folded" : ""}" data-box="${cls}" data-lane="${cls}"><div class="bh"><span aria-hidden="true">${FLEET_GROUPS[cls].icon}</span>
      <button class="bt" data-fleet-expand="${cls}" aria-expanded="${ex === cls}" title="${ex === cls ? "Click to show every box" : "Click to list every entry since " + (f.since ? "the last Reset All (" + hhmm(f.since) + ")" : "the first one") + ", acknowledged or not"}">${title(cls)}</button>
      <span class="muted bsub"><span data-count="${cls === "red" ? "warnings" : "cautions"}">${n(b.count ?? b.total)}</span> ${cls === "red" ? "warning" : "caution"}${(b.count ?? b.total) === 1 ? "" : "s"}${f.since ? " since Reset All " + esc(hhmm(f.since)) : ""}${b.listed ? ` · ${n(b.listed)} to acknowledge` : ""}</span>
      <span class="bhb">${more(cls, b)}</span></div>${rows(cls, b)}</div>` : "";
  // green, idle and grey: the agents in that group now, listed when opened (the count only, closed)
  // the not-connected group: its tile, and its box only when that tile opens it (the initech's list: red, amber, green, idle)
  const gbox = (cls, extra) => (cls === "green" || (cls === "idle" && C[cls] > 0) || ex === cls) && (!ex || ex === cls) ? `<div class="fbox ${cls}${ex === cls ? " expanded" : ""}" data-box="${cls}"${cls === "green" ? ' data-lane="green"' : ""}><div class="bh"><span aria-hidden="true">${FLEET_GROUPS[cls].icon}</span>
      <button class="bt" data-fleet-expand="${cls}" aria-expanded="${ex === cls}" title="${ex === cls ? "Click to show every box" : "Click to list them"}">${title(cls)}</button>${extra || ""}
      ${ex === cls ? `<span class="bhb"><button class="btn more" data-fleet-expand="${cls}" aria-expanded="true">Show less</button></span>` : ""}</div>${ex === cls
      ? `<div class="fall">${FLEET.all === null ? (C[cls] ? loading : "") : FLEET.all.map(m => groupRow(m, cls)).join("") || `<div class="r fload muted">None now.</div>`}</div>` : ""}</div>` : "";
  const html = `<div class="fleet"><div class="fhd"><span><span data-count="agents">${n(f.total)}</span> AGENT${f.total === 1 ? "" : "S"} MONITORED${f.mode === "on" ? "" : ` · <span class="mode-off" title="${esc(MODE_TIP)}">DISARMED · Watch only</span>`}</span>
      <span class="facts">${listed ? `<button class="btn ackall" data-fleet-ack-all title="Mark every alert here as seen, and the caution light's alerts too. This doesn't restart any agent or change a limit.">Acknowledge all</button>` : ""}<button class="btn" data-fleet-reset title="Reset All: clears every warning and caution from the list, acknowledged or not, and its counts. It doesn't change any agent.">Reset All</button></span></div>`
    + (FLEET.err ? `<div class="p-warn" role="alert" style="font-size:12.5px">${esc(FLEET.err)}</div>` : "")
    + fleetSummary(f) + box("red", f.red) + box("yellow", f.yellow)
    // green means all good (note 12): no error count here; an agent with provider errors is in CAUTION
    + gbox("green", `<span class="muted gl">${n(g.req_per_min)} requests a minute · ${fmtUsdFine(g.spend_today)} today</span>`)
    + gbox("idle") + gbox("grey") + `</div>`;
  // redrawn only when something changed: a redraw between pressing and releasing a button would lose the click
  if (el.dataset.html !== html) {
    const fall = el.querySelector(".fbox.expanded .fall"), top = fall ? fall.scrollTop : 0;
    el.innerHTML = html; el.dataset.html = html; FLOW.lanesSig = null;
    const again = el.querySelector(".fbox.expanded .fall"); if (again && top) again.scrollTop = top;
  }
  fitOpenList();
  // an open box's list holds still while open (the initech's review 5b, note 7: it was fetched again every 5 s and jumped back
  // to the top, so nothing past the first rows could be read): its title's count stays live; folded and opened
  // again, it is fetched anew. After Acknowledge, Reset All, Resume or Release it is fetched again, the scroll kept
  // an agent's dots go on its box's lane
  FLOW.boxOf = new Map();
  for (const cls of ["yellow", "red"]) for (const k of (f[cls].keys || [])) FLOW.boxOf.set(k, cls);
  return true;
}
// an opened box's list scrolls inside the box and never makes the page scroll (self-check 4: 20 entries at 1280x800
// pushed the page 300 px down): its height is what the window leaves, at least 120 px
function fitOpenList() {
  const f = document.querySelector("#f-agents .fbox.expanded .fall"); if (!f) return;
  f.style.maxHeight = "";
  const over = document.documentElement.scrollHeight - innerHeight;
  if (over > 0) f.style.maxHeight = Math.max(120, f.clientHeight - over - 2) + "px";
}
addEventListener("resize", () => fitOpenList());
function laneOf(key) {
  const L = FLOW.lanes || {};
  return L["a:" + key] || (FLOW.boxOf && (L["box:" + (FLOW.boxOf.get(key) || "green")] || L["box:green"]));
}
async function fleetAck(body) {
  FLEET.err = "";
  const asked = performance.now();
  try { renderLight((await api("POST", "/api/fleet/ack", body)).light, asked); }
  catch (e) { FLEET.err = "Not acknowledged: " + e.message; }
  await flowRefresh(); renderFlowWindow();
  if (FLEET.expand) fleetAll();     // an open list holds still (note 7), but shows what was just acknowledged
}
// GW's own dialog, never the browser's (the initech's review 8, note 5: no browser pop-ups anywhere in the app).
// confirmDlg: two buttons, Cancel the default; resolves true for the confirm button.
// opts.alone: a message with one button (alertDlg); "value" in opts: a text field (promptDlg), resolves its text or
// null; opts.secret: the field hides what is typed (a key)
function confirmDlg(title, text, ok, opts = {}) {
  const d = $("#confirm-dlg"), inp = $("#confirm-input"), field = "value" in opts;
  $("#confirm-title").textContent = title; $("#confirm-text").textContent = text; $("#confirm-ok").textContent = ok;
  $("#confirm-cancel").classList.toggle("hidden", !!opts.alone);
  inp.classList.toggle("hidden", !field);
  if (field) { inp.type = opts.secret ? "password" : "text"; inp.value = opts.value || ""; }
  return new Promise(res => {
    const done = (v) => { d.onclose = null; inp.onkeydown = null; if (d.open) d.close(); res(field ? (v ? inp.value : null) : v); };
    $("#confirm-ok").onclick = () => done(true); $("#confirm-cancel").onclick = () => done(false);
    inp.onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); done(true); } };
    d.onclose = () => done(false);
    d.showModal(); (field ? inp : opts.alone ? $("#confirm-ok") : $("#confirm-cancel")).focus();
  });
}
const alertDlg = (text, title = "Gorilla Warden") => confirmDlg(title, text, "OK", {alone: true});
const promptDlg = (title, text, ok, value = "", secret = false) => confirmDlg(title, text, ok, {value, secret});
// a change refused for want of the dashboard password: the box was cancelled, or too many wrong ones (a wrong one asks
// again, api()). Nothing was saved, so a form shows the saved values again (initech, Dec 7, 1.1 review item 3: the field
// still read 80 while the saved limit was 50)
const passwordRefused = (err) => !!(err && (err.cancelled || err.status === 429));
document.addEventListener("click", async (e) => {
  const b = e.target.closest("[data-field-reset]"); if (!b) return;
  e.preventDefault(); e.stopPropagation();
  if (!await confirmDlg("Reset this count?", "It counts from now on. Usage history and limits aren't affected.", "Reset")) return;
  try { await api("POST", "/api/field-reset", {field: b.dataset.fieldReset}); }
  catch (err) { await alertDlg("Not reset: " + err.message); return; }
  poll(); flowRefresh();
});
async function fleetReset() {
  if (!await confirmDlg("Reset All", "Clear all warnings and cautions from the list? This doesn't change any agent.", "Reset All")) return;
  FLEET.err = "";
  const asked = performance.now();
  try { renderLight((await api("POST", "/api/fleet/reset", {})).light, asked); }
  catch (e) { FLEET.err = "Not reset: " + e.message; }
  await flowRefresh(); renderFlowWindow();
  if (FLEET.expand) fleetAll();
}
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-fleet-ack], [data-fleet-ack-all], [data-fleet-reset]");
  if (!b) return;
  if (b.hasAttribute("data-fleet-reset")) fleetReset();
  else if (b.dataset.fleetAck) fleetAck({ids: [Number(b.dataset.fleetAck)]});
  else if (b.hasAttribute("data-fleet-ack-all")) fleetAck({all: true});
});
// "+N more" and a summary line (flight note 6) open the Agents tab showing only that group's agents, under a
// heading with the group and its count and a "Show all agents" button (simulation finding 6: the line used to land
// on the whole list scrolled to the group, a few cards with no heading or count). The group is read again from the
// latest snapshot at each redraw, so the list follows agents moving between groups
const AGENT_GROUP = {red: "Stopped agents", yellow: "Agents in caution", green: "Agents running normally",
                     idle: "Idle agents", grey: "Agents not connected"};
let AGENT_FILTER = null;   // null (all agents) or {box: "red" | "yellow" | "green" | "idle" | "grey", now: bool}
let AGENT_FOCUS = null;    // an agent's key: its line is shown highlighted (an Agent Alert System entry's name, note 7)
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-fleet-list]"); if (!b) return;
  if (!(FLOW.data || {}).fleet) return;
  AGENT_FILTER = {box: b.dataset.fleetList, now: "fleetNow" in b.dataset}; AGENT_FOCUS = null;
  $("#agents").scrollTop = 0;
  go("agents");
});
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-agent-go]"); if (!b) return;
  AGENT_FILTER = null; AGENT_FOCUS = b.dataset.agentGo;
  go("agents");
});
// a box's title or "+N more": that box alone with every entry it lists (from the server: the flow carries a few)
async function fleetExpand(cls) {
  FLEET.expand = FLEET.expand === cls ? null : cls; FLEET.all = null;
  shut("expand", FLEET.expand ? () => fleetExpand(FLEET.expand) : null, () => view === "dashboard");
  renderFlowWindow();
  if (FLEET.expand) await fleetAll();
}
async function fleetAll() {
  const cls = FLEET.expand; if (!cls || FLEET.allBusy) return;
  FLEET.allBusy = true;
  // a group's list is the snapshot its title counted (self-check 6: 614 listed under 617 at 1,000 agents)
  const f = (FLOW.data || {}).fleet || {}, snap = ["green", "idle", "grey"].includes(cls) && f.snap ? "&snap=" + f.snap : "";
  try { const r = await api("GET", "/api/fleet/list?box=" + cls + snap); if (FLEET.expand === cls) { FLEET.all = r.rows; FLEET.err = ""; renderFlowWindow(); } }
  catch (e) { FLEET.err = "The full list didn't load: " + e.message; renderFlowWindow(); }
  finally { FLEET.allBusy = false; }
}
document.addEventListener("click", (e) => { const b = e.target.closest("[data-fleet-expand]"); if (b) fleetExpand(b.dataset.fleetExpand); });
// the whole folded box opens its list, the open box's heading folds it (note 8); its own buttons and links do their own
document.addEventListener("click", (e) => {
  if (e.target.closest("button, a, [data-fleet-expand]")) return;
  const box = e.target.closest("#f-agents .fbox.folded, #f-agents .fbox.expanded .bh");
  if (box) fleetExpand((box.closest(".fbox") || box).dataset.box);
});
document.addEventListener("click", (e) => { if (e.target.closest("[data-go-events]")) go("events"); });
document.addEventListener("click", (e) => { if (e.target.closest("[data-go-agents]")) go("agents"); });
// the open "⋯" menu over the page beside its button, below it or above it when there's no room (the initech's 0.6.2 install
// test, note 7: inside the list it was cut off when there were few rows)
function placeRowMenu(d) {
  const m = d && d.querySelector(".menu"), b = d && d.querySelector("summary");
  if (!m || !b || !d.open) return;
  // its right edge under the button's (no width to measure), kept 8 px inside the window
  const r = b.getBoundingClientRect(), h = m.offsetHeight || 120;
  const below = r.bottom + 4 + h <= window.innerHeight - 8;
  m.style.left = "auto"; m.style.bottom = "auto";
  m.style.right = `${Math.max(8, document.documentElement.clientWidth - r.right)}px`;
  m.style.top = `${Math.max(8, below ? r.bottom + 4 : r.top - 4 - h)}px`;
}
// the list scrolls or the window changes: the open menu follows its button
document.addEventListener("scroll", () => placeRowMenu(document.querySelector("details.rowmenu[open]")), true);
window.addEventListener("resize", () => placeRowMenu(document.querySelector("details.rowmenu[open]")));
// the Active AI Agents rows' "⋯" menus (the initech's review 5, note 9): one open at a time, kept open across the list's
// redraws (ROWMENU, declared with the list), closed by a click elsewhere, a choice in it, or Escape
document.addEventListener("toggle", (e) => {
  const d = e.target; if (!(d instanceof HTMLDetailsElement) || !d.classList.contains("rowmenu")) return;
  if (d.open) { ROWMENU = Number(d.dataset.menuFor); for (const o of document.querySelectorAll("details.rowmenu[open]")) if (o !== d) o.open = false; placeRowMenu(d); }
  else if (ROWMENU === Number(d.dataset.menuFor)) ROWMENU = null;
}, true);
document.addEventListener("click", (e) => {
  if (e.target.closest("details.rowmenu summary")) return;
  if (e.target.closest("details.rowmenu .menu button") || !e.target.closest("details.rowmenu")) {
    ROWMENU = null;     // at once: a redraw before the toggle event would open it again
    for (const o of document.querySelectorAll("details.rowmenu[open]")) o.open = false;
  }
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") { ROWMENU = null; for (const o of document.querySelectorAll("details.rowmenu[open]")) { o.open = false; o.querySelector("summary").focus(); } }
});
// "No key yet? Add a provider first." and the empty Live data flow's steps: the Add/Remove Provider tab
document.addEventListener("click", (e) => { const a = e.target.closest("[data-go-providers]"); if (a) { e.preventDefault(); go("providers"); } });
document.addEventListener("click", (e) => { const a = e.target.closest("[data-go-add]"); if (a) { e.preventDefault(); go("connections", "add"); } });
// red (stopped), yellow (caution), grey (not connected), green: the Agent Alert System's box for an agent, from the
// server's lists (a map made once per snapshot: 1,000 agents looked up in lists of hundreds was slow)
const BOXES = new WeakMap();
function agentBox(key) {
  const f = (FLOW.data || {}).fleet; if (!f) return "green";
  let m = BOXES.get(f);
  if (!m) {
    m = new Map();
    for (const cls of ["green", "idle", "grey", "yellow", "red"]) for (const k of ((f[cls] || {}).keys || [])) m.set(k, cls);
    BOXES.set(f, m);
  }
  return m.get(key) || "green";
}
// the agent's state now, as the summary line's numbers count it: a box's list above also holds agents whose alert is
// over but not acknowledged ("+N more" shows those); a summary group shows the agents its number counts (self-check 5)
const NOW_BOXES = new WeakMap();
function agentNow(key) {
  const f = (FLOW.data || {}).fleet; if (!f) return "green";
  let m = NOW_BOXES.get(f);
  if (!m) {
    m = new Map();
    for (const cls of ["grey", "idle"]) for (const k of ((f[cls] || {}).keys || [])) m.set(k, cls);
    for (const cls of ["yellow", "red"]) for (const k of Object.keys((f[cls] || {}).kinds || {})) m.set(k, cls);
    NOW_BOXES.set(f, m);
  }
  return m.get(key) || "green";
}
document.addEventListener("click", (e) => {
  if (e.target.id === "agents-filter-clear") { AGENT_FILTER = null; renderAgents(); }
});
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-fleet-mode]"); if (!b) return;
  FLEET.force = false;
  try { localStorage.setItem(FLEET_MODE_KEY, b.dataset.fleetMode); } catch (err) {}
  renderFlowWindow();
});
const FLOW_SLOTS = 10;   // = gw/ui.py FLEET_VIEW_FROM
const SLOT_RANK = {blocked: 0, loop: 0, failed: 1, warn: 1, near: 1};   // = gw/ui.py flow_data's rank
const bySlot = (x, y) => ((SLOT_RANK[x.problem] ?? 2) - (SLOT_RANK[y.problem] ?? 2))
  || String(x.name).localeCompare(String(y.name)) || String(x.key).localeCompare(String(y.key));
function renderFlowWindow() {
  const d = FLOW.data; if (!d) return;
  const fleet = renderFleet(d);
  if (!fleet) FLOW.boxOf = null;
  // the busiest (problems first) that fit one screen with the rest of the Dashboard tab (the initech's round 2); the rest
  // are on the Agents tab
  // ten one-line slots (the initech's Nov 10 flight note 5); above 10 agents the server shows the Agent Alert System
  // when they all fit, each keeps its row: problems first (as the server sends them), then by name. The server's
  // "most recent first" moved quiet rows up and down on every poll at 10 agents (simulation note 3); it still picks
  // which 10 show when the Agents view is chosen with more
  const agents = fleet ? [] : d.agents.length <= FLOW_SLOTS ? d.agents.slice().sort(bySlot) : d.agents.slice(0, FLOW_SLOTS);
  const hidden = d.agents.length - agents.length;
  $("#f-agents").classList.toggle("slots", !fleet);
  if (!fleet) $("#f-agents").innerHTML = agents.length ? agents.map(a => {
    const [cls, st] = agentStatus(a);
    return `<div class="frow ${cls}" data-key="${esc(a.key)}" style="--c:${esc(a.color)}"><span class="dot"></span>
      <div class="nm" title="${esc(a.key)}">${esc(a.name)}</div><div class="st">${st}</div>
      ${a.kind === "subscription" ? `<span class="sp" title="tokens today${subsOn() ? " (subscription: not billed per token)" : ""}">${fmtTok(a.tokens_today)}</span>`
                                  : (a.unpriced || []).length
                                  ? `<span class="sp p-warn" title="No price known for ${esc(a.unpriced.join(", "))}: those requests count as $0, so this amount and dollar budgets leave them out. Token limits still apply.">${fmtUsdFine(a.spend_today)} + ?</span>`
                                  : `<span class="sp" title="spend today">${fmtUsdFine(a.spend_today)}</span>`}</div>`;
  }).join("") + (hidden > 0 ? `<div class="muted" style="font-size:12px">+ ${fmtCount(hidden)} more agents (quietest)</div>` : "")
    : `<div class="muted">No agents yet.<ol class="mac-steps"><li>Add your provider key on <a href="#providers" data-go-providers><b>Add/Remove Provider</b></a>.</li><li>Add your agent on <a href="#connections" data-go-add><b>Add/Remove AI Agent</b></a>.</li></ol></div>`;
  const live = Object.values(FLOW.inflight), on = d.mode === "on";
  const w = $("#f-warden"); w.classList.toggle("off", !on);
  // the snapshot's counts (the initech's load review, notes 11 and 16): the same numbers as the Agent Alert System; the mode
  // shows only on the switch
  const k = (d.fleet && d.fleet.counts) || {agents: d.agents.length, stopped: 0}, stopped = k.stopped;
  w.innerHTML = `<div class="t">Gorilla Warden</div>
    <div class="l">Watching <span data-count="agents">${fmtCount(k.agents)}</span> agent${k.agents === 1 ? "" : "s"}${stopped ? ` · <span style="color:${css("--critical-ink")}"><span data-count="stopped">${fmtCount(stopped)}</span> stopped</span>` : ""}</div>
    <div class="l" title="requests in the last minute: sent by agents, and answered (by a provider, or from a saved identical answer)">${fmtCount(d.warden.req_per_min + recent(FLOW.startsSince))} sent · ${fmtCount((d.warden.answered_per_min || 0) + recent(FLOW.answeredSince))} answered a minute</div>
    <div class="sv rz" title="Saved by trimming repeated text and reusing identical answers: what answered requests cost less than as the agents sent them. The same figure as the Bloat removed tile.">${resetIco("flow.saved", "saved")}${fmtUsdFine(d.warden.saved_today)} saved by trimming ${(d.warden.since || {}).saved ? sinceWord(d.warden.since.saved) : "today"} (est.)</div>
    ${d.warden.saved_note ? `<div class="l muted" style="max-width:220px">${esc(d.warden.saved_note)}</div>` : ""}
    ${d.warden.avoided_today > 0 || (d.warden.since || {}).avoided ? `<div class="sv rz av" title="Not spent: what the requests Gorilla Warden refused (a limit set to stop, a loop stop) would have cost at list price. Never sent, so not in the saved-by-trimming figure or the Bloat removed tile.">${resetIco("flow.avoided", "not spent")}${fmtUsdFine(d.warden.avoided_today)} not spent (blocked requests${(d.warden.since || {}).avoided ? ", " + sinceWord(d.warden.since.avoided) : ""}, est.)</div>` : ""}`;
  const winHtml = (L) => L.windows.map(w => {
    const col = w.pct > .9 ? "--critical" : w.pct > .7 ? "--warning" : "--good";
    return `<div class="ln" style="margin-top:6px"><span>${esc(w.label)} ${Math.round(w.pct * 100)}% used</span>
      <span>${w.reset ? "resets in " + esc(dur(w.reset)) : ""}</span></div>
      <div class="bar" style="margin:3px 0 0"><i style="width:${Math.min(100, w.pct * 100)}%;background:${css(col)}"></i></div>`;
  }).join("") + `<div class="ln" style="margin-top:4px"><span class="muted">reported by Anthropic, ${esc(ago(L.asOf))}</span></div>`;
  $("#f-conns").innerHTML = d.connections.length ? d.connections.map(c => {
    const L = connLine(c), [title, own] = connTitle(c);
    // named by company and key (the initech's no-load review, Nov 12): "Anthropic · your API key"; the name the user gave
    // the key stays beside it
    const tip = c.name === "Default upstream" ? "These agents aren't set up with a provider key in Gorilla Warden, so their requests go to the default address. To see them under their provider: 1. Open Add/Remove AI Agent. 2. Add the agent with a provider key. Advanced: the [upstreams] address in the settings file."
      : title + (own ? " (" + own + ")" : "");
    const head = `<div class="nm"><span title="${esc(tip)}">${esc(title)}</span>${own ? `<span class="pill own" title="${esc(own)}">${esc(own)}</span>` : ""}</div>`;
    if (L.windows) return `<div class="fconn" data-conn="${esc(c.name)}" data-count="provider_agents" data-n="${c.agents || 0}" data-money="provider_spend" data-v="${c.spend_today || 0}">${head}${winHtml(L)}</div>`;
    const bar = L.pct == null ? "" : `<div class="bar"><i style="width:${Math.min(100, L.pct * 100)}%;background:${css(L.col)}"></i></div>`;
    return `<div class="fconn" data-conn="${esc(c.name)}" data-count="provider_agents" data-n="${c.agents || 0}" data-money="provider_spend" data-v="${c.spend_today || 0}"${L.title ? ` title="${esc(L.title)}"` : ""}>${head}${bar}
      <div class="ln" ${bar ? "" : 'style="margin-top:6px"'}><span>${esc(L.left)}</span><span>${esc(L.right)}</span></div></div>`;
  }).join("") : `<p class="muted">No AI providers connected yet. Add your API key on <a href="#providers" data-go-providers>Add/Remove Provider</a>.</p>`;
  // the busy/queued tile, in the Dashboard's one row of tiles (layout pass, Nov 12: the four tiles under the flow
  // pushed the page past one screen at 1366x610). Spent today and Saved today are not repeated there: the row's API
  // spend and Bloat removed tiles and the Warden box's "saved" already show them
  // no "Agents busy" tile (the initech's load review, note 15: it said 0 with 134 agents in caution); the alerts tile follows
  // the snapshot too, so it never shows other numbers than the boxes
  const fhtml = "";
  const at = $("#tile-alerts"); if (at) { const h = alertsTile(); if (at.outerHTML !== h) at.outerHTML = h; }
  if ($("#f-tiles").dataset.html !== fhtml) { $("#f-tiles").innerHTML = fhtml; $("#f-tiles").dataset.html = fhtml; }
  renderHours(d.hours || []);
  renderLog(d);
  // the lanes follow the rows' places: recomputed (a layout read for every row) only when the rows, the Warden box
  // or the window's size changed
  const sig = [fleet ? "fleet:" + $$("#f-agents [data-lane]").map(b => b.dataset.lane + b.offsetHeight).join(",")
               : agents.map(a => a.key).join("\n"), d.connections.map(c => c.name).join("\n"), $("#flow").clientWidth,
               $("#flow").clientHeight, w.offsetHeight].join("|");
  if (sig !== FLOW.lanesSig) { FLOW.lanesSig = sig; drawLanes(); }
}
// the event log under the flow: refusals and failures in red, warnings and queued requests in orange (as on
// flamingape.ai); the snapshot's lines (gw/ui.py flow_log) topped up by live events with the same rule
function logEvent(d, ev) {
  const kind = ev.type === "queued" ? "queued" : ev.type === "user_action" ? (["resume", "release"].includes(ev.action) ? ev.action : null)
    : ev.type !== "done" ? null
    : ["warn", "watch", "blocked", "loop", "error"].includes(ev.outcome) ? ev.outcome : ev.outcome === "ok" && ev.near ? "near" : null;
  if (!kind) return;
  const log = d.log = d.log || [], last = log[log.length - 1];
  if (last && last.kind === kind && last.agent === ev.agent) { last.ts = ev.ts; last.n++; return; }
  log.push({ts: ev.ts, kind, agent: ev.agent, n: 1, connection: ev.connection, reason: kind === "near" ? ev.near : ev.reason});
  if (log.length > 8) log.shift();
}
function renderLog(d) {
  const el = $("#f-log"); if (!el) return;
  const log = d.log || [];
  if (!log.length) { el.innerHTML = ""; return; }
  const name = (k) => nameWords((d.agents.find(a => a.key === k) || {}).name, k);
  const what = {queued: (e) => `${name(e.agent)} is waiting its turn: ${e.connection || "the provider"} asked us to slow down, so Gorilla Warden holds the request instead of letting it fail`,
                watch: (e) => `Would have stopped: ${nameAnd(name(e.agent), e.reason)} · watch only`,
                warn: (e) => `Over a limit (warn only): ${nameAnd(name(e.agent), e.reason)}`,
                near: (e) => `Nearing a limit (80%): ${nameAnd(name(e.agent), e.reason)}`,
                blocked: (e) => `Blocked: ${nameAnd(name(e.agent), e.reason)}`,
                loop: (e) => `Loop stopped: ${nameAnd(name(e.agent), e.reason)}`,
                error: (e) => `Failed: ${nameAnd(name(e.agent), e.reason)}`,
                resume: (e) => `${name(e.agent)}: ${e.reason || "Resumed by user"}`,
                release: (e) => `${name(e.agent)}: ${e.reason || "Released by user after a loop stop"}`};
  // the latest two on the Dashboard tab (the whole list is on Limit events; the initech's round 2: one screen), with a way there
  el.innerHTML = `<div class="hd">Events<button type="button" data-go-events>All limit events</button></div>` + log.slice(-2).reverse().map(e =>
    `<div class="e ${["queued", "warn", "watch", "near"].includes(e.kind) ? "q" : ["resume", "release"].includes(e.kind) ? "u" : "r"}"><span class="tm">${esc(new Date(e.ts * 1000).toLocaleTimeString())}</span>
      <span title="${esc(what[e.kind](e))}">${esc(what[e.kind](e))}${e.n > 1 ? ` (×${e.n})` : ""}</span></div>`).join("");
}
// "Last 24 hours · spend per hour": each hour's bar is what the agents' API requests would have cost as sent, the
// spent part grey at the bottom and the saved part green on top; the current hour outlined
function renderHours(hours) {
  const el = $("#f-hours"); if (!el) return;
  if (!hours.length) { el.innerHTML = ""; return; }
  // no spend: the chart on its smallest scale and one line saying so, not an empty panel (the initech, re-flight note 4)
  const none = !hours.some(h => h.spent > 0 || h.saved > 0);
  // a round dollar scale, never under 10 cents, so a fraction of a cent looks as small as it is (flight note 11)
  const max = Math.max(...hours.map(h => h.spent + h.saved));
  const top = [0.1, 0.25, 0.5, 1, 2.5, 5, 10, 25, 50, 100, 250, 500, 1000].find(v => v >= max) || Math.ceil(max / 1000) * 1000;
  const pct = (v) => `${(v / top * 100).toFixed(1)}%`, usd = (v) => `$${v.toLocaleString(undefined, {minimumFractionDigits: v % 1 ? 2 : 0, maximumFractionDigits: 2})}`;   // $0.05, $2.50, $1,000
  const hh = (t) => new Date(t * 1000).toLocaleTimeString([], {hour: "numeric"});
  el.innerHTML = `<div class="hd"><b style="color:var(--text)">Last 24 hours · spend per hour</b>
      <span><i class="sw" style="background:var(--axis)"></i> spent</span><span style="color:var(--good-ink)"><i class="sw" style="background:var(--good)"></i> saved (est.)</span></div>${none ? `
    <p class="muted" id="f-hours-none" style="margin:2px 0">No spend in the last 24 hours.</p>` : ""}
    <div class="plot"><div class="yax" aria-hidden="true"><span>${usd(top)}</span><span>${usd(top / 2)}</span><span>$0</span></div>
    <div class="bars">${hours.map((h, i) => `<div class="b${i === hours.length - 1 ? " now" : ""}" title="${esc(hh(h.t))}: ${esc(fmtUsdFine(h.spent))} spent, ${esc(fmtUsdFine(h.saved))} saved (est.)${i === hours.length - 1 ? ", this hour so far" : ""}">
      <i class="g" style="height:${pct(h.saved)}"></i><i class="s" style="height:${pct(h.spent)}"></i></div>`).join("")}</div></div>
    <div class="ax" style="margin-left:${usd(top).length * 0.62 + 0.4}em">${hours.map((h, i) => `<span>${i % 6 === 0 ? esc(hh(h.t)) : i === hours.length - 1 ? "now" : ""}</span>`).join("")}</div>`;
}
function anchor(el, side) {
  const box = $("#flow").getBoundingClientRect(), r = el.getBoundingClientRect();
  return {x: (side === "right" ? r.right : r.left) - box.left, y: r.top + r.height / 2 - box.top};
}
function drawLanes() {
  const svg = $("#f-svg"), flow = $("#flow");
  if (!FLOW.data || getComputedStyle(svg).display === "none") return;
  svg.setAttribute("viewBox", `0 0 ${flow.clientWidth} ${flow.clientHeight}`);
  const w = $("#f-warden"), rows = $$("#f-agents .frow, #f-agents [data-lane]"), conns = $$("#f-conns .fconn");
  const wl = anchor(w, "left"), wr = anchor(w, "right"), wb = w.getBoundingClientRect();
  const spread = (i, n) => n < 2 ? 0 : (i / (n - 1) - .5) * Math.min(wb.height * .6, n * 10);
  const curve = (a, b) => { const mx = (a.x + b.x) / 2; return `M ${a.x} ${a.y} C ${mx} ${a.y}, ${mx} ${b.y}, ${b.x} ${b.y}`; };
  let s = "";
  FLOW.lanes = {};
  rows.forEach((r, i) => {
    const box = r.dataset.lane, col = box ? css({red: "--critical", yellow: "--warning", green: "--good"}[box])
                                          : r.style.getPropertyValue("--c");
    const a = anchor(r, "right"), t = {x: wl.x, y: wl.y + spread(i, rows.length)};
    const req = curve({x: a.x, y: a.y - 2}, {x: t.x, y: t.y - 2}), res = curve({x: t.x, y: t.y + 2}, {x: a.x, y: a.y + 2});
    s += `<path d="${req}" fill="none" stroke="${esc(col)}" stroke-width="1" opacity=".3"/>`;
    s += `<path d="${res}" fill="none" stroke="${css("--axis")}" stroke-width=".8" opacity=".45"/>`;
    FLOW.lanes[box ? "box:" + box : "a:" + r.dataset.key] = {req, res};
  });
  conns.forEach((c, i) => {
    const b = anchor(c, "left"), f = {x: wr.x, y: wr.y + spread(i, conns.length)};
    const req = curve({x: f.x, y: f.y - 3}, {x: b.x, y: b.y - 3}), res = curve({x: b.x, y: b.y + 3}, {x: f.x, y: f.y + 3});
    s += `<path d="${req}" fill="none" stroke="${css("--axis")}" stroke-width="1" opacity=".6"/>`;
    s += `<path d="${res}" fill="none" stroke="${css("--axis")}" stroke-width=".8" opacity=".45"/>`;
    FLOW.lanes["c:" + c.dataset.conn] = {req, res};
  });
  // the lanes and the travelling dots are separate layers: every event redraws the lanes, and the dots already on
  // their way must not go with them (initech, Oct 31: only the answer rings showed, started 700 ms after the redraw)
  if (!$("#f-dots")) svg.innerHTML = `<g id="f-lanes"></g><g id="f-dots"></g>`;
  $("#f-lanes").innerHTML = s;
}
// the glowing data flow (initech, Nov 4): thin, dim carrier lines, and for each request a short bright spark racing
// along them, like a signal in a neural network: right for a request (agent -> Warden -> provider), back left for
// its answer; green normal, yellow warned or queued, red blocked (it stops at Warden with a brief flash). Busier
// lines get more sparks. Each spark is a short dash on its lane (a soft halo, a dimmer tail, a bright head) moved by
// its dash offset, all by one animation loop; at most SPARKS_MAX at once (past that one is left out, the counts
// beside the flow stay exact); none with reduced motion
const SPARKS_MAX = 40, SPARKS = [], SPARK = {halo: 16, tail: 16, head: 5};
function spark(pathD, color, ms = 250 + Math.random() * 200, then = null) {
  if (FLOW.reduce || !pathD || SPARKS.length >= SPARKS_MAX) return false;
  const g = $("#f-dots"); if (!g) return false;
  const NS = "http://www.w3.org/2000/svg", parts = [];
  for (const [len, w, op] of [[SPARK.halo, 7, .22], [SPARK.tail, 2, .5], [SPARK.head, 2.6, 1]]) {
    const p = document.createElementNS(NS, "path");
    p.setAttribute("d", pathD); p.setAttribute("fill", "none"); p.setAttribute("stroke", color);
    p.setAttribute("stroke-width", w); p.setAttribute("stroke-linecap", "round"); p.setAttribute("opacity", op);
    parts.push([p, len]);
  }
  g.append(...parts.map(x => x[0]));
  const total = parts[0][0].getTotalLength();
  for (const [p, len] of parts) { p.setAttribute("stroke-dasharray", `${len} ${total + 2 * SPARK.halo}`); p.setAttribute("stroke-dashoffset", len); }
  SPARKS.push({parts, total, t0: performance.now(), ms, then});
  if (SPARKS.length === 1) requestAnimationFrame(sparksStep);
  return true;
}
function sparksStep(now) {
  for (let i = SPARKS.length - 1; i >= 0; i--) {
    const s = SPARKS[i], k = Math.min(1, (now - s.t0) / s.ms), head = k * s.total;
    // every part's front edge at the head: the tail and halo trail behind it
    for (const [p, len] of s.parts) p.setAttribute("stroke-dashoffset", len - head);
    if (k >= 1) { for (const [p] of s.parts) p.remove(); SPARKS.splice(i, 1); if (s.then) s.then(); }
  }
  if (SPARKS.length) requestAnimationFrame(sparksStep);
}
function flash(kind) {
  const w = $("#f-warden"); if (!w) return;
  w.classList.add(kind === "warn" ? "fl-warn" : "fl-block");
  setTimeout(() => w.classList.remove("fl-warn", "fl-block"), 1100);
}
function popSaved(text, color) {
  const w = $("#f-pops"); if (!w) return;   // own layer: the Warden box is redrawn on every event
  // one at a time: at 1,000 agents the pops of a burst stacked over each other and couldn't be read (simulation
  // note 4); a newer one while one rises takes its words
  const cur = w.querySelector(".pop");
  if (cur) { cur.style.color = css(color); cur.textContent = text; return; }
  const el = document.createElement("div"); el.className = "pop"; el.style.color = css(color); el.textContent = text;
  w.appendChild(el); setTimeout(() => el.remove(), 2700);
}
// a short callout over the flow (as on flamingape.ai), at most one of each kind per 30 s so a burst doesn't flicker
function callout(kind, text, full) {
  const el = $("#f-callout"), now = Date.now(); if (!el) return;
  FLOW.callouts = FLOW.callouts || {};
  if (now - (FLOW.callouts[kind] || 0) < 30000) return;
  FLOW.callouts[kind] = now;
  el.textContent = text; el.title = (full || text) + (kind === "queued" ? "" : ". Click for details and what to do.");
  el.className = "fcallout" + (kind === "queued" ? "" : " crit"); el.dataset.kind = kind; el.hidden = false;
  clearTimeout(FLOW.calloutT); FLOW.calloutT = setTimeout(() => { el.hidden = true; }, 8000);
}
function flowEvent(ev) {
  const d = FLOW.data; if (!d) return;
  logEvent(d, ev);
  const byKey = FLOW.byKey || new Map();
  let a = byKey.get(ev.agent);
  if (ev.type === "start") {
    FLOW.inflight[ev.id] = {agent: ev.agent, connection: ev.connection, stage: "sent", kind: ev.kind, tools: !!ev.tools};
    if (a && ev.kind) a.kind = ev.kind;   // shown as its latest request is billed (#13)
    FLOW.startsSince.push(ev.ts);   // requests since the last snapshot count towards req/min
    if (!a) { flowRefreshSoon(); return; }   // new agent: fetch its row, then animate its next request
    const lane = laneOf(ev.agent);
    spark(lane && lane.req, css("--good"));
  } else if (ev.type === "queued") {
    const f = FLOW.inflight[ev.id]; if (f && f.stage === "sent") f.stage = "queued";
    if (f) { callout("queued", `${f.connection} asked to slow down: requests wait their turn instead of failing`);
             const lane = laneOf(f.agent); spark(lane && lane.req, css("--warning")); }
  } else if (ev.type === "upstream") {
    const f = FLOW.inflight[ev.id]; if (!f) return;
    a = byKey.get(f.agent);
    if (f.stage === "sent" || f.stage === "queued") {
      const lane = (FLOW.lanes || {})["c:" + f.connection];
      spark(lane && lane.req, css(f.stage === "queued" ? "--warning" : "--good"));
    }
    f.stage = "streaming";
  } else if (ev.type === "user_action") {   // a Resume or Release (initech, Nov 12): the agent isn't stopped any more
    if (a) { a.problem = null; a.problem_text = null; a.stop = null; }
    flowRefreshSoon();
  } else if (ev.type === "dropped") {   // its worker no longer has it (its "done" was lost)
    delete FLOW.inflight[ev.id];
  } else if (ev.type === "done") {
    const f = FLOW.inflight[ev.id]; delete FLOW.inflight[ev.id];
    const al = laneOf(ev.agent), cl = (FLOW.lanes || {})["c:" + ev.connection];
    if (ev.outcome === "loop" || ev.outcome === "blocked") {
      // a red spark to Warden, where it stops (never on to the provider)
      // (when the spark is left out, at the cap or with no lane, the flash still shows)
      if (FLOW.reduce || !al || !spark(al.req, css("--critical"), undefined, () => flash("block"))) flash("block");
      // a refused request saved nothing by trimming: its estimate is spend avoided, counted apart
      popSaved(ev.saved_est > 0 ? `+${fmtUsdFine(ev.saved_est)} not spent (est.)` : (ev.outcome === "loop" ? "loop stopped" : "blocked"), "--critical-ink");
      d.warden.avoided_today = (d.warden.avoided_today || 0) + (ev.saved_est || 0);
      // a short sentence, whole (review 4, note 9: the reason was cut off mid-number); the full reason on hover, and
      // clicking it opens the alert with what to do (Resume or Release)
      const who = nameWords(a && a.name, ev.agent);
      callout(ev.outcome, ev.outcome === "loop" ? `Loop stopped: ${who} kept repeating the same call`
                                                 : `Request blocked: ${who} reached a limit set to stop`,
              ev.reason ? `${ev.outcome === "loop" ? "Loop stopped" : "Request blocked"}: ${nameAnd(who, ev.reason)}` : "");
      if (a) { a.problem = ev.outcome; a.problem_text = ev.reason + (ev.outcome === "blocked" ? "; stopped" : ""); }   // as the next poll says it
    } else {
      if (ev.outcome === "ok" || ev.outcome === "warn" || ev.outcome === "watch") FLOW.answeredSince.push(ev.ts || Date.now() / 1000);
      const back = css(ev.outcome === "warn" || ev.outcome === "watch" ? "--warning" : ev.outcome === "error" ? "--critical" : "--good");
      // the answer back from the provider, then on to the agent (a cached answer starts at Warden)
      const home = () => spark(al && al.res, back);
      if (!spark(cl && cl.res, back, undefined, home)) home();
      if (ev.outcome === "warn") { flash("warn"); if (a) { a.problem = a.problem || "warn"; a.problem_text = ev.reason + "; kept going"; } }
      else if (ev.outcome === "watch") { flash("warn"); if (a) { a.problem = a.problem || "watch"; a.problem_text = ev.reason + "; watch only: not stopped"; } }
      else if (ev.outcome === "ok" && ev.near && a && !a.problem) { a.problem = "near"; a.problem_text = ev.near + "; not stopped yet"; }
      if (ev.saved_est > 0 && ev.outcome !== "error") d.warden.saved_today += ev.saved_est;
      // spend: API-billed only; the request's own billing decides, not what the card knew before (#13: a new
      // subscription agent's card added up API-equivalent dollars)
      // the provider's card too (as the agent's row): the cards come from the snapshot, polled every 10 s, so with
      // nothing stopped (Watch only, the initech's review 5) they ran up to 10 s behind "API spend today" ($10.45 vs $12.22)
      const pc = (d.connections || []).find(c => c.name === ev.connection);
      if (pc && (f && f.kind || (a && a.kind) || pc.kind) !== "subscription") pc.spend_today = (pc.spend_today || 0) + (ev.cost || 0);
      if (a) { if ((f && f.kind || a.kind) !== "subscription") a.spend_today += ev.cost || 0;
               a.tokens_today = (a.tokens_today || 0) + (ev.tokens || 0); a.last_tool = ev.tool; a.last_tokens = ev.tokens; }
    }
    if (a) a.last_ts = ev.ts;
    // the Agent Alert System's boxes come from the snapshot (polled every 10 s), so a stop, a warning or a near-limit
    // answer fetches it sooner (at most every 2 s): the WARNING box showed up to ~8 s after the block (flight
    // rehearsal, Nov 11); the agent rows above already change at once
    if (fleetOn(d) && (ev.outcome === "loop" || ev.outcome === "blocked" || ev.outcome === "warn" || ev.outcome === "watch" || ev.near)) flowRefreshSoon();
  }
  flowSchedule();
}
new ResizeObserver(() => { FLOW.lanesSig = null; drawLanes(); }).observe(document.documentElement);

// ---------------------------------------------------------------- connections
async function loadState() {
  STATE = await api("GET", "/api/state");
  renderMode(STATE.mode); renderReportOffer(STATE.report_offer); renderUacCaution(STATE.uac_caution);
  const ex = $("#exposed"); ex.textContent = "⚠ " + (STATE.exposure || ""); ex.classList.toggle("hidden", !STATE.exposure);   // audit F-006
  const keepProv = $("#conn-provider").value, keepConn = $("#agent-conn").value;  // re-render must not lose a choice
  $("#conn-provider").innerHTML = Object.entries(STATE.providers).map(([k, v]) => `<option value="${esc(k)}">${esc(v)}</option>`).join("");
  $("#agent-conn").innerHTML = `<option value="">(none: send to the default address in the settings file)</option>` +
    STATE.connections.map(c => `<option value="${c.id}">${esc(c.name)} (${c.kind === "api" ? "API key" : subsOn() ? "subscription" : "sign-in"})</option>`).join("");
  if (keepProv) $("#conn-provider").value = keepProv;
  if (keepConn && STATE.connections.some(c => String(c.id) === keepConn)) $("#agent-conn").value = keepConn;
  renderConnections(); renderAgents(); renderRemove(); renderAllLimits(); renderExportAgents(); await renderOnboard();
  if (!$("#add-flow").innerHTML) addFlow(1);
}
function renderExportAgents() {
  const sel = $("#export-agent"), keep = sel.value;
  sel.innerHTML = `<option value="">all agents</option>` + STATE.agents.map(a => [`${a.tenant}/${a.name}`, ownerName(a.tenant, a.name)])
    .sort((x, y) => x[1].localeCompare(y[1])).map(([k, t]) => `<option value="${esc(k)}">${esc(t)}</option>`).join("");
  if ([...sel.options].some(o => o.value === keep)) sel.value = keep;
}
$("#export-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const agent = $("#export-agent").value, from = $("#export-from").value, to = $("#export-to").value, q = {};
  $("#export-err").textContent = "";
  if (from && to && from > to) { $("#export-err").textContent = "The From date is after the To date."; return; }
  if (agent) q.agent = agent;
  // this computer's days (flight note 13): from its midnight at the start of From to its midnight after To
  if (from) q.since = String(new Date(from + "T00:00:00").getTime() / 1000);
  if (to) { const d = new Date(to + "T00:00:00"); d.setDate(d.getDate() + 1); q.until = String(d.getTime() / 1000); }
  if (!from && !to) q.days = "3650";
  exportDownload(q);
});
// "Programs on this computer" (gw/connect.py): the service edits the user's settings files, with a backup;
// Disconnect is the way back if Gorilla Warden is ever down
let ONBOARD = null;
async function renderOnboard() {
  try { ONBOARD = await api("GET", "/api/onboard"); } catch (err) { ONBOARD = null; return; }
  const el = $("#onboard");
  // Linux/macOS system install: the initech's line replaces the card's own (initech, Nov 17); Windows keeps its page
  const sub = $("#onboard-card .sub");
  if (sub) sub.classList.toggle("hidden", !!ONBOARD.system);
  if (!ONBOARD.available) { el.innerHTML = (ONBOARD.links || []).length ? trayLinks(ONBOARD) : `<p class="muted">${esc(ONBOARD.reason)}</p>`; return; }
  el.innerHTML = ONBOARD.programs.map(p => {
    const status = p.problem ? `<span class="err">${esc(p.problem)}</span>`
      : p.connected ? connectedStatus(p)
      : p.sends_here ? `<span class="muted">already sends to Gorilla Warden (set by hand)</span>`
      : p.other_address ? `<span class="muted">now sends to ${esc(p.other_address)}; connecting replaces it, Disconnect puts it back</span>`
      : p.found ? `<span class="muted">found, not connected</span>` : `<span class="muted">not found on this computer</span>`;
    // a program known to sign in with a subscription, in a build without pass-through: no Connect button, grayed with
    // the amber line and a link to Add an agent (initech, Nov 15, review 7 note 4)
    const awaiting = !p.connected && p.found && !p.problem && !p.sends_here && signinBlocked(p);
    const btn = p.connected ? `<button class="btn" data-ob="disconnect" data-kind="${esc(p.kind)}">Disconnect</button>`
      : awaiting ? `<span class="ob-await" id="ob-await-${esc(p.kind)}"><span class="awaiting">${AWAITING}</span> · <a href="#" data-ob-add>Add an agent with an API key</a></span>`
      : (p.found && !p.problem && !p.sends_here) ? `<button class="btn primary" data-ob="connect" data-kind="${esc(p.kind)}">Connect</button>` : "";
    return `<div class="row${awaiting ? " ob-off" : ""}" style="margin:6px 0"><b style="min-width:22em">${esc(p.label)}</b>${awaiting ? `<span class="muted">signs in with a subscription</span>` : status}<span class="spacer"></span>${btn}</div>`;
  }).join("") + `<div class="check" role="status" id="onboard-out"></div>` +
    (ONBOARD.programs.some(p => p.connected) ? `<div class="row" style="margin-top:8px"><span class="muted">If Gorilla Warden stops working, Disconnect all sends every program straight to its provider again.</span><span class="spacer"></span><button class="btn" data-ob="all">Disconnect all</button></div>` : "") +
    changedList(ONBOARD.changed || []);
  el.querySelectorAll("[data-ob]").forEach(b => b.onclick = async () => {
    const p = (ONBOARD.programs || []).find(x => x.kind === b.dataset.kind);
    // known to use an API key: nothing to warn about; not known: GW's own dialog, Cancel the default (initech, Nov 15)
    if (b.dataset.ob === "connect" && p && !p.forward && signinWarned(p) && !await signinConfirm(p.label)) return;
    onboardAct(b.dataset.ob, b.dataset.kind);
  });
}
// the subscription isn't let through here: a build without pass-through, or (where it's built in) switched off
const signinRefused = () => { const sb = STATE.subscriptions || {}; return !(sb.available && sb.on); };
const signinBlocked = (p) => !(STATE.subscriptions || {}).available && p.signin === "subscription";
const signinWarned = (p) => signinRefused() && p.signin !== "key";
async function signinConfirm(label) {
  return confirmDlg(`Connect ${label} anyway?`, signinWarning(label, STATE.subscriptions || {}), "Connect anyway");
}
// The initech's Nov 10 flight note 15: Connect here keeps the program's own sign-in, which this build (or this setting) refuses
function signinWarning(label, sb) {
  if (!sb.available) return `${label} keeps its own sign-in when it's connected here. This version of Gorilla Warden works `
    + `with API keys only, so it will refuse requests made with that sign-in. With an API key, add the agent under Add an `
    + `agent instead.`;
  return `${label} keeps its own sign-in when it's connected here. If that sign-in is a subscription (for example a `
    + `Claude or ChatGPT plan), ${sb.available ? "subscription pass-through is off (Settings, Subscriptions), so " : "this version doesn't pass subscription sign-ins through, so "}`
    + `Gorilla Warden will refuse its requests. With an API key, add the agent under Add an agent instead.`;
}
// "Add an agent with an API key" on a grayed row, on every page kind (the Windows and system-install rows are drawn by
// trayLinks, which binds nothing: the link went nowhere there)
document.addEventListener("click", ev => {
  const a = ev.target.closest && ev.target.closest("#onboard [data-ob-add]");
  if (!a) return;
  ev.preventDefault();
  go("connections", "add");
});
// note 15 on Windows: Connect there is a gorilla-warden:// link (below), not a button, so the same sign-in warning is
// asked when the link is clicked; Cancel keeps Windows from starting the tray at all
document.addEventListener("click", ev => {
  const a = ev.target.closest && ev.target.closest('#onboard a[href^="gorilla-warden://connect/"]');
  if (!a) return;
  const sb = STATE.subscriptions || {}, kind = a.getAttribute("href").slice("gorilla-warden://connect/".length).split("?")[0];
  const l = ((ONBOARD && ONBOARD.links) || []).find(x => x.kind === kind);
  if (!(sb.available && sb.on) && !(l && l.signin === "key")) {     // GW's own dialog (initech, Nov 15); the link opens only after Connect anyway
    ev.preventDefault();
    signinConfirm(l ? l.label : "This program").then(ok => { if (ok) location.href = a.href; });
  }
});
// Windows: the service can't change a user's settings; each button is a gorilla-warden:// link that Windows hands to
// the signed-in user's tray, which asks before changing anything (gw/tray.py parse_link)
// Linux/macOS system install (initech, Nov 17): the same rows and statuses, but no links: each user's ape icon connects
// that user's programs (it sends its list here, gw/ui.py local_programs), so a row says "Connect from the ape icon"
function trayLinks(ob) {
  const intro = ob.system
    ? `<p class="sub" id="onboard-system">${esc(ob.reason)}</p><p class="muted ob-adv">Advanced: in a terminal, run <code>gorilla-warden connect &lt;program&gt;</code></p>`
    : `<ol class="mac-steps muted" id="onboard-win-steps"><li>Click <b>Connect</b> next to the program.</li><li>If Windows asks, let it open Gorilla Warden.</li>`
      + `<li>Click <b>Yes</b> when the ape icon asks to confirm.</li></ol>`
      + `<p class="muted">Nothing happens? Right-click the ape icon near the clock (on Windows 11 it may be under the ^ arrow) and choose <b>Connect</b> there.</p>`;
  return intro +
    ob.links.map(l => {
      const on = (ob.progress || []).filter(p => p.kind === l.kind);
      // Mac/Linux system install: "for user casey", so a stranger knows what it is (initech, Nov 17); Windows keeps "(casey)"
      const status = on.length ? on.map(p => connectedStatus(p, p) + (p.user ? ` <span class="muted">${ob.system ? `for user ${esc(p.user)}` : `(${esc(p.user)})`}</span>` : "")).join(" ")
        : `<span class="muted">not connected</span>`;
      // the service can't tell which Windows user is looking: when anyone has it connected, both (the tray says
      // plainly if one doesn't apply to this user)
      // known (from the user's tray, gw/tray.py programs_report) to sign in with a subscription, in a build without
      // pass-through: grayed as on Linux and macOS, no Connect (the initech's 0.6.2 install test, note 1)
      const awaiting = signinBlocked(l);
      const btn = !l.connect ? (on.length ? `<span class="muted ob-ape">Disconnect from the ape icon</span>` : "")
        + (awaiting ? `${on.length ? " · " : ""}<span class="ob-await" id="ob-await-${esc(l.kind)}"><span class="awaiting">${AWAITING}</span> · <a href="#" data-ob-add>Add an agent with an API key</a></span>`
          : on.length ? "" : `<span class="muted ob-ape">Connect from the ape icon</span>`)
        : (on.length ? `<a class="btn" href="${esc(l.disconnect)}">Disconnect</a> ` : "") + (awaiting
        ? `<span class="ob-await" id="ob-await-${esc(l.kind)}"><span class="awaiting">${AWAITING}</span> · <a href="#" data-ob-add>Add an agent with an API key</a></span>`
        : `<a class="btn${on.length ? "" : " primary"}" href="${esc(l.connect)}">Connect${on.length ? " (another user)" : ""}</a>`);
      return `<div class="row${awaiting && !on.length ? " ob-off" : ""}" style="margin:6px 0"><b style="min-width:22em">${esc(l.label)}</b>${awaiting && !on.length ? `<span class="muted">signs in with a subscription</span>` : status}<span class="spacer"></span>${btn}</div>`;
    }).join("");
}
// Windows: Connect/Disconnect happen in the tray, outside this page, so nothing here reloads the list afterwards
// (the row kept saying "not connected"). While Programs on this computer is shown, look again every 3 s; redraw only on a
// change, and keep the keyboard on the same link
setInterval(async () => {
  if (view !== "connections" || ADD_SUB !== "programs" || document.hidden || !ONBOARD || ONBOARD.available || !(ONBOARD.links || []).length) return;
  let ob;
  try { ob = await api("GET", "/api/onboard"); } catch (err) { return; }
  if (ob.available || !(ob.links || []).length) return;
  const html = trayLinks(ob), changed = html !== trayLinks(ONBOARD);
  ONBOARD = ob;
  if (!changed) return;
  const had = document.activeElement && document.activeElement.closest && document.activeElement.closest("#onboard a[href]");
  const href = had ? had.getAttribute("href") : null;
  $("#onboard").innerHTML = html;
  const n = href && [...$$("#onboard a[href]")].find(x => x.getAttribute("href") === href);
  if (n) n.focus();
}, 3000);
// plan O2: what was changed, where the backups are; Disconnect takes out exactly these
function changedList(list) {
  if (!list.length) return "";
  const keep = $("#onboard-changed") && $("#onboard-changed").open ? " open" : "";
  return `<details id="onboard-changed" style="margin-top:8px"${keep}><summary>What Gorilla Warden changed on this computer</summary>` +
    list.map(r => `<p style="margin:8px 0 2px"><b>${esc(r.label)}</b>${r.time ? ` <span class="muted">(${esc(new Date(r.time * 1000).toLocaleString())})</span>` : ""}${r.pending ? ` <span class="err">not finished: use Disconnect</span>` : ""}</p>
      <ul style="margin:0 0 0 18px">${r.changes.map(c => `<li>${esc(c)}</li>`).join("")}</ul>` +
      (r.backup ? `<p class="muted" style="margin:2px 0 0">Backup of the original files: ${esc(r.backup)}</p>` : "")).join("") +
    `<p class="muted" style="margin:8px 0 0">Disconnect takes out exactly these, and leaves anything you changed since.</p></details>`;
}
function connectedStatus(p, pr) {
  pr = pr || (ONBOARD.progress || []).find(x => x.kind === p.kind);
  const tail = !pr ? "" : pr.ok_ts ? ", working" : pr.failed_ts ? `, but its last request failed: ${pr.problem}`
             : ", waiting for its first request";
  const bad = pr && !pr.ok_ts && pr.failed_ts;
  return `<span class="check ${bad ? "bad" : "ok"}">${bad ? "" : "✓ "}connected as ${esc(p.agent || p.kind)}${esc(tail)}</span>`;
}
// Add an agent: an agent on its own sign-in can be connected to a program here in one click (API-key agents need their
// token in the program's settings, which Gorilla Warden doesn't write)
function autoConnect(a, outId) {   // outId: the status line's id in the calling view
  const c = STATE.connections.find(x => x.id === a.connection_id);
  if (!ONBOARD || !ONBOARD.available || (c && c.kind !== "subscription")) return "";
  // a program Gorilla Warden forwards to its own endpoint (Hermes) gets its own agent: Agents tab only
  const ps = ONBOARD.programs.filter(p => p.found && !p.connected && !p.problem && !p.sends_here && !p.forward);
  if (!ps.length) return "";
  return `<h3>On this computer?</h3><p class="sub">Point a program here at this agent in one click (a backup is kept; Disconnect under Programs on this computer undoes it).</p>
    <div class="row">${ps.map(p => `<button class="btn primary" data-auto="${esc(p.kind)}">Connect ${esc(p.label)}</button>`).join("")}</div>
    <div class="check" role="status" id="${outId}"></div><h3>Or set it up by hand</h3>`;
}
// what to do after a Connect that needs a restart (the initech's standing order, Nov 18: the action first, then why)
const RESTART_TEXT = "To finish, restart your computer (or sign out and back in). Programs that are already open keep their old address until they restart.";
function onboardDone(r) {
  const advanced = r.changed && r.changed.length ? "changed " + r.changed.join("; ") : "";
  if (r.restart) return {ok: true, advanced, message: `Connected. ${r.restart_how || RESTART_TEXT} A green check appears when its first request arrives.`};
  return {ok: true, advanced, message: "Connected. The next time it starts, it sends through Gorilla Warden; nothing else to do. A green check appears when its first request arrives."};
}
let ONBOARD_BUSY = false;
async function onboardAct(act, kind, agentId, out) {
  if (ONBOARD_BUSY) return;            // a double click must not connect twice
  ONBOARD_BUSY = true;
  document.querySelectorAll("[data-ob],[data-auto]").forEach(b => b.disabled = true);
  try { await onboardRun(act, kind, agentId, out); }
  finally { ONBOARD_BUSY = false; document.querySelectorAll("[data-ob],[data-auto]").forEach(b => b.disabled = false); }
}
async function onboardRun(act, kind, agentId, out) {
  out = out || $("#onboard-out");
  const id = out.id;
  checkLine(out, {ok: null, message: act === "connect" ? "Connecting…" : "Disconnecting…"});
  try {
    if (act === "connect") {
      const r = await api("POST", "/api/onboard/connect", agentId ? {kind, agent_id: agentId} : {kind});
      await loadState();
      checkLine(document.getElementById(out.id) || out, onboardDone(r));   // re-rendered
    } else {
      const r = await api("POST", "/api/onboard/disconnect", act === "all" ? {all: true} : {kind});
      const kept = r.results.flatMap(o => (o.results || []).filter(x => x.result === "changed").map(x => x.what));
      await loadState();
      checkLine($("#onboard-out"), {ok: true, message: "Disconnected: back to how it was." +
        (kept.length ? ` Left as you changed it: ${kept.join("; ")}.` : "")});
    }
  } catch (err) { checkLine(document.getElementById(id) || out, {ok: false, message: err.message}); }
}
$("#conn-kind").onchange = () => {
  const api_ = $("#conn-kind").value === "api";
  $("#conn-key-wrap").classList.toggle("hidden", !api_);
  $("#conn-plan-wrap").classList.toggle("hidden", api_);
};
$("#conn-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const d = Object.fromEntries(new FormData(e.target));
  $("#conn-err").textContent = "";
  try { await api("POST", "/api/connections", d); e.target.reset(); $("#conn-kind").onchange(); loadState(); }
  catch (err) { $("#conn-err").textContent = err.message; }
});
// shown wherever pass-through can be turned on (the initech's Nov 10 flight note 20; README says the same)
const SUBS_RISK = "Check your provider's terms before you turn this on. Some providers forbid using a subscription sign-in in third-party programs such as Gorilla Warden, and doing so can put your account at risk. Google-account (Gemini) sign-ins are always refused.";
function renderSubs() {
  const sb = STATE.subscriptions || {};
  const opt = $("#conn-kind").querySelector('option[value="subscription"]');
  if (opt && !sb.available) opt.remove();
  $("#conn-kind").closest("label").classList.toggle("hidden", !sb.available);   // one type left: API key
  document.body.classList.toggle("no-subs", !sb.available);                     // .subs-only text (Known limits)
  $("#conn-sub-text").classList.toggle("hidden", !sb.available);
  $("#subs-tab").classList.toggle("hidden", !sb.available);
  if (!sb.available && SETTINGS_SUB === "subs") SETTINGS_SUB = "alerts";
  // a build without pass-through (every beta build, initech, Oct 31): shown greyed out and locked, no working switch
  $("#subs-card").classList.toggle("locked", !sb.available);
  $("#subs-switch").disabled = !sb.available;
  if (!sb.available) {
    $("#subs-switch").setAttribute("aria-checked", "false");
    $("#subs-title").textContent = "Subscription sign-in";
    $("#subs-label").textContent = "Pending provider approval";
    $("#subs-desc").textContent = "Some AI providers limit subscription sign-ins to their own apps, and others haven't "
      + "said whether third-party tools are allowed. Until a provider approves, Gorilla Warden won't pass its "
      + "subscription sign-ins through. We've asked each provider for permission. The feature is built for Claude "
      + "Code, and support for others will follow as providers approve. For now, connect with an API key.";
    $("#subs-note").textContent = "";
    return;
  }
  $("#subs-switch").setAttribute("aria-checked", String(!!sb.on));
  $("#subs-label").textContent = sb.on ? "On" : "Off";
  $("#subs-risk").textContent = "⚠ " + SUBS_RISK; $("#subs-risk").classList.remove("hidden");
  const agents = (sb.agents || []).map(esc).join(", ");
  $("#subs-note").innerHTML = sb.on
    ? (agents ? `In use in the last 24 h by: ${agents}.` : "On. Start your agent (for example Claude Code) and its requests show up here.")
    : (sb.refused ? `<b>${sb.refused} request(s) were turned away in the last 24 h</b> because this is off. Switch it on to let your own subscription through.`
                  : "Off: sign-in (subscription) traffic is turned away with a message saying how to switch this on.");
}
$("#subs-switch").addEventListener("click", async () => {
  const on = $("#subs-switch").getAttribute("aria-checked") !== "true";
  if (on && !await confirmDlg("Turn subscription pass-through on?", SUBS_RISK, "Turn on")) return;
  try { STATE.subscriptions = await api("POST", "/api/subscriptions", {on}); renderSubs(); renderConnections(); }
  catch (err) { $("#conn-err").textContent = err.message; }
});
function renderConnections() {
  renderSubs();
  renderUpdates(); renderAlerts();
  const ks = STATE.key_store || {};
  $("#key-store").textContent = ks.label ? `Stored API keys are encrypted; the key that unlocks them is kept in ${ks.label}.` : "";
  const w = STATE.warden || {};
  $("#this-machine").innerHTML = w.warden_id ? `This computer: <b>${esc(w.machine)}</b>${w.machine_renamed ? "" : " (its own name)"}
    <button class="btn" id="rename-machine" title="The name other people see next to this computer's agents, e.g. coder @ ${esc(w.machine)}">Rename</button>
    <span title="This Warden's ID: random, made at first start, kept with its data">ID ${esc(w.warden_id.slice(0, 8))}</span>` : "";
  const used = {};
  STATE.agents.forEach(a => used[a.connection_id] = (used[a.connection_id] || 0) + 1);
  $("#connections").innerHTML = STATE.connections.length ? STATE.connections.map(c => `
    <div class="card"><div class="row"><b>${esc(c.name)}</b>
      <span class="pill">${c.kind === "api" ? "🔑 API key " + esc(c.key_hint || "") : (subsOn() ? "👤 subscription" + (c.plan ? ": " + esc(c.plan) : "") : "👤 sign-in (refused: API keys only)")}</span>
      <span class="pill">${esc(STATE.providers[c.provider] || c.provider)}</span>
      <span class="muted">${used[c.id] ? `${used[c.id]} agent${used[c.id] === 1 ? "" : "s"}` : "Connected · no agents using it yet"}</span><span class="spacer"></span>
      <button class="btn" data-act="test" data-id="${c.id}" aria-label="Test connection ${esc(c.name)}">Test connection</button>
      ${c.kind === "api" ? `<button class="btn" data-act="key" data-id="${c.id}" aria-label="Replace key of ${esc(c.name)}">Replace key</button>
      <button class="btn" data-act="budget" data-id="${c.id}" aria-label="Monthly budget of ${esc(c.name)}">Monthly budget</button>` : ""}
      <button class="btn danger" data-act="del-conn" data-id="${c.id}" aria-label="Remove key ${esc(c.name)}">Remove</button></div>
      <dl class="kv" style="margin-top:8px">${c.monthly_budget ? `<dt>Monthly budget</dt><dd>${fmtUsd(c.monthly_budget)} (the data flow shows what's left and the runway)</dd>` : ""}${c.notes ? `<dt>Notes</dt><dd>${esc(c.notes)}</dd>` : ""}</dl>
      <p class="adv-line">Advanced: sends to ${esc(c.base_url)}</p>
      <div class="check" role="status" id="ctest-${c.id}"></div></div>`).join("")
    : "";
  const sb = STATE.subscriptions || {};
  // the sign-in pass-through is a connection too, though nothing is stored for it (the initech's Sandbox test, #12)
  const subsCard = sb.available && sb.on ? `
    <div class="card"><div class="row"><b>Subscription login (pass-through)</b>
      <span class="pill">👤 your own sign-in</span><span class="muted">${(sb.agents || []).length} agent(s) in the last 24 h</span></div>
      <p class="muted" style="margin:8px 0 0">Each agent uses its own sign-in; Gorilla Warden passes it through unchanged and stores nothing.</p></div>` : "";
  if (subsCard) $("#connections").innerHTML = subsCard + $("#connections").innerHTML;
  if (!STATE.connections.length && !subsCard)
    $("#connections").innerHTML = `<p class="muted">No provider keys yet. Add one above${sb.available ? ", or switch on subscription pass-through (Settings, Subscriptions) for your own sign-in" : ""}.</p>`;
}
// this copy's version under the name (initech, Nov 19); nothing when it isn't known (a source checkout)
function renderVersion() {
  const v = STATE.version, el = $("#app-version");
  el.textContent = v ? `v${v}` : "";
  el.classList.toggle("hidden", !v);
}
function renderSupport() {
  const s = STATE.support || {};
  $("#support-link").classList.toggle("hidden", !s.show);
}
function renderUpdates() {
  renderSupport();
  renderVersion();
  const u = STATE.updates || {};
  $("#updates-choice").value = u.available ? u.choice || "notify" : "none";   // never "Automatic" beside "never checks"
  $("#updates-choice").disabled = !u.available;
  const when = t => new Date(t * 1000).toLocaleString();
  const lines = [];
  if (!u.available) lines.push(`This copy of Gorilla Warden doesn't check for updates. New versions and prices come with a new download.`
    + `<span class="adv-line" style="display:block">Advanced: built without a release-signing key.</span>`);
  else if (u.choice === "off") lines.push("<b>Off.</b> You won't hear about new versions, including security fixes.");
  else {
    if (u.last_install) lines.push(esc(u.last_install));
    if (u.offer) lines.push(`<b>Version ${esc(u.offer.version)} is available${u.offer.urgency === "urgent" ? " (urgent fix)" : ""}.</b> ${esc(u.offer.notes)}`
      + (u.offer.failed ? " It didn't start properly here, so it won't be tried again; the next version will be."
         : u.choice === "auto" && u.installs && !u.install_error ? " It will be installed automatically; agents may wait a few seconds while it switches over."
         : u.system ? ""      // the numbered steps under Update now say it (initech, Nov 18)
         : u.choice === "auto" ? " Installing it for you isn't available for this kind of install yet; download it from the release page." : ""));
    if (u.install_error) lines.push(`Installing the update didn't work: ${esc(u.install_error)}. It tries again tomorrow.`);
    if (u.error) lines.push(`Last check didn't work: ${esc(u.error)}${u.last_try ? ` (${when(u.last_try)})` : ""}. It tries again tomorrow.`
      + (u.error_advanced ? `<span class="adv-line" style="display:block">Advanced: ${esc(u.error_advanced)}</span>` : ""));   // Nov 21
    else if (u.last_ok) lines.push(`Last checked ${when(u.last_ok)}.`);
    else lines.push("Not checked yet.");
  }
  lines.push(u.prices ? `Prices: updated list from ${esc(when(u.prices_issued))} (${esc(String(u.prices))} models), checked to come from us; otherwise the list that came with this version.`
                      : "Prices: the list that came with this version.");
  $("#updates-note").innerHTML = lines.join("<br>");
  renderUpdateBand(u);
  // the Linux/macOS system install (initech, Nov 17, answer (c)): the user's ape icon asks for the administrator password
  $("#update-now-row").classList.toggle("hidden", !(u.system && u.available && u.choice !== "off" && u.offer && !u.offer.failed));
}
// the update banner (initech, Nov 18, option a; words Nov 19): noticeable, not huge; "Later" hides it until the next daily
// check, for everyone (POST /api/update-later)
function renderUpdateBand(u) {
  const show = !!(u.available && u.choice !== "off" && u.offer && !u.offer.failed && !(u.later && u.later >= (u.last_ok || 0)));
  $("#update-band").classList.toggle("hidden", !show);
  if (!show) return;
  const can = !!(u.system || u.installs);    // the system install (the ape icon asks for the password) or one that updates itself
  $("#ub-now").classList.toggle("hidden", !can);
  // The initech's words (Nov 19): nothing more in the banner; the downtime is a Known limits item
  $("#ub-text").innerHTML = "<b>Update Available, Restart Required after Update</b>"
    + (can ? "" : `<br>This copy can't update itself: download the new version from the <a href="${esc(u.release_page || "")}" `
      + `target="_blank" rel="noopener noreferrer">release page</a> and install it over this one.`);   // a link (initech, Nov 19)
}
$("#ub-later").addEventListener("click", async () => {
  $("#update-band").classList.add("hidden");
  try { STATE.updates = await api("POST", "/api/update-later", {}); } catch (e) { /* hidden here anyway */ }
});
$("#ub-now").addEventListener("click", async () => {
  const note = $("#ub-note"), btn = $("#ub-now");
  btn.disabled = true;
  try {
    await api("POST", "/api/update-now", {});
    note.textContent = (STATE.updates || {}).system ? "Step 1 done. The password box should appear within half a minute."
      : "Installing now. This page reconnects by itself once Gorilla Warden has restarted.";
  } catch (e) {
    btn.disabled = false;
    note.textContent = e.message.charAt(0).toUpperCase() + e.message.slice(1).replace(/\.$/, "") + ".";
  }
});
$("#update-now").addEventListener("click", async () => {
  const note = $("#update-now-note");
  try {
    await api("POST", "/api/update-now", {});
    note.textContent = " Step 1 done. The password box should appear within half a minute.";
  } catch (e) { note.textContent = " " + e.message.charAt(0).toUpperCase() + e.message.slice(1).replace(/\.$/, "") + "."; }
});
// alerts (plan D6): settings on the Settings tab (moved from Connections, initech, Nov 10); optional browser notifications while the dashboard is open
const ALERT_KINDS = {loop: "Loop stopped", blocked: "Request blocked", limit: "Limit passed (warning only)", nearing: "Nearing a limit (80%)", price: "A dollar limit can't count a model (no price)", repeating: "Repeating the same request", warden: "Gorilla Warden problems", update: "New versions"};
function renderAlerts() {
  const a = STATE.alerts || {settings: {desktop: true, kinds: []}}, st = a.settings;
  $("#alerts-switch").setAttribute("aria-checked", String(st.desktop));
  $("#alerts-label").textContent = st.desktop ? "Desktop notifications on" : "Desktop notifications off";
  $("#blink-switch").setAttribute("aria-checked", String(st.blink !== false));      // The initech's review 8, note 8
  $("#blink-label").textContent = st.blink !== false ? "Blink on new warnings" : "Blink on new warnings: off";
  $("#alerts-kinds").innerHTML = Object.entries(ALERT_KINDS).map(([k, l]) =>
    `<label><input type="checkbox" data-alert-kind="${k}"${st.kinds.includes(k) ? " checked" : ""}> ${esc(l)}</label>`).join("");
  const noDesk = "Gorilla Warden can't show desktop notices here. Turn on Also show them in this browser below instead.";
  const where = a.container ? noDesk
    : a.tray ? "Shown as Windows notifications by the Gorilla Warden tray icon (it must be running: it starts when you sign in)."
    : a.desktop_here ? "Shown as desktop notifications on this computer."
    : noDesk;
  const adv = !st.desktop ? "" : a.container ? "running in a container." : !a.tray && !a.desktop_here ? "Linux needs notify-send and a desktop session." : "";
  $("#alerts-note").innerHTML = esc((st.desktop ? where : "Off: alerts still show on the dashboard (Limit events and the warnings at the top).")
    + " Browser: " + browserAlertsState() + ".") + (adv ? `<span class="adv-line" style="display:block">Advanced: ${esc(adv)}</span>` : "");
  renderMail();
  $("#alerts-browser").textContent = localStorage.getItem("gw-browser-alerts") === "on" ? "Stop showing them in this browser" : "Also show them in this browser";
}
function renderMail() {
  const m = (STATE.alerts || {}).email; if (!m) return;
  const f = $("#mail-form"), st = m.status || {};
  if (!f.dataset.filled || !$("#mail-box").open) {   // don't overwrite what the user is typing
    f.enabled.checked = m.enabled; f.host.value = m.host; f.port.value = m.port; f.security.value = m.security;
    f.user.value = m.user; f.from.value = m.from; f.to.value = m.to.join(", "); f.password.value = "";
    f.dataset.filled = "1";
  }
  $("#mail-pw").placeholder = m.has_password ? "saved (leave empty to keep it)" : "";
  $("#mail-forget").classList.toggle("hidden", !m.has_password);
  const when = t => new Date(t * 1000).toLocaleString();
  $("#mail-status").textContent = !m.host ? "Not set up." : (m.enabled ? "Email alerts are on." : "Email alerts are off (tick \"Send alerts by email\" to turn them on).")
    + (st.last_error ? ` Last email failed: ${st.last_error} (${when(st.last_try)}).` : st.last_ok ? ` Last email sent ${when(st.last_ok)}.` : "")
    + (st.skipped ? ` ${st.skipped} alert(s) not emailed (more than 12 in an hour).` : "");
}
$("#mail-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target;
  const body = {enabled: f.enabled.checked, host: f.host.value, port: Number(f.port.value), security: f.security.value,
                user: f.user.value, from: f.from.value, to: f.to.value, password: f.password.value};
  try { STATE.alerts = await api("POST", "/api/alerts/email", body); f.dataset.filled = ""; renderMail(); $("#mail-out").textContent = "Saved."; }
  catch (err) { $("#mail-out").textContent = err.message; }
});
$("#mail-forget").addEventListener("click", async () => {
  const f = $("#mail-form");
  const body = {enabled: f.enabled.checked, host: f.host.value, port: Number(f.port.value), security: f.security.value,
                user: f.user.value, from: f.from.value, to: f.to.value, password: null};
  try { STATE.alerts = await api("POST", "/api/alerts/email", body); f.dataset.filled = ""; renderMail(); $("#mail-out").textContent = "Password removed."; }
  catch (err) { $("#mail-out").textContent = err.message; }
});
$("#mail-test").addEventListener("click", async () => {
  const b = $("#mail-test"); b.disabled = true;
  $("#mail-out").textContent = "Sending (with the saved settings)…";
  try { const r = await api("POST", "/api/alerts/email/test", {});
    $("#mail-out").textContent = r.ok ? "Test email sent. Check the inbox (and the spam folder)." : "Didn't work: " + r.error + "."; }
  catch (err) { $("#mail-out").textContent = err.message; }
  finally { b.disabled = false; }
});
function browserAlertsState() {
  if (!("Notification" in window)) return "this browser can't show notifications";
  if (localStorage.getItem("gw-browser-alerts") !== "on") return "off";
  return Notification.permission === "granted" ? "on while the dashboard is open in a tab" : "on, but notifications are blocked for this page in the browser's settings";
}
async function saveAlerts(desktop, kinds, blink) {
  try { $("#alerts-err").textContent = ""; STATE.alerts = await api("POST", "/api/alerts", {desktop, kinds, blink}); }
  catch (err) { $("#alerts-err").textContent = err.message; }
  renderAlerts();
}
$("#alerts-switch").addEventListener("click", () => {
  const st = STATE.alerts.settings; saveAlerts(!st.desktop, st.kinds);
});
$("#blink-switch").addEventListener("click", () => {
  const st = STATE.alerts.settings; saveAlerts(st.desktop, st.kinds, st.blink === false);
});
$("#alerts-kinds").addEventListener("change", () => {
  saveAlerts(STATE.alerts.settings.desktop, [...document.querySelectorAll("[data-alert-kind]:checked")].map(e => e.dataset.alertKind));
});
$("#alerts-browser").addEventListener("click", async () => {
  if (localStorage.getItem("gw-browser-alerts") === "on") localStorage.removeItem("gw-browser-alerts");
  else if ("Notification" in window) {
    if (Notification.permission === "default") { try { await Notification.requestPermission(); } catch (e) {} }
    localStorage.setItem("gw-browser-alerts", "on");
  }
  renderAlerts();
});
let SEEN_ALERT = null;   // {boot, id}: the newest alert this tab has seen (only newer ones notify)
function browserAlerts(list, boot) {
  const same = SEEN_ALERT && SEEN_ALERT.boot === boot, top = list.length ? list[0].id : 0;
  const fresh = same ? list.filter(x => x.id > SEEN_ALERT.id)
              : SEEN_ALERT ? list.filter(x => x.boot === boot) : [];   // first poll in this tab: nothing; dashboard restarted: its new ones (kept older ones were shown before)
  SEEN_ALERT = {boot, id: Math.max(top, same ? SEEN_ALERT.id : 0)};
  if (localStorage.getItem("gw-browser-alerts") !== "on" || !("Notification" in window) || Notification.permission !== "granted") return;
  for (const x of fresh.slice(0, 3).reverse()) { try { new Notification(`${x.title} at ${new Date(x.ts * 1000).toTimeString().slice(0, 5)}`, {body: x.text, tag: "gw-" + x.id}); } catch (e) {} }
}
// the live poll stops while the tab is hidden or on another view: then a light check every 15 s (the header's caution
// light on another view; the browser's own notifications, when they're on)
setInterval(async () => {
  const notify = localStorage.getItem("gw-browser-alerts") === "on";
  if (!STATE || !getToken() || (LIVE_VIEWS.has(view) && !document.hidden) || (document.hidden && !notify)) return;   // signed out: nothing to ask
  const asked = performance.now();
  try { const d = await api("GET", "/api/alerts"); renderLight(d.light, asked); if (notify) browserAlerts(d.recent, d.boot); } catch (e) {}
}, 15000);

// ---------------------------------------------------------------- caution light (beta UI list item 4)
// green: nothing new; yellow, blinking: a warn-mode limit passed or a Warden problem; red, blinking: an agent was
// stopped (loop, block). Opening the dashboard, an alert or the light acknowledges (gw/alerts.py); the Agent Alert
// System's WARNING and CAUTION entries keep it lit until they're acknowledged in the fleet view (initech, Nov 4). The
// label says what its number means ("Warning · 2 to acknowledge", the initech's round 2): the boxes count every entry since
// the last Reset, acknowledged or not
const LIGHT_LOOK = {ok: ["✓", "All clear"], caution: ["!", "Caution"], warning: ["■", "Warning"]};
let LIGHT = null, LIGHT_ASKED = 0;
// `asked`: when the request carrying `l` was sent (performance.now(): a clock change can't freeze the light). An answer to an older request is dropped: /api/flow can take
// seconds with many agents, and its light (from before a click on the light or Acknowledge) would otherwise paint
// the old Warning back over the newer All clear until the next poll
function renderLight(l, asked = performance.now()) {
  if (!l || asked < LIGHT_ASKED) return;
  LIGHT_ASKED = asked; LIGHT = l;
  const b = $("#light"), [mark, word] = LIGHT_LOOK[l.level] || LIGHT_LOOK.ok;
  b.className = "light " + (LIGHT_LOOK[l.level] ? l.level : "ok");
  // the number is what the Agent Alert System's boxes say is left to acknowledge, when it lists any, so the light
  // and the boxes read the same (the initech's round 2 #6); otherwise the alerts' own count
  const f = l.fleet || {}, nf = (f.red || 0) + (f.yellow || 0), todo = nf || l.count;
  b.innerHTML = `<span class="mark" aria-hidden="true">${mark}</span> <span class="lt">${esc(word)}${l.level !== "ok" && todo > 0 ? ` · ${Number(todo).toLocaleString()} to acknowledge` : ""}</span>`;
  // as wide as its whole label and no wider (index.html .hbar: the label itself doesn't size the row)
  const lt = b.querySelector(".lt"), words = document.createRange();
  words.selectNodeContents(lt);       // the words' own width (the label box itself may be stretched or shortened)
  b.style.maxWidth = Math.ceil(words.getBoundingClientRect().width + b.offsetWidth - lt.offsetWidth) + 2 + "px";
  // the label first: on a narrow header its words are shortened ("Warning · 5 to ack…")
  b.title = (l.level !== "ok" ? lt.textContent + ". " : "")
    + (l.alert ? `${l.alert.title} at ${hhmm(l.alert.ts)}. Click for the details.`
       : nf ? `${nf} Agent Alert System entr${nf === 1 ? "y" : "ies"} not acknowledged. Click to see them.` : "No new alerts");
}
// the light lit only by fleet entries: show the fleet view (also below 25 agents or switched off) and go to it
function showFleet() {
  if (FLEET.force && view === "dashboard") { FLEET.force = false; shut("light-fleet", null); renderFlowWindow(); return; }   // again: closed
  FLEET.force = true; go("dashboard"); renderFlowWindow();
  shut("light-fleet", () => { FLEET.force = false; renderFlowWindow(); }, () => view === "dashboard");
  if (fleetOn(FLOW.data)) $("#flow").scrollIntoView({behavior: "smooth", block: "start"});
}
async function ackLight() {
  const asked = performance.now();
  try { renderLight((await api("POST", "/api/alerts/ack", {})).light, asked); } catch (e) {}
}
// something to do: numbered steps (the initech's standing order, Nov 18); fixed text, so kept as HTML
const ALERT_NEXT_HTML = {
  loop: "It was sending the same request again and again.<ol class=\"mac-steps\"><li>Look at what the agent was doing (its own window or log).</li>"
    + "<li>If it should go on, open <b>Active AI Agents</b> and press <b>Release</b> on its line.</li><li>Tell the agent to continue.</li></ol>",
  blocked: "A limit set to stop refused its request. To let it go on:<ol class=\"mac-steps\"><li>Open <b>Active AI Agents</b>.</li>"
    + "<li>Press <b>Resume</b> on its line and raise the limit in the box that opens.</li></ol>Or wait for the limit's time period to pass.",
};
const ALERT_NEXT = {
  limit: "Nothing was stopped: the limit is set to warn. If the agent should be stopped next time, set its limits to stop in its Settings on Active AI Agents.",
  nearing: "Nothing was stopped yet: the agent has used 80% of a limit set to stop. If the work needs more, raise the limit in the agent's Settings on Active AI Agents before it is reached; otherwise its requests are refused at the limit.",
  price: "Nothing was stopped: the model has no price in Gorilla Warden, so its requests count as $0 and the agent's dollar limit never fills. Give the agent a token limit in its Settings on Active AI Agents to cap it, or switch it to a model with a price.",
  repeating: "Nothing was stopped: the agent sent exactly the same request again and again and got an answer each time. Look at what it was doing (its own log or session); a script stuck in a loop is the usual cause. To cap such an agent, give it limits set to stop in its Settings on Active AI Agents.",
  warden: "See the warning on the dashboard. If it doesn't clear by itself in a few minutes, restart Gorilla Warden and use Report a bug if it keeps happening.",
  update: "See the Settings tab for the new version.",
};
async function showAlert(id) {
  let d;
  const asked = performance.now();
  try { d = await api("GET", "/api/alerts/" + encodeURIComponent(id)); }
  catch (e) { $("#dlg-body").innerHTML = `<h2>Alert</h2><p>${esc(e.message)}</p>`; openDlg(); return; }
  const a = d.alert;
  // the pop-up's text starts with "<agent>: " (a pop-up has no agent row); the dialog shows the agent on its own row
  const what = a.agent && a.text.startsWith(a.agent + ": ") ? a.text.slice(a.agent.length + 2) : a.text;
  renderLight(d.light, asked);
  $("#dlg-body").innerHTML = `<h2>${esc(a.title)}</h2><dl class="alert-facts">` +
    `<dt>When</dt><dd>${esc(new Date(a.ts * 1000).toLocaleString())}</dd>` +
    (a.agent ? `<dt>Agent</dt><dd>${esc(a.agent)}</dd>` : "") +
    `<dt>What happened</dt><dd>${esc(what)}</dd>` +
    (ALERT_NEXT_HTML[a.kind] ? `<dt>What to do</dt><dd>${ALERT_NEXT_HTML[a.kind]}</dd>`
     : ALERT_NEXT[a.kind] ? `<dt>What to do</dt><dd>${esc(ALERT_NEXT[a.kind])}</dd>` : "") + `</dl>`;
  openDlg();
}
// the badge (the initech's load review 4, note 3): every entry not yet acknowledged, oldest first, one at a time, each with
// Acknowledge and Next (N of M), its full text (note 9: it was cut off) and what to do: Resume or Release
const STEP_TITLE = {blocked: "Request blocked", loop: "Loop stopped", watch: "Would have stopped (watch only)", warn: "Over a limit (warn only)",
                    near: "Nearing a limit (80%)", errors: "Repeated provider errors"};
const STEP_RELEASE_HTML = "<ol class=\"mac-steps\"><li>Look at what the agent was doing.</li><li>If it should go on, press <b>Release</b> (below).</li><li>Tell the agent to continue.</li></ol>";
const STEP_NEXT = {
  blocked: (st) => st && st.action === "resume" ? "Press Resume to raise the limit that stopped it just enough, so the agent can go on. Or wait for the limit's period to pass."
    : st && st.why_not ? st.why_not : "If it should go on, change its limits in its Settings on Active AI Agents.",
  loop: (st) => st && st.action === "release" ? STEP_RELEASE_HTML
    : "Look at what the agent was doing (its own log or session): it kept sending the same request.",
  watch: () => "Nothing was stopped: Gorilla Warden is disarmed (watch only). Armed, it would have stopped this agent. Arm it with the switch at the top to enforce limits and the loop stop.",
  warn: () => "Nothing was stopped: the limit is set to warn. To stop the agent next time, set its limits to stop in its Settings on Active AI Agents.",
  near: () => "Nothing was stopped yet. If the work needs more, raise the limit in the agent's Settings on Active AI Agents before it's reached.",
  errors: () => "The provider refused or failed several requests. Check the provider's status and the agent's key on Add/Remove Provider."};
// the numbered steps are fixed text (HTML); every other line is escaped (why_not comes from the server)
const stepNext = (kind, st) => { const t = (STEP_NEXT[kind] || (() => ""))(st); return t === STEP_RELEASE_HTML ? t : esc(t); };
const STEP = {rows: [], i: 0};
async function stepAlerts() {
  const asked = performance.now();
  try { const r = await api("GET", "/api/fleet/unacked"); STEP.rows = r.rows; STEP.i = 0; renderLight(r.light, asked); }
  catch (e) { $("#dlg-body").innerHTML = `<h2>Alerts</h2><p>${esc(e.message)}</p>`; openDlg(); return; }
  if (!STEP.rows.length) return LIGHT && LIGHT.alert ? showAlert(LIGHT.alert.id) : ackLight();
  renderStep(); openDlg();
}
function renderStep() {
  const N = STEP.rows.length;
  if (!N) { $("#dlg-body").innerHTML = `<h2 id="dlg-title">All acknowledged</h2><p>Every alert has been acknowledged.</p>`; $("#dlg-close").focus(); return; }
  STEP.i = Math.min(STEP.i, N - 1);
  const r = STEP.rows[STEP.i], st = (r.kind === "blocked" || r.kind === "loop") && !r.cleared_ts ? stopOf(r.key, r.kind) : null;
  const now = r.cleared_ts || r.on === false ? `Over${r.cleared_ts ? " at " + hhmm(r.cleared_ts) : ""}` : r.kind === "blocked" || r.kind === "loop" ? "Still stopped" : "Still on";
  $("#dlg-body").innerHTML = `<h2 id="dlg-title">${esc(STEP_TITLE[r.kind] || r.kind)}</h2><dl class="alert-facts">`
    + `<dt>When</dt><dd>${esc(new Date((r.first_ts || r.ts) * 1000).toLocaleString())}</dd>`
    + `<dt>Agent</dt><dd>${esc(r.name)}${r.removed ? ' <span class="muted">· agent removed (kept until Reset All)</span>' : ""}</dd>`
    + `<dt>What happened</dt><dd>${esc(st ? st.line : r.text || FLEET_LONG[r.kind] || r.kind)}${!st && r.text ? "" : ""}</dd>`
    + `<dt>Now</dt><dd>${esc(now)}</dd>`
    + `<dt>What to do</dt><dd>${r.removed ? "Nothing: this agent has been removed. Acknowledge to clear it from the badge." : stepNext(r.kind, st)}${st ? `<div class="stepact">${stopBtn(st, r.name)}</div>` : ""}</dd></dl>`
    + `<div class="row stepbtns"><button class="btn primary" id="step-ack">Acknowledge</button>`
    + `<button class="btn" id="step-next"${N < 2 ? " disabled" : ""}>Next (${STEP.i + 1} of ${N})</button></div>`
    + `<div class="err" id="step-err" role="alert"></div>`;
  $("#step-ack").focus();
}
document.addEventListener("click", async (e) => {
  if (e.target.id === "step-next") { STEP.i = (STEP.i + 1) % Math.max(1, STEP.rows.length); renderStep(); return; }
  if (e.target.id !== "step-ack") return;
  const r = STEP.rows[STEP.i]; if (!r) return;
  const asked = performance.now();
  try { renderLight((await api("POST", "/api/fleet/ack", {ids: [r.id]})).light, asked); }
  catch (err) { $("#step-err").textContent = "Not acknowledged: " + err.message; return; }
  STEP.rows.splice(STEP.i, 1);         // the next one moves into its place
  renderStep(); await flowRefresh(); renderFlowWindow();
});
$("#f-callout").addEventListener("click", () => { if ($("#f-callout").dataset.kind !== "queued") stepAlerts(); });
$("#light").onclick = () => LIGHT && LIGHT.fleet && (LIGHT.fleet.red || LIGHT.fleet.yellow) ? stepAlerts()
  : LIGHT && LIGHT.alert ? showAlert(LIGHT.alert.id) : ackLight();
$("#history-delete").addEventListener("click", async () => {
  const typed = await promptDlg("Delete all usage history now?", "This can't be undone. Usage lines, saved answers, the content log and past alerts are deleted. Settings, agents and keys stay. Type DELETE to confirm.", "Delete");
  if (typed === null) return;
  $("#history-err").textContent = ""; $("#history-note").textContent = "Deleting...";
  try {
    const r = await api("POST", "/api/history/delete", {confirm: typed.trim()});
    // plain words first; the files and copies on the Advanced line (the initech's standing order, Nov 18)
    const plural = (n, one, many) => `${n.toLocaleString()} ${n === 1 ? one : many}`, left = r.copies_left || [];
    const adv = [r.content_log_files ? plural(r.content_log_files, "content log file", "content log files") : "",
                 r.copies ? `also cleaned ${plural(r.copies, "older database copy", "older database copies")} (kept before an update or after damage; their settings stay)` : "",
                 r.shrunk ? "file shrunk" : "the file didn't shrink (another program was using it); its space is reused",
                 left.length ? "copies that couldn't be opened: " + left.join(", ") : ""].filter(Boolean).join("; ");
    $("#history-note").innerHTML = esc(`Deleted ${plural(r.requests, "usage line", "usage lines")}.`) +
      (left.length ? esc(" Some older copies of the history couldn't be opened and still hold it: delete the files named under Advanced by hand.") : "") +
      `<span class="adv-line" style="display:block">Advanced: ${esc(adv)}.</span>`;
    poll();
  } catch (e) { $("#history-note").textContent = ""; $("#history-err").textContent = e.message; }
});
$("#updates-choice").addEventListener("change", async (e) => {
  try { STATE.updates = await api("POST", "/api/updates", {choice: e.target.value}); renderUpdates(); }
  catch (err) { $("#conn-err").textContent = err.message; }
});
$("#this-machine").addEventListener("click", async (e) => {
  if (!e.target.closest("#rename-machine")) return;
  const name = await promptDlg("Name for this computer", "Leave it empty to use the computer's own name.", "Save", (STATE.warden || {}).machine_renamed ? STATE.warden.machine : "");
  if (name === null) return;
  try { STATE.warden = await api("POST", "/api/warden", {machine: name}); renderConnections(); }
  catch (err) { $("#conn-err").textContent = err.message; }
});
$("#connections").addEventListener("click", async (e) => {
  const b = e.target.closest("button[data-act]"); if (!b) return;
  if (b.dataset.act === "test") return testConn(b.dataset.id, $("#ctest-" + b.dataset.id));
  try {
    if (b.dataset.act === "del-conn" && await confirmDlg("Remove this provider key?", "Agents that use it stop working until you give them another key.", "Remove")) await api("DELETE", "/api/connections/" + b.dataset.id);
    if (b.dataset.act === "budget") {
      const c = STATE.connections.find(x => String(x.id) === b.dataset.id) || {};
      const v = await promptDlg("Monthly budget", "What you mean to spend on this connection a month, in dollars (empty: no budget). Gorilla Warden can't read your account's balance: the data flow shows this budget less this month's spend through Gorilla Warden, and how long it lasts at the last 5 hours' rate.", "Save", c.monthly_budget || "");
      if (v !== null) await api("PATCH", "/api/connections/" + b.dataset.id, {monthly_budget: v.trim().replace(/^\$/, "")});
    }
    if (b.dataset.act === "key") { const k = await promptDlg("New API key", "Paste the new API key. It is stored encrypted and never shown again.", "Save", "", true); if (k) await api("PATCH", "/api/connections/" + b.dataset.id, {api_key: k}); }
    await loadState(); refocus("#connections", b);
  } catch (err) { await alertDlg(err.message); }
});

// ---------------------------------------------------------------- agents
// what happens at a limit, in the initech's words (#8, Oct 16): Stop comes first and is the choice for new agents
const MODE_STOP = "Stop the agent and warn me", MODE_WARN = "Just warn me, don't stop the agent";
const modeOptions = (sel) => `<option value="block" ${sel === "block" ? "selected" : ""}>${MODE_STOP}</option><option value="warn" ${sel === "block" ? "" : "selected"}>${MODE_WARN}</option>`;
// the form's fields only; an emptied field is null (no limit). 0 is a limit (blocks or warns on everything)
function limitsFrom(d) {
  const s = {on_limit: d.on_limit}, has = (k) => d[k] !== undefined && String(d[k]).trim() !== "";
  ["max_tokens_per_hour", "max_tokens_per_day", "max_job_tokens"].forEach(k => { s[k] = has(k) ? parseInt(d[k], 10) : null; });
  s.max_usd_per_day = has("max_usd_per_day") ? parseFloat(d.max_usd_per_day) : null;
  // only the settings dialog has a $ per job field: a form without it leaves the stored value alone
  if (d.max_job_cost_usd !== undefined) s.max_job_cost_usd = has("max_job_cost_usd") ? parseFloat(d.max_job_cost_usd) : null;
  // the answer cap (initech, Nov 5): only the settings dialog has it; empty = off
  if (d.answer_cap !== undefined) s.answer_cap = has("answer_cap") ? parseInt(d.answer_cap, 10) : null;
  s.allowed_models = has("allowed_models") ? d.allowed_models.split(",").map(x => x.trim()).filter(Boolean) : null;
  return s;
}
const showAdvTotalNote = watchTotalNote($("#agent-form"));
$("#agent-adv").addEventListener("toggle", () => showAdvTotalNote && showAdvTotalNote());
$("#agent-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const d = Object.fromEntries(new FormData(e.target));
  $("#agent-err").textContent = "";
  try {
    const r = await api("POST", "/api/agents", {tenant: d.tenant, team: d.team, name: d.name,
      connection_id: d.connection_id ? parseInt(d.connection_id, 10) : null, settings: limitsFrom(d)});
    await loadState();
    ["name", "max_tokens_per_hour", "max_tokens_per_day", "max_usd_per_day", "max_job_tokens", "allowed_models"]
      .forEach(k => e.target[k].value = "");
    e.target.on_limit.value = "block";  // each new agent starts from Stop (#8)
    showConnect(STATE.agents.find(a => a.id === r.id), r.token);
  } catch (err) { $("#agent-err").textContent = err.message; }
});
// limits for every agent: the total on this computer, and agent names Warden doesn't know (child agents, copies)
function renderAllLimits() {
  const f = $("#all-limits-form"), L = STATE.limits || {}, u = L.unknown_agents || {}, t = L.total || {};
  if (!f || f.contains(document.activeElement)) return;   // not while the user is typing in it
  const v = (x) => x === undefined || x === null ? "" : String(x);
  f.total_usd_per_day.value = v(t.max_usd_per_day); f.total_tokens_per_day.value = v(t.max_tokens_per_day);
  f.on_limit.value = u.on_limit || "block";        // as preselected in the page and the setup guide (#8)
  f.max_usd_per_day.value = v(u.max_usd_per_day); f.max_tokens_per_day.value = v(u.max_tokens_per_day);
}
$("#all-limits-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const d = Object.fromEntries(new FormData(e.target)), num = (x, int) => String(x ?? "").trim() === "" ? null : (int ? parseInt(x, 10) : parseFloat(x));
  $("#all-limits-err").textContent = "";
  try {
    STATE.limits = await api("POST", "/api/limits", {
      total: {max_usd_per_day: num(d.total_usd_per_day), max_tokens_per_day: num(d.total_tokens_per_day, true)},
      unknown_agents: {on_limit: d.on_limit, max_usd_per_day: num(d.max_usd_per_day), max_tokens_per_day: num(d.max_tokens_per_day, true)}});
    document.activeElement.blur(); renderAllLimits();
  } catch (err) {
    $("#all-limits-err").textContent = err.message;
    if (passwordRefused(err)) {   // back to the saved values (renderAllLimits leaves a form being typed in alone)
      if (e.target.contains(document.activeElement)) document.activeElement.blur();
      renderAllLimits();
    }
  }
});
function snippets(a, token) {
  const c = STATE.connections.find(x => x.id === a.connection_id);
  const base = STATE.proxy_url, path = `${base}/a/${a.tenant}/${a.name}`;
  const openaiStyle = c && c.provider !== "anthropic";
  // a build without pass-through (every release build): no setup to show (initech, Nov 18)
  if (c && c.kind === "subscription" && !subsOn()) return {intro: AWAITING + ". Use an API key for now.", blocks: []};
  if (c && c.kind === "subscription") {
    return {intro: "Keep the agent signed in with its own subscription account. Only change the address it sends to. Do not set an API key.",
      blocks: openaiStyle
        ? [["Address to put in your program's settings", `${path}/v1`, "both"]]
        : [["Windows (PowerShell)", `$env:ANTHROPIC_BASE_URL = "${path}"\nclaude`, "win"], ["macOS / Linux", `export ANTHROPIC_BASE_URL="${path}"\nclaude`, "unix"]]};
  }
  const tok = token || NO_TOKEN;
  const intro = c ? "The agent uses its own Gorilla Warden token as its API key. Gorilla Warden swaps in the real key." :
                    "This agent uses its own sign-in or key, so nothing is stored here. Only the address it sends to changes.";
  // one small real request (16 tokens out, about $0.0001) so "Is it connected?" can go green without an agent; also
  // in How to connect (initech, Oct 19), where it works once the lines above are set with this agent's token. The
  // agent's first allowed model if it has a list (else the allowlist would refuse the test)
  const allowed = (((a.effective || a.settings || {}).allowed_models || [])[0] || "").replace(/'/g, "");
  const hi = (model) => JSON.stringify({model, max_tokens: 16, messages: [{role: "user", content: "Say hi"}]});
  // the test requests reuse the variable set above, so the token isn't on a command line (visible to other users
  // in the process list while it runs) or in history a second time
  // Step 2 of How to connect: run in the same window, after Step 1 (each tagged with its system: the initech's 0.6.3 note a)
  const tests = (url, psHeaders, shLine, shVar, shMore, body) => [
    ["Test request (Windows PowerShell)",
     `Invoke-RestMethod -Method Post -Uri "${base}${url}" -ContentType "application/json" -Headers @{${psHeaders}} -Body '${body}'`, "test-win"],
    ["Test request (macOS / Linux)",
     `printf '${shLine}\\n' "$${shVar}" | curl -s ${base}${url} -H @-${shMore} -H "content-type: application/json" -d '${body}'`, "test-unix"]];
  // Google's own format: Gemini CLI takes a custom address only with an API key (GOOGLE_GEMINI_BASE_URL, http only
  // for localhost); the key goes in x-goog-api-key, or ?key= (docs/design-google-adapter.md)
  if (c && c.provider === "google") return {intro, blocks: [
    ["Gemini CLI, Windows (PowerShell)", `$env:GOOGLE_GEMINI_BASE_URL = "${base}"\n$env:GEMINI_API_KEY = "${tok}"\ngemini`, "win"],
    ["Gemini CLI, macOS / Linux", `export GOOGLE_GEMINI_BASE_URL="${base}"\nexport GEMINI_API_KEY="${tok}"\ngemini`, "unix"],
    ["Other apps that use Google's Gemini: address and key", `Address: ${base}\nKey: ${tok}`, "more", "the key goes in the x-goog-api-key header."]]};
  if (openaiStyle) {
    const model = allowed || (c && c.provider === "openai" ? "gpt-4o-mini" : "");   // a local server's models vary
    const test = c && model ? tests("/v1/chat/completions", `Authorization="Bearer $env:OPENAI_API_KEY"`,
                                    "Authorization: Bearer %s", "OPENAI_API_KEY", "", hi(model)) : [];
    return {intro, blocks: [["Windows (PowerShell)", `$env:OPENAI_BASE_URL = "${base}/v1"\n$env:OPENAI_API_KEY = "${tok}"`, "win"],
                                          ["macOS / Linux", `export OPENAI_BASE_URL="${base}/v1"\nexport OPENAI_API_KEY="${tok}"`, "unix"],
                                          ["Other OpenAI-compatible agents (e.g. Hermes)", `Base URL: ${base}/v1\nAPI key:  ${tok}`, "more"],
                                          // checked with real Codex CLI 0.160.0 (harness/real_codex.py)
                                          ["Codex CLI: paste at the top of its settings file",
                                           `model_provider = "gorilla-warden"\n\n[model_providers.gorilla-warden]\nname = "Gorilla Warden"\nbase_url = "${base}/v1"\nenv_key = "GW_TOKEN"\nwire_api = "responses"`, "codex", CODEX_ADV],
                                          // the token Codex reads (env_key above), then Codex itself, in one paste
                                          ["Codex CLI, Windows (PowerShell)", `$env:GW_TOKEN = "${tok}"\ncodex`, "codex-win"],
                                          ["Codex CLI, macOS / Linux", `export GW_TOKEN="${tok}"\ncodex`, "codex-unix"], ...test]};
  }
  const test = tests("/v1/messages", `"x-api-key"=$env:ANTHROPIC_API_KEY; "anthropic-version"="2023-06-01"`,
                     "x-api-key: %s", "ANTHROPIC_API_KEY", ' -H "anthropic-version: 2023-06-01"', hi(allowed || "claude-haiku-4-5"));
  return {intro, blocks: c ? [["Windows (PowerShell)", `$env:ANTHROPIC_BASE_URL = "${base}"\n$env:ANTHROPIC_API_KEY = "${tok}"`, "win"],
                              ["macOS / Linux", `export ANTHROPIC_BASE_URL="${base}"\nexport ANTHROPIC_API_KEY="${tok}"`, "unix"], ...test]
                           : [["Windows (PowerShell), e.g. Claude Code", `$env:ANTHROPIC_BASE_URL = "${path}"`, "win"],
                              ["macOS / Linux, e.g. Claude Code", `export ANTHROPIC_BASE_URL="${path}"`, "unix"],
                              ["Programs that use the OpenAI format: address", `${path}/v1`, "more"]]};
}
function showConnect(a, token) {
  const s = snippets(a, token);
  $("#dlg-body").innerHTML = `<h2>Connect ${esc(qn(a.name))} to Gorilla Warden</h2>
    ${token ? `<p><b>Copy the token now.</b> It is shown only once; Gorilla Warden stores only a fingerprint of it.</p>` : ""}
    <p class="sub">${esc(s.intro)}</p>` + connectSteps(s, false) + resultBlock(a, "agent-check");
  openDlg();
  watchAgent(a, !!token, $("#agent-check"));
}
// How to connect in two steps, for this computer's system (the initech's 0.6.3 install check, note a): a Windows | macOS /
// Linux choice in each step (this computer's preselected, the two kept together), only the matching box shown, and
// every Copy on the right beside its box. Other ways (another program's own settings) behind Show details.
const HERE_OS = /win/i.test(navigator.platform || navigator.userAgent || "") ? "win" : "unix";
const OS_NAMES = [["win", "Windows"], ["unix", "macOS / Linux"]];
// a box with no token in it (the token is shown only once): a New token button in place of Copy, so the placeholder
// is never pasted into a shell (the initech's 0.6.4 check, Nov 17: it broke PowerShell)
const NO_TOKEN = "<this agent's token - use “New token” if you don't have it>";
const codeBox = ([t, v, tag]) => `<div class="codebox"${tag ? ` data-os-box="${tag}"` : ""}><pre>${esc(v)}</pre>` +
  (v.includes(NO_TOKEN)
    ? `<button class="btn sm" type="button" data-new-token aria-label="New token: ${esc(t)}">New token</button></div>`
    : `<button class="btn sm" type="button" data-copy="${esc(v)}" aria-label="Copy: ${esc(t)}">Copy</button></div>`);
const named = ([t, v, , adv]) => `<p class="box-name">${esc(t)}</p>` + codeBox([t, v, ""]) + (adv ? `<p class="adv-line">Advanced: ${esc(adv)}</p>` : "");
const CODEX_ADV = "the file is ~/.codex/config.toml; Codex reads this agent's token from the environment variable GW_TOKEN.";
// what to do with a box (the initech's standing order, Nov 18): numbered steps for each system, shown with its boxes
const OS_STEPS = (first) => ({
  win: [first, "Open <b>PowerShell</b> (Start menu, type PowerShell).", "Paste with right-click, then press Enter."],
  unix: [first, "Open <b>Terminal</b>.", "Paste and press Enter."]});
const stepList = (os, items) => `<ol class="mac-steps" data-os-steps="${os}">${items.map(t => `<li>${t}</li>`).join("")}</ol>`;
const osPick = (step) => `<div class="os-pick" role="group" aria-label="${step}: this computer's system">` +
  OS_NAMES.map(([k, t]) => `<button type="button" class="btn sm" data-os="${k}" aria-pressed="${k === HERE_OS}">${t}</button>`).join("") + `</div>`;
function connectSteps(s, codex) {
  const B = (...tags) => s.blocks.filter(b => tags.includes(b[2]));
  const setup = B("win", "unix"), tests = B("test-win", "test-unix");
  const more = s.blocks.filter(b => b[2] === "more" || (b[2] === "codex" && !codex) || !b[2]);
  const copy = setup.some(b => b[1].includes(NO_TOKEN)) ? "Click <b>New token</b>, then <b>Copy</b>." : "Click <b>Copy</b>.";
  const steps1 = setup.length ? Object.entries(OS_STEPS(copy)).map(([os, l]) => stepList(os, [...l, "Start your agent in that same window."])).join("")
    + `<p class="sub">This tells the agent to send its requests through Gorilla Warden. It lasts until you close that window.</p>` : "";
  const cx = codex ? B("codex") : [], cxRun = codex ? B("codex-win", "codex-unix") : [];
  const codexHtml = cx.length ? `<p class="box-name">Codex CLI</p><ol class="mac-steps"><li>Open Codex's settings file (see Advanced).</li>`
      + `<li>Paste the text below at the very top and save.</li><li>Click <b>Copy</b> on the box under it, paste it in a `
      + `${"<span data-os-steps=\"win\">PowerShell</span><span data-os-steps=\"unix\">Terminal</span>"} window and press Enter: `
      + `it gives Codex this agent's token and starts Codex.</li></ol>`
      + cx.map(b => codeBox([b[0], b[1], ""])).join("") + cxRun.map(codeBox).join("") + `<p class="adv-line">Advanced: ${esc(CODEX_ADV)}</p>` : "";
  return `<div class="connect-steps" data-os-now="${HERE_OS}">
    <h3>Step 1: Point your agent at Gorilla Warden</h3>` + (setup.length ? osPick("Step 1") : "") + steps1 +
    setup.map(codeBox).join("") + B("both").map(named).join("") + codexHtml +
    (more.length ? `<details class="more-ways"><summary>Show details: other ways to set it up</summary>${more.map(named).join("")}</details>` : "") +
    (tests.length ? `<h3>Step 2: Send a test request (optional)</h3>
      <p class="sub">One small request (about $0.0001), so you can see the result below without starting your agent.</p>` +
      osPick("Step 2") + stepList("any", ["Click <b>Copy</b>.", "Paste it in the same window as Step 1 and press Enter."]) + tests.map(codeBox).join("") : "") + `</div>`;
}
// the result in plain English (the server's words, no status codes), with the way to the limit that refused it
const resultBlock = (a, id) => `<h3>Result</h3><div class="check-row"><div class="check" role="status" id="${id}"></div>
  <button class="btn primary sm check-fix" type="button" data-fix-agent="${a.id}" hidden>Settings</button></div>`;
document.addEventListener("click", (e) => {
  const o = e.target.closest(".connect-steps [data-os]");
  if (o) {
    const w = o.closest(".connect-steps"); w.dataset.osNow = o.dataset.os;
    w.querySelectorAll("[data-os]").forEach(x => x.setAttribute("aria-pressed", String(x.dataset.os === o.dataset.os)));
    return;
  }
  const n = e.target.closest(".connect-steps button[data-new-token]");
  if (n) {
    const id = n.closest(".connect-steps").parentElement.querySelector("[data-fix-agent]")?.dataset.fixAgent;
    const a = STATE.agents.find(x => String(x.id) === id);
    if (a) (async () => {
      try {
        if (!await confirmDlg("Make a new token?", "The old one stops working immediately.", "Make a new token")) return;
        const r = await api("POST", `/api/agents/${a.id}/rotate`, {}); showConnect(a, r.token);
      } catch (err) { alertDlg(err.message); }
    })();
    return;
  }
  const f = e.target.closest("button.check-fix");
  if (!f) return;
  if (f.dataset.limit === "all") { if ($("#dlg").open) $("#dlg").close(); return go("limits", "all"); }
  const a = STATE.agents.find(x => String(x.id) === f.dataset.fixAgent);
  if (a) editLimits(a);
});
$("#dlg-body").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-copy]"); if (!b) return;
  navigator.clipboard?.writeText(b.dataset.copy).then(() => b.textContent = "Copied", () => b.textContent = "Select and copy");
});
$("#dlg-close").onclick = () => $("#dlg").close();
// the dialog is named by its heading (aria-labelledby="dlg-title"); its content is replaced while it's open (setup
// guide steps, "Password changed"), which drops the focus to the page: move it to the new content's first control
function openDlg() {
  const d = $("#dlg"), h = $("#dlg-body h2");
  if (h) h.id = "dlg-title";
  if (!d.open) { d.showModal(); return; }
  const f = $("#dlg-body").querySelector("input:not([type=hidden]):not(:disabled), select:not(:disabled), textarea, button:not(:disabled)");
  (f || $("#dlg-close")).focus();
}
// a model with no price under a stop-mode dollar limit (audit F-001, initech, Nov 2): refuse it (default), count it
// at a stand-in price, or let it through at $0. The refusal message points to this field by its label.
const UNPRICED = [["refuse", "Refuse them before sending (recommended)"], ["standin", "Count them at a stand-in price"],
  ["allow", "Let them through, counted as $0"]];
const unpricedOptions = (sel) => UNPRICED.map(([v, t]) => `<option value="${v}"${(sel || "refuse") === v ? " selected" : ""}>${t}</option>`).join("");
// the settings dialog's no-price choice, stand-in price and extra API calls; an emptied field is null (config applies)
function pricePathsFrom(d, choice) {
  const out = {}, blank = (x) => String(x ?? "").trim() === "";
  if (d.unpriced !== undefined) out.unpriced = d.unpriced;
  out.standin_usd_per_mtok = null;     // hidden unless that choice is made: only used with it
  if (choice === "standin") {
    if (blank(d.standin_in) || blank(d.standin_out))
      throw new Error("Counting at a stand-in price needs the price for both input and output tokens (dollars per million).");
    out.standin_usd_per_mtok = [parseFloat(d.standin_in), parseFloat(d.standin_out)];
  }
  out.allowed_paths = blank(d.allowed_paths) ? null : d.allowed_paths.split(",").map(x => x.trim()).filter(Boolean);
  return out;
}
function limitText(s) {
  const p = [];
  const set = (k) => s[k] !== undefined && s[k] !== null;   // 0 is a limit too
  if (set("max_tokens_per_hour")) p.push(fmtTok(s.max_tokens_per_hour) + " tokens/h");
  if (set("max_tokens_per_day")) p.push(fmtTok(s.max_tokens_per_day) + " tokens/24 h");
  if (set("max_usd_per_hour")) p.push(fmtUsd(s.max_usd_per_hour) + "/h");
  if (set("max_usd_per_day")) p.push(fmtUsd(s.max_usd_per_day) + "/24 h");
  if (set("max_job_tokens")) p.push(fmtTok(s.max_job_tokens) + " tokens/job");
  if (set("max_job_cost_usd")) p.push(fmtUsd(s.max_job_cost_usd) + "/job");
  if (s.allowed_models) p.push("models: " + s.allowed_models.join(", "));
  if (s.unpriced === "standin" && s.standin_usd_per_mtok) p.push(`models with no price counted at $${s.standin_usd_per_mtok[0]} in / $${s.standin_usd_per_mtok[1]} out per million tokens`);
  if (s.unpriced === "allow") p.push("no-price models allowed at $0");
  if (s.allowed_paths) p.push("extra provider features allowed (" + s.allowed_paths.join(", ") + ")");
  if (set("answer_cap")) p.push("answers up to " + fmtTok(s.answer_cap) + " tokens unless the agent chooses");
  return p.join(" · ") || "no limits";
}
// what happens to a model with no price under this agent's dollar limit (Settings, Models with no price)
function noPriceText(eff) {
  const stops = (eff.on_limit || "warn") === "block", how = eff.unpriced || "refuse";
  if (stops && how === "refuse") return "this agent's requests to it are refused, since its dollar limit can't count them. To use it, choose a stand-in price or allow it in Settings.";
  if (how === "standin") return "its requests count at this agent's stand-in price.";
  return "its requests count as $0, so this agent's dollar limit can't count them. Its token limits still apply: set one in Settings to cap it.";
}
// Active AI Agents (the initech's spec, Nov 12): a summary strip, then one line per agent (status dot, name, model, provider
// key, today's spend, limit, % used, last active, Disconnect / Settings / New token / Delete, ⚠ with the warnings on
// hover), worst first; the column headers sort. The rows are built as one string (1,000 agents: one layout, no reads)
const AGENT_COLS = [   // [key, header, first click: "ascending" | "descending", numeric]
  ["status", "Status", "ascending"], ["name", "Agent", "ascending"], ["model", "Model", "ascending"],
  ["conn", "Provider key", "ascending"], ["spend", "Today", "descending", true], ["limit", "Limit", "descending", true],
  ["pct", "Used", "descending", true], ["link", "Connection", "ascending"], ["last", "Last active", "descending", true]];
// worst first, in the Agent Alert System's order (the initech's Nov 12 note D): stopped, caution, running, idle, not connected
const AGENT_RANK = {red: 0, yellow: 1, green: 2, idle: 3, grey: 4};
const AGENT_WORD = {red: "Stopped", yellow: "Caution", green: "Normal", idle: "Idle", grey: "Not connected"};
// "active": a request in flight, or one in the last minute (walkthrough note 4) = gw/ui.py ACTIVE_S, the AAS's running
const ACTIVE_S = 60;
let AGENT_SORT = {col: "status", dir: "ascending"};
let ROWMENU = null;   // the agent id whose "⋯" menu is open (review 5, note 9; its listeners are with the page's others)   // worst first; then % used, highest first
// the fullest of an agent's hour/day limits (the Limits tab's meters, the very totals the limit check reads)
function fullestLimit(m) {
  return ((m || {}).limits || []).reduce((best, l) => !best || l.pct > best.pct ? l : best, null);
}
// Used on Active AI Agents (the initech's review 5b, note 3: some rows 8-10% below Today / Limit): the meters are read every
// third refresh (15 s), Today at each (5 s) and with each answer. Each agent's Today and tokens when the meters were
// read; between reads a limit's use grows by what the agent spent since, so Used and Today move together
let METER_BASE = new Map();
function meterBase(f) {
  METER_BASE = new Map(((f || {}).agents || []).map(a => [a.key, {usd: a.spend_today || 0, tok: a.tokens_today || 0}]));
}
function limitNow(m, fa) {
  // the meters' own since-midnight figures, read with them (recheck 6): Used = the meter - that + Today as shown,
  // so it follows the Today on the row exactly, whichever was read first
  const t = (m || {}).today, b = t ? {usd: t.usd, tok: t.tokens} : METER_BASE.get(m.agent);
  const d = !b ? null : t ? {usd: (fa.spend_today || 0) - b.usd, tokens: (fa.tokens_today || 0) - b.tok}
    : {usd: Math.max(0, (fa.spend_today || 0) - b.usd), tokens: Math.max(0, (fa.tokens_today || 0) - b.tok)};
  return fullestLimit({limits: ((m || {}).limits || []).map(l => {
    const [unit, span] = l.label.split("/"), used = Math.max(0, l.used + (d ? d[unit] || 0 : 0));
    // a 24-hour window's use from before midnight, which Today doesn't count (self-check 6b, just past midnight:
    // Used 92% beside Today $0.00)
    const before = t && span === "day" ? Math.max(0, l.used - (unit === "usd" ? t.usd : t.tokens)) : 0;
    return {...l, used, before, pct: l.limit ? used / l.limit * 100 : 100};
  })});
}
// "37%"; below 1% one decimal, never "0%" for some use ("0.3%", "<0.1%"); past 100% "1.5× limit", "190× limit"
// (note 3: "19,089%")
function fmtUsed(pct) {
  if (pct > 100) { const x = pct / 100; return (x < 1.1 ? String(Math.ceil(x * 100) / 100) : x < 10 ? String(Math.round(x * 10) / 10) : Math.round(x).toLocaleString()) + "× limit"; }
  if (pct <= 0) return "0%";
  if (pct < 1) return pct < 0.05 ? "<0.1%" : (Math.round(pct * 10) / 10) + "%";
  return Math.min(100, Math.round(pct)) + "%";
}
// a limit's use in words: "$0.072 of $0.002 in the last 24 hours" (the Used cell's hover; a caution line)
function usedWords(l) {
  const [unit, span] = l.label.split("/"), amt = (v) => unit === "usd" ? fmtUsdFine(v) : fmtTok(v) + " tokens";
  return `${amt(l.used)} of ${amt(l.limit)} in the last ${span === "hour" ? "hour" : "24 hours"}`;
}
// why Used and Today differ, for the Used cell's hover (note 3: "or make the row say why they differ")
function usedWhy(l) {
  const [unit, span] = l.label.split("/"), amt = (v) => unit === "usd" ? fmtUsdFine(v) : fmtTok(v) + " tokens";
  if (span === "hour") return " (an hourly limit: Today counts since midnight)";
  const tiny = unit === "usd" ? 0.0005 : 1;
  return l.before >= tiny ? ` (${amt(l.before)} of it before midnight: Today counts since midnight)` : "";
}
function limitShort(l) {
  const [unit, span] = l.label.split("/"), per = span === "hour" ? "/h" : "/24 h";
  return (unit === "usd" ? fmtUsdFine(l.limit) : fmtTok(l.limit) + " tokens") + per;
}
function agentRows(list, conns) {
  const byKey = new Map((((FLOW.data || {}).agents) || []).map(x => [x.key, x]));
  const meters = new Map((((LIVE || {}).meters) || []).map(m => [m.agent, m]));
  const fleet = (FLOW.data || {}).fleet || {}, now = Date.now() / 1000;
  return list.map(a => {
    const key = a.tenant + "/" + a.name, c = conns[a.connection_id], eff = a.effective || a.settings;   // enforced: config file limits included
    const fa = byKey.get(key) || {}, lim = meters.has(key) ? limitNow(meters.get(key), fa) : null;
    // the Status is what the agent is doing now; its alert stays in its Agent Alert System box until acknowledged or
    // Reset All (the initech's answer, Nov 14). hist: the box that lists it (the boxes' "+N more" list those)
    const box = agentNow(key), hist = agentBox(key);
    // Initech, Oct 19 (4b): a dollar limit can't count a model with no price (its requests are $0); today's models
    // with no price come with the data-flow figures
    const noPrice = (fa.unpriced || []).length && ["max_usd_per_hour", "max_usd_per_day", "max_job_cost_usd"]
      .some(k => eff[k] !== null && eff[k] !== undefined) ? fa.unpriced : null;
    const warns = [];
    if (fa.problem_text && box === "red") warns.push(fa.problem_text);
    if (noPrice) warns.push(`No price known for ${noPrice.join(", ")}: ${noPriceText(eff)}`);
    for (const w of a.reserve_warnings || []) warns.push(w.replace("choose an answer cap below", "choose an answer cap in Settings"));
    // connected: it has sent a request (the last 30 days, or today) and isn't disconnected; active: working now
    const last = fa.last_ts || a.last_ts || 0, seen = !!last;
    // its program disconnected under Programs on this computer: "Not connected", gray (the initech's review 8, note 4)
    const link = !a.enabled ? "off" : fa.unlinked ? "unlinked" : !seen ? "never" : (fa.inflight > 0 || now - last < ACTIVE_S) ? "active" : "idle";
    // the reason now, or, for an agent the box still lists whose condition is over, its newest alert's
    const [why, whyText] = (box === "red" || box === "yellow") ? ((fleet[box].kinds || {})[key] !== undefined
      ? [fleet[box].kinds[key], fa.problem_text] : ((fleet[box].earlier || {})[key] || [null, fa.problem_text])) : [null, null];
    // its own colour as on the Dashboard (the palette's default when none was chosen)
    // the stop holding it now, named with its numbers, and Resume or Release (initech, Nov 12)
    const stop = box === "red" && fa.stop ? fa.stop : null;
    // an agent in caution says why on its own amber line under it, as a stopped one does (the initech's review 5b, note 2)
    const caution = box === "yellow" ? cautionLine(why, lim, whyText) : null;
    return {a, c, eff, key, box, hist, why, link, stop, caution, color: fa.color || a.color || "var(--border)", name: a.display_name || key,
            model: fa.model || "", conn: c ? c.name : "none (default address)", spend: fa.spend_today || 0,
            sub: fa.kind === "subscription", tokens: fa.tokens_today || 0, lim, pct: lim ? lim.pct : -1, last, warns};
  });
}
const LINK_RANK = {active: 0, idle: 1, never: 2, off: 3};
function sortAgentRows(rows) {
  const {col, dir} = AGENT_SORT, sign = dir === "ascending" ? 1 : -1;
  const val = {status: r => AGENT_RANK[r.box], name: r => r.name.toLowerCase(), model: r => r.model.toLowerCase(),
               conn: r => r.conn.toLowerCase(), spend: r => r.spend, pct: r => r.pct, last: r => r.last,
               link: r => LINK_RANK[r.link],
               // dollar limits before token limits, each by its amount
               limit: r => r.lim ? (r.lim.label.startsWith("usd") ? 1e12 : 0) + r.lim.limit : -1}[col];
  const cmp = (x, y) => x < y ? -1 : x > y ? 1 : 0;
  return rows.sort((x, y) => sign * cmp(val(x), val(y)) || (col === "status" ? y.pct - x.pct : 0)
    || AGENT_RANK[x.box] - AGENT_RANK[y.box] || x.name.localeCompare(y.name));
}
// the status in words and colour (the initech's walkthrough note 3): red Stopped and why, amber Caution and why, green only
// when running normally; not connected in grey
// a caution agent's line (note 2): "Over limit (warn only): $0.072 of $0.002 in the last 24 hours. Still running."
// the reason without its own "watch only: not stopped (...)", which the line's head already says (the initech's review 7,
// note 5): "the same view_file call returned identical results 42 times in a row"
function watchWhy(t) {
  return String(t || "").replace(/[;.]?\s*watch only: not stopped \(an armed Warden would have stopped it\)\.?$/i, "")
    .replace(/ \(\d[\d,]* tool steps\)$/, "").replace(/^(the same [^,(]+?) call\(s\)/, "$1 call").replace(/[.;]\s*$/, "");
}
function cautionLine(why, lim, text) {
  const t = String(text || "").replace(/[.;]\s*$/, "");
  if (why === "warn" && lim && lim.pct >= 100) return `Over limit (warn only): ${usedWords(lim)}. Still running.`;
  if (why === "near" && lim) return `Nearing a limit set to stop: ${usedWords(lim)}. Still running.`;
  if (why === "watch") { const r = watchWhy(t); return `${watchLine(t).replace(" · watch only", " (watch only)")}${lim && lim.pct >= 100 && !/in a row/.test(t) ? ": " + usedWords(lim) : r ? ": " + r : ""}. Still running.`; }
  if (why === "errors" && t) return `${t[0].toUpperCase()}${t.slice(1)}. Still running.`;    // "3 provider errors in the last 10 minutes; latest: …"
  const w = FLEET_WHAT[why] || "";
  if (!t && !w) return "Caution. Still running.";      // a Caution row always has its line (self-check 6)
  return `${w ? w[0].toUpperCase() + w.slice(1) + (t ? ": " : "") : ""}${t}. Still running.`;
}
function statusText(r) {
  if (r.stop) return "Stopped";       // the stop's own line under it says which limit (initech, Nov 12)
  if (r.box === "yellow") return "Caution";   // its own line under it says why (note 2)
  const why = r.why ? FLEET_WHAT[r.why] || r.why : "";
  const word = r.box === "grey" ? (r.link === "off" ? "Disconnected" : r.link === "unlinked" ? "Not connected" : "Not connected yet") : AGENT_WORD[r.box];   // idle: "Idle"
  return why ? `${word}: ${why}` : word;
}
// the status's icon before its word (the initech's 0.6.2 install test, note 9): "⚠ Stopped", "⚠ Caution", "● Normal"; any
// other warning (the old ⚠ column's, e.g. a model without a price) also shows as ⚠, its text in the cell's title
function stIcon(r, a, warn) {
  if (r.stop || r.box === "red" || r.box === "yellow" || warn)
    return `<span class="st-ico ${r.box}" role="img" aria-label="Warning${warn ? ": " + esc(warn) : ""}">⚠</span>`;
  return `<span class="sdot ${r.box}${a.enabled ? "" : " off"}" aria-hidden="true"></span>`;
}
function agentLine(r) {
  const {a, c, eff} = r, nm = esc(r.name), st = statusText(r);
  // connected once it has sent a request (initech, Oct 19; walkthrough note 5: "not connected yet" never beside "active");
  // its name shows how to connect and its status; Disconnect = disable. "active" is green only on a normal agent
  const connected = r.link === "active" || r.link === "idle";
  const stopsAt = (eff.on_limit || "warn") === "block" ? "Stops the agent at a limit" : "Warns at a limit (doesn't stop the agent)";
  const used = r.lim ? fmtUsed(r.lim.pct) : "";
  // over a warn-only limit: the Caution amber, as its bar on the Limits tab (review 5, note 7); red only for a stop
  const usedCls = r.lim && r.lim.pct >= 100 ? ((eff.on_limit || "warn") === "block" ? " over" : " near") : r.lim && r.lim.pct >= 80 ? " near" : "";
  const link = r.link === "off" ? `<span class="muted">Disconnected</span>`
    : r.link === "unlinked" ? `<span class="muted" title="Disconnected under Programs on this computer. Its history stays; Remove an agent deletes it.">Not connected</span>`
    : r.link === "never" ? `<button class="lnk" data-act="connect" data-id="${a.id}" aria-label="How to connect ${nm}" title="Not connected yet: how to connect it">How to connect</button>`
    : `Connected · ${r.link === "active" ? `<span class="act${r.box === "green" ? " ok" : ""}">active</span>` : `<span class="muted">inactive</span>`}`;
  const warn = r.warns.join("\n");
  return `<tr data-id="${a.id}" data-key="${esc(r.key)}" data-agent-box="${r.box}" class="${a.enabled ? "" : "off"}${r.key === AGENT_FOCUS ? " hl" : ""}">
    <td class="st ${r.box}" title="${esc(st + (warn ? "\n" + warn : ""))}">${stIcon(r, a, warn)}${esc(st)}</td>
    <td class="nm"><span class="sw" style="background:${esc(r.color)}" aria-hidden="true"></span><button class="lnk name" data-act="connect" data-id="${a.id}"
      title="${esc(r.key)} · team ${esc(a.team)}${a.token_hint ? " · token " + esc(a.token_hint) : ""}"
      aria-label="${connected ? `${nm} is connected: how to connect and its status` : `How to connect ${nm}`}">${esc(midName(r.name, 44))}</button></td>
    <td title="${esc(r.model)}">${r.model ? esc(r.model) : '<span class="muted">none today</span>'}</td>
    <td title="${esc(r.conn)}">${esc(r.conn)}</td>
    <td class="num">${r.sub ? `<span title="tokens today${subsOn() ? " (subscription: not billed per token)" : ""}">${fmtTok(r.tokens)}</span>` : fmtUsdFine(r.spend)}</td>
    <td class="lim" title="${esc(stopsAt + ": " + limitText(eff))}">${r.lim ? esc(limitShort(r.lim)) : `<span class="muted">${limitText(eff) === "no limits" ? "none" : "per job"}</span>`}</td>
    <td class="num${usedCls}"${r.lim ? ` title="${esc(usedWords(r.lim) + usedWhy(r.lim))}"` : ""}>${used}</td>
    <td class="ln">${link}</td>
    <td>${r.last ? esc(ago(r.last)) : '<span class="muted">never</span>'}</td>
    <td class="acts"><details class="rowmenu" data-menu-for="${a.id}"${ROWMENU === a.id ? " open" : ""}><summary aria-label="Actions for ${nm}" title="Disconnect, New token, Delete">⋯</summary><div class="menu" role="menu"><button class="lnk" data-act="toggle" data-id="${a.id}" aria-label="${a.enabled ? "Disconnect" : "Reconnect"} ${nm}"
        title="${a.enabled ? "Refuse this agent's requests until you reconnect it" : "Let this agent's requests through again"}">${a.enabled ? "Disconnect" : "Reconnect"}</button>${c && c.kind === "api"
        ? `<button class="lnk" data-act="rotate" data-id="${a.id}" aria-label="New token for ${nm}">New token</button>` : ""}<button class="lnk danger" data-act="del" data-id="${a.id}" aria-label="Delete agent ${nm}">Delete</button></div></details></td>
    <td class="set"><button class="btn primary sm" data-act="limits" data-id="${a.id}" aria-label="Settings for ${nm}">Settings</button></td></tr>`
    // a stopped agent's line goes on under it: what stopped it, in the limit's own unit and window, and its button
    + (r.stop ? `<tr class="stopln${r.key === AGENT_FOCUS ? " hl" : ""}" data-stop-for="${a.id}"><td colspan="11"><span class="sl" title="${esc(r.stop.line)}">${esc(r.stop.line)}</span>${stopBtn(r.stop, r.name)}${r.stop.action === "resume" && r.stop.shared
        ? `<span class="muted sh">${esc(r.stop.shared)}</span>` : !r.stop.action && r.stop.why_not ? `<span class="muted sh">${esc(r.stop.why_not)}</span>` : ""}</td></tr>`
    : r.caution ? `<tr class="stopln cautln${r.key === AGENT_FOCUS ? " hl" : ""}" data-caution-for="${a.id}"><td colspan="11"><span class="sl" title="${esc(r.caution)}">${esc(r.caution)}</span></td></tr>` : "");
}
// the strip above the list: the whole machine's agents, whatever the list shows
function agentsSummary(rows) {
  const d = FLOW.data || {}, n = {red: 0, yellow: 0, green: 0, idle: 0, grey: 0};
  for (const r of rows) n[r.box]++;
  // the counts of the same snapshot as the Dashboard (the initech's load review, note 12); agents that aren't registered
  // (no Settings to change) are counted there and said apart, since the list below has registered agents only
  const k = (d.fleet || {}).counts;
  let all = rows.length, extra = 0;
  if (k) { n.red = k.stopped; n.yellow = k.caution; n.green = k.running; n.idle = k.idle; n.grey = k.not_connected; all = k.agents; extra = k.agents - rows.length; }
  const total = rows.filter(r => !r.sub).reduce((s, r) => s + r.spend, 0);
  const items = (xs, label, more) => {
    const MAX = 6, shown = xs.slice(0, MAX), rest = xs.slice(MAX);
    return `<span class="lbl">${label}</span>` + (xs.length ? shown.map(x => `<span class="it" title="${esc(x[1])}">${x[0]}</span>`).join("")
      + (rest.length ? `<span class="it muted" title="${esc(rest.map(x => x[1]).join("\n"))}">+${fmtCount(rest.length)} more</span>` : "")
      : `<span class="it muted">${more}</span>`);
  };
  const models = (d.models || []).map(m => [`${esc(m.model)} ${fmtCount(m.agents)} · ${fmtUsdFine(m.spend_today)}`,
    `${m.model}: ${fmtCount(m.agents)} agent${m.agents === 1 ? "" : "s"} today, ${fmtUsdFine(m.spend_today)} spent`]);
  const keys = (d.connections || []).filter(c => c.agents || c.spend_today).sort((x, y) => y.spend_today - x.spend_today)
    .map(c => c.kind === "subscription" && !subsOn() ? [esc(SIGNIN_REFUSED), `${SIGNIN_REFUSED}: this version works with API keys only`] :
      [`${esc(c.name)} ${c.kind === "subscription" ? "plan" : fmtUsdFine(c.spend_today)}`,
      `${c.name}: ${c.kind === "subscription" ? "subscription, not billed per token" : fmtUsdFine(c.spend_today) + " today"}, ${fmtCount(c.agents)} agent${c.agents === 1 ? "" : "s"}`]);
  const dot = (b) => `<span class="sdot ${b}" aria-hidden="true"></span>`;
  const c = (key, v) => `<span data-count="${key}">${fmtCount(v)}</span>`;
  // each group shows only its agents, as the Dashboard's tiles do (the initech's review 5, note 8); the whole list again with
  // the heading's "Show all agents"
  const on = AGENT_FILTER && AGENT_FILTER.box;
  const grp = (box, key, v, word) => `<button type="button" class="it lnk sgrp" data-fleet-list="${box}" data-fleet-now aria-pressed="${on === box}" title="Show only the ${esc(AGENT_GROUP[box].toLowerCase())}">${dot(box)}${c(key, v)} ${word}</button>`;
  const html = `<div class="srow"><b>${c("agents", all)} agent${all === 1 ? "" : "s"}</b>${extra > 0 ? `<span class="it muted" title="Agents that sent requests today under a name Gorilla Warden has no registration for (set up in Gorilla Warden's settings file, or an agent's helpers): counted everywhere, not listed here, since they have no Settings to change">${fmtCount(extra)} not registered, not listed</span>` : ""}
      ${grp("red", "stopped", n.red, "stopped")}${grp("yellow", "caution", n.yellow, "caution")}
      ${grp("green", "running", n.green, "running")}${grp("idle", "idle", n.idle, "idle")}${n.grey ? grp("grey", "not_connected", n.grey, "not connected") : ""}<span class="spacer"></span>
      <span class="it" title="API spend today of the ${fmtCount(rows.length)} agent${rows.length === 1 ? "" : "s"} listed below">Spent today (${rows.length === 1 ? "this agent" : `these ${fmtCount(rows.length)} agents`}) <b>${fmtUsdFine(total)}</b></span></div>
    <div class="srow">${items(models, "Models today", "no requests yet today")}</div>
    <div class="srow">${items(keys, `<span title="Every request through each key today, also from agents removed since and agents not registered: it can be more than Spent today">Provider keys today (all agents, including removed)</span>`, "none used yet today")}</div>`;
  const el = $("#agents-sum"); if (el.innerHTML !== html) el.innerHTML = html;
}
function renderAgents() {
  const conns = Object.fromEntries(STATE.connections.map(c => [c.id, c]));
  const all = agentRows(STATE.agents, conns);
  agentsSummary(all);
  const fl = $("#agents-filter"), list = sortAgentRows(AGENT_FILTER ? all.filter(r => (AGENT_FILTER.now ? r.box : r.hist) === AGENT_FILTER.box) : all);
  fl.classList.toggle("hidden", !AGENT_FILTER);
  // the group's colour on its heading (walkthrough note 6)
  if (AGENT_FILTER) fl.innerHTML = `<div class="row"><h2 class="grp ${AGENT_FILTER.box}" style="margin:0">${esc(AGENT_GROUP[AGENT_FILTER.box])}: ${fmtCount(list.length)}</h2>
    <span class="muted">of ${fmtCount(STATE.agents.length)} registered agent${STATE.agents.length === 1 ? "" : "s"}, from the Agent Alert System</span>
    <span class="spacer"></span><button class="btn" id="agents-filter-clear">Show all agents</button></div>`;
  const box = $("#agents");
  if (!STATE.agents.length) { box.innerHTML = `<p class="muted">No agents yet.</p>`; box._rows = null; return; }
  const head = AGENT_COLS.map(([k, t, , num]) => {
    const on = AGENT_SORT.col === k, arrow = on ? (AGENT_SORT.dir === "ascending" ? "▲" : "▼") : "";
    return `<th${num ? ' class="num"' : ""} aria-sort="${on ? AGENT_SORT.dir : "none"}"><button class="th-sort" data-sort="${k}">${t}<span class="arr" aria-hidden="true">${arrow}</span></button></th>`;
  }).join("");
  const parts = list.map(agentLine), ids = list.map(r => r.a.id + (r.stop ? "+" : r.caution ? "~" : "")).join(","), prev = box._rows, tb = box.querySelector("tbody");
  // the same lines in the same order (a refresh): only those that changed are redrawn, so a click or the keyboard
  // isn't lost to a redraw of 1,000 lines every 5 s. A stopped agent's line has its stop line under it (two rows)
  const rowsOf = list.map(r => r.stop || r.caution ? 2 : 1), at = [];
  rowsOf.reduce((n, k, i) => (at[i] = n, n + k), 0);
  if (prev && tb && prev.ids === ids && prev.head === head && list.length && tb.children.length === rowsOf.reduce((x, y) => x + y, 0)) {
    const had = document.activeElement, hadRow = had && had.closest && had.closest("#agents tbody tr");
    parts.forEach((h, i) => {
      if (h === prev.parts[i]) return;
      const old = Array.from(tb.children).slice(at[i], at[i] + rowsOf[i]), t = document.createElement("tbody");
      t.innerHTML = h; old[0].before(...t.children); old.forEach(x => x.remove());
    });
    if (hadRow && !hadRow.isConnected && had.dataset.act) refocus("#agents", had);
  } else {
    box.innerHTML = `<table class="alist"><colgroup><col class="c-st"><col class="c-nm"><col class="c-md"><col class="c-cn"><col class="c-sp">
        <col class="c-lm"><col class="c-pc"><col class="c-ln"><col class="c-la"><col class="c-ac"><col class="c-set"></colgroup>
      <thead><tr>${head}<th><span class="sr-only">Actions</span></th><th><span class="sr-only">Settings</span></th></tr></thead>
      <tbody>${list.length ? parts.join("") : `<tr><td colspan="11" class="muted">No agents in this group now.</td></tr>`}</tbody></table>`;
  }
  box._rows = {ids, head, parts};
  placeRowMenu(box.querySelector("details.rowmenu[open]"));
  // an Agent Alert System entry's name (note 7): its line, highlighted, scrolled into view once
  if (AGENT_FOCUS && box._focused !== AGENT_FOCUS) {
    const tr = box.querySelector(`tr[data-key="${CSS.escape(AGENT_FOCUS)}"]`);
    if (tr) { box._focused = AGENT_FOCUS; tr.scrollIntoView({block: "center"}); }
  }
  if (!AGENT_FOCUS) box._focused = null;
}
// a column header sorts by it; again: the other way (keyboard: the header is a button)
$("#agents").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-sort]"); if (!b) return;
  const col = b.dataset.sort, first = AGENT_COLS.find(c => c[0] === col)[2];
  AGENT_SORT = AGENT_SORT.col === col ? {col, dir: AGENT_SORT.dir === "ascending" ? "descending" : "ascending"} : {col, dir: first};
  renderAgents();
  const n = $(`#agents button[data-sort="${col}"]`); if (n) n.focus();
});
$("#agents").addEventListener("click", async (e) => {
  const b = e.target.closest("button[data-act]"); if (!b) return;
  const a = STATE.agents.find(x => x.id === parseInt(b.dataset.id, 10));
  try {
    if (b.dataset.act === "connect") return showConnect(a, null);
    if (b.dataset.act === "rotate" && await confirmDlg("Make a new token?", "The old one stops working immediately.", "Make a new token")) {
      const r = await api("POST", `/api/agents/${a.id}/rotate`, {}); showConnect(a, r.token);
    }
    if (b.dataset.act === "toggle") await api("PATCH", `/api/agents/${a.id}`, {enabled: !a.enabled});
    if (b.dataset.act === "del" && await confirmDlg(`Delete ${ownerWords(a.tenant, a.name)}?`, DELETE_TEXT + "To stop it instead, use Disconnect.", "Delete")) await api("DELETE", `/api/agents/${a.id}`, {});
    if (b.dataset.act === "limits") return editLimits(a);
    await loadState(); refocus("#agents", b);
  } catch (err) { await alertDlg(err.message); }
});
function editLimits(a) {
  const s = a.settings, v = (k) => s[k] ?? "", eff = a.effective || s;
  const sin = s.standin_usd_per_mtok || eff.standin_usd_per_mtok || [];
  const mode = (x) => (x.on_limit || "warn") === "block" ? "blocks" : "warns";
  // the config file's limits for this agent apply too and can't be loosened here (Agent.cfg)
  const cfgNote = (limitText(eff) !== limitText(s) || mode(eff) !== mode(s))
    ? `<p class="muted">Gorilla Warden's settings file also sets limits for this agent, so it ${mode(eff) === "blocks" ? "stops" : "warns"} at: ${esc(limitText(eff))}. `
      + `Emptying a field here keeps that file's limit, and a stop set there stays a stop, so no limit is dropped by mistake. To remove them, change that file.`
      + `<span class="adv-line" style="display:block">Advanced: config.toml.</span></p>` : "";
  $("#dlg-body").innerHTML = `<h2>Settings for ${esc(ownerWords(a.tenant, a.name))}</h2>${cfgNote}<form id="lim-form" class="form">
    <label class="f">Display name <input type="text" name="display_name" maxlength="40" value="${esc(a.display_name || "")}" placeholder="${esc(a.name)}"></label>
    <label class="f">Job name <span class="muted">(optional, shown in the data flow, e.g. "coding")</span> <input type="text" name="job_label" maxlength="30" value="${esc(a.job_label || "")}"></label>
    <label class="f">Color <input type="color" name="color" value="${esc(a.color || "#2a78d6")}"></label>
    <label class="f">When a limit is reached <select name="on_limit">${modeOptions(s.on_limit)}</select></label>
    ${LIMIT_NOTE}
    <label class="f">Max tokens / hour <input type="number" min="0" name="max_tokens_per_hour" value="${esc(v("max_tokens_per_hour"))}"></label>
    <label class="f">Max tokens / 24 h (rolling) <input type="number" min="0" name="max_tokens_per_day" value="${esc(v("max_tokens_per_day"))}"></label>
    <label class="f">Max $ / 24 h (rolling) <input type="number" min="0" step="0.01" name="max_usd_per_day" value="${esc(v("max_usd_per_day"))}"></label>
    <label class="f">Max tokens per job <input type="number" min="0" name="max_job_tokens" value="${esc(v("max_job_tokens"))}"></label>
    <label class="f">Max $ per job <input type="number" min="0" step="any" name="max_job_cost_usd" value="${esc(v("max_job_cost_usd"))}"></label>
    <label class="f">Allowed models <input type="text" name="allowed_models" value="${esc((s.allowed_models || []).join(", "))}" placeholder="any"></label>
    <label class="f">Models with no price <span class="muted">(only when a dollar limit stops this agent: their cost can't be counted)</span>
      <select name="unpriced">${unpricedOptions(s.unpriced || eff.unpriced)}</select></label>
    <div class="row" id="lim-standin"${(s.unpriced || eff.unpriced) === "standin" ? "" : ' style="display:none"'}>
      <label class="f">Stand-in $ per million input tokens <input type="number" min="0" step="any" name="standin_in" value="${esc(sin[0] ?? "")}"></label>
      <label class="f">Stand-in $ per million output tokens <input type="number" min="0" step="any" name="standin_out" value="${esc(sin[1] ?? "")}"></label></div>
    <label class="f">Longest answer, when the agent doesn't choose one (in tokens; empty = off) <span class="muted">A smaller number lets a stop limit hold back less room before each request. Longer answers are cut off at this length.</span>
      <input type="number" min="1" max="1000000" step="1" name="answer_cap" value="${esc(v("answer_cap"))}" placeholder="${esc(eff.answer_cap ?? "off")}">
      <span class="adv-line">Advanced: sent as max_tokens; without it a stop limit reserves 32,768 tokens; an agent's own max_tokens is kept.</span></label>
    <label class="f">Extra provider features this agent may use with your key (most agents need none)
      <input type="text" name="allowed_paths" value="${esc((s.allowed_paths || []).join(", "))}" placeholder="${esc((eff.allowed_paths || []).join(", ") || "none")}">
      <span class="adv-line">Advanced: comma-separated API paths beyond chat, model lists and embeddings, e.g. GET /v1/files, POST /v1/batches; * allows every call.</span></label>
    <button class="btn primary" type="submit">Save</button></form>${LOOSEN_NOTE}<div class="err" role="alert" id="lim-err"></div>`;
  const form = $("#lim-form"), shown = form.unpriced.value;
  form.unpriced.addEventListener("change", () => { $("#lim-standin").style.display = form.unpriced.value === "standin" ? "" : "none"; });
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = Object.fromEntries(new FormData(e.target)), choice = f.unpriced;
    // an unchanged choice the dashboard never set stays unset, so the config file's choice keeps applying
    if (s.unpriced == null && f.unpriced === shown) delete f.unpriced;
    let more;
    try { more = pricePathsFrom(f, choice); } catch (err) { $("#lim-err").textContent = err.message; return; }
    try {
      const r = await api("PATCH", `/api/agents/${a.id}`, {settings: {...a.settings, ...limitsFrom(f), ...more}, display_name: f.display_name, job_label: f.job_label, color: f.color});
      loadState();
      // saved; a limit too small for one request without max_tokens is shown before closing (initech, Nov 5)
      if ((r.warnings || []).length) {
        $("#lim-err").innerHTML = `<div class="noprice" role="status">Saved. ${r.warnings.map(w => "⚠ " + esc(w)).join("<br>")}</div>`;
        return;
      }
      $("#dlg").close();
    }
    catch (err) {
      if (passwordRefused(err)) editLimits(a);   // nothing saved: the window shows the saved settings again
      $("#lim-err").textContent = err.message;
    }
  });
  openDlg();
}

// ---------------------------------------------------------------- connection checks and setup guide
let checkTimer = null;
$("#dlg").addEventListener("close", () => { clearInterval(checkTimer); checkTimer = null; });
// a re-rendered list (Disconnect -> Reconnect, Replace key) keeps the keyboard on the same button, if it's still there
function refocus(list, b) {
  if (document.activeElement && document.activeElement !== document.body) return;
  const n = $(`${list} button[data-act="${b.dataset.act}"][data-id="${b.dataset.id}"]`);
  if (n) n.focus();
}
function checkLine(el, r) {
  if (!el) return;
  if (!el.getAttribute("role")) el.setAttribute("role", r.ok === false ? "alert" : "status");   // read out, not only coloured
  const cls = "check " + (r.ok === true ? "ok" : r.ok === false ? "bad" : "wait");
  const text = (r.ok === true ? "✓ " : r.ok === false ? "✗ " : "") + r.message, adv = r.advanced ? "Advanced: " + r.advanced : "";
  if (el.className === cls && el.textContent === text + adv) return;   // a poll with no news isn't read out again
  el.className = cls; el.textContent = text;
  if (adv) { const s = document.createElement("span"); s.className = "adv-line"; s.style.display = "block"; s.textContent = adv; el.appendChild(s); }
}
async function testConn(id, el) {
  checkLine(el, {ok: null, message: "Testing… (asks the provider for its model list; uses no tokens)"});
  try { const r = await api("POST", `/api/connections/${id}/test`, {}); checkLine(el, r); return r; }
  catch (err) { checkLine(el, {ok: false, message: err.message}); return {ok: false}; }
}
// Polls until the agent's first request arrives. fresh = a token just issued: only requests from now on count.
function watchAgent(a, fresh, el) {
  clearInterval(checkTimer);
  let since = fresh ? null : 0;
  const tick = async () => {
    try {
      const r = await api("GET", `/api/agents/${a.id}/check?since=${since ?? 0}`);
      if (since === null) { since = r.now - 2; return tick(); }
      checkLine(el, r.seen ? r : {ok: null, message: "Waiting… " + r.message});
      const fix = el && el.parentElement && el.parentElement.querySelector("button.check-fix");
      if (fix) {
        fix.hidden = !(r.seen && r.limit); fix.dataset.limit = r.limit || "";
        fix.textContent = r.limit === "all" ? "Limits for all agents" : "Settings";
      }
      if (r.seen && r.ok) { clearInterval(checkTimer); checkTimer = null; }
    } catch (err) { checkLine(el, {ok: false, message: err.message}); }
  };
  tick(); checkTimer = setInterval(tick, 2000);
}

// the setup guide and Known limits open a tab: pushed again (or Escape), back to where you were (item 8)
function opensTab(key, v, sub, here) {
  if (here()) { const o = OPEN.find(x => x[0] === key); if (o) { shut(key, null); o[1](); } return; }
  const back = [view, view === "connections" ? ADD_SUB : view === "settings" ? SETTINGS_SUB : view === "limits" ? LIMITS_SUB : TEAM_SUB];
  AGENT_FILTER = null; AGENT_FOCUS = null; EVENT_FILTER = null; go(v, sub);
  shut(key, () => go(back[0], back[1]));
}
// no "Setup guide" button: the empty Dashboard's Step 1 / Step 2 guides a new user (the initech's review 8, note 1)
$("#known-limits").onclick = () => opensTab("known-limits", "settings", "known", () => view === "settings" && SETTINGS_SUB === "known");   // one onboarding path: Add an agent (initech, Nov 11 18:14)

// the daily check, disclosed in setup (decision B): the same choice as the Settings tab's card;
// shown at Add an agent's last step for the first agent (the old setup guide's last step, removed after the re-flight)
function updatesChoice() {
  const u = STATE.updates || {};
  const opt = (v, t) => `<option value="${v}"${(u.choice || "notify") === v ? " selected" : ""}>${t}</option>`;
  return `<h3>Updates and prices</h3>
    <p class="sub">Once a day Gorilla Warden downloads one small signed file from GitHub with new versions and current prices.
      It only downloads: nothing about you, your agents or your usage is ever sent. You can change it under Settings.</p>
    <label class="f">Daily check <select id="add-updates">${opt("auto", "Automatic")}${opt("notify", "Tell me")}${opt("off", "Don't check (you won't hear about fixes)")}</select></label>
    <div class="err" role="alert" id="add-updates-err"></div>`;
}

// ---------------------------------------------------------------- Add/Remove AI Agent (initech, Nov 10 flight notes 14-19)
// One guided flow on the tab itself, with the key step built in: 1 subscription or API key (the beginner explainer),
// 2 which program, 3 which provider key, 4 limits (default: stop the agent and warn me), 5 connect and check.
const ADD = {step: 1, how: null, program: null, conn: null, agent: null, token: null};
const ADD_PROGRAMS = [
  ["claude-code", "Claude Code", "anthropic", "claude-code"], ["codex", "Codex CLI", "openai", "codex"],
  ["app", "A Python app or script of your own", "", "my-app"], ["other", "Another program", "", ""]];
// where each provider's keys are made (note 17): prepay a small amount and turn auto-recharge off
const KEY_HOWTO = {anthropic: "console.anthropic.com (Settings, API keys; credits under Billing)",
  openai: "platform.openai.com (API keys; credits under Billing)", xai: "console.x.ai (API keys; credits under Billing)",
  gemini: "aistudio.google.com (Get API key)", google: "aistudio.google.com (Get API key)",
  openai_compatible: "your provider's website (OpenRouter: openrouter.ai, Keys); a server on this computer needs no key"};
// a subscription choice in a build without pass-through (the initech's review 7, notes 2 and 3)
const AWAITING = "Function Awaiting Providers' Approval";
function addStep(n, title) {
  // step 1 always (the initech's review 7, note 2: keep the page and both explanation boxes; in a build without subscription
  // pass-through its subscription choice is grayed, "Function Awaiting Providers' Approval")
  const skip = 0;
  const names = ["Subscription or API key?", "Which program?", "Which provider key?", "Limits", "Connect"].slice(skip);
  return `<ol class="steps" aria-label="Steps">${names.map((t, i) => `<li${i + 1 + skip === n ? ' aria-current="step"' : i + 1 + skip < n ? ' class="done"' : ""}>${i + 1} ${esc(t)}</li>`).join("")}</ol><h2>${esc(title)}</h2>`;
}
function addFlow(step) {
  if (step) ADD.step = step;
  clearInterval(checkTimer);
  const el = $("#add-flow"), sb = STATE.subscriptions || {}, back = `<button class="btn" id="add-back">Back</button>`;
  const choice = (id, title, text, extra = "") => `<button class="btn choice" id="${id}" ${extra}><b>${title}</b><span class="muted">${text}</span></button>`;
  if (ADD.step === 1) {
    el.innerHTML = addStep(1, "Before you start: subscription or API key?") + `
      <div class="grid two explain">
        <div><b>A subscription</b> (for example a Claude or ChatGPT plan) is a fixed monthly price. You don't see
          what each task uses, only that the plan is "draining fast".</div>
        <div><b>An API key</b> is pay as you go, with the actual numbers: every request has a token count and a price.
          Gorilla Warden turns those numbers into insight: what each agent spends, when, and where it stops.</div>
      </div>
      <div class="choices" style="margin-top:12px">
        ${choice("add-api", "My agent uses an API key", "Or I'll make one now. It's stored encrypted on this computer; the agent gets its own Gorilla Warden token.")}
        ${sb.available ? choice("add-sub", "My agent signs in with a subscription", "Passed through unchanged; Gorilla Warden never stores your sign-in.")
          : `<div>${choice("add-sub", "My agent signs in with a subscription", "", 'disabled aria-describedby="add-sub-wait"')}<p id="add-sub-wait" class="awaiting">${AWAITING}</p></div>`}
      </div>
      <div id="add-sub-note" class="hidden"></div>`;
    $("#add-api").onclick = () => { ADD.how = "api"; addFlow(2); };
    $("#add-sub").onclick = () => {
      if (!sb.available) return;
      const n = $("#add-sub-note"); n.classList.remove("hidden"); $("#add-sub").classList.add("picked");
      n.innerHTML = `<p class="noprice" role="note">⚠ ${esc(SUBS_RISK)}</p>
        <div class="row"><button class="btn primary" id="add-sub-on">${sb.on ? "Continue" : "Turn pass-through on and continue"}</button></div>
        <div class="check" role="status" id="add-sub-out"></div>`;
      $("#add-sub-on").onclick = async () => {
        try { if (!sb.on) STATE.subscriptions = await api("POST", "/api/subscriptions", {on: true}); renderSubs(); ADD.how = "sub"; addFlow(2); }
        catch (err) { checkLine($("#add-sub-out"), {ok: false, message: err.message}); }
      };
    };
  } else if (ADD.step === 2) {
    el.innerHTML = addStep(2, "Which program will use it?") + `<div class="choices">${ADD_PROGRAMS.map(([k, t]) =>
      choice("add-prog-" + k, esc(t), k === "app" ? "Something you or a developer wrote that talks to Anthropic or OpenAI." : k === "other" ? "Any program that lets you change the address it sends to." : "")).join("")}</div>
      <div class="row" style="margin-top:12px">${back}</div>`;
    ADD_PROGRAMS.forEach(([k]) => $("#add-prog-" + k).onclick = () => { ADD.program = k; addFlow(ADD.how === "sub" ? 4 : 3); });
    if ($("#add-back")) $("#add-back").onclick = () => addFlow(1);
  } else if (ADD.step === 3) {
    const prog = ADD_PROGRAMS.find(p => p[0] === ADD.program) || [], keys = STATE.connections.filter(c => c.kind === "api");
    const provs = Object.entries(STATE.providers).map(([k, v]) => `<option value="${esc(k)}"${k === prog[2] ? " selected" : ""}>${esc(v)}</option>`).join("");
    el.innerHTML = addStep(3, "Which provider key?") + `<p class="muted" style="margin:0 0 8px"><a href="#providers" data-go-providers>No key yet? Add a provider first.</a></p>` + (keys.length ? `
      <label class="f">Use a saved key <select id="add-key">${keys.map(c => `<option value="${c.id}"${c.id === ADD.conn ? " selected" : ""}>${esc(c.name)} ${esc(c.key_hint || "")}</option>`).join("")}
        <option value="new">Add a new key…</option></select></label>` : "") + `
      <form id="add-key-form" class="form${keys.length ? " hidden" : ""}">
        <label class="f">Provider <select name="provider" id="add-prov">${provs}</select></label>
        <p class="muted wide" id="add-howto" style="font-size:12.5px;margin:0"></p>
        <label class="f hidden" id="add-url-wrap">Address of the AI program on this computer (for example Ollama) <input type="text" name="base_url" placeholder="e.g. http://127.0.0.1:11434"><span class="adv-line">Advanced: Ollama's usual address is http://127.0.0.1:11434.</span></label>
        <label class="f">API key <input type="password" name="api_key" autocomplete="off" id="add-api-key"></label>
        <button class="btn primary" type="submit">Save and test</button>
      </form>
      <div class="check" role="status" id="add-check"></div>
      <div class="row" style="margin-top:12px">${back}<span class="spacer"></span><button class="btn primary${keys.length ? "" : " hidden"}" id="add-next">Next</button></div>`;
    const howto = () => {
      const p = $("#add-prov").value, local = !STATE.provider_urls[p];
      $("#add-url-wrap").classList.toggle("hidden", !local); $("#add-api-key").placeholder = local ? "leave empty for an AI running on this computer, such as Ollama" : "";
      $("#add-howto").textContent = `How to get a key: make one at ${KEY_HOWTO[p] || "your provider's website"}. Prepay a small amount and turn auto-recharge off, so a runaway can never spend more than you put in.`;
    };
    $("#add-prov").onchange = howto; howto();
    if ($("#add-key")) $("#add-key").onchange = () => {
      const isNew = $("#add-key").value === "new";
      $("#add-key-form").classList.toggle("hidden", !isNew); $("#add-next").classList.toggle("hidden", isNew); checkLine($("#add-check"), {ok: null, message: ""});
    };
    $("#add-back").onclick = () => addFlow(2);
    $("#add-next").onclick = () => {
      const v = $("#add-key") ? parseInt($("#add-key").value, 10) : NaN;
      if (Number.isInteger(v)) ADD.conn = v;
      if (!Number.isInteger(ADD.conn)) { checkLine($("#add-check"), {ok: false, message: "Choose a provider key first."}); return; }
      addFlow(4);
    };
    $("#add-key-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const d = Object.fromEntries(new FormData(e.target)), label = STATE.providers[d.provider];
      try {
        const taken = new Set(STATE.connections.map(c => c.name));
        let name = label, i = 2;
        while (taken.has(name)) name = `${label} (${i++})`;
        ADD.conn = (await api("POST", "/api/connections", {kind: "api", name, provider: d.provider, base_url: d.base_url, api_key: d.api_key})).id;
        e.target.api_key.value = "";
        await loadState();
        const r = await testConn(ADD.conn, $("#add-check"));
        // the list was drawn before this key existed: add it, or the choice would be empty and the agent keyless
        const sel = $("#add-key");
        if (sel) {
          if (![...sel.options].some(o => o.value === String(ADD.conn)))
            sel.insertBefore(new Option(name, String(ADD.conn)), sel.querySelector('option[value="new"]'));
          sel.value = String(ADD.conn);
        }
        $("#add-key-form").classList.add("hidden");
        $("#add-next").textContent = r.ok ? "Next" : "Next anyway (fix the key later on Add/Remove Provider)";
        $("#add-next").classList.remove("hidden");
      } catch (err) { checkLine($("#add-check"), {ok: false, message: err.message}); }
    });
  } else if (ADD.step === 4) {
    const own = ADD.how === "sub", prog = ADD_PROGRAMS.find(p => p[0] === ADD.program) || [];
    const taken = new Set(STATE.agents.map(a => a.name));
    let name = prog[3] || "", i = 2;
    while (name && taken.has(name)) name = `${prog[3]}-${i++}`;
    el.innerHTML = addStep(4, "Limits") + `
      <p class="sub">Runaway loops are always stopped. Choose what happens when the agent reaches its ${own ? "token limit" : "daily budget"}.${own ? " A subscription isn't billed per token, so its use is counted in tokens, not dollars." : ""}</p>
      <form id="add-agent-form" class="form">
        <label class="f">Agent name <input type="text" name="name" value="${esc(name)}" placeholder="e.g. claude-code" required></label>
        ${own ? `<label class="f">Daily token limit (empty = none) <input type="number" name="max_tokens_per_day" min="0" step="1000" placeholder="e.g. 20000000"></label>`
              : `<label class="f">Daily budget ($, empty = none) <input type="number" name="max_usd_per_day" min="0" step="0.01" value="20"></label>`}
        <label class="f">At the limit <select name="on_limit">${modeOptions("block")}</select></label>
        ${TOTAL_NOTE}
        ${LIMIT_NOTE}
        <p class="muted" style="font-size:12.5px">Limits for all agents together are on the Limits tab; this agent's other limits are in its Settings on Active AI Agents.</p>
        <button class="btn primary" type="submit">Add agent</button>
      </form>${LOOSEN_NOTE}
      <div class="err" role="alert" id="add-err"></div>
      <div class="row" style="margin-top:12px">${back}</div>`;
    $("#add-back").onclick = () => addFlow(own ? 2 : 3);
    watchTotalNote($("#add-agent-form"));
    $("#add-agent-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const d = Object.fromEntries(new FormData(e.target));
      try {
        const r = await api("POST", "/api/agents", {tenant: "default", team: "default", name: d.name.trim(),
          connection_id: own ? null : ADD.conn, settings: limitsFrom(d)});
        ADD.agent = r.id; ADD.token = r.token;
        await loadState(); addFlow(5);
      } catch (err) { $("#add-err").textContent = err.message; }
    });
  } else {
    const a = STATE.agents.find(x => x.id === ADD.agent);
    if (!a) return addFlow(1);
    const s = snippets(a, ADD.token), auto = autoConnect(a, "add-auto-out");
    el.innerHTML = addStep(5, `Connect ${qn(a.name)} to Gorilla Warden`) +
      (ADD.token && a.connection_id ? `<p><b>Copy the token now.</b> It is shown only once.</p>` : "") + auto +
      `<p class="sub">${esc(s.intro)}</p>` + connectSteps(s, ADD.program === "codex") + resultBlock(a, "add-agent-check") +
      // only where this build checks (the initech's 0.6.2 install test, note 11: "never checks" beside "Daily check:
      // Automatic"); a build without it has nothing to disclose, and Settings says so
      (STATE.agents.length === 1 && (STATE.updates || {}).available ? updatesChoice() : "") +
      `
      <div class="row" style="margin-top:12px"><span class="spacer"></span><button class="btn" id="add-another">Add another agent</button>
        <button class="btn primary" id="add-done">Done</button></div>`;
    ADD.token = null;    // shown once: going back to this step later doesn't show it again
    watchAgent(a, true, $("#add-agent-check"));
    if ($("#add-updates")) $("#add-updates").onchange = async (e) => {
      try { STATE.updates = await api("POST", "/api/updates", {choice: e.target.value}); renderUpdates(); $("#add-updates-err").textContent = ""; }
      catch (err) { $("#add-updates-err").textContent = err.message; }
    };
    el.querySelectorAll("[data-auto]").forEach(b => b.onclick = () => onboardAct("connect", b.dataset.auto, a.id, $("#add-auto-out")));
    $("#add-another").onclick = () => { Object.assign(ADD, {how: null, program: null, conn: null, agent: null}); addFlow(1); };
    $("#add-done").onclick = () => { Object.assign(ADD, {how: null, program: null, conn: null, agent: null}); addFlow(1); go("agents"); };
  }
}
$("#add-flow").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-copy]"); if (!b) return;
  navigator.clipboard?.writeText(b.dataset.copy).then(() => b.textContent = "Copied", () => b.textContent = "Select and copy");
});
// a deleted agent's address still passes on requests that carry the agent's own sign-in or key, as an agent name
// Gorilla Warden doesn't know: without this agent's limits; Disconnect refuses them
const DELETE_TEXT = "Its usage history stays, and its Gorilla Warden token stops working at once. If the agent signs in with its own account or key, its requests still go through, under Limits for all agents (the total, and the limits for unknown agent names) instead of these. ";
// Remove an agent: the same Delete as before, in its own place
function renderRemove() {
  const el = $("#remove-list");
  el.innerHTML = STATE.agents.length ? STATE.agents.map(a => `<div class="row" style="margin:6px 0"><b style="min-width:16em">${esc(a.display_name || a.name)}</b>
    <span class="muted">${esc(ownerName(a.tenant, a.name))}${a.last_ts ? " · last request " + esc(ago(a.last_ts)) : " · no requests yet"}</span><span class="spacer"></span>
    <button class="btn danger" data-act="del" data-id="${a.id}" aria-label="Remove agent ${esc(a.display_name || ownerName(a.tenant, a.name))}">Remove</button></div>`).join("")
    : `<p class="muted">No agents yet.</p>`;
}
$("#remove-list").addEventListener("click", async (e) => {
  const b = e.target.closest("button[data-act=del]"); if (!b) return;
  const a = STATE.agents.find(x => x.id === parseInt(b.dataset.id, 10)); if (!a) return;
  if (!await confirmDlg(`Remove ${ownerWords(a.tenant, a.name)}?`, DELETE_TEXT + "To stop it instead, use Disconnect on Active AI Agents.", "Remove")) return;
  try { await api("DELETE", `/api/agents/${a.id}`, {}); await loadState(); } catch (err) { await alertDlg(err.message); }
});

// ---------------------------------------------------------------- start
// Known limits before the Dashboard (the initech's review 8, note 2): at the first sign-in, right after the password is set,
// and again when an update changes them, with what changed. The server records when, the version and the items.
function knownItems() {
  const noSubs = document.body.classList.contains("no-subs");
  return $$("#known-card .known-list > li").filter(li => getComputedStyle(li).display !== "none").map(li => {
    const c = li.cloneNode(true);
    if (noSubs) for (const x of c.querySelectorAll(".subs-only")) x.parentNode.removeChild(x);
    return [c, c.textContent.replace(/\s+/g, " ").trim()];
  });
}
async function knownGate() {
  let rec;
  try { rec = (await api("GET", "/api/known-limits")).accepted; } catch (e) { return; }   // never locks anyone out
  if (!STATE) { try { await loadState(); } catch (e) { /* the list still shows */ } }
  const got = knownItems(), items = got.map(x => x[1]);
  if (rec && JSON.stringify(rec.items) === JSON.stringify(items)) return;
  const before = new Set(rec ? rec.items : []), removed = rec ? rec.items.filter(t => !items.includes(t)) : [];
  const list = $("#kg-list"); list.innerHTML = "";
  for (const [li, t] of got) {
    if (rec && !before.has(t)) { li.classList.add("kg-new"); li.insertAdjacentHTML("afterbegin", '<span class="kg-tag">New</span>'); }
    list.appendChild(li);
  }
  const ch = $("#kg-changed"), n = got.filter(x => !before.has(x[1])).length;
  ch.classList.toggle("hidden", !rec);
  if (rec) {
    $("#kg-sub").textContent = "The Known limits changed in this version. Please read them again.";
    ch.innerHTML = `Since you accepted them on ${esc(new Date(rec.ts * 1000).toLocaleDateString())}: ${n} new or changed (marked New)`
      + (removed.length ? `, ${removed.length} removed:<ul>${removed.map(t => `<li><s>${esc(t)}</s></li>`).join("")}</ul>` : ".");
  }
  $("#app").classList.add("hidden"); $("#known-gate").classList.remove("hidden"); $("#kg-ok").focus();
  document.title = "Known limits · Gorilla Warden";
  await new Promise(res => {
    $("#kg-ok").onclick = async () => {
      $("#kg-err").textContent = "";
      try { await api("POST", "/api/known-limits/accept", {items}); $("#known-gate").classList.add("hidden"); res(); }
      catch (err) { $("#kg-err").textContent = err.message; }
    };
  });
}
async function start() {
  let s;
  try { s = await api("GET", "/api/session"); }
  catch (e) { offline(true); setTimeout(start, 3000); return; }   // not a blank page: say so, and retry
  if (!s.signed_in) return showAuth(s.setup_needed, s.setup_hint, s.setup_by_dialog);
  $("#auth").classList.add("hidden");
  await knownGate();          // Known limits first, until accepted (the initech's review 8, note 2)
  $("#app").classList.remove("hidden");
  // a link straight to a tab or the report (the 403 message's #connections, the tray's #report)
  // and the tray's or a pop-up's link to one alert (#alert/<id>)
  const want = location.hash.slice(1), alertId = (/^alert\/(\d+)$/.exec(want) || [])[1];
  if (["dashboard", "agents", "connections"].includes(want)) view = want;
  await loadState(); go(view);
  if (alertId) showAlert(alertId);
  else if (want === "fleet") { ackLight(); showFleet(); }      // the tray's link while only fleet entries light it
  else ackLight();             // opening the dashboard acknowledges the caution light
  if (want === "report") $("#report").click();
  // first run: Add/Remove Provider, Step 1 (the initech's 0.6.2 install test, note 5: a new user has no provider key yet)
  else if (!STATE.connections.length && !STATE.agents.length && !want) go("providers");
  if (want) history.replaceState(null, "", location.pathname);
  await poll(); clearInterval(timer); timer = setInterval(poll, 2500);
  flowStart();
}
start();
