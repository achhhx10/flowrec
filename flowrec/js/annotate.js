/* flowrec annotation UI — main world, so it can receive keyboard input.
 *
 *   Alt+N  note attached to the focused field
 *   Alt+E  note about the step as a whole
 *   Alt+S  manual full-page screenshot request
 *   Esc    cancel the open panel
 *
 * Notes are the only thing the recorder cannot observe: the *why*. Everything
 * else (fields, labels, options, values) is captured structurally, so a note
 * that merely describes the page is wasted.
 */
(() => {
  if (window.__flowrec_annotate_ready) return;
  window.__flowrec_annotate_ready = true;

  let panel = null;

  const styles = `
    position: fixed; z-index: 2147483647; left: 50%; bottom: 28px;
    transform: translateX(-50%); width: min(560px, 92vw);
    background: #16181d; color: #e8eaed; border: 1px solid #33373f;
    border-radius: 10px; box-shadow: 0 18px 48px rgba(0,0,0,.55);
    font: 13px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    padding: 12px 14px;`;
  const inputStyle = `
    width: 100%; box-sizing: border-box; margin-top: 8px; padding: 9px 10px;
    background: #0f1115; color: #e8eaed; border: 1px solid #3a3f48;
    border-radius: 7px; font: inherit; outline: none;`;
  const hintStyle = `margin: 0; color: #8b93a1; font-size: 11.5px;`;
  const badgeStyle = `
    position: fixed; z-index: 2147483647; right: 18px; bottom: 18px;
    background: #1f7a4d; color: #fff; padding: 7px 12px; border-radius: 999px;
    font: 12px/1 -apple-system, sans-serif; box-shadow: 0 6px 18px rgba(0,0,0,.4);`;

  const flash = (msg, colour) => {
    try {
      const b = document.createElement("div");
      b.setAttribute("style", badgeStyle + (colour ? `background:${colour};` : ""));
      b.textContent = msg;
      document.documentElement.appendChild(b);
      setTimeout(() => b.remove(), 1700);
    } catch (e) { /* ignore */ }
  };

  const close = () => {
    if (panel) { panel.remove(); panel = null; }
  };

  const open = (mode) => {
    close();
    const wrap = document.createElement("div");
    wrap.setAttribute("style", styles);
    wrap.setAttribute("data-flowrec", "panel");

    const title = document.createElement("p");
    title.setAttribute("style", "margin:0;font-weight:600;");
    title.textContent = mode === "field"
      ? "Note sur ce champ" : "Note sur cette étape";

    const hint = document.createElement("p");
    hint.setAttribute("style", hintStyle + "margin-top:4px;");
    const active = document.activeElement;
    let label = "";
    try {
      if (active && active !== document.body) {
        label = active.getAttribute("aria-label") || active.getAttribute("name") ||
                active.getAttribute("id") || active.tagName.toLowerCase();
      }
    } catch (e) { label = ""; }
    hint.textContent = mode === "field"
      ? `Champ : ${label || "(aucun champ actif — la note portera sur la page)"}`
      : "Dites la règle, l'exception, le piège — pas la description de la page.";

    const input = document.createElement("input");
    input.setAttribute("style", inputStyle);
    input.setAttribute("placeholder", mode === "field"
      ? "ex. « mettre le montant en CHF, pas en EUR »"
      : "ex. « si le poste est en allemand, changer la langue de la lettre »");

    const foot = document.createElement("p");
    foot.setAttribute("style", hintStyle + "margin-top:8px;");
    foot.textContent = "Entrée = enregistrer · Échap = annuler";

    wrap.appendChild(title);
    wrap.appendChild(hint);
    wrap.appendChild(input);
    wrap.appendChild(foot);
    document.documentElement.appendChild(wrap);
    panel = wrap;

    setTimeout(() => input.focus(), 10);

    input.addEventListener("keydown", (ev) => {
      ev.stopPropagation();
      if (ev.key === "Escape") { close(); ev.preventDefault(); return; }
      if (ev.key !== "Enter") return;
      ev.preventDefault();
      const text = input.value.trim();
      close();
      if (!text) return;
      // Write onto <html> for the recorder (isolated world) to collect, and
      // into sessionStorage so the note survives the navigation that usually
      // follows a form note. This world's `window.__flowrec_note` is a
      // different object from the recorder's, so a direct call is a no-op.
      let saved = false;
      const payload = {
        text: String(text).slice(0, 2000), mode,
        sel: (active && active !== document.body && active.id)
          ? `#${active.id}` : null,
        ts: Date.now(),
      };
      try {
        const root = document.documentElement;
        let items = [];
        try {
          items = JSON.parse(root.getAttribute("data-flowrec-notes") || "[]") || [];
        } catch (e) { items = []; }
        items.push(payload);
        root.setAttribute("data-flowrec-notes", JSON.stringify(items.slice(-40)));
        saved = true;
      } catch (e) { saved = false; }
      try {
        const key = "__flowrec_notes";
        let stored = [];
        try {
          stored = JSON.parse(sessionStorage.getItem(key) || "[]") || [];
        } catch (e) { stored = []; }
        stored.push(payload);
        sessionStorage.setItem(key, JSON.stringify(stored.slice(-40)));
        saved = true;
      } catch (e) { /* quota or blocked storage: the attribute may still work */ }
      flash(saved ? (mode === "field" ? "Note de champ enregistrée"
                                      : "Note d'étape enregistrée")
                  : "Note non enregistrée", saved ? null : "#a33");
    });
  };

  addEventListener("keydown", (ev) => {
    if (!ev.altKey || ev.ctrlKey || ev.metaKey) return;
    const k = (ev.key || "").toLowerCase();
    if (k === "n") {
      ev.preventDefault(); ev.stopPropagation();
      open("field");
    } else if (k === "e") {
      ev.preventDefault(); ev.stopPropagation();
      open("step");
    } else if (k === "s") {
      ev.preventDefault(); ev.stopPropagation();
      try {
        if (window.__flowrec_shot) window.__flowrec_shot("manual");
      } catch (e) { /* ignore */ }
      flash("Capture demandée");
    } else if (k === "escape") {
      close();
    }
  }, true);

  addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && panel) close();
  }, true);

  // The daemon calls this to confirm a screenshot landed.
  window.__flowrec_flash = flash;
})();
