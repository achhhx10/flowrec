#!/usr/bin/env python3
"""Search a job board through its OWN search box instead of a guessed URL.

Why this exists: every hand-written search URL was wrong at least once --
meteojob `/fr/jobs` 404, jobijoba `/fr/offres-emploi/...` 404, lesjeudis
`/emploi/recherche` dropped. Rebuilding a site's query string from memory is a
guess about internals that change without notice; typing into the box the site
actually ships is a guess only about the box, which is visible on screen.

Strategy, in order of preference:
  1. the search input on the HOME page (most stable placement);
  2. the search input on a `/jobs`, `/offres`, `/emploi` landing page;
  3. a documented `--search-url` fallback, only if the UI has no usable input.

Usage:
    .venv/bin/python tests/search_via_ui.py xing --term commercial --location Neuchâtel
"""
from __future__ import annotations

import argparse
import json
import sys

CDP = "http://127.0.0.1:9333"

SITES: dict[str, dict] = {
    "xing": {
        "home": "https://www.xing.com/",
        # The site serves an ENGLISH job-search landing with a single AI search
        # input that has no name and a generated React id; placeholder is the
        # only stable handle. Location is not offered on this landing page.
        "keyword_inputs": ["input[placeholder*='Find your next job']",
                           "input[placeholder*='job']", "input[type=search]"],
        "location_inputs": [],
        "submit": ["button[type=submit]", "button:has-text('Search')",
                   "button:has-text('Jobs finden')"],
        "login": ["Log in", "Einloggen", "Anmelden"],
        "consent": ["Accept all", "Alle akzeptieren", "Tout accepter", "Accept"],
    },
    "efinancialcareers": {
        "home": "https://www.efinancialcareers.fr/",
        # The keyword box has neither name nor id -- only a placeholder. There
        # are also two email inputs (newsletter) that must not be matched.
        "keyword_inputs": ["input[placeholder*='Intitulé du poste']",
                           "input[placeholder*='mots-clés']",
                           "input[name='keywords']", "input[type=search]"],
        "location_inputs": ["#location-search", "input[placeholder='Localisation']"],
        "submit": ["button[type=submit]", "button:has-text('Rechercher')"],
        "login": ["Connexion", "Se connecter", "S'identifier"],
    },
    "figaroemploi": {
        "home": "https://emploi.lefigaro.fr/",
        # The hero search has NO name attribute -- only ids and placeholders,
        # so name-based selectors found nothing.
        "keyword_inputs": ["#home-search-hp-autocomplete",
                           "input[placeholder*='Quel emploi']",
                           "input[name='keyword']"],
        "location_inputs": ["input.location-input",
                            "input[placeholder*='Ville, département']"],
        "submit": ["button[type=submit]", "button:has-text('Rechercher')",
                   ".btn-search", "button:has-text('Trouver')"],
        "login": ["Connexion", "Se connecter"],
    },
    "welcometothejungle": {
        "home": "https://www.welcometothejungle.com/fr/jobs",
        "keyword_inputs": ["input[data-testid=jobs-hero-search-input]",
                           "input[placeholder*='job']", "input[type=search]"],
        "location_inputs": [],
        "submit": ["button[data-testid=jobs-hero-search-button]",
                   "button:has-text('Rechercher')"],
        "login": ["Se connecter"],
        "consent": ["OK pour moi", "Tout accepter"],
    },
}


def dismiss_consent(page, labels: list[str]) -> str | None:
    """Dismiss a consent banner, including banners inside an iframe.

    CMP overlays (appconsent, Didomi, Onetrust) frequently render in a
    `srcdoc` iframe; the buttons are then invisible to `page.locator`, and
    worse, the iframe intercepts pointer events so every later click retries
    until it times out. Both layers must be handled.
    """
    wanted = {l.upper() for l in labels}
    for frame in page.frames:
        try:
            clicked = frame.evaluate(
                """(wanted) => {
                  const norm = s => (s || '').replace(/\s+/g, ' ').trim().toUpperCase();
                  const els = Array.from(document.querySelectorAll('button,a,[role=button]'));
                  for (const el of els) {
                    if (wanted.includes(norm(el.innerText))) { el.click(); return norm(el.innerText); }
                  }
                  return null;
                }""",
                list(wanted),
            )
            if clicked:
                return clicked
        except Exception:
            continue
    return None


def dismiss_overlays(page) -> list[str]:
    """Close blocking popups that are not CMP banners.

    Angular sites (efinancialcareers) open a Google Sign-In popup on load whose
    `.popup-overlay` swallows every pointer event, so the search box cannot be
    clicked. Closing by its own close control is enough; nothing is submitted.
    """
    closed = []
    for sel in ("[aria-label='Close popup']", "[aria-label='Fermer']",
                "button[aria-label*='Close']", ".popup-close", ".modal-close"):
        try:
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible():
                loc.click(timeout=2500)
                closed.append(sel)
                page.wait_for_timeout(700)
        except Exception:
            continue
    if not closed:
        # Last resort: hide any overlay that covers the page.
        try:
            hidden = page.evaluate(
                """() => {
                  let n = 0;
                  document.querySelectorAll('.popup-overlay,[class*=backdrop]').forEach(e => {
                    if (e.offsetWidth || e.offsetHeight) { e.style.display = 'none'; n++; }
                  });
                  return n;
                }"""
            )
            if hidden:
                closed.append(f"{hidden} overlay(s) masqué(s)")
        except Exception:
            pass
    return closed


def first_visible(page, selectors: list[str]):
    """Return the first selector that resolves to a visible element."""
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible():
                return loc, sel
        except Exception:
            continue
    return None, None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("site")
    ap.add_argument("--term", default="commercial")
    ap.add_argument("--location", default="")
    ap.add_argument("--search-url", help="fallback URL with {term}/{location}")
    args = ap.parse_args()

    cfg = SITES.get(args.site)
    if not cfg:
        print(f"site inconnu: {args.site}; connus: {', '.join(SITES)}")
        return 2

    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(CDP)
        ctx = browser.contexts[0]
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        page.goto(cfg["home"], wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(4500)

        # Consent gates first: WTTJ renders nothing clickable until dismissed,
        # and Playwright's exact-text match fails on the padded label.
        done = dismiss_consent(page, cfg.get("consent") or [
            "TOUT ACCEPTER", "Tout accepter", "OK pour moi", "J'accepte",
            "Continuer sans accepter", "Accepter",
        ])
        if done:
            print(f"  consentement: {done}")
            page.wait_for_timeout(3500)
        overlays = dismiss_overlays(page)
        if overlays:
            print(f"  popups fermées: {overlays}")

        used = "ui"
        kw, kwsel = first_visible(page, cfg["keyword_inputs"])
        if kw is None and args.search_url:
            used = "url"
            url = args.search_url.replace("{term}", args.term).replace(
                "{location}", args.location
            )
            print(f"  moteur introuvable → URL imposée: {url[:80]}")
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(5000)
        elif kw is None:
            print("  moteur de recherche introuvable (aucun input visible)")
            return 1
        else:
            print(f"  moteur trouvé: {kwsel}")
            kw.click()
            kw.fill("")
            kw.press_sequentially(args.term, delay=45)
            page.wait_for_timeout(900)

            if args.location and cfg["location_inputs"]:
                loc, locsel = first_visible(page, cfg["location_inputs"])
                if loc is not None:
                    print(f"  lieu trouvé: {locsel}")
                    loc.click()
                    loc.fill("")
                    loc.press_sequentially(args.location, delay=45)
                    page.wait_for_timeout(1200)
                    # Suggestions must be dismissed, or a dropdown swallows Enter.
                    try:
                        page.keyboard.press("Escape")
                    except Exception:
                        pass
                    page.wait_for_timeout(300)

            before = page.url
            btn, btnsel = first_visible(page, cfg["submit"])
            if btn is not None:
                print(f"  submit: {btnsel}")
                try:
                    with page.expect_navigation(timeout=25000):
                        btn.click()
                except Exception:
                    page.wait_for_timeout(6000)
            else:
                try:
                    with page.expect_navigation(timeout=25000):
                        kw.press("Enter")
                except Exception:
                    page.wait_for_timeout(6000)
            page.wait_for_timeout(4500)
            if page.url == before:
                print("  (URL inchangée — résultat peut-être en JS)")

        print(f"\n  via {used} → {page.url[:100]}")
        info = page.evaluate(
            """() => {
              const txt = (document.body.innerText || '').replace(/\\s+/g, ' ');
              const hrefs = Array.from(document.querySelectorAll('a[href]'))
                .map(a => a.href).filter(Boolean);
              const counts = {};
              hrefs.forEach(h => {
                if (h.includes('javascript:')) return;
                const p = h.replace(/[0-9a-f]{8,}/gi, '<id>').replace(/\\d+/g, '<n>');
                counts[p.slice(0, 70)] = (counts[p.slice(0, 70)] || 0) + 1;
              });
              return {
                title: document.title.slice(0, 60),
                count: (txt.match(/([\\d\\s\\u00a0]+)\\s*offres?/i) || [])[1] || null,
                top: Object.entries(counts).sort((a, b) => b[1] - a[1]).slice(0, 8),
                body: txt.slice(0, 170),
              };
            }"""
        )
        print(f"  {info['title']}  | offres={info['count']}")
        for pat, n in info["top"]:
            print(f"    {n:>3}x {pat}")
        print(f"  corps: {info['body'][:150]}")

        for p in list(ctx.pages)[1:]:
            try:
                p.close()
            except Exception:
                pass
        return 0


if __name__ == "__main__":
    sys.exit(main())
