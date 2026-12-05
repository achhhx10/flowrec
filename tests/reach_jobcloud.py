"""Reach the application form on JobCloud frontends (jobs.ch / jobup.ch).

Both sites run the same platform with a different route:
    jobs.ch   /fr/offres-emplois/
    jobup.ch  /fr/emplois/

Everything else — the button semantics, the popup, the "already applied" label —
is identical, because it is one codebase. Keeping a single script means the
knowledge is not duplicated and a difference between the two sites shows up as
a *difference in behaviour*, not as two divergent scripts.

Never submits. Reaching the form is the goal.

Usage: reach_jobcloud.py <site> [--port N] [--max N] [--login-file PATH]
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

OUT = Path("/Users/devops/Desktop/flowrec")

SITES = {
    "jobs": {
        "host": "www.jobs.ch",
        "route": "offres-emplois",
        "search": "https://www.jobs.ch/fr/offres-emplois/?term={term}&location={loc}",
    },
    "jobup": {
        "host": "www.jobup.ch",
        "route": "emplois",
        "search": "https://www.jobup.ch/fr/emplois/?term={term}&location={loc}",
    },
}

OPEN_LABELS = ("candidature simplifiée", "postuler", "postuler maintenant",
               "candidater", "bewerben")
DONE_LABELS = ("voir ma candidature", "candidature envoyée", "voir candidature")
FRIEND_MARKERS = ("send2friend", "emailsender", "sendername")


def log(msg: str = "") -> None:
    print(msg, flush=True)


def arg(flag, default=None):
    if flag in sys.argv:
        i = sys.argv.index(flag)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return default


SITE_KEY = next((a for a in sys.argv[1:] if a in SITES), "jobs")
PORT = arg("--port", "9333")
MAX = int(arg("--max", "10"))
TERM = arg("--term", "commercial")
CITY = arg("--city", "Neuchâtel")
LOGIN_FILE = arg("--login-file")
CFG = SITES[SITE_KEY]


def dismiss(page) -> None:
    for sel in ("button:has-text('Tout accepter')", "button:has-text('Accepter')",
                "button:has-text('Alle akzeptieren')"):
        try:
            el = page.locator(sel).first
            if el.count() and el.is_visible():
                el.click(timeout=2000)
                page.wait_for_timeout(400)
                return
        except Exception:
            continue


def creds_for(service: str):
    """Read one service's credentials. Never printed, never stored."""
    if not LOGIN_FILE:
        return None
    try:
        lines = Path(LOGIN_FILE).read_text(errors="replace").splitlines()
    except OSError:
        return None
    start = None
    for i, line in enumerate(lines):
        if line.strip().lower().startswith("-") and service in line.lower():
            start = i
            break
    if start is None:
        return None
    login = password = None
    for line in lines[start + 1:]:
        if line.strip().startswith("- ") and not line.strip().startswith("---"):
            break
        if login is None:
            m = re.match(r"\s*id\s*:\s*(\S+)", line, re.I)
            if m:
                login = m.group(1)
                continue
        if login and password is None:
            m = re.match(r"\s*(?:mdp|mot de passe|pass\w*)\s*:\s*(\S+)", line, re.I)
            if m:
                password = m.group(1)
    return (login, password) if login and password else None


def logged_in(page) -> bool:
    try:
        body = (page.inner_text("body") or "").lower()
        return "se connecter" not in body
    except Exception:
        return False


def do_login(page, service: str) -> str:
    """Arrive through the site's own button: Auth0's state param needs it."""
    pair = creds_for(service)
    if not pair:
        return f"pas d'identifiants pour {service}"
    ident, secret = pair

    page.goto(f"https://{CFG['host']}/fr/{CFG['route']}/", wait_until="domcontentloaded")
    page.wait_for_timeout(2500)
    dismiss(page)

    clicked = False
    for sel in ("button:has-text('Se connecter')", "a:has-text('Se connecter')",
                "a[href*='auth.']", "[data-cy*='login']"):
        try:
            el = page.locator(sel).first
            if el.count() and el.is_visible():
                el.click(timeout=6000)
                clicked = True
                break
        except Exception:
            continue
    if not clicked:
        return "bouton 'Se connecter' introuvable"

    try:
        page.wait_for_url(lambda u: "auth." in u, timeout=15000)
    except Exception:
        return "pas de redirection vers auth"
    page.wait_for_timeout(2200)

    email = page.locator("#username, input[type='email'], input[name='username']").first
    if not email.count():
        return "champ identifiant introuvable"
    email.fill(ident)
    page.wait_for_timeout(400)

    for sel in ("button[type=submit]:has-text('Continuer')", "button[type=submit]",
                "button:has-text('Continuer')"):
        try:
            btn = page.locator(sel).first
            if btn.count() and btn.is_visible():
                btn.click(timeout=6000)
                break
        except Exception:
            continue
    page.wait_for_timeout(4000)

    pwd = page.locator("input[type='password']").first
    if not pwd.count():
        return "pas d'étape mot de passe"
    try:
        pwd.wait_for(state="visible", timeout=10000)
    except Exception:
        return "mot de passe resté masqué"
    pwd.fill(secret)
    page.wait_for_timeout(400)

    for sel in ("button[type=submit]:has-text('Continuer')",
                "button[type=submit]:has-text('Se connecter')",
                "button[type=submit]"):
        try:
            btn = page.locator(sel).first
            if btn.count() and btn.is_visible():
                btn.click(timeout=8000)
                break
        except Exception:
            continue

    for _ in range(30):
        page.wait_for_timeout(1000)
        if "auth." not in page.url:
            break
    if "auth." in page.url:
        body = (page.inner_text("body") or "").lower()
        for marker, label in (("vérification", "2FA"), ("code", "code demandé"),
                              ("incorrect", "identifiants refusés"),
                              ("captcha", "captcha")):
            if marker in body:
                return f"arrêt: {label}"
        return "arrêt: toujours sur auth"
    return "connecté"


def apply_state(page) -> dict:
    """Read the apply control, waiting for it to exist.

    jobs.ch renders the apply button from JavaScript *after* load, and renders
    two copies (one per responsive breakpoint): the hidden one belongs to the
    other breakpoint. Reading too early returns nothing, which looks exactly
    like "this offer has no apply button".
    """
    try:
        page.wait_for_selector('[data-cy*="apply"],[data-cy*="application"],'
                               'button:has-text("Postuler")', timeout=20000)
    except Exception:
        pass
    page.wait_for_timeout(800)
    return page.evaluate("""() => {
      const out = {buttons: [], h1: null};
      const h1 = document.querySelector('h1');
      out.h1 = h1 ? h1.innerText.trim().slice(0, 90) : null;
      document.querySelectorAll('[data-cy="dynamic-application-button"],[data-cy="apply-button-external"],a,button').forEach((b) => {
        const cy = b.getAttribute('data-cy') || '';
        const t = (b.innerText || b.value || '').replace(/\\s+/g, ' ').trim();
        if (!/application|apply/i.test(cy) && !/postul|candidat|bewerb/i.test(t)) return;
        if (/optimiser|cv-optimizer/i.test(cy) || /optimiser mon cv/i.test(t)) return;
        out.buttons.push({tag: b.tagName.toLowerCase(), cy,
                          text: t.slice(0, 45),
                          visible: !!(b.offsetWidth || b.offsetHeight)});
      });
      return out;
    }""")


def shape_of(page) -> dict:
    return page.evaluate("""() => {
      const out = {url: location.href, host: location.hostname,
                   title: document.title, forms: 0, fields: [], submit: []};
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
          label, required: !!el.required, visible: !!(el.offsetWidth || el.offsetHeight),
          options: el.tagName === 'SELECT'
            ? Array.from(el.options).slice(0, 10).map(o => o.text.trim()).filter(Boolean) : null});
      });
      document.querySelectorAll('button[type=submit],input[type=submit]').forEach((b) => {
        const t = (b.innerText || b.value || '').replace(/\\s+/g, ' ').trim();
        if (t) out.submit.push(t.slice(0, 40));
      });
      return out;
    }""")


def is_friend_form(shape: dict) -> bool:
    names = {(f["name"] or "").lower() for f in shape["fields"]}
    return sum(1 for m in FRIEND_MARKERS if any(m in n for n in names)) >= 2


def follow_click(page, label: str):
    """Click the *visible* instance of the button and follow the result.

    The page renders one button per responsive breakpoint; only one is
    displayed. `get_by_role(...).first` can land on the hidden copy, whose click
    silently does nothing — that is what made three sites look like "the click
    opens nothing".
    """
    ctx = page.context
    before = {id(p) for p in ctx.pages}
    start_url = page.url

    clicked = False
    for cy in ("dynamic-application-button", "apply-button-external"):
        try:
            els = page.locator(f'[data-cy="{cy}"]')
            for i in range(els.count()):
                el = els.nth(i)
                if el.is_visible() and el.inner_text().strip().lower().startswith(
                        label.lower()[:12]):
                    el.click(timeout=8000)
                    clicked = True
                    break
        except Exception:
            pass
        if clicked:
            break
    if not clicked:
        try:
            page.get_by_role("button", name=label, exact=True).first.click(timeout=8000)
            clicked = True
        except Exception:
            return page, False

    target, new_tab = page, False
    for _ in range(50):
        page.wait_for_timeout(500)
        fresh = [p for p in ctx.pages if id(p) not in before]
        if fresh:
            target, new_tab = fresh[-1], True
            break
        if page.url != start_url and "/detail/" not in page.url:
            break
        fields = page.evaluate(
            "() => document.querySelectorAll('input:not([type=hidden]),textarea,select').length")
        if fields and page.url != start_url:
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
    target.wait_for_timeout(1500)
    return target, new_tab


def main() -> int:
    log(f"site: {CFG['host']} (route /{CFG['route']}/)  port {PORT}")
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
            log("Chrome injoignable")
            return 1

        ctx = browser.contexts[0]
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        search_url = CFG["search"].format(
            term=TERM.replace(" ", "%20"), loc=CITY.replace(" ", "%20"))

        log("\n== session ==")
        page.goto(search_url, wait_until="domcontentloaded")
        page.wait_for_timeout(3000)
        dismiss(page)
        state = "auth" if logged_in(page) else "anon"
        log(f"  {state}")
        if state == "anon" and LOGIN_FILE:
            log("  connexion…")
            log(f"  {do_login(page, SITE_KEY)}")
            page.goto(search_url, wait_until="domcontentloaded")
            page.wait_for_timeout(2500)
            dismiss(page)
            state = "auth" if logged_in(page) else "anon"
            log(f"  après: {state}")

        log(f"\n== résultats ({search_url[:70]}) ==")
        cards = page.evaluate("""() => {
          const out = [];
          document.querySelectorAll('[data-cy="serp-item"]').forEach((card) => {
            const a = card.querySelector('a[href*="/detail/"]');
            if (!a) return;
            const href = new URL(a.getAttribute('href'), location.origin).href;
            if (out.some(x => x.href === href)) return;
            out.push({href, text: (card.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 85)});
          });
          return out;
        }""")
        if not cards:
            # Fallback: some frontends do not use data-cy on the SERP.
            cards = page.evaluate("""() => {
              const out = [];
              document.querySelectorAll('a[href*="/detail/"]').forEach((a) => {
                const href = new URL(a.getAttribute('href'), location.origin).href;
                if (out.some(x => x.href === href)) return;
                out.push({href, text: (a.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 85)});
              });
              return out;
            }""")
        log(f"  {len(cards)} annonces")

        reached, skipped = [], []
        for index, card in enumerate(cards[:MAX], 1):
            log(f"\n== {index}. {card['text'][:56]} ==")
            page.goto(card["href"], wait_until="domcontentloaded")
            page.wait_for_timeout(2300)
            dismiss(page)

            state_info = apply_state(page)
            log(f"  {state_info['h1']!r}")
            if not state_info["buttons"]:
                log("  aucun contrôle de candidature")
                skipped.append({"offer": card, "why": "aucun bouton"})
                continue

            choice, done = None, False
            for b in state_info["buttons"]:
                low = b["text"].lower()
                if any(d in low for d in DONE_LABELS):
                    done = True
                    break
                if any(o in low for o in OPEN_LABELS):
                    choice = b
                    break
            if done:
                log("  déjà postulé — on passe")
                skipped.append({"offer": card, "why": "déjà postulé"})
                continue
            if choice is None:
                log(f"  libellé non reconnu: {[b['text'] for b in state_info['buttons']]}")
                skipped.append({"offer": card, "why": "libellé inconnu"})
                continue

            log(f"  clic {choice['text']!r} (cy={choice['cy']})")
            target, new_tab = follow_click(page, choice["text"])
            log(f"  → {'nouvel onglet' if new_tab else 'même onglet'} : {target.url[:78]}")

            shape = shape_of(target)
            kind = ("interne" if CFG["host"] in shape["host"]
                    else f"ATS:{shape['host']}")

            if "auth." in shape["host"]:
                log("  → LOGIN requis")
                skipped.append({"offer": card, "why": "login"})
            elif is_friend_form(shape):
                log("  → REJETÉ: envoi à un ami")
                skipped.append({"offer": card, "why": "envoi à un ami"})
            elif not shape["fields"]:
                log(f"  → aucun champ ({shape['title'][:50]!r})")
                skipped.append({"offer": card, "why": "aucun champ"})
            else:
                log(f"  → {kind} · {len(shape['fields'])} champs")
                for f in shape["fields"]:
                    log(f"       {f['tag']:8} {(f['name'] or f['id'] or '?'):<30} "
                        f"{(f['type'] or '-'):<10} {'REQ' if f['required'] else '   '} "
                        f"{str(f['label'])[:36]}")
                reached.append({"offer": card, "label": choice["text"],
                                "kind": kind, "shape": shape})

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

        path = OUT / f"out-{SITE_KEY}-reached.json"
        path.write_text(json.dumps({"site": SITE_KEY, "search": search_url,
                                    "reached": reached, "skipped": skipped},
                                   ensure_ascii=False, indent=1), encoding="utf-8")
        log(f"\nrapport: {path}")
        log(f"formulaires atteints: {len(reached)}")
        for r in reached:
            log(f"  {r['kind']} — {r['offer']['text'][:48]}")
        if len(reached) >= 2:
            a = {f["name"] or f["id"] for f in reached[0]["shape"]["fields"]}
            b = {f["name"] or f["id"] for f in reached[1]["shape"]["fields"]}
            log(f"  communs: {sorted(x for x in a & b if x)}")
        return 0 if len(reached) >= 2 else 3


if __name__ == "__main__":
    raise SystemExit(main())
