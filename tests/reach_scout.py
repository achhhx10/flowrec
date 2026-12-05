"""Reach two application forms on jobscout24.ch.

jobscout24.ch is NOT JobCloud — it is ASP.NET MVC with its own account system,
and it differs from jobup/jobs.ch in ways that matter:

* the consent modal (`#consentModalDialog` + `.modal-backdrop`) covers the page
  and intercepts every click until a button in it is clicked;
* the search route is `/fr/jobs/`, not `/fr/offres-emplois/`; results are
  `/fr/job/<uuid>/` cards;
* the apply control changes shape after login: a `<button class="apply-external"
  data-redirect="…/externalapply/">` becomes an `<a class="apply-external"
  href="https://easyapply.jobs/r/…">`;
* the apply chain can be several hops — jobscout24 → easyapply.jobs → the
  employer's own ATS (randstad.ch, or an "my-randstad/registrierung" signup page)
  which is not an application form at all.

So "reached a form" must be verified by counting real fields, and a redirect to a
registration/signup page must be rejected rather than counted as success.

Never submits.

Usage: reach_scout.py [--port N] [--max N]
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

OUT = Path("/Users/devops/Desktop/flowrec")
BASE = "https://www.jobscout24.ch"
#: Correct search: the typeahead resolves "Neuchâtel" to postal code 2000 and the
#: site expects `psz`, not a free-text location. Passing `SearchWhat=`/`SearchWhere=`
#: in the URL silently returns the whole country — which is how an earlier run
#: collected Winterthur and Fribourg offers while claiming to filter Neuchâtel.
SEARCH = "https://www.jobscout24.ch/fr/jobs/?ft=commercial&psz=2000"
PORT = sys.argv[sys.argv.index("--port") + 1] if "--port" in sys.argv else "9333"
MAX = int(sys.argv[sys.argv.index("--max") + 1]) if "--max" in sys.argv else 10

#: Path fragments that mean "signup", never "application form".
SIGNUP_MARKERS = ("registrierung", "/register", "/signup", "/inscription",
                  "account/logon", "/login")


def log(msg=""):
    print(msg, flush=True)


def accept_consent(page) -> str:
    """The consent modal is modal: nothing is clickable until it is dismissed."""
    try:
        present = page.evaluate("""() => {
          const m = document.querySelector('#consentModalDialog');
          const b = document.querySelector('.modal-backdrop');
          return !!(m && (m.offsetWidth || m.offsetHeight)) || !!(b && b.offsetWidth);
        }""")
    except Exception:
        return "pas de page"
    if not present:
        return "aucune"
    for text in ("Accepter tout", "Accepter la sélection", "Accepter"):
        try:
            el = page.get_by_role("button", name=text, exact=True).first
            if el.count() and el.is_visible():
                el.click(timeout=5000)
                page.wait_for_timeout(1200)
                left = page.evaluate("""() => {
                  const m=document.querySelector('#consentModalDialog');
                  const b=document.querySelector('.modal-backdrop');
                  return !!(m&&(m.offsetWidth||m.offsetHeight))||!!(b&&b.offsetWidth);
                }""")
                if not left:
                    return text
        except Exception:
            continue
    # The modal is us-controlled markup; if the buttons do not work, hide it.
    try:
        page.evaluate("""() => {
          const m = document.querySelector('#consentModalDialog');
          if (m) { m.classList.remove('show'); m.style.display = 'none'; }
          document.querySelectorAll('.modal-backdrop').forEach((b) => b.remove());
          document.body.classList.remove('modal-open');
        }""")
        return "forcée"
    except Exception:
        return "non fermée"


def is_signup(url: str) -> bool:
    low = url.lower()
    return any(m in low for m in SIGNUP_MARKERS)


def shape_of(page) -> dict:
    return page.evaluate("""() => {
      const out = {url: location.href, host: location.hostname,
                   title: document.title, fields: [], buttons: [], text: null};
      const seen = new Set();
      document.querySelectorAll('input,select,textarea').forEach((el) => {
        if (el.type === 'hidden') return;
        const key = (el.name || el.id || '') + '|' + el.type;
        if (seen.has(key)) return;
        seen.add(key);
        let label = null;
        if (el.id) {
          const q = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
          if (q) label = q.textContent.replace(/\\s+/g,' ').trim().slice(0, 50);
        }
        if (!label) { const w = el.closest('label'); if (w) label = w.textContent.replace(/\\s+/g,' ').trim().slice(0, 50); }
        out.fields.push({tag: el.tagName.toLowerCase(), name: el.name || null,
          id: el.id || null, type: el.type || null, label, required: !!el.required,
          visible: !!(el.offsetWidth || el.offsetHeight)});
      });
      document.querySelectorAll('button[type=submit],input[type=submit]').forEach((b) => {
        const t = (b.innerText || b.value || '').replace(/\\s+/g, ' ').trim();
        if (t) out.buttons.push(t.slice(0, 35));
      });
      out.text = (document.body.innerText || '').replace(/\\s+/g, ' ').slice(0, 200);
      return out;
    }""")


#: Fields that belong to the site's own chrome (header search, filters), never
#: to an application form. Counting them made the jobscout24 search form look
#: like a successful application form.
SITE_CHROME_FIELDS = ("searchwhat", "searchwhere", "searchwhereinput",
                      "searchwhereregions", "region", "cbxsearchorder",
                      "__requestverificationtoken", "isapprenticeship")


def has_form(shape: dict) -> bool:
    """A real application form has several visible, named, non-chrome fields."""
    named = []
    for f in shape["fields"]:
        key = (f["name"] or f["id"] or "").lower()
        if not key or not f["visible"]:
            continue
        if f["type"] in ("checkbox", "submit", "button", "hidden", "radio"):
            continue
        if any(key.startswith(c) or c in key for c in SITE_CHROME_FIELDS):
            continue
        named.append(f)
    return len(named) >= 2


def follow(page, expect_new_tab=True, timeout_s=25) -> tuple["object", bool]:
    """Wait for a click's outcome: a new tab, or a same-tab navigation."""
    ctx = page.context
    before = {id(p) for p in ctx.pages}
    start = page.url
    for _ in range(int(timeout_s / 0.5)):
        page.wait_for_timeout(500)
        fresh = [p for p in ctx.pages if id(p) not in before]
        if fresh:
            target = fresh[-1]
            try:
                target.wait_for_load_state("domcontentloaded", timeout=15000)
            except Exception:
                pass
            target.wait_for_timeout(2500)
            return target, True
        if page.url != start:
            return page, False
    return page, False


def main() -> int:
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
        ctx = browser.contexts[0]
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        log("== résultats ==")
        page.goto(SEARCH, wait_until="domcontentloaded")
        page.wait_for_timeout(4000)
        log(f"  consentement: {accept_consent(page)}")
        cards = page.evaluate("""() => {
          const out = [];
          document.querySelectorAll('a[href*="/fr/job/"]').forEach((a) => {
            const h = a.getAttribute('href') || '';
            if (!/\\/fr\\/job\\/[0-9a-f-]{20,}\\//i.test(h)) return;
            const abs = new URL(h, location.origin).href;
            if (out.some(x => x.href === abs)) return;
            out.push({href: abs, text: (a.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 80)});
          });
          return out;
        }""")
        log(f"  {len(cards)} annonces")

        reached, skipped = [], []
        for idx, card in enumerate(cards[:MAX], 1):
            log(f"\n== {idx}. {card['text'][:54] or '(sans titre)'} ==")
            page.goto(card["href"], wait_until="domcontentloaded")
            page.wait_for_timeout(2500)
            accept_consent(page)

            info = page.evaluate("""() => ({
              h1: (document.querySelector('h1') || {}).innerText,
              btn: (() => {
                const b = document.querySelector('button.apply-external');
                if (b) return {kind:'button', href:null, redirect:b.getAttribute('data-redirect')};
                const a = document.querySelector('a.apply-external');
                if (a) return {kind:'link', href:a.getAttribute('href'), redirect:null};
                return null;
              })(),
            })""")
            log(f"  {(info['h1'] or '')[:60]!r}")
            if not info["btn"]:
                log("  aucun contrôle de candidature")
                skipped.append({"offer": card, "why": "aucun bouton"})
                continue

            control = info["btn"]
            log(f"  contrôle: {control['kind']} "
                f"({control['redirect'] or control['href']})")

            target = page
            if control["kind"] == "button":
                try:
                    page.locator("button.apply-external").first.click(timeout=8000)
                except Exception as exc:
                    log(f"  clic bloqué: {type(exc).__name__}")
                    accept_consent(page)
                    skipped.append({"offer": card, "why": "clic bloqué"})
                    continue
                target, new_tab = follow(page)
            else:
                try:
                    page.locator("a.apply-external").first.click(timeout=8000)
                except Exception:
                    # Take the href directly: the anchor may be covered.
                    target = ctx.new_page()
                    target.goto(control["href"], wait_until="domcontentloaded")
                    new_tab = True
                else:
                    target, new_tab = follow(page)

            log(f"  → {'nouvel onglet' if new_tab else 'même onglet'}: {target.url[:85]}")

            # A chain of redirects can land on yet another "apply" page.
            for _ in range(3):
                accept_consent(target)
                shape = shape_of(target)
                if has_form(shape):
                    break
                nxt = target.evaluate("""() => {
                  const a = document.querySelector('a.apply-external, a[href*="/externalapply/"], a[href*="easyapply"], a[href*="bewerben"], a[href*="apply"]');
                  return a ? new URL(a.getAttribute('href'), location.origin).href : null;
                }""")
                if not nxt or nxt == target.url:
                    break
                log(f"    relais: {nxt[:80]}")
                try:
                    target.goto(nxt, wait_until="domcontentloaded")
                    target.wait_for_timeout(3000)
                except Exception:
                    break

            accept_consent(target)
            shape = shape_of(target)
            kind = ("interne" if "jobscout24.ch" in shape["host"]
                    else f"ATS:{shape['host']}")

            if is_signup(shape["url"]):
                log("  → REJETÉ: page d'inscription, pas un formulaire")
                skipped.append({"offer": card, "why": "inscription"})
            elif not has_form(shape):
                log(f"  → aucun formulaire ({len(shape['fields'])} champs) — {shape['text'][:70]}")
                skipped.append({"offer": card, "why": "aucun formulaire"})
            else:
                log(f"  → {kind} · {len(shape['fields'])} champs")
                for f in shape["fields"]:
                    log(f"       {f['tag']:8} {(f['name'] or f['id'] or '?'):<28} "
                        f"{(f['type'] or '-'):<10} {'REQ' if f['required'] else '   '} "
                        f"{str(f['label'])[:32]}")
                reached.append({"offer": card, "kind": kind, "shape": shape})

            if new_tab and target is not page and target is not ctx.pages[0]:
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

        path = OUT / "out-scout-reached.json"
        path.write_text(json.dumps({"reached": reached, "skipped": skipped},
                                   ensure_ascii=False, indent=1), encoding="utf-8")
        log(f"\nrapport: {path}")
        log(f"formulaires atteints: {len(reached)}")
        for r in reached:
            log(f"  {r['kind']} — {r['offer']['text'][:45]}")
        log(f"écartés: {[(s['offer']['text'][:26] or '?', s['why']) for s in skipped]}")
        return 0 if len(reached) >= 2 else 3


if __name__ == "__main__":
    raise SystemExit(main())
