/* flowrec recorder — passive capture, isolated world.
 *
 * Contract with the daemon (flowrec/recorder.py):
 *   __flowrec_drain()  -> JSON array of events, queue emptied
 *   __flowrec_state()  -> JSON StateView of the current page
 *   __flowrec_flush()  -> force the in-memory queue into sessionStorage
 *
 * Nothing here calls preventDefault, stopPropagation, or blocks the page.
 * Every listener is passive and registered in capture phase, so the state we
 * read is genuinely the state *before* the site's own handler ran.
 *
 * Every event is also mirrored into sessionStorage under a random key so that
 * a same-origin navigation cannot destroy an event that was pushed milliseconds
 * before the unload. The daemon drains both sources and de-duplicates on `id`.
 */
(() => {
  if (window.__flowrec_ready) return;
  window.__flowrec_ready = true;

  const KEY = "__flowrec_q";
  const LIMIT = 4000;
  let local = 0;

  const store = (() => {
    try {
      if (window.sessionStorage) {
        window.sessionStorage.setItem("__flowrec_probe", "1");
        window.sessionStorage.removeItem("__flowrec_probe");
        return window.sessionStorage;
      }
    } catch (e) { /* sandboxed or blocked */ }
    return null;
  })();

  const readStored = () => {
    if (!store) return [];
    try {
      const raw = store.getItem(KEY);
      return raw ? JSON.parse(raw) : [];
    } catch (e) { return []; }
  };
  const writeStored = (items) => {
    if (!store) return;
    try {
      // Keep the tail: never lose the most recent events to a quota error.
      let out = items.slice(-LIMIT);
      for (let i = 0; i < 6 && out.length; i++) {
        try {
          store.setItem(KEY, JSON.stringify(out));
          return;
        } catch (e) {
          out = out.slice(Math.ceil(out.length / 2));
        }
      }
      store.removeItem(KEY);
    } catch (e) { /* ignore */ }
  };

  const queue = readStored();
  const seen = new Set(queue.map((e) => e.id));

  const nextId = () => {
    local += 1;
    return `${Date.now().toString(36)}-${local.toString(36)}-${Math.random()
      .toString(36).slice(2, 7)}`;
  };

  const push = (kind, obj) => {
    let ev;
    try {
      ev = Object.assign({ kind, ts: Date.now(), id: nextId() }, obj || {});
      queue.push(ev);
      seen.add(ev.id);
      if (queue.length > LIMIT * 2) queue.splice(0, queue.length - LIMIT);
      writeStored(queue);
    } catch (e) { /* a recorder must never break the page */ }
    return ev;
  };

  // ------------------------------------------------------- notes: the bridge
  //
  // The annotation panel runs in the page's MAIN world (it must receive the
  // keyboard). This recorder runs in an ISOLATED world, where the panel's JS
  // objects do not exist — `window.__flowrec_note` from the panel would be a
  // different, undefined object. The two worlds *do* share the DOM, so the note
  // is left on an attribute of <html> and collected by the next drain.
  //
  // Two carriers, because a note written just before a form submit would
  // otherwise die with the document: the DOM attribute covers the live page,
  // sessionStorage covers the navigation. Notes are de-duplicated on `ts`.
  const NOTES_ATTR = "data-flowrec-notes";
  const NOTES_KEY = "__flowrec_notes";

  const readNotes = () => {
    /* Reads notes from both carriers and clears the *DOM attribute* only.
     *
     * sessionStorage is left populated on purpose: if the document is torn down
     * before the daemon drains (the usual case right after a form note), the
     * note must still be there on the next page. Notes carry a `ts`, so
     * re-reading them is idempotent — the compiler keeps the last one.
     */
    const out = [];
    const seenTs = new Set();
    const take = (raw) => {
      if (!raw) return;
      let items;
      try { items = JSON.parse(raw); } catch (e) { return; }
      if (!Array.isArray(items)) return;
      items.forEach((item) => {
        if (!item || !item.text) return;
        const key = item.ts || 0;
        if (seenTs.has(key)) return;
        seenTs.add(key);
        out.push(item);
      });
    };
    try {
      take(store ? store.getItem(NOTES_KEY) : null);
    } catch (e) { /* ignore */ }
    try {
      take(document.documentElement.getAttribute(NOTES_ATTR));
      document.documentElement.removeAttribute(NOTES_ATTR);
    } catch (e) { /* ignore */ }
    return out;
  };

  const collectNotes = () => {
    const out = [];
    readNotes().forEach((item) => {
      let d = null;
      try {
        const el = item.sel ? document.querySelector(item.sel)
                            : document.activeElement;
        d = el && el.nodeType === 1 ? window.__flowrec_describe(el) : null;
      } catch (e) { d = null; }
      out.push({
        kind: "note",
        text: String(item.text).slice(0, 2000),
        mode: item.mode || "step",
        target: d,
        url: location.href,
        ts: item.ts || Date.now(),
      });
    });
    return out;
  };

  window.__flowrec_drain = () => {
    /* Returns everything not yet confirmed, and clears the in-memory queue.
     *
     * sessionStorage is deliberately NOT cleared here. The previous document's
     * world can be destroyed faster than the daemon drains it (a form submit
     * navigates in milliseconds), so the only durable carrier is storage. The
     * daemon de-duplicates on `id`, which makes re-delivering an event harmless
     * and makes losing one impossible — the trade is a little redundant traffic
     * for a trace that cannot lose its last click.
     */
    try {
      const out = queue.splice(0, queue.length);
      const stored = store ? readStored() : [];
      const byId = new Map();
      stored.forEach((e) => { if (e && e.id) byId.set(e.id, e); });
      out.forEach((e) => { if (e && e.id) byId.set(e.id, e); });
      const merged = Array.from(byId.values());
      writeStored(merged);
      return JSON.stringify(out.concat(collectNotes()));
    } catch (e) { return "[]"; }
  };

  window.__flowrec_flush = () => {
    try { writeStored(queue); return queue.length; } catch (e) { return -1; }
  };

  // ---------------------------------------------------------------- identity

  const TESTID_ATTRS = ["data-testid", "data-cy", "data-test", "data-qa",
                        "data-test-id", "data-automation-id"];

  const cssEscape = (v) => {
    if (window.CSS && window.CSS.escape) return window.CSS.escape(v);
    return String(v).replace(/[^a-zA-Z0-9_-]/g, (c) => `\\${c}`);
  };

  const visible = (el) => {
    try {
      if (!el || !el.getBoundingClientRect) return false;
      const r = el.getBoundingClientRect();
      if (r.width === 0 && r.height === 0) return false;
      const s = getComputedStyle(el);
      if (!s) return false;
      if (s.visibility === "hidden" || s.display === "none") return false;
      if (parseFloat(s.opacity || "1") === 0) return false;
      return true;
    } catch (e) { return false; }
  };

  const labelOf = (el) => {
    try {
      if (!el) return "";
      const aria = el.getAttribute && el.getAttribute("aria-label");
      if (aria) return aria.trim().slice(0, 120);
      const by = el.getAttribute && el.getAttribute("aria-labelledby");
      if (by) {
        const txt = by.split(/\s+/).map((id) => {
          const n = document.getElementById(id);
          return n ? n.textContent : "";
        }).join(" ").trim();
        if (txt) return txt.slice(0, 120);
      }
      if (el.id) {
        try {
          const lab = document.querySelector(`label[for="${cssEscape(el.id)}"]`);
          if (lab && lab.textContent) return lab.textContent.trim().slice(0, 120);
        } catch (e) { /* ignore */ }
      }
      const wrap = el.closest && el.closest("label");
      if (wrap && wrap.textContent) return wrap.textContent.trim().slice(0, 120);
      let prev = el.previousElementSibling;
      for (let i = 0; prev && i < 3; i += 1, prev = prev.previousElementSibling) {
        if (prev.tagName === "LABEL" && prev.textContent) {
          return prev.textContent.trim().slice(0, 120);
        }
      }
      const ph = el.getAttribute && el.getAttribute("placeholder");
      if (ph) return ph.trim().slice(0, 120);
      return "";
    } catch (e) { return ""; }
  };

  const sectionOf = (el) => {
    try {
      if (!el || !el.closest) return null;
      const fs = el.closest("fieldset");
      if (fs) {
        const lg = fs.querySelector("legend");
        if (lg && lg.textContent.trim()) return lg.textContent.trim().slice(0, 120);
      }
      let node = el;
      for (let i = 0; node && i < 8; i += 1, node = node.parentElement) {
        const h = node.previousElementSibling;
        if (h && /^H[1-6]$/.test(h.tagName) && h.textContent.trim()) {
          return h.textContent.trim().slice(0, 120);
        }
        const inner = node.querySelector && node.querySelector("h1,h2,h3,h4");
        if (inner && inner.textContent.trim()) {
          return inner.textContent.trim().slice(0, 120);
        }
      }
      return null;
    } catch (e) { return null; }
  };

  const shortText = (el) => {
    try {
      if (!el) return "";
      const t = (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim();
      return t.slice(0, 90);
    } catch (e) { return ""; }
  };

  // Build a CSS path. `scoped` stops at the nearest ancestor carrying a stable
  // attribute; `bare` walks all the way to <html> as a last resort.
  const pathTo = (el, scoped) => {
    const parts = [];
    let node = el;
    let depth = 0;
    while (node && node.nodeType === 1 && node !== document.documentElement) {
      if (scoped && depth > 0) {
        const id = node.getAttribute && node.getAttribute("id");
        if (id && /^[A-Za-z][\w-]*$/.test(id) && document.querySelectorAll(`#${cssEscape(id)}`).length === 1) {
          parts.unshift(`#${cssEscape(id)}`);
          return parts.join(" > ");
        }
        for (const attr of TESTID_ATTRS) {
          const v = node.getAttribute && node.getAttribute(attr);
          if (v) {
            const sel = `[${attr}="${v.replace(/"/g, '\\"')}"]`;
            if (document.querySelectorAll(sel).length === 1) {
              parts.unshift(sel);
              return parts.join(" > ");
            }
          }
        }
      }
      const parent = node.parentElement;
      const tag = node.tagName.toLowerCase();
      if (!parent) {
        parts.unshift(tag);
        break;
      }
      const same = Array.from(parent.children).filter((c) => c.tagName === node.tagName);
      parts.unshift(same.length > 1 ? `${tag}:nth-of-type(${same.indexOf(node) + 1})` : tag);
      node = parent;
      depth += 1;
      if (depth > 14) break;
    }
    return parts.join(" > ");
  };

  const unique = (sel) => {
    try { return sel && document.querySelectorAll(sel).length === 1; }
    catch (e) { return false; }
  };

  window.__flowrec_describe = (el) => {
    try {
      if (!el || el.nodeType !== 1) return null;
      const attr = (n) => (el.getAttribute ? el.getAttribute(n) : null);
      const testid = TESTID_ATTRS.map((a) => [a, attr(a)]).find(([, v]) => v) || [null, null];
      const css = pathTo(el, true);
      const bare = pathTo(el, false);
      const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
      const out = {
        tag: el.tagName ? el.tagName.toLowerCase() : null,
        id: attr("id") || null,
        name: attr("name") || null,
        type: attr("type") || null,
        role: attr("role") || null,
        testid: testid[1] || null,
        testid_attr: testid[0] || null,
        aria: attr("aria-label") || null,
        title: attr("title") || null,
        href: attr("href") || null,
        alt: attr("alt") || null,
        placeholder: attr("placeholder") || null,
        autocomplete: attr("autocomplete") || null,
        label: labelOf(el) || null,
        section: sectionOf(el),
        text: shortText(el),
        css: css || null,
        css_unique: unique(css),
        bare: bare || null,
        bare_unique: unique(bare),
        visible: visible(el),
        disabled: !!(el.disabled || attr("aria-disabled") === "true"),
        readonly: !!el.readOnly,
        required: !!(el.required || attr("aria-required") === "true"),
        // Only a checkbox or radio has a meaningful `checked`. Every input
        // element exposes the property (a text input reports `false`), so
        // testing `typeof === "boolean"` made every text field look like a
        // checkbox downstream.
        checked: (el.type === "checkbox" || el.type === "radio")
          ? !!el.checked : null,
        value_len: typeof el.value === "string" ? el.value.length : 0,
        aria_expanded: attr("aria-expanded"),
        aria_checked: attr("aria-checked"),
        aria_pressed: attr("aria-pressed"),
        files: el.files ? Array.from(el.files).map((f) => f.name) : null,
        x: rect ? Math.round(rect.x) : null,
        y: rect ? Math.round(rect.y) : null,
        w: rect ? Math.round(rect.width) : null,
        h: rect ? Math.round(rect.height) : null,
      };
      // Optgroup of a <select> option, so a select step can say which group.
      if (el.tagName === "OPTION" && el.parentElement && el.parentElement.tagName === "OPTGROUP") {
        out.optgroup = el.parentElement.getAttribute("label") || null;
      }
      return out;
    } catch (e) { return null; }
  };

  // -------------------------------------------------------------- state view

  const overlayList = () => {
    const out = [];
    try {
      const sel = '[role="dialog"],[role="alertdialog"],[aria-modal="true"],' +
                  '[class*="consent" i],[id*="consent" i],[class*="cookie" i],' +
                  '[id*="cookie" i],[class*="banner" i]';
      const nodes = document.querySelectorAll(sel);
      for (let i = 0; i < nodes.length && out.length < 5; i += 1) {
        const n = nodes[i];
        if (!visible(n)) continue;
        const r = n.getBoundingClientRect();
        if (r.width * r.height < 2500) continue;
        out.push({
          field: n.id ? `#${cssEscape(n.id)}` : pathTo(n, true),
          role: n.getAttribute("role") || n.tagName.toLowerCase(),
          label: (n.getAttribute("aria-label") || shortText(n)).slice(0, 80) || null,
        });
      }
    } catch (e) { /* ignore */ }
    return out;
  };

  const stateNow = (target) => {
    const out = {
      url: location.href, title: (document.title || "").slice(0, 200),
      ready: document.readyState,
      nodes: document.querySelectorAll("*").length,
      text_len: (document.body ? (document.body.innerText || "").length : 0),
      scrollY: Math.round(window.scrollY || 0),
      sel_len: (window.getSelection && String(window.getSelection())) ? String(window.getSelection()).length : 0,
      active: null, form: null, dialog: null, fieldset: null,
      overlays: [], aria: null,
    };
    try {
      const a = target || document.activeElement;
      if (a && a !== document.body) {
        const d = window.__flowrec_describe(a);
        if (d) out.active = { tag: d.tag, id: d.id, name: d.name, type: d.type, role: d.role, testid: d.testid, css: d.css };
      }
      const el = target;
      if (el && el.closest) {
        const f = el.closest("form");
        if (f) {
          out.form = {
            field: f.id ? `#${cssEscape(f.id)}` : pathTo(f, true),
            method: (f.getAttribute("method") || "get").toLowerCase(),
            action_url: f.getAttribute("action") || null,
          };
        }
        out.fieldset = sectionOf(el);
        const dlg = el.closest('[role="dialog"],[aria-modal="true"],dialog');
        if (dlg) {
          out.dialog = {
            field: dlg.id ? `#${cssEscape(dlg.id)}` : pathTo(dlg, true),
            role: dlg.getAttribute("role") || "dialog",
            label: dlg.getAttribute("aria-label") || shortText(dlg).slice(0, 60) || null,
          };
        }
        out.aria = {
          expanded: el.getAttribute("aria-expanded"),
          checked: el.getAttribute("aria-checked"),
          pressed: el.getAttribute("aria-pressed"),
          hidden: el.getAttribute("aria-hidden"),
          disabled: el.getAttribute("aria-disabled"),
          required: el.getAttribute("aria-required"),
          invalid: el.getAttribute("aria-invalid"),
        };
      }
      out.overlays = overlayList();
    } catch (e) { /* ignore */ }
    return out;
  };

  window.__flowrec_state = (sel) => {
    try {
      let el = null;
      if (sel) { try { el = document.querySelector(sel); } catch (e) { el = null; } }
      return JSON.stringify(stateNow(el));
    } catch (e) { return "{}"; }
  };

  // ------------------------------------------------------------------ events

  const opts = { capture: true, passive: true };

  const target = (ev) => {
    const t = ev.target;
    if (!t || t.nodeType !== 1) return null;
    return window.__flowrec_describe(t);
  };

  const mods = (ev) => ({
    meta: !!ev.metaKey, ctrl: !!ev.ctrlKey, alt: !!ev.altKey,
    shift: !!ev.shiftKey, button: typeof ev.button === "number" ? ev.button : 0,
  });

  const onClick = (ev) => {
    const d = target(ev);
    if (!d) return;
    push("click", {
      target: d, mods: mods(ev),
      x: Math.round(ev.clientX || 0), y: Math.round(ev.clientY || 0),
      pre_state: stateNow(ev.target),
    });
  };

  const onDbl = (ev) => {
    const d = target(ev);
    if (d) push("dblclick", { target: d, mods: mods(ev), pre_state: stateNow(ev.target) });
  };

  const onDown = (ev) => {
    const d = target(ev);
    if (d) push("mousedown", { target: d, mods: mods(ev) });
  };

  // Typing is coalesced: one record per burst, carrying only the final value.
  const typing = { el: null, timer: null, first: 0, seen: "" };
  const emitInput = () => {
    const el = typing.el;
    if (!el) return;
    typing.el = null;
    typing.timer = null;
    const d = window.__flowrec_describe(el);
    if (!d) return;
    push("input", {
      target: d,
      value: typeof el.value === "string" ? el.value : null,
      input_type: typing.seen || "insertText",
      pre_state: stateNow(el),
    });
  };

  const onInput = (ev) => {
    const el = ev.target;
    if (!el || typeof el.value !== "string") return;
    if (typing.el && typing.el !== el) emitInput();
    typing.el = el;
    typing.seen = ev.inputType || "insertText";
    if (typing.timer) clearTimeout(typing.timer);
    typing.timer = setTimeout(emitInput, 180);
  };

  const onChange = (ev) => {
    const el = ev.target;
    const d = window.__flowrec_describe(el);
    if (!d) return;
    if (typing.el === el) { typing.el = null; if (typing.timer) clearTimeout(typing.timer); }
    // A checkbox fires `change` on focus in some browsers with its *unchanged*
    // value, which would record a phantom "fill" before the real click. Only
    // emit when the state genuinely differs from what the DOM already showed.
    if (el.type === "checkbox" || el.type === "radio") {
      const key = d.css || d.id || d.name || "";
      if (key && window.__flowrec_lastchecked && key in window.__flowrec_lastchecked
          && window.__flowrec_lastchecked[key] === el.checked) {
        return;
      }
      if (key) {
        window.__flowrec_lastchecked = window.__flowrec_lastchecked || {};
        window.__flowrec_lastchecked[key] = el.checked;
      }
    }
    const rec = { target: d, pre_state: stateNow(el) };
    if (typeof el.value === "string") rec.value = el.value;
    if (typeof el.checked === "boolean") rec.checked = el.checked;
    if (el.tagName === "SELECT") {
      rec.options = Array.from(el.options || []).slice(0, 200).map((o) => ({
        value: o.value, text: (o.textContent || "").trim().slice(0, 80), selected: o.selected,
      }));
    }
    push("change", rec);
  };

  const onPaste = (ev) => {
    const d = target(ev);
    if (!d) return;
    let txt = "";
    try {
      txt = (ev.clipboardData || window.clipboardData).getData("text") || "";
    } catch (e) { txt = ""; }
    push("paste", { target: d, value: txt, pre_state: stateNow(ev.target) });
  };

  const onKey = (ev) => {
    // Only the keys that change state are worth a line: Enter submits, Escape
    // dismisses, Tab moves. Plain typing is already covered by `input`.
    if (ev.altKey) return; // Alt combos belong to the annotation UI
    const keep = ["Enter", "Escape", "Tab"].indexOf(ev.key) >= 0;
    if (!keep) return;
    const d = target(ev);
    if (!d) return;
    push("key", { key: ev.key, target: d, mods: mods(ev) });
  };

  const onFocus = (ev) => {
    const d = target(ev);
    if (d) push("focus", { target: d });
  };

  const onBlur = (ev) => {
    const d = target(ev);
    if (!d) return;
    const rec = { target: d, pre_state: stateNow(ev.target) };
    if (typeof ev.target.value === "string") rec.value = ev.target.value;
    push("blur", rec);
  };

  const onScroll = (() => {
    let last = 0;
    return () => {
      const now = Date.now();
      if (now - last < 400) return;
      last = now;
      push("scroll", { y: Math.round(window.scrollY || 0) });
    };
  })();

  const onSelect = () => {
    try {
      const s = String(window.getSelection() || "").trim();
      if (s.length < 3) return;
      push("selection", { text: s.slice(0, 200), len: s.length });
    } catch (e) { /* ignore */ }
  };

  const onPageHide = () => { try { window.__flowrec_flush(); } catch (e) { /* ignore */ } };

  addEventListener("click", onClick, opts);
  addEventListener("dblclick", onDbl, opts);
  addEventListener("mousedown", onDown, opts);
  addEventListener("input", onInput, opts);
  addEventListener("change", onChange, opts);
  addEventListener("paste", onPaste, opts);
  addEventListener("keydown", onKey, opts);
  addEventListener("focusin", onFocus, opts);
  addEventListener("focusout", onBlur, opts);
  addEventListener("scroll", onScroll, { capture: true, passive: true });
  addEventListener("mouseup", onSelect, opts);
  addEventListener("pagehide", onPageHide, opts);
  addEventListener("beforeunload", onPageHide, opts);

  // Notes are written by the annotation panel (main world) onto an attribute;
  // this world only reads them. See collectNotes() above.
  window.__flowrec_shown = () => true;
})();
