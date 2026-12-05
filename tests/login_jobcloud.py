"""Log in to a JobCloud frontend (jobs.ch / jobup.ch), then prove it.

Every step here cost a failure to learn, so they are written down rather than
rediscovered:

1. Start from the HOMEPAGE. The Auth0 `state` parameter is minted by the click
   on "Se connecter"; a deep link to /u/login/identifier is rejected.
2. Dismiss the cookie wall first — it sits over the login control.
3. CLEAR the e-mail field before typing. A stale value from a previous attempt
   concatenates with the new one (`a@b.com` + `a@b.com` → `a@ba@b.com`) and the
   site rejects an address that looks correct in a screenshot.
4. Never click `button[type=submit]`: Auth0 renders a hidden `aria-hidden`
   duplicate for the other breakpoint, and Playwright's click is intercepted by
   it (or by the input overlapping it). Pressing Enter inside the field submits
   the real form.
5. `Locator.fill()` alone can leave React's state empty on a controlled input,
   so the value must be typed; and on a *fresh* field, typing is enough.

Usage: login_jobcloud.py <site> [--port N] [--creds PATH]
Exit 0 = logged in and verified on a real page.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

SITES = {
    "jobs": {"home": "https://www.jobs.ch/fr/", "check": "https://www.jobs.ch/fr/offres-emplois/"},
    "jobup": {"home": "https://www.jobup.ch/fr/", "check": "https://www.jobup.ch/fr/emplois/"},
}
DEFAULT_CREDS = "/Users/devops/Desktop/auto_job/job_mdp.txt"
#: jobs.ch and jobup.ch share one JobCloud account: the jobup entry works for both.
CREDS_SERVICE = "jobup"


def log(msg=""):
    print(msg, flush=True)


def arg(flag, default=None):
    if flag in sys.argv:
        i = sys.argv.index(flag)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return default


SITE = next((a for a in sys.argv[1:] if a in SITES), "jobs")
PORT = arg("--port", "9333")
CREDS = arg("--creds", DEFAULT_CREDS)


def creds(service: str):
    """Read one service's id/password. Never logged, never stored."""
    try:
        lines = Path(CREDS).read_text(errors="replace").splitlines()
    except OSError:
        return None
    start = None
    for i, line in enumerate(lines):
        if line.strip().lower().startswith("-") and service in line.lower():
            start = i
            break
    if start is None:
        return None
    ident = secret = None
    for line in lines[start + 1:]:
        if line.strip().startswith("- ") and not line.strip().startswith("---"):
            break
        if ident is None:
            m = re.match(r"\s*id\s*:\s*(\S+)", line, re.I)
            if m:
                ident = m.group(1)
                continue
        if ident and secret is None:
            m = re.match(r"\s*(?:mdp|mot de passe|pass\w*)\s*:\s*(\S+)", line, re.I)
            if m:
                secret = m.group(1)
    return (ident, secret) if ident and secret else None


def dismiss_cookies(page) -> str:
    """Close the consent wall. It covers the login button, so this comes first."""
    for _ in range(3):
        cands = page.evaluate("""() => {
          const out = [];
          document.querySelectorAll('button,a,[role=button]').forEach((b) => {
            const t = (b.innerText || b.value || '').replace(/\\s+/g, ' ').trim();
            if (!t || t.length > 60) return;
            if (!/tout accepter|accepter|accept all|alle akzeptieren|zustimmen|^ok$/i.test(t)) return;
            if (!(b.offsetWidth || b.offsetHeight)) return;
            out.push(t);
          });
          return out;
        }""")
        if not cands:
            return "aucune bannière"
        for text in cands:
            try:
                el = page.locator(f"button:has-text('{text}')").first
                if el.count() and el.is_visible():
                    el.click(timeout=3000)
                    page.wait_for_timeout(900)
                    return text
            except Exception:
                continue
        page.wait_for_timeout(600)
    return "bannière persistante"


def signed_in(page) -> bool:
    """Judge by the header: a signed-in JobCloud shows initials, not 'Se connecter'."""
    try:
        body = page.inner_text("body") or ""
    except Exception:
        return False
    return not bool(re.search(r"Se connecter|Anmelden", body))


def main() -> int:
    pair = creds(CREDS_SERVICE)
    if not pair:
        log(f"identifiants introuvables ({CREDS_SERVICE})")
        return 2
    ident, secret = pair
    cfg = SITES[SITE]

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
        ctx = browser.contexts[0]
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        log(f"== {SITE} : page d'accueil ==")
        page.goto(cfg["home"], wait_until="domcontentloaded")
        page.wait_for_timeout(3000)
        log(f"  cookies: {dismiss_cookies(page)}")

        if signed_in(page):
            log("  déjà connecté")
        else:
            log("\n== connexion ==")
            clicked = False
            for sel in ("button:has-text('Se connecter')", "a:has-text('Se connecter')",
                        "a[href*='auth.']", "[data-cy='login-link']"):
                try:
                    el = page.locator(sel).first
                    if el.count() and el.is_visible():
                        el.click(timeout=7000)
                        clicked = True
                        break
                except Exception:
                    continue
            if not clicked:
                log("  bouton 'Se connecter' introuvable")
                return 3

            page.wait_for_url(lambda u: "auth." in u, timeout=20000)
            page.wait_for_timeout(2500)
            dismiss_cookies(page)

            email = page.locator("#username").first
            if not email.count():
                email = page.locator("input[type='email']").first
            if not email.count():
                log("  champ e-mail introuvable")
                return 4
            email.click()
            email.fill("")              # a stale value duplicates the address
            page.wait_for_timeout(200)
            email.press_sequentially(ident, delay=35)
            page.wait_for_timeout(600)
            got = email.input_value()
            log(f"  e-mail saisi: {'valide' if re.match(r'^[^@]+@[^@]+$', got) else 'INVALIDE'}")
            if got != ident:
                email.fill("")
                email.press_sequentially(ident, delay=35)
                page.wait_for_timeout(400)

            # Enter, not the button: the visible submit is a hidden duplicate.
            email.press("Enter")
            try:
                page.wait_for_url(lambda u: "/password" in u, timeout=20000)
            except Exception:
                page.wait_for_timeout(3000)
            if "/password" not in page.url:
                errs = page.evaluate(
                    "() => Array.from(document.querySelectorAll('[role=alert]'))"
                    ".map(e => e.innerText.trim()).filter(Boolean)")
                log(f"  pas d'étape mot de passe — {errs}")
                return 5
            log("  étape mot de passe atteinte")

            pwd = page.locator("input[type='password']").first
            pwd.wait_for(state="visible", timeout=15000)
            pwd.click()
            pwd.fill("")
            page.wait_for_timeout(200)
            pwd.press_sequentially(secret, delay=35)
            page.wait_for_timeout(500)
            pwd.press("Enter")

            for _ in range(30):
                page.wait_for_timeout(1000)
                if "auth." not in page.url:
                    break
            if "auth." in page.url:
                errs = page.evaluate(
                    "() => Array.from(document.querySelectorAll('[role=alert]'))"
                    ".map(e => e.innerText.trim()).filter(Boolean)")
                log(f"  connexion bloquée — {errs}")
                return 6

        log("\n== vérification sur une page réelle ==")
        page.goto(cfg["check"], wait_until="domcontentloaded")
        page.wait_for_timeout(3000)
        dismiss_cookies(page)
        ok = signed_in(page)
        body = (page.inner_text("body") or "").replace("\n", " ")
        log(f"  {body[:110]}")
        log(f"  RÉSULTAT: {'connecté' if ok else 'NON connecté'}")
        return 0 if ok else 7


if __name__ == "__main__":
    raise SystemExit(main())
