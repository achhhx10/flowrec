"""Log in to jobscout24.ch, then verify on a page that requires an account.

jobscout24.ch is NOT JobCloud: it is an ASP.NET MVC site with its own account
system, its own URLs and a consent modal that blocks every click until accepted.
Nothing learned on jobup.ch/jobs.ch transfers except the general lessons.

Credentials come from the `jobscout24` block of the user's file. Nothing printed.

Usage: login_scout.py [--port N]
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

PORT = sys.argv[sys.argv.index("--port") + 1] if "--port" in sys.argv else "9333"
CREDS = "/Users/devops/Desktop/auto_job/job_mdp.txt"
SERVICE = "jobscout24"
BASE = "https://www.jobscout24.ch"
PROTECTED = f"{BASE}/fr/customer/"


def log(msg=""):
    print(msg, flush=True)


def creds(service: str):
    """Read a credentials block.

    Two details this must respect, both of which made an earlier scan report
    "no credentials" for a block that exists:
      * the heading may be a bare line (`jobscout24`) rather than `- name`;
      * the password key may be `password`, `mdp`, or `mot de passe`.
    """
    try:
        lines = Path(CREDS).read_text(errors="replace").splitlines()
    except OSError:
        return None

    start = None
    for i, line in enumerate(lines):
        token = line.strip().lstrip("-").strip()
        if token.lower() == service or token.lower().startswith(service):
            start = i
            break
    if start is None:
        return None

    ident = secret = None
    for line in lines[start + 1:start + 8]:
        stripped = line.strip()
        if not stripped:
            continue
        if ident is None:
            m = re.match(r"\s*id\s*:\s*(\S+)", line, re.I)
            if m:
                ident = m.group(1)
                continue
        if ident and secret is None:
            m = re.match(r"\s*(?:password|mdp|mot de passe|pass\w*)\s*:\s*(\S+)", line, re.I)
            if m:
                secret = m.group(1)
                break
    return (ident, secret) if ident and secret else None


def accept_consent(page) -> str:
    """jobscout24 blocks the whole page behind a consent modal until accepted."""
    state = page.evaluate("""() => {
      const m = document.querySelector('#consentModalDialog');
      const bd = document.querySelector('.modal-backdrop');
      return {modal: !!(m && (m.offsetWidth || m.offsetHeight)),
              backdrop: !!(bd && bd.offsetWidth)};
    }""")
    if not state["modal"] and not state["backdrop"]:
        return "aucune modale"
    for text in ("Accepter tout", "Accepter la sélection", "Accepter"):
        try:
            el = page.get_by_role("button", name=text, exact=True).first
            if el.count() and el.is_visible():
                el.click(timeout=5000)
                page.wait_for_timeout(1500)
                left = page.evaluate(
                    "() => { const m=document.querySelector('#consentModalDialog');"
                    " const b=document.querySelector('.modal-backdrop');"
                    " return !!(m&&(m.offsetWidth||m.offsetHeight))||!!(b&&b.offsetWidth); }")
                if not left:
                    return f"acceptée ({text})"
        except Exception:
            continue
    # Last resort: the backdrop alone still swallows clicks.
    page.evaluate("""() => {
      const m = document.querySelector('#consentModalDialog');
      if (m) { m.classList.remove('show'); m.style.display = 'none'; }
      document.querySelectorAll('.modal-backdrop').forEach((b) => b.remove());
      document.body.classList.remove('modal-open');
    }""")
    page.wait_for_timeout(500)
    return "forcée par JS"


def type_safe(el, text: str) -> None:
    """Clear, then type. A stale value would concatenate with the new one."""
    el.click()
    el.fill("")
    el.press_sequentially(text, delay=35)


def main() -> int:
    pair = creds(SERVICE)
    if not pair:
        log(f"aucun bloc d'identifiants « {SERVICE} » trouvé")
        return 2
    ident, secret = pair

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
        ctx = browser.contexts[0]
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        log("== page de connexion ==")
        page.goto(f"{BASE}/fr/account/logon/", wait_until="domcontentloaded")
        page.wait_for_timeout(3000)
        log(f"  consentement: {accept_consent(page)}")

        log("\n== étape 1 : e-mail ==")
        email = page.locator("#enter-mail-input, input[name='email']").first
        if not email.count():
            log("  champ e-mail introuvable")
            return 3
        type_safe(email, ident)
        page.wait_for_timeout(500)
        log("  saisi")

        cont = page.get_by_role("button", name="Continuer", exact=True).first
        if cont.count() and cont.is_visible():
            cont.click(timeout=8000)
        else:
            email.press("Enter")
        page.wait_for_timeout(4500)
        log(f"  url: {page.url[:95]}")
        log(f"  consentement: {accept_consent(page)}")

        log("\n== étape 2 : mot de passe ==")
        pwd = page.locator("input[type='password']").first
        if not pwd.count():
            body = (page.inner_text("body") or "").replace("\n", " ")
            log(f"  pas de champ mot de passe — {body[:180]}")
            return 4
        pwd.wait_for(state="visible", timeout=12000)
        type_safe(pwd, secret)
        page.wait_for_timeout(500)
        log("  saisi")

        submit = page.locator("button[type=submit], input[type=submit]").first
        if submit.count() and submit.is_visible():
            submit.click(timeout=9000)
        else:
            pwd.press("Enter")
        page.wait_for_timeout(6000)
        accept_consent(page)
        log(f"  url: {page.url[:95]}")

        log("\n== vérification sur une page protégée ==")
        page.goto(PROTECTED, wait_until="domcontentloaded")
        page.wait_for_timeout(3000)
        accept_consent(page)
        body = (page.inner_text("body") or "").replace("\n", " ")
        redirected = "logon" in page.url or "account" in page.url
        log(f"  url: {page.url[:95]}")
        log(f"  {body[:150]}")
        ok = not redirected and "geschützt" not in body and "protégé" not in body
        log(f"  RÉSULTAT: {'connecté' if ok else 'NON connecté'}")
        return 0 if ok else 5


if __name__ == "__main__":
    raise SystemExit(main())
