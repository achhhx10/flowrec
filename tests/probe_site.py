#!/usr/bin/env python3
"""Probe a job board's real search shape before running the explorer.

Every hand-guessed search URL so far was wrong at least once: meteojob's
`/fr/jobs` 404s, jobijoba's `/fr/offres-emploi/...` 404s, lesjeudis dropped its
`/emploi/recherche` endpoint entirely. Guessing costs a full exploration run
each time. This probes candidates cheaply, reports which one actually returns
offers, and prints the offer-link pattern so `SITES` can be filled with fact
instead of invention.

Usage:
    .venv/bin/python tests/probe_site.py jobteaser
    .venv/bin/python tests/probe_site.py welcometothejungle --term commercial --location Montpellier
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from urllib.parse import quote_plus

CDP = "http://127.0.0.1:9333"

#: Candidate search shapes per site. First entry is the best guess; the rest are
#: fallbacks. `{term}`/`{location}` are substituted URL-encoded.
PROBES: dict[str, list[str]] = {
    "jobteaser": [
        "https://www.jobteaser.com/fr/job-offers?query={term}&location={location}",
        "https://www.jobteaser.com/fr/job-offers?search%5Bquery%5D={term}&search%5Blocation%5D={location}",
        "https://www.jobteaser.com/fr/job-offers",
        "https://www.jobteaser.com/fr",
    ],
    "welcometothejungle": [
        "https://www.welcometothejungle.com/fr/jobs?query={term}&aroundQuery={location}",
        "https://www.welcometothejungle.com/fr/jobs?refinementList%5Boffices.city%5D%5B0%5D={location}&query={term}",
        "https://www.welcometothejungle.com/fr/jobs",
    ],
    "glassdoor": [
        "https://www.glassdoor.fr/Job/france-jobs.htm?sc.keyword={term}&locT=C&locKeyword={location}",
        "https://www.glassdoor.fr/Emploi/index.htm",
        "https://www.glassdoor.fr/",
    ],
    "figaroemploi": [
        "https://emploi.lefigaro.fr/recherche-jobs?keyword={term}&location={location}",
        "https://emploi.lefigaro.fr/emploi/recherche?q={term}&l={location}",
        "https://emploi.lefigaro.fr/",
    ],
    "francetravail": [
        "https://candidat.francetravail.fr/offres/recherche?motsCles={term}&lieux={location}",
        "https://candidat.francetravail.fr/offres/recherche",
        "https://www.francetravail.fr/",
    ],
    "efinancialcareers": [
        "https://www.efinancialcareers.fr/jobs?keywords={term}&location={location}",
        "https://www.efinancialcareers.fr/",
    ],
    "xing": [
        "https://www.xing.com/jobs/search?keywords={term}&location={location}",
        "https://www.xing.com/jobs",
    ],
}


def pattern_of(hrefs: list[str]) -> list[tuple[str, int]]:
    """Collapse hrefs into countable path shapes."""
    counts: dict[str, int] = {}
    for h in hrefs:
        if not h or h.startswith("#") or len(h) < 8:
            continue
        p = re.sub(r"[0-9a-f]{8,}", "<id>", h, flags=re.I)
        p = re.sub(r"\d+", "<n>", p)
        counts[p[:60]] = counts.get(p[:60], 0) + 1
    return sorted(counts.items(), key=lambda kv: -kv[1])[:8]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("site")
    ap.add_argument("--term", default="commercial")
    ap.add_argument("--location", default="Montpellier")
    args = ap.parse_args()

    if args.site not in PROBES:
        print(f"site inconnu: {args.site}; connus: {', '.join(PROBES)}")
        return 2

    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(CDP)
        ctx = browser.contexts[0]
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        for tpl in PROBES[args.site]:
            url = tpl.replace("{term}", quote_plus(args.term)).replace(
                "{location}", quote_plus(args.location)
            )
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(4500)
            except Exception as exc:
                print(f"ERREUR  {url[:78]}\n          {type(exc).__name__}")
                continue

            info = page.evaluate(
                """() => {
                  const hrefs = Array.from(document.querySelectorAll('a[href]'))
                    .map(a => a.getAttribute('href') || '').filter(Boolean);
                  const txt = (document.body.innerText || '').replace(/\\s+/g,' ');
                  return {
                    title: document.title.slice(0, 60),
                    url: location.href,
                    is404: /404|introuvable|not found/i.test(document.title),
                    total: hrefs.length,
                    count: (txt.match(/([\\d\\s\\u00a0]+)\\s*offres?/i) || [])[1] || null,
                    hrefs: hrefs.slice(0, 600),
                    body: txt.slice(0, 130),
                  };
                }"""
            )

            flag = "ERR " if info["is404"] else "OK  "
            print(f"{flag} {url[:74]}")
            print(f"     → {info['url'][:74]}")
            print(f"     {info['title']}  | offres={info['count']}  liens={info['total']}")
            if not info["is404"]:
                for pat, n in pattern_of(info["hrefs"]):
                    print(f"       {n:>3}x {pat}")
            print()

        # Leave exactly one tab.
        pages = list(ctx.pages)
        for p in pages[1:]:
            try:
                p.close()
            except Exception:
                pass
        return 0


if __name__ == "__main__":
    sys.exit(main())
