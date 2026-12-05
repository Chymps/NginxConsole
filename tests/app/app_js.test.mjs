/* Behavioural test for src/nginx_console/static/app.js, run by tests/app/test_app_js.py.
 *
 *   node tests/app/app_js.test.mjs
 *
 * There is no browser and no jsdom here: a ~120-line DOM shim is enough to answer the two
 * questions that matter — "does clicking this button close that dialog" and "does the domains
 * filter narrow the table without a reload" — and it runs the real app.js source rather than a
 * copy. The fixture deliberately has **no #log element**, because that is the page shape where
 * a top-level `return` in app.js used to skip the whole dialog wiring and leave the close
 * buttons dead.
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const here = dirname(fileURLToPath(import.meta.url));
/* The page loads these three everywhere and domains.js on the overview; running all four in one
   context is what the overview page does. APP_JS points the whole run at a single file instead,
   which is how these checks are proved to fail on the code before a fix. */
const JS_DIR = join(here, "..", "..", "src", "nginx_console", "static", "js");
const MODULES = process.env.APP_JS
  ? [process.env.APP_JS]
  : ["switcher.js", "joblog.js", "dialogs.js", "domains.js", "preview.js", "otp.js", "copy.js",
   "shares.js"]
      .map((name) => join(JS_DIR, name));

let failures = 0;

function check(label, ok, detail) {
  if (ok) {
    console.log("  ok    " + label);
    return;
  }
  failures += 1;
  console.log("  FAIL  " + label + (detail ? "\n        " + detail : ""));
}

/* ---------- selectors: only what app.js and this fixture use ---------- */

function matchesSimple(el, sel) {
  const parts = sel.trim().match(/(^[a-zA-Z][\w-]*)|(#[^.#\[\]\s]+)|(\.[^.#\[\]\s]+)|(\[[^\]]+\])/g);
  if (!parts) {
    return false;
  }
  for (const part of parts) {
    if (part[0] === "#") {
      if (el.id !== part.slice(1)) {
        return false;
      }
    } else if (part[0] === ".") {
      const want = part.slice(1);
      if (!(" " + el.className + " ").includes(" " + want + " ")) {
        return false;
      }
    } else if (part[0] === "[") {
      const inner = part.slice(1, -1);
      const eq = inner.indexOf("=");
      if (eq < 0) {
        if (!el.hasAttribute(inner.trim())) {
          return false;
        }
      } else {
        const name = inner.slice(0, eq).trim();
        const value = inner.slice(eq + 1).trim().replace(/^["']|["']$/g, "");
        if (el.getAttribute(name) !== value) {
          return false;
        }
      }
    } else if (el.tagName !== part.toUpperCase()) {
      return false;
    }
  }
  return true;
}

function matchesOne(el, rawSel) {
  let sel = rawSel.trim();
  let negated = null;
  const not = sel.match(/:not\(([^)]*)\)/);
  if (not) {
    sel = sel.replace(not[0], "");
    negated = not[1];
  }
  if (!matchesSimple(el, sel)) {
    return false;
  }
  return negated ? !matchesSimple(el, negated) : true;
}

/* ---------- the shim ---------- */

const ALL = [];

class El {
  constructor(tag, attrs = {}) {
    this.tagName = tag.toUpperCase();
    this.attrs = {};
    for (const [key, value] of Object.entries(attrs)) {
      this.attrs[key.toLowerCase()] = String(value);
    }
    this.children = [];
    this.parent = null;
    this.listeners = {};
    this.style = {};
    this.dataset = {};
    this.focused = 0;
    ALL.push(this);
  }

  get id() { return this.attrs.id || ""; }
  get className() { return this.attrs.class || ""; }
  /* A minimal classList: enough for `toggle`, which is how the real DOM is used here. */
  get classList() {
    const el = this;
    return {
      toggle(name, on) {
        const current = (el.attrs.class || "").split(/\s+/).filter(Boolean);
        const has = current.indexOf(name) >= 0;
        const want = on === undefined ? !has : Boolean(on);
        if (want && !has) { current.push(name); }
        if (!want && has) { current.splice(current.indexOf(name), 1); }
        el.attrs.class = current.join(" ");
      },
      contains(name) { return (el.attrs.class || "").split(/\s+/).indexOf(name) >= 0; },
    };
  }
  get open() { return "open" in this.attrs; }
  set open(value) { if (value) { this.attrs.open = ""; } else { delete this.attrs.open; } }
  /* `hidden` is a boolean property in the DOM, not a string; fixtures rely on both directions. */
  get hidden() { return "hidden" in this.attrs; }
  set hidden(value) { if (value) { this.attrs.hidden = ""; } else { delete this.attrs.hidden; } }

  hasAttribute(name) { return name.toLowerCase() in this.attrs; }
  getAttribute(name) { const key = name.toLowerCase(); return key in this.attrs ? this.attrs[key] : null; }
  setAttribute(name, value) { this.attrs[name.toLowerCase()] = String(value); }
  removeAttribute(name) { delete this.attrs[name.toLowerCase()]; }

  append(...nodes) {
    for (const node of nodes) {
      node.parent = this;
      this.children.push(node);
    }
    return this;
  }

  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }

  contains(node) {
    for (let walk = node; walk; walk = walk.parent) {
      if (walk === this) { return true; }
    }
    return false;
  }

  matches(sel) { return sel.split(",").some((part) => matchesOne(this, part)); }

  closest(sel) {
    for (let walk = this; walk; walk = walk.parent) {
      if (typeof walk.matches === "function" && walk.matches(sel)) { return walk; }
    }
    return null;
  }

  querySelectorAll(sel) {
    return ALL.filter((el) => el !== this && this.contains(el) && matchesOne(el, sel));
  }

  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }

  focus() { this.focused += 1; }

  getBoundingClientRect() { return { left: 100, right: 500, top: 100, bottom: 400 }; }

  click(clientX = 300, clientY = 300) { return fire(this, "click", { clientX, clientY }); }
}

class DialogEl extends El {
  constructor(attrs) {
    super("dialog", attrs);
    this.modal = false;
    this.showModalCalls = 0;
    this.closeCalls = 0;
  }

  showModal() {
    this.showModalCalls += 1;
    this.modal = true;
    this.open = true;
  }

  close() {
    this.closeCalls += 1;
    const wasOpen = this.open;
    this.open = false;
    this.modal = false;
    if (wasOpen) { fire(this, "close"); }
  }
}

function fire(target, type, extra = {}) {
  const event = {
    type,
    target,
    defaultPrevented: false,
    preventDefault() { this.defaultPrevented = true; },
    stopPropagation() {},
    ...extra,
  };
  for (let node = target; node; node = node.parent) {
    const handlers = (node.listeners || {})[type];
    if (handlers) {
      for (const fn of handlers.slice()) { fn.call(node, event); }
    }
  }
  return event;
}

const location = { pathname: "/sites/app.planckly.com", search: "?rename=app.planckly.com", hash: "" };

const history = {
  replaceState(_state, _title, url) {
    const hashAt = url.indexOf("#");
    const hash = hashAt < 0 ? "" : url.slice(hashAt);
    const rest = hashAt < 0 ? url : url.slice(0, hashAt);
    const queryAt = rest.indexOf("?");
    location.pathname = queryAt < 0 ? rest : rest.slice(0, queryAt);
    location.search = queryAt < 0 ? "" : rest.slice(queryAt);
    location.hash = hash;
  },
};

const document = {
  activeElement: { tagName: "BODY" },
  listeners: {},
  getElementById(id) { return ALL.find((el) => el.id === id) || null; },
  querySelectorAll(sel) { return ALL.filter((el) => matchesOne(el, sel)); },
  querySelector(sel) { return ALL.find((el) => matchesOne(el, sel)) || null; },
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); },
};

const timeouts = [];
const copied = [];
const window = { location, history, document, EventSource: undefined,
  setTimeout: (fn) => { timeouts.push(fn); return timeouts.length; } };

/* ---------- the fixtures: a site page, with dialogs and no #log ---------- */

const renameX = new El("button", { class: "dialog-x", "data-close": "", type: "button" });
const renameFootClose = new El("button", { class: "button", "data-close": "", type: "button" });
const renameDialog = new DialogEl({ id: "rename-app-planckly-com", open: "" }).append(
  new El("div", { class: "dialog-head" }).append(new El("h2"), renameX),
  new El("div", { class: "dialog-body" }),
  new El("div", { class: "dialog-foot" }).append(renameFootClose),
);

const issueX = new El("button", { class: "dialog-x", "data-close": "", type: "button" });
const issueFootCancel = new El("button", { class: "button ghost", "data-close": "", type: "button" });
const issueDialog = new DialogEl({ id: "issue-shop" }).append(
  new El("form", { method: "post" }).append(
    new El("div", { class: "dialog-head" }).append(new El("h2"), issueX),
    new El("div", { class: "dialog-foot" }).append(issueFootCancel),
  ),
);

const addBlockDialog = new DialogEl({ id: "add-block-dialog" }).append(
  new El("div", { class: "dialog-head" }).append(new El("button", { class: "dialog-x", "data-close": "" })),
  new El("div", { class: "dialog-body" }),
);
const addBlockOpener = new El("a", { class: "button", href: "/sites/x?addblock=1", "data-dialog": "add-block-dialog" });

/* ---------- the overview's domains table: 20 rows, all rendered ---------- */

const domainInput = new El("input", { id: "domain-filter", name: "domain" });
const domainForm = new El("form", { id: "domain-filter-form", method: "get" }).append(domainInput);
const domainCount = new El("p", { id: "domain-count" });
const domainsBody = new El("tbody", { id: "domains-body" });
const domainRows = [];
for (let i = 0; i < 20; i += 1) {
  const name = "host" + i + ".planckly.com";
  const row = new El("tr", { "data-search": name + " app.planckly.com dev app.planckly.com" });
  row.append(new El("td", { class: "mono" }), new El("td"), new El("td"));
  domainsBody.append(row);
  domainRows.push(row);
}

function visibleRows() {
  return domainRows.filter((row) => row.hidden !== true).length;
}

/* ---------- the preview timeline: three steps, the middle one needs the user ---------- */

const timeline = new El("ol", { class: "timeline" });
const timelineSteps = [];
for (let i = 0; i < 3; i += 1) {
  const step = new El("li", { class: "step " + (i === 1 ? "user waiting" : "auto done") });
  const head = new El("button", { class: "step-head", type: "button" });
  const body = new El("div", { class: "step-body" });
  step.append(head, body);
  timeline.append(step);
  timelineSteps.push({ step: step, head: head, body: body });
}

/* ---------- a second timeline: nothing waits on the user, one step left to run ---------- */

const timeline2 = new El("ol", { class: "timeline" });
const timeline2Steps = [];
for (const cls of ["step auto done", "step auto pending"]) {
  const step = new El("li", { class: cls });
  const head = new El("button", { class: "step-head", type: "button" });
  const body = new El("div", { class: "step-body" });
  step.append(head, body);
  timeline2.append(step);
  timeline2Steps.push({ step: step, head: head, body: body });
}

/* ---------- a third timeline: the chain stopped, and the failed step is not the first ---------- */

const timeline3 = new El("ol", { class: "timeline" });
const timeline3Steps = [];
for (const cls of ["step auto done", "step auto done", "step auto failed",
                   "step auto skipped"]) {
  const step = new El("li", { class: cls });
  const head = new El("button", { class: "step-head", type: "button" });
  const body = new El("div", { class: "step-body" });
  step.append(head, body);
  timeline3.append(step);
  timeline3Steps.push({ step: step, head: head, body: body });
}

/* ---------- two blocks that share a certificate ---------- */

const shareCards = [];
for (const name of ["chat2.planckly.com", "captcha.planckly.com", "other.planckly.com"]) {
  const card = new El("article", { class: "blockcard", "data-block": name });
  card.append(new El("span", { class: "blockname" }));
  shareCards.push(card);
}
const sharedCards = new El("div", { class: "cards" }).append(...shareCards);
const shareLink = new El("span", { class: "share-link",
  "data-shares": "captcha.planckly.com|other.planckly.com" });

/* ---------- a form that asks for a one-time code ---------- */

const otpInput = new El("input", { name: "totp", type: "text" });
const otpSubmit = new El("button", { class: "button primary", type: "submit" });
const otpNote = new El("p", { class: "hint otp-note", hidden: "" });
const otpForm = new El("form", { method: "post", action: "/sites/new" })
  .append(otpInput, otpNote, otpSubmit);

/* ---------- a DNS record with its copy button ---------- */

const copyButton = new El("button", { class: "button ghost", type: "button",
  "data-copy": "_acme-challenge.demo.planckly.com CNAME demo.auth.acme-dns.io" });
copyButton.textContent = "Copy";
const records = new El("div", { class: "records" }).append(copyButton);

/* ---------- run the real modules, in the order the pages load them ---------- */

const context = vm.createContext({
  window, document, console,
  navigator: { clipboard: { writeText: (text) => { copied.push(text); return Promise.resolve(); } } },
});
for (const file of MODULES) {
  vm.runInContext(readFileSync(file, "utf8"), context, { filename: file });
}

/* ---------- the assertions ---------- */

check(
  "the fixture has no #log element (the page shape that used to break every dialog)",
  document.getElementById("log") === null,
);

check(
  "a dialog the server rendered open is promoted to a real modal",
  renameDialog.open === true && renameDialog.modal === true,
  "open=" + renameDialog.open + " modal=" + renameDialog.modal,
);
check(
  "…promoted once, not stacked",
  renameDialog.showModalCalls === 1,
  "showModal called " + renameDialog.showModalCalls + " time(s)",
);

renameX.click();
check("the × in the dialog header closes the dialog", renameDialog.open === false);
check(
  "…and closing drops the ?rename= parameter from the URL",
  location.search === "",
  "search is still " + JSON.stringify(location.search),
);

const opened = addBlockOpener.click();
check(
  "a [data-dialog] trigger opens its dialog as a modal",
  addBlockDialog.open === true && addBlockDialog.modal === true,
);
check("…and the link does not navigate away", opened.defaultPrevented === true);

issueDialog.showModal();
const cancel = issueFootCancel.click();
check("the cancel button in the footer closes its dialog", issueDialog.open === false);
check("…without letting the button submit the form", cancel.defaultPrevented === true);
const xInForm = issueX.click();
check("the × inside a <form> closes the dialog too", issueDialog.open === false);

addBlockDialog.click(700, 700);
check("a click outside the dialog box closes it (backdrop)", addBlockDialog.open === false);

addBlockDialog.showModal();
addBlockDialog.querySelector("div").click(300, 300);
check("a click inside the dialog box leaves it open", addBlockDialog.open === true);

renameDialog.showModal();
location.search = "?site=promocue&rename=app.planckly.com";
renameFootClose.click();
check(
  "closing keeps the other query parameters",
  location.search === "?site=promocue",
  "search is now " + JSON.stringify(location.search),
);
check("the footer close button closes the dialog", renameDialog.open === false);

/* ---------- the domains table ---------- */

check(
  "the domains table shows 15 of 20 rows on load",
  visibleRows() === 15,
  "visible: " + visibleRows(),
);
check(
  "…and the count says how many there are in total",
  domainCount.textContent === "showing the first 15 of 20 domains — filter to narrow it",
  JSON.stringify(domainCount.textContent),
);

domainInput.value = "host1";
const typed = fire(domainInput, "input");
check(
  "typing filters the rows without touching the page",
  visibleRows() === 11,
  "visible: " + visibleRows(),
);
check(
  "…and the count reports the matches and the total",
  domainCount.textContent === "11 of 20 domains match \u201chost1\u201d",
  JSON.stringify(domainCount.textContent),
);
check("…and typing never submits the form", typed.defaultPrevented === false);

const submitted = fire(domainForm, "submit");
check("pressing Enter in the filter does not reload the page", submitted.defaultPrevented === true);

domainInput.value = "nothing-matches";
fire(domainInput, "input");
check("a filter that matches nothing hides every row", visibleRows() === 0);
check(
  "…and says so instead of showing an empty table",
  domainCount.textContent === "\u201cnothing-matches\u201d matches no domain",
  JSON.stringify(domainCount.textContent),
);

domainInput.value = "";
fire(domainInput, "input");
check("clearing the filter brings the first 15 rows back", visibleRows() === 15);

domainInput.value = "dev";
fire(domainInput, "input");
check(
  "the filter also matches the host column, and still pages at 15",
  visibleRows() === 15 && domainCount.textContent === "showing the first 15 of 20 matches — narrow the filter",
  JSON.stringify(domainCount.textContent),
);

/* ---------- the preview timeline ---------- */

check("the step that needs the user is the one opened on load",
  timelineSteps[1].body.hidden !== true, "manual step body hidden");
check("…and the others start collapsed",
  timelineSteps[0].body.hidden === true && timelineSteps[2].body.hidden === true);
check("…and the open step is marked for styling",
  timelineSteps[1].step.getAttribute("data-open") === "1",
  "data-open=" + timelineSteps[1].step.getAttribute("data-open"));

timelineSteps[2].head.click();
check("clicking a step opens its details",
  timelineSteps[2].body.hidden !== true && timelineSteps[1].body.hidden === true);
check("…and the list records that it is scripted",
  timeline.getAttribute("data-js") === "1");

check("with nothing waiting, the first unfinished step is the one opened",
  timeline2Steps[1].body.hidden !== true && timeline2Steps[0].body.hidden === true,
  JSON.stringify([timeline2Steps[0].body.hidden, timeline2Steps[1].body.hidden]));

check("a chain that stopped opens the step that failed, not the first step",
  timeline3Steps[2].body.hidden !== true && timeline3Steps[0].body.hidden === true,
  JSON.stringify(timeline3Steps.map((s) => s.body.hidden)));
check("…so its reason is on screen, and the step after it is collapsed",
  timeline3Steps[3].body.hidden === true);

/* ---------- the one-time code gate ---------- */

check("a form that asks for a code starts with its button disabled", otpSubmit.disabled === true);

otpInput.value = "12345";
fire(otpInput, "input");
check("…five digits is not enough", otpSubmit.disabled === true);

otpInput.value = "594 046";
fire(otpInput, "input");
check("…a code pasted with a space counts as six digits", otpSubmit.disabled === false,
  JSON.stringify(otpInput.value));
check("…and the note stays quiet for a real code", otpNote.hidden === true);

fire(otpForm, "submit");
check("…and it is submitted without the space", otpInput.value === "594046",
  JSON.stringify(otpInput.value));

otpInput.value = "JBSWY3DPEHPK3PXP";
fire(otpInput, "input");
check("…the secret is not a code: the button stays disabled", otpSubmit.disabled === true);
check("…and the page says why instead of silently ignoring it", otpNote.hidden === false);

otpInput.value = "594046";
fire(otpInput, "input");
check("…typing a real code enables it again", otpSubmit.disabled === false);

otpInput.value = "";
fire(otpInput, "input");
check("…clearing the field disables the button again", otpSubmit.disabled === true);

otpInput.value = "59-40-46";
fire(otpInput, "input");
check("…dashes are fine too", otpSubmit.disabled === false);

/* ---------- hovering the shared-certificate link ---------- */

check("hovering a share link highlights the blocks that share the certificate",
  (fire(shareLink, "mouseenter"), shareCards[1].className.includes("highlight")
   && shareCards[2].className.includes("highlight")));
check("…and not the block it belongs to", !shareCards[0].className.includes("highlight"),
  JSON.stringify(shareCards[0].className));
fire(shareLink, "mouseleave");
check("…and leaving clears them again",
  !shareCards[1].className.includes("highlight")
  && !shareCards[2].className.includes("highlight"));

/* ---------- the copy button ---------- */

copyButton.click();
check("a copy button copies exactly its record",
  copied.length === 1 && copied[0] === "_acme-challenge.demo.planckly.com CNAME demo.auth.acme-dns.io",
  JSON.stringify(copied));
check("…and says so on the button", copyButton.textContent === "Copied",
  JSON.stringify(copyButton.textContent));

if (failures) {
  console.log("\napp.js: " + failures + " check(s) failed");
  process.exit(1);
}
console.log("\napp.js: ok");
