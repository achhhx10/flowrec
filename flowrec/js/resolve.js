/* flowrec selector resolver — one implementation, used by both sides.
 *
 * Offline validation loads this into a saved DOM and asks "does exactly one
 * element match?". Live replay loads the same file into the real page and asks
 * the same question, then marks the winner. Because both call the same code,
 * a selector that validated offline genuinely resolves online; a second
 * implementation would only prove that two implementations disagree.
 *
 *   __flowrec_count(sel)   -> {n, reason}
 *   __flowrec_mark(sel)    -> {n, token, reason}   tags the single match
 */
(() => {
  if (window.__flowrec_resolve_ready) return;
  window.__flowrec_resolve_ready = true;

  const ATTR = "data-flowrec-hit";

  const esc = (v) => {
    if (window.CSS && window.CSS.escape) return window.CSS.escape(String(v));
    return String(v).replace(/[^a-zA-Z0-9_-]/g, (c) => `\\${c}`);
  };

  const qsa = (s) => {
    try { return Array.from(document.querySelectorAll(s)); }
    catch (e) { return null; }   // invalid CSS, as opposed to "no match"
  };

  const visible = (el) => {
    try {
      const r = el.getBoundingClientRect();
      if (r.width === 0 && r.height === 0) return false;
      const s = getComputedStyle(el);
      return !!(s && s.visibility !== "hidden" && s.display !== "none");
    } catch (e) { return false; }
  };

  /* Label resolution mirrors the recorder's labelOf(), so a label recorded at
     capture time resolves to the same element at replay. */
  const labelTargets = (label) => {
    const want = String(label).trim().toLowerCase();
    if (!want) return [];
    const out = new Set();
    document.querySelectorAll("label").forEach((lab) => {
      if ((lab.textContent || "").trim().toLowerCase() !== want) return;
      const forId = lab.getAttribute("for");
      if (forId) {
        const n = document.getElementById(forId);
        if (n) out.add(n);
      }
      lab.querySelectorAll("input,select,textarea,button").forEach((n) => out.add(n));
    });
    // aria-labelledby / aria-label fall back
    document.querySelectorAll("[aria-label]").forEach((n) => {
      if ((n.getAttribute("aria-label") || "").trim().toLowerCase() === want) out.add(n);
    });
    return Array.from(out);
  };

  const byTestid = (value) => {
    const attrs = ["data-testid", "data-cy", "data-test", "data-qa",
                   "data-test-id", "data-automation-id"];
    const found = [];
    attrs.forEach((a) => {
      const list = qsa(`[${a}="${String(value).replace(/"/g, '\\"')}"]`);
      if (list) found.push(...list);
    });
    return found;
  };

  const byText = (sel, value) => {
    const list = qsa(sel.kind === "text" ? "*" : sel.tag || "*");
    if (!list) return [];
    const want = String(value).replace(/\s+/g, " ").trim();
    return list.filter((el) => {
      const t = (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim();
      return t === want;
    });
  };

  const candidates = (sel) => {
    const kind = sel.kind;
    const value = sel.value;
    const tag = sel.tag || null;
    if (kind === "testid") return byTestid(value);
    if (kind === "id") return qsa(`#${esc(value)}`) || [];
    if (kind === "name") return qsa(`[name="${String(value).replace(/"/g, '\\"')}"]`) || [];
    if (kind === "aria") return qsa(`[aria-label="${String(value).replace(/"/g, '\\"')}"]`) || [];
    if (kind === "label") {
      const list = labelTargets(value);
      return tag ? list.filter((el) => el.tagName.toLowerCase() === tag) : list;
    }
    if (kind === "placeholder") {
      return qsa(`[placeholder="${String(value).replace(/"/g, '\\"')}"]`) || [];
    }
    if (kind === "text") {
      const list = byText(sel, value);
      const scope = tag ? list.filter((el) => el.tagName.toLowerCase() === tag) : list;
      // Prefer the innermost match: the container's text equals the leaf's.
      return scope.slice().sort(
        (a, b) => a.querySelectorAll("*").length - b.querySelectorAll("*").length);
    }
    if (kind === "css") return qsa(value) || [];
    return [];
  };

  const evaluate = (sel) => {
    if (!sel || !sel.kind) return { list: [], reason: "selector_vide" };
    let list = candidates(sel);
    if (list === null) return { list: [], reason: "css_invalide" };
    if (!list.length) return { list: [], reason: "absent" };
    // Filter out hidden duplicates only when that leaves a single candidate:
    // a hidden element is often the "real" one in a collapsed menu, and
    // dropping it silently would report absent when it is merely closed.
    if (list.length > 1) {
      const vis = list.filter(visible);
      if (vis.length === 1) list = vis;
    }
    return { list, reason: list.length === 1 ? "ok" : "ambigu" };
  };

  const clean = (sel) => {
    const out = { kind: sel.kind, value: sel.value };
    if (sel.tag) out.tag = sel.tag;
    if (sel.index !== undefined && sel.index !== null) out.index = sel.index;
    return out;
  };

  window.__flowrec_count = (sel) => {
    try {
      const { list, reason } = evaluate(sel);
      return JSON.stringify({ n: list.length, reason });
    } catch (e) {
      return JSON.stringify({ n: 0, reason: "erreur:" + (e && e.name) });
    }
  };

  window.__flowrec_mark = (sel) => {
    try {
      const { list, reason } = evaluate(sel);
      if (list.length !== 1) return JSON.stringify({ n: list.length, reason });
      const token = "m" + Math.random().toString(36).slice(2, 10);
      list[0].setAttribute(ATTR, token);
      // A marked element may be inside a shadow root the query cannot reach;
      // the caller only needs the token, Playwright resolves the rest.
      return JSON.stringify({ n: 1, token, reason: "ok", sel: clean(sel) });
    } catch (e) {
      return JSON.stringify({ n: 0, reason: "erreur:" + (e && e.name) });
    }
  };

  window.__flowrec_unmark = (token) => {
    try {
      document.querySelectorAll(`[${ATTR}="${token}"]`).forEach((n) => n.removeAttribute(ATTR));
      return true;
    } catch (e) { return false; }
  };

  window.__flowrec_attr = ATTR;
})();
