/* Behavioural test for src/nginx_console/static/app.js, run by tests/app/test_dialogs_js.py.
 *
 *   node tests/app/dialogs.test.mjs
 *
 * There is no browser and no jsdom here: a ~120-line DOM shim is enough to answer the only
 * question that matters, "does clicking this button close that dialog", and it runs the real
 * app.js source rather than a copy. The fixture deliberately has **no #log element**, because
 * that is the page shape where a top-level `return` in app.js used to skip the whole dialog
 * wiring and leave the close buttons dead.
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const here = dirname(fileURLToPath(import.meta.url));
const APP_JS = join(here, "..", "..", "src", "nginx_console", "static", "app.js");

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
  get open() { return "open" in this.attrs; }
  set open(value) { if (value) { this.attrs.open = ""; } else { delete this.attrs.open; } }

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

const window = { location, history, document, EventSource: undefined, setTimeout: (fn) => fn() };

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

/* ---------- run the real app.js ---------- */

vm.runInNewContext(readFileSync(APP_JS, "utf8"), { window, document, console });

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

if (failures) {
  console.log("\ndialogs: " + failures + " check(s) failed");
  process.exit(1);
}
console.log("\ndialogs: ok");
