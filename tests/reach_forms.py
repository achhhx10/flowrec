"""jobup.ch: reach the application form for two offers, without submitting.

Rules this encodes, each learned from a failure:

* The apply control is a `<button>` whose LABEL states the state:
  `Candidature simplifiée` / `Postuler` = not applied yet,
  `Voir ma candidature` = already applied (skip it, there is nothing to reach).
* `data-cy` gives the flow: `dynamic-application-button` = jobup's own form,
  `apply-button-external` = a third-party ATS.
* Both open a NEW TAB, sometimes after a delay. Poll for it.
* A page with `send2friend-submit-button` is a "send to a friend" form, not an
  application. Detect it by its own field names and reject it.
* Never click the final submit: the goal is the form, not a sent application.

Usage: reach_forms.py <cdp_port> [--want-internal] [--max N]
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

SEARCH = "https://www.jobup.ch/fr/emplois/?location=neuch%C3%A2tel&term=commercial"
OUT = Path("/Users/devops/Desktop/flowrec")

#: Labels that mean "there is an application still to do".
OPEN_LABELS = ("candidature simplifiée", "postuler", "postuler maintenant")
#: Labels that mean "already applied".
DONE_LABELS = ("voir ma candidature", "candidature envoyée", "voir candidature")
#: Field names that only belong to a "send to a friend" form.
FRIEND_MARKERS = ("send2friend", "emailsender", "sendername", "subject")


def log(msg: str = "") -> None:
    print(msg, flush=True)


def arg(flag, default=None):
    if flag in sys.argv:
        i = sys.argv.index(flag)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return default


PORT = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1].isdigit() else "9333"
MAX = int(arg("--max", "10"))


def dismiss(page) -> None:
    for sel in ("button:has-text('Tout accepter')", "button:has-text('Accepter')"):
        try:
            el = page.locator(sel).first
            if el.count() and el.is_visible():
                el.click(timeout=2000)
                page.wait_for_timeout(400)
                return
        except Exception:
            continue


def apply_state(page) -> dict:
    """What apply control is on this offer page, and what it says."""
    return page.evaluate("""() => {
      const out = {buttons: [], h1: null, logged: !/Se connecter/.test(document.body.innerText)};
      const h1 = document.querySelector('h1');
      out.h1 = h1 ? h1.innerText.trim().slice(0, 90) : null;
      document.querySelectorAll('[data-cy="dynamic-application-button"],[data-cy="apply-button-external"],button,a').forEach((b) => {
        const cy = b.getAttribute('data-cy') || '';
        const t = (b.innerText || b.value || '').replace(/\\s+/g, ' ').trim();
        if (!/application|apply/i.test(cy) && !/postul|candidat/i.test(t)) return;
        if (/optimiser|cv-optimizer/i.test(cy) || /optimiser mon cv/i.test(t)) return;
        out.buttons.push({tag: b.tagName.toLowerCase(), cy, text: t.slice(0, 45),
                          disabled: !!b.disabled});
      });
      return out;
    }""")


def is_friend_form(shape: dict) -> bool:
    names = {(f["name"] or "").lower() for f in shape["fields"]}
    hits = sum(1 for m in FRIEND_MARKERS if any(m in n for n in names))
    return hits >= 2


def shape_of(page) -> dict:
    return page.evaluate("""() => {
      const out = {url: location.href, host: location.hostname,
                   title: document.title, forms: 0, fields: [], submit: [], text: null,
                   blocking: []};
      out.forms = document.querySelectorAll('form').length;
      const seen = new Set();
      document.querySelectorAll('input,select,textarea').forEach((el) => {
        if (el.type === 'hidden' && !/recaptcha/.test(el.name || '')) return;
        const key = (el.name || el.id || '') + '|' + el.type;
        if (seen.has(key)) return;
        seen.add(key);
        let label = null;
        if (el.id) {
          const q = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
          if (q) label = q.textContent.replace(/\\s+/g,' ').trim().slice(0, 55);
        }
        if (!label) { const w = el.closest('label'); if (w) label = w.textContent.replace(/\\s+/g,' ').trim().slice(0, 55); }
        out.fields.push({tag: el.tagName.toLowerCase(), name: el.name || null,
          id: el.id || null, type: el.type || null, testid: el.getAttribute('data-cy'),
          label, required: !!el.required, visible: !!(el.offsetWidth || el.offsetHeight)});
      });
      document.querySelectorAll('button[type=submit],input[type=submit],[role=button]').forEach((b) => {
        const t = (b.innerText || b.value || '').replace(/\\s+/g, ' ').trim();
        if (t) out.submit.push(t.slice(0, 40));
      });
      document.querySelectorAll('[role=alert],[class*=error]').forEach((e) => {
        const t = (e.innerText || '').replace(/\\s+/g, ' ').trim();
        if (t && t.length < 160) out.blocking.push(t);
      });
      out.text = (document.body.innerText || '').replace(/\\s+/g, ' ').slice(0, 200);
      return out;
    }""")


def follow_click(page, label: str):
    """Click, then find the tab that actually carries the result.

    The external ATS opens its tab late — sometimes 5-10 s after the click,
    while jobup resolves the posting. If we give up too early the page URL is
    unchanged and the click *looks* like it did nothing, so the rule is: only
    conclude "same tab" once the tab count has been checked for long enough AND
    the page itself now carries fields.
    """
    ctx = page.context
    before = {id(p) for p in ctx.pages}
    start_url = page.url
    try:
        el = page.get_by_role("button", name=label, exact=True).first
        if not el.count():
            el = page.get_by_role("link", name=label, exact=True).first
        el.click(timeout=8000)
    except Exception:
        return page, False

    target, new_tab = page, False
    for _ in range(50):  # up to 25 s: the ATS redirect is genuinely slow
        page.wait_for_timeout(500)
        fresh = [p for p in ctx.pages if id(p) not in before]
        if fresh:
            target, new_tab = fresh[-1], True
            break
        if page.url != start_url and "/emplois/detail/" not in page.url:
            break  # same-tab navigation to the form
        fields = page.evaluate(
            "() => document.querySelectorAll('input:not([type=hidden]),textarea,select').length")
        if fields and page.url != start_url:
            break
        if fields and "/application" in page.url:
            break

    try:
        target.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception:
        pass
    try:
        target.wait_for_function(
            "() => document.querySelectorAll('input:not([type=hidden]),textarea,select').length > 0",
            timeout=20000)
    except Exception:
        pass
    target.wait_for_timeout(1200)
    return target, new_tab


def main() -> int:
    with sync_playwright() as pw:
        browser = None
        for _ in range(30):
            try:
                browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
                break
            except Exception:
                import time
                time.sleep(0.5)
        if browser is None:
            log(f"Chrome injoignable sur {PORT}")
            return 1

        ctx = browser.contexts[0]
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        log("== résultats ==")
        page.goto(SEARCH, wait_until="domcontentloaded")
        page.wait_for_timeout(3500)
        dismiss(page)
        cards = page.evaluate("""() => {
          const out = [];
          document.querySelectorAll('[data-cy="serp-item"]').forEach((card) => {
            const a = card.querySelector('a[href*="/emplois/detail/"]');
            if (!a) return;
            const href = new URL(a.getAttribute('href'), location.origin).href;
            if (out.some(x => x.href === href)) return;
            out.push({href, text: (card.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 85)});
          });
          return out;
        }""")
        log(f"  {len(cards)} annonces")

        reached: list[dict] = []
        skipped: list[dict] = []

        for index, card in enumerate(cards[:MAX], 1):
            log(f"\n== {index}. {card['text'][:56]} ==")
            page.goto(card["href"], wait_until="domcontentloaded")
            page.wait_for_timeout(2300)
            dismiss(page)

            state = apply_state(page)
            log(f"  {state['h1']!r} (connecté={state['logged']})")
            if not state["buttons"]:
                log("  aucun contrôle de candidature")
                skipped.append({"offer": card, "why": "aucun bouton"})
                continue

            choice = None
            for b in state["buttons"]:
                low = b["text"].lower()
                if any(d in low for d in DONE_LABELS):
                    log(f"  bouton {b['text']!r} → déjà postulé, on passe")
                    skipped.append({"offer": card, "why": "déjà postulé"})
                    choice = "done"
                    break
                if any(o in low for o in OPEN_LABELS):
                    choice = b
                    break

            if choice == "done" or choice is None:
                if choice is None:
                    log(f"  aucun libellé de candidature reconnu: "
                        f"{[b['text'] for b in state['buttons']]}")
                    skipped.append({"offer": card, "why": "libellé inconnu"})
                continue

            log(f"  clic {choice['text']!r} (cy={choice['cy']})")
            target, new_tab = follow_click(page, choice["text"])
            log(f"  → {'nouvel onglet' if new_tab else 'même onglet'} : {target.url[:80]}")

            shape = shape_of(target)
            kind = ("jobup-interne" if shape["host"] == "www.jobup.ch"
                    else f"ATS:{shape['host']}")

            if "auth.jobup.ch" in shape["host"]:
                log("  → LOGIN requis")
                skipped.append({"offer": card, "why": "login"})
            elif is_friend_form(shape):
                log(f"  → REJETÉ: formulaire « envoyer à un ami » "
                    f"({[f['name'] for f in shape['fields']][:5]})")
                skipped.append({"offer": card, "why": "envoyer à un ami"})
            else:
                log(f"  → {kind} · {len(shape['fields'])} champs · "
                    f"{shape['forms']} form")
                for f in shape["fields"]:
                    log(f"       {f['tag']:8} {(f['name'] or f['id'] or '?'):<28} "
                        f"{(f['type'] or '-'):<10} req={'O' if f['required'] else '.'} "
                        f"vis={'O' if f['visible'] else '.'} {str(f['label'])[:34]}")
                reached.append({"offer": card, "label": choice["text"],
                                "kind": kind, "new_tab": new_tab, "shape": shape})

            if new_tab and target is not page:
                try:
                    target.close()
                except Exception:
                    pass
                try:
                    page.bring_to_front()
                except Exception:
                    pass

            if len(reached) >= 2:
                log("\n  deux formulaires atteints — arrêt")
                break
        path = OUT / "out-jobup-reached.json"
        path.write_text(json.dumps({"reached": reached, "skipped": skipped},
                                   ensure_ascii=False, indent=1), encoding="utf-8")
        log(f"\nrapport: {path}")
        log(f"formulaires atteints: {len(reached)}")
        for r in reached:
            log(f"  {r['kind']} — {r['offer']['text'][:50]}")
            log(f"    champs: {[f['name'] or f['id'] for f in r['shape']['fields']]}")
        log(f"écartés: {[(s['offer']['text'][:30], s['why']) for s in skipped]}")
        return 0 if len(reached) >= 2 else 3


if __name__ == "__main__":
    raise SystemExit(main())
