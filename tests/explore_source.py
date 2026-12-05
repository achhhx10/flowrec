"""Generic explorer: log in, search, sort by date, reach application forms.

One driver, one site at a time. The per-site knowledge lives in SITES (selectors
where they are known) and in `recon/<site>.json` (what was measured). Everything
else is heuristic, because eleven job boards will not share selectors.

Protocol (from the user):
  1. log in with the stored credentials;
  2. search with a sensible term and location;
  3. sort by date;
  4. open offers until 2-3 application forms are reached;
  5. if credentials do not suffice -> try without logging in;
  6. if that fails too -> record the reason and stop.

Never creates an account. Never submits an application. Never prints credentials.

Usage:
    explore_source.py <site> [--port N] [--max N] [--term T] [--location L]
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

OUT = Path("/Users/devops/Desktop/flowrec")
RECON = OUT / "recon"
CREDS = "/Users/devops/Desktop/auto_job/job_mdp.txt"

#: Per-site knowledge. `home` is where the login button lives; `search` is a
#: template filled with {term} and {location}.
SITES = {
    "hellowork": {
        "creds": "hellowork", "home": "https://www.hellowork.com/fr-fr/",
        "search": "https://www.hellowork.com/fr-fr/emploi/recherche.html?k={term}&l={location}",
        # Offer pages: /fr-fr/emplois/<id>.html — without an explicit pattern the
        # extractor also returns the account menu ("Mon espace", "Mes alertes"),
        # which is how 8 of the first 8 "offers" turned out to be navigation.
        "offer_re": r"/fr-fr/emplois/\d+\.html",
        "login": ["Se connecter", "Connexion"],
    },
    "meteojob": {
        "creds": "meteojob", "home": "https://www.meteojob.com/",
        # Meteojob has no URL search: /fr/jobs is a 404 and /offres-emploi?what=
        # renders the form without results. The personalised feed is the way in.
        "search": "https://www.meteojob.com/jobs/meteo",
        "offer_re": r"/jobs/\d+",
        "login": ["Mon compte", "Connexion", "Se connecter"],
        # Native application is an UPLOAD, not a form: the detail page shows
        # "Postuler avec mon CV" with a single `#applicationResume` file input,
        # and Meteojob then extracts the data itself. There is no field-by-field
        # form to reach, so `reached` will only ever contain third-party ATS.
        "native_apply": "upload_cv",
    },
    "jobijoba": {
        "creds": "jobijoba", "home": "https://www.jobijoba.com/fr/",
        # /fr/offres-emploi/... is a 404. The working shape is a metier/city
        # slug; offers are /fr/annonce/<n>/<hex>.
        "search": "https://www.jobijoba.com/fr/emploi/{term}/{location}",
        "offer_re": r"jobijoba\.com/fr/annonce/\d+/[0-9a-f]+",
        "login": ["Se connecter", "Connexion", "Mon compte"],
    },
    "lesjeudis": {
        "creds": "lesjeudis", "home": "https://lesjeudis.com/",
        # No search endpoint: /emploi/recherche is a 404. Offers live under a
        # metier/location path, and the metier vocabulary is TECH ONLY --
        # "commercial" 404s, "sales" is parsed as a location. Direct apply works
        # without login (`direct-apply-*` fields).
        "search": "https://lesjeudis.com/emploi/{term}/{location}",
        "offer_re": r"/offers/[a-z0-9-]+",
        "login": ["Se connecter", "Connexion"],
    },
    "jobteaser": {
        "creds": "jobteaser", "home": "https://www.jobteaser.com/fr",
        "search": "https://www.jobteaser.com/fr/job-offers?query={term}&location={location}",
    },
    "welcometothejungle": {
        "creds": "welcomme to the jungle", "home": "https://www.welcometothejungle.com/fr",
        "search": "https://www.welcometothejungle.com/fr/jobs?query={term}&aroundQuery={location}",
    },
    "glassdoor": {
        "creds": "glassdoor", "home": "https://www.glassdoor.fr/",
        "search": "https://www.glassdoor.fr/Job/{location}-{term}-emplois-SRCH_IL.0,14_IC{location}-KO0,10.htm",
    },
    "lefigaro": {
        "creds": "le figaro emploi", "home": "https://emploi.lefigaro.fr/",
        "search": "https://emploi.lefigaro.fr/recherche-jobs?q={term}&l={location}",
    },
    "francetravail": {
        "creds": "france travail", "home": "https://candidat.francetravail.fr/",
        "search": "https://candidat.francetravail.fr/offres/recherche?motsCles={term}&lieux={location}",
    },
    "efinancialcareers": {
        "creds": "efinancialcareers", "home": "https://www.efinancialcareers.fr/",
        # Angular SPA: the keyword box has no name/id, and a Google Sign-In
        # popup intercepts pointer events. Search is driven by JS-set values.
        "search_ui": {
            "keyword": ["input[placeholder*='Intitulé du poste']", "input[type=search]"],
            "location": ["#location-search", "input[placeholder='Localisation']"],
            "submit": ["button[type=submit]", "button:has-text('Rechercher')"],
            "js_set": True,
        },
        # Offers are `/emploi-<Pays>-<Ville>-<titre>.id<digits>`; requiring the
        # `.id<digits>` suffix keeps the search chips (Trader, Stage, ...) out.
        "offer_re": r"efinancialcareers\.fr/emploi-[^/]*\.id\d+",
        # Auth lives in #efcRegistrationWidget: email -> "Continuer" -> password.
        "login_steps": "efc_widget",
        "login": ["Se connecter", "Connexion"],
    },
    "xing": {
        "creds": "xing", "home": "https://www.xing.com/",
        # The clean `?keywords=&location=` search redirects to
        # /jobs/search/ki?...&id=<hash> and renders 17 real offers. The home page
        # only ships a fake input (data-testid=search-bar-fake-input, aria-hidden)
        # that opens a dialog exposing a Location field alone.
        "search": "https://www.xing.com/jobs/search?keywords={term}&location={location}",
        "offer_re": r"xing\.com/jobs/[a-z0-9-]+-\d+|^/jobs/[a-z0-9-]+-\d+",
        "login": ["Log in", "Einloggen", "Anmelden"],
        "consent_first": True,
        # "Easy apply" opens /jobs/custom-apply/<slug> (<n>): a 4-step form
        # (contact -> documents -> questions -> review) with react-aria names.
        "apply_route": "custom-apply",
    },
    "figaroemploi": {
        "creds": "figaroemploi", "home": "https://emploi.lefigaro.fr/",
        # Search MUST go through the site's own box: the results URL carries a
        # base64 `q` payload (`cT1jb21tZXJjaWFsJmpvYkRhdGVzPWFsbA==`), so no
        # hand-written query string can be correct. `search_ui` drives the form.
        "search_ui": {
            "keyword": ["#home-search-hp-autocomplete", "input[placeholder*='Quel emploi']"],
            "location": ["input.location-input", "input[placeholder*='Ville']"],
            "submit": ["button:has-text('Rechercher')", "button[type=submit]"],
            "consent": ["TOUT ACCEPTER", "Continuer sans accepter", "Tout accepter"],
        },
        "offer_re": r"emploi\.lefigaro\.fr/offres-emploi/\d+",
        "login": ["Connexion", "Se connecter"],
    },
}

LOGIN_TEXTS = ("connexion", "se connecter", "s'identifier", "s’identifier",
               "login", "log in", "sign in", "anmelden", "einloggen",
               "mon compte", "espace candidat")
PWD_HINTS = ("password", "mot de passe", "passwort", "mdp")
USER_HINTS = ("email", "e-mail", "courriel", "identifiant", "username", "login",
              "adresse")

SIGNUP_MARKERS = ("registrierung", "/register", "/signup", "/inscription",
                  "account/logon", "/login", "creer-un-compte", "creer_compte")
CHROME_FIELDS = ("search", "recherche", "keyword", "motscles", "where", "location",
                 "lieu", "region", "q", "l", "k", "what", "query", "csrf", "token",
                 "captcha", "website", "honeypot")


def log(msg=""):
    print(msg, flush=True)


def arg(flag, default=None):
    if flag in sys.argv:
        i = sys.argv.index(flag)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return default


SITE = next((a for a in sys.argv[1:] if a in SITES), None)
PORT = arg("--port", "9333")
MAX_OFFERS = int(arg("--max", "8"))
WANT_FORMS = int(arg("--want", "3"))
TERM = arg("--term", "commercial")
LOCATION = arg("--location", "Montpellier")


# ------------------------------------------------------------------ creds

def creds_for(name: str):
    """Read a credentials block by fuzzy heading match."""
    try:
        lines = Path(CREDS).read_text(errors="replace").splitlines()
    except OSError:
        return None
    # Headings are free text ("- le figaro emploi", "- efinancialcareers.com")
    # while lookup keys are slugs ("figaroemploi"). Comparing raw strings missed
    # every multi-word heading, so a site with real credentials was reported as
    # "pas d'identifiants".
    norm = lambda t: re.sub(r"[^a-z0-9]", "", t.lower())
    want = norm(name)
    start = None
    for i, line in enumerate(lines):
        raw = line.strip().lstrip("-").strip()
        if not raw or ":" in raw:
            continue
        token = norm(raw)
        if not token:
            continue
        if want in token or token in want:
            start = i
            break
    if start is None:
        return None
    ident = secret = None
    for line in lines[start + 1:start + 8]:
        if ident is None:
            m = re.match(r"\s*id\s*:\s*(\S+)", line, re.I)
            if m:
                ident = m.group(1)
                continue
        if ident and secret is None:
            m = re.match(r"\s*(?:password|mdp|mot de passe|pass\w*)\s*:\s*(\S+)",
                         line, re.I)
            if m:
                secret = m.group(1)
                break
    return (ident, secret) if ident and secret else None


# ----------------------------------------------------------------- helpers

#: A challenge wall (Cloudflare interstitial, Turnstile, reCAPTCHA) is not content.
CHALLENGE_SIGNS = ("security check", "vérification supplémentaire",
                   "un instant", "just a moment", "vérification en cours",
                   "checking your browser", "attention required",
                   "captcha", "are you a robot", "je ne suis pas un robot")


def is_challenge(page) -> bool:
    """True when the page is an anti-bot wall rather than the requested content."""
    try:
        blob = (page.title() + " " + (page.inner_text("body") or ""))[:1200].lower()
    except Exception:
        return False
    return any(sign in blob for sign in CHALLENGE_SIGNS)


def pass_challenge(page, attempts: int = 2) -> str:
    """Try a wall at most `attempts` times, clicking an ordinary control if one
    is offered. Turnstile widgets that need a real attestation are not solved;
    the two attempts cover walls that clear on a click, a reload, or a short wait.
    """
    for attempt in range(1, attempts + 1):
        if not is_challenge(page):
            return "pas de mur"
        log(f"     mur anti-bot détecté (tentative {attempt}/{attempts})")
        # A plain control is fair game: back-home links, reload, "continuer".
        hit = page.evaluate("""() => {
          const re = /(revenir|retour|reload|recharger|r[ée]essayer|continuer|accueil|home|verify)/i;
          for (const b of document.querySelectorAll('a,button,[role=button]')) {
            const t = (b.innerText || '').trim();
            if (!t || t.length > 30 || !re.test(t)) continue;
            if (!(b.offsetWidth || b.offsetHeight)) continue;
            b.click();
            return t;
          }
          return null;
        }""")
        if hit:
            log(f"     clic {hit!r}")
            page.wait_for_timeout(6000)
        else:
            try:
                page.reload(wait_until="domcontentloaded", timeout=30000)
            except Exception:
                pass
            page.wait_for_timeout(8000)
        if not is_challenge(page):
            return f"passé (tentative {attempt})"
    return "mur persistant"


def trim_tabs(page, keep_url_prefixes=("hellowork", "meteojob", "jobijoba")):
    """Close every tab except one.

    Explorer runs leave a tab per offer behind; five of them were sitting open
    during a single site pass. Keeping exactly one tab is both polite and what
    the user asked for, and it also keeps `pages[-1]` from being a stale tab.
    """
    ctx = page.context
    pages = list(ctx.pages)
    if len(pages) <= 1:
        return
    target = None
    for p in pages:
        try:
            if any(k in p.url for k in keep_url_prefixes):
                target = p
                break
        except Exception:
            continue
    target = target or pages[0]
    for p in pages:
        if p is target:
            continue
        try:
            p.close()
        except Exception:
            pass
    try:
        target.bring_to_front()
    except Exception:
        pass


def remember_credentials(page, origin: str, ident: str, secret: str) -> str:
    """Ask Chrome to save the login so it autofills next time.

    Three layers exist, and only the first two are reliable:

    1. **Session cookies** — already handled: they live in the profile
       (`--user-data-dir`), so a successful login survives restarts without
       anything here.
    2. **Credential Management API** (`navigator.credentials.store`) — what a
       real login form calls. Chrome may then show its "save password?" bubble.
       It requires a secure origin and, in a scripted context, the bubble may be
       suppressed by the browser's own policy; a silent no-op is expected and is
       not an error.
    3. **`Login Data` SQLite** in the profile — deliberately NOT touched. It is
       encrypted against the OS keychain, and writing into it would bypass the
       user's own consent. Reporting "saved" on that basis would be a lie.

    Returns a short verdict.
    """
    try:
        result = page.evaluate("""async ([origin, ident, secret]) => {
          try {
            if (!window.PasswordCredential || !navigator.credentials) return 'api absente';
            if (!window.isSecureContext) return 'contexte non sécurisé';
            const cred = new PasswordCredential({ id: ident, password: secret, name: ident });
            await navigator.credentials.store(cred);
            return 'demandé à Chrome';
          } catch (e) { return 'refusé: ' + (e && e.name); }
        }""", [origin, ident, secret])
        return str(result)
    except Exception as exc:
        return f"erreur: {type(exc).__name__}"

def drop_cmp(page) -> int:
    """Remove a consent-management overlay from the DOM.

    Usercentrics (`#usercentrics-cmp-ui`) re-mounts on navigation and its
    <aside> intercepts pointer events, so on login.xing.com every click on
    `#username` retried for 30s and failed. Accepting is not always offered on
    a sub-domain; removing the node is what makes the form usable.
    """
    try:
        return page.evaluate("""() => {
          let n = 0;
          ['#usercentrics-cmp-ui', 'aside[data-nosnippet]'].forEach(sel => {
            document.querySelectorAll(sel).forEach(e => { e.remove(); n++; });
          });
          return n;
        }""")
    except Exception:
        return 0


def dismiss(page) -> str:
    """Close cookie banners and consent modals. Returns what was handled."""
    done = []
    for _ in range(3):
        hit = page.evaluate("""() => {
          const re = /tout accepter|accepter et fermer|^accepter|accept all|alle akzeptieren|zustimmen|j'accepte|^ok$|autoriser/i;
          for (const b of document.querySelectorAll('button,a[role=button]')) {
            const t = (b.innerText || b.value || '').replace(/\\s+/g,' ').trim();
            if (!t || t.length > 40 || !re.test(t)) continue;
            if (!(b.offsetWidth || b.offsetHeight)) continue;
            b.click();
            return t;
          }
          return null;
        }""")
        if not hit:
            break
        done.append(hit)
        page.wait_for_timeout(1200)
    return ", ".join(done) or "aucune"


def type_safe(el, text: str) -> None:
    """Clear then type: React/Vue state needs the keystroke events, and a stale
    value would concatenate with the new one."""
    el.click()
    el.fill("")
    try:
        el.press_sequentially(text, delay=30)
    except Exception:
        el.fill(text)


def find_first(page, selectors):
    for sel in selectors:
        try:
            loc = page.locator(sel)
            for i in range(min(loc.count(), 4)):
                if loc.nth(i).is_visible():
                    return loc.nth(i)
        except Exception:
            continue
    return None


def login(page, site: str) -> str:
    """Try to sign in. Returns a short verdict string."""
    pair = creds_for(SITES[site]["creds"])
    if not pair:
        return "pas d'identifiants"
    ident, secret = pair

    # Find and follow the login entry point.
    clicked = page.evaluate("""(texts) => {
      const re = new RegExp(texts.join('|'), 'i');
      for (const b of document.querySelectorAll('a,button,[role=button]')) {
        const t = (b.innerText || '').replace(/\\s+/g,' ').trim();
        if (!t || t.length > 40 || !re.test(t)) continue;
        if (!(b.offsetWidth || b.offsetHeight)) continue;
        b.click();
        return t;
      }
      return null;
    }""", list(LOGIN_TEXTS))
    if not clicked:
        # No login control on a site that has one means the session is already
        # authenticated. Reporting "button not found" hid a successful session
        # on HelloWork and eFinancialCareers alike.
        signed_in = page.evaluate("""() => {
          const txt = document.body.innerText || '';
          return /d[ée]connexion|mon compte|mon profil|mes candidatures|se d[ée]connecter/i.test(txt);
        }""")
        return "connecté (session existante)" if signed_in else "bouton connexion introuvable"
    page.wait_for_timeout(4000)

    # Some sites open auth in a new tab.
    ctx = page.context
    if len(ctx.pages) > 1:
        page = ctx.pages[-1]
        try:
            page.wait_for_load_state("domcontentloaded", timeout=12000)
        except Exception:
            pass
        page.wait_for_timeout(2500)

    dismiss(page)
    drop_cmp(page)

    if SITES[site].get("login_steps") == "efc_widget":
        # Verified flow: the auth form lives in #efcRegistrationWidget and asks
        # for the email FIRST, then reveals the password after "Continuer".
        # Filling both at once is impossible -- the password input does not
        # exist yet -- and clicking the page's own email input instead is
        # blocked by the widget overlay, which is why this needed its own path.
        w = page.locator("#efcRegistrationWidget input[type=email]").first
        if not w.count():
            page.evaluate("""() => {
              const el = Array.from(document.querySelectorAll('button,a,[role=button]'))
                .find(e => (e.innerText||'').trim() === 'Se connecter' && e.offsetWidth);
              if (el) el.click();
            }""")
            page.wait_for_timeout(3000)
            w = page.locator("#efcRegistrationWidget input[type=email]").first
        if not w.count():
            return "widget de connexion introuvable"
        w.click(); w.fill(""); w.press_sequentially(ident, delay=40)
        page.wait_for_timeout(700)
        page.evaluate("""() => {
          const b = Array.from(document.querySelectorAll('#efcRegistrationWidget button'))
            .find(e => /continuer|suivant|next/i.test((e.innerText||'').trim()));
          if (b) b.click();
        }""")
        page.wait_for_timeout(5000)
        pwd = page.locator("#efcRegistrationWidget input[type=password]").first
        if not pwd.count():
            return "échec: étape mot de passe absente"
        pwd.click(); pwd.fill(""); pwd.press_sequentially(secret, delay=40)
        page.wait_for_timeout(700)
        page.evaluate("""() => {
          const b = Array.from(document.querySelectorAll('#efcRegistrationWidget button'))
            .find(e => /se connecter|valider|connexion|log in/i.test((e.innerText||'').trim()));
          if (b) b.click();
        }""")
        page.wait_for_timeout(9000)
        still = page.evaluate("""() => !!Array.from(document.querySelectorAll('button,a'))
          .find(e => /^(se connecter|connexion)$/i.test((e.innerText||'').trim()) && e.offsetWidth)""")
        return "échec: formulaire encore affiché" if still else "connecté"

    # Email field.
    email = find_first(page, [
        "input[type=email]:visible",
        "input[name*=mail i]:visible",
        "input[id*=mail i]:visible",
        "input[name*=user i]:visible",
        "input[name*=login i]:visible",
        "input[name*=identifiant i]:visible",
        "input[type=text]:visible",
    ])
    if email is None:
        return "champ identifiant introuvable"
    try:
        email.click(timeout=4000)
    except Exception:
        drop_cmp(page)
        try:
            email.click(timeout=4000)
        except Exception:
            pass
    type_safe(email, ident)
    page.wait_for_timeout(400)

    # Some flows validate the identifier first.
    pwd = find_first(page, ["input[type=password]:visible"])
    if pwd is None:
        if not submit(page):
            email.press("Enter")
        page.wait_for_timeout(4000)
        pwd = find_first(page, ["input[type=password]:visible"])
    if pwd is None:
        body = (page.inner_text("body") or "").lower()
        for marker, label in (("vérification", "2FA"), ("code", "code demandé"),
                              ("captcha", "captcha"), ("incorrect", "identifiants refusés")):
            if marker in body:
                return f"arrêt: {label}"
        return "pas d'étape mot de passe"
    type_safe(pwd, secret)
    page.wait_for_timeout(400)

    if not submit(page):
        pwd.press("Enter")
    page.wait_for_timeout(6000)

    if len(ctx.pages) > 1:
        page = ctx.pages[-1]
    for _ in range(12):
        if not re.search(r"login|connexion|signin|auth|anmelden", page.url, re.I):
            break
        page.wait_for_timeout(1000)

    body = (page.inner_text("body") or "").lower()
    if re.search(r"login|connexion|signin|auth\.|anmelden", page.url, re.I):
        for marker, label in (("vérification", "2FA"), ("code à", "code demandé"),
                              ("captcha", "captcha"), ("incorrect", "identifiants refusés"),
                              ("mot de passe oublié", "formulaire encore affiché")):
            if marker in body:
                return f"échec: {label}"
        return "échec: toujours sur la page de connexion"
    return "connecté"


def submit(page) -> bool:
    """Submit a login form by its real control.

    Clicking anything whose TEXT says "se connecter" is unreliable: lesjeudis
    shows `Je suis candidat` / `Se connecter` tabs plus a `Se connecter ->`
    submit, and the tab was clicked instead of the submit -- the form never
    sent, and the run concluded "identifiants refusés" on a perfect account.
    A real submit button therefore wins over any lookalike.
    """
    for sel in ("button[type=submit]:visible", "input[type=submit]:visible",
                "button:has-text('Se connecter'):visible",
                "button:has-text('Connexion'):visible",
                "button:has-text('Continuer'):visible",
                "button:has-text('Valider'):visible"):
        try:
            loc = page.locator(sel)
            for i in range(min(loc.count(), 3)):
                el = loc.nth(i)
                if el.is_visible():
                    el.click(timeout=6000)
                    return True
        except Exception:
            continue
    return False


def sort_by_date(page) -> str:
    """Click a date/recentness sort control if one is offered."""
    for text in ("date", "plus récentes", "Les plus récentes", "récentes",
                 "Date de publication", "Trier par date", "Neueste"):
        try:
            el = page.get_by_role("combobox").first
            if el and el.count() and el.is_visible():
                el.select_option(label=re.compile(text, re.I))
                page.wait_for_timeout(2500)
                return f"trié par {text}"
        except Exception:
            pass
        try:
            btn = page.locator(f"button:has-text('{text}'), a:has-text('{text}')").first
            if btn.count() and btn.is_visible():
                btn.click(timeout=4000)
                page.wait_for_timeout(2500)
                return f"trié par {text}"
        except Exception:
            continue
    return "tri par date non proposé"


def dismiss_consent(page, labels) -> str | None:
    """Dismiss a consent banner that may live inside a srcdoc iframe.

    CMP overlays (appconsent, Didomi, OneTrust) often render in an iframe: the
    buttons are invisible to `page.locator`, and the iframe intercepts pointer
    events, so every later click retries until it times out.
    """
    wanted = {l.upper() for l in labels}
    for frame in page.frames:
        try:
            clicked = frame.evaluate(
                """(wanted) => {
                  const norm = s => (s || '').replace(/\\s+/g, ' ').trim().toUpperCase();
                  for (const el of document.querySelectorAll('button,a,[role=button]')) {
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


def first_visible(page, selectors):
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible():
                return loc
        except Exception:
            continue
    return None


def ui_search(page, ui: dict, term: str, location: str) -> str:
    """Type the query into the site's own search box, then submit.

    Rebuilding a board's query string from memory is a guess about internals
    that change silently: meteojob, jobijoba and lesjeudis each 404'd on a
    hand-written URL. Driving the visible form only assumes the form exists.
    """
    dismiss_consent(page, ui.get("consent") or ["Tout accepter", "TOUT ACCEPTER",
                                                 "Continuer sans accepter", "Accepter"])

    if ui.get("js_set"):
        # Angular page with an overlay that intercepts clicks: set the values
        # through the native setter so the framework's own listeners fire, and
        # drop the blocking popup from the DOM first.
        page.evaluate("""() => {
          document.querySelectorAll('efc-google-sign-in,.popup-overlay,[class*=popup]')
            .forEach(e => e.remove());
        }""")
        filled = page.evaluate(
            """([kwSel, locSel, term, location]) => {
              const setVal = (el, v) => {
                const d = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
                d.set.call(el, v);
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
              };
              let kw = null;
              for (const s of kwSel) { kw = document.querySelector(s); if (kw) break; }
              if (!kw) return 'moteur introuvable';
              setVal(kw, term);
              if (location) {
                for (const s of locSel) {
                  const l = document.querySelector(s);
                  if (l) { setVal(l, location); break; }
                }
              }
              return 'rempli';
            }""",
            [ui["keyword"], ui.get("location") or [], term, location],
        )
        print(f"  remplissage JS: {filled}")
        page.wait_for_timeout(1500)
        kw = first_visible(page, ui["keyword"])
        if kw is not None:
            try:
                kw.press("Enter")
            except Exception:
                pass
        page.wait_for_timeout(7000)
        return page.url

    kw = first_visible(page, ui["keyword"])
    if kw is None:
        raise RuntimeError("moteur de recherche introuvable")
    kw.click(); kw.fill(""); kw.press_sequentially(term, delay=45)
    page.wait_for_timeout(900)

    if location:
        loc = first_visible(page, ui.get("location") or [])
        if loc is not None:
            loc.click(); loc.fill(""); loc.press_sequentially(location, delay=45)
            page.wait_for_timeout(1200)
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass

    btn = first_visible(page, ui.get("submit") or [])
    if btn is not None:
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
    page.wait_for_timeout(4000)
    return page.url


def offer_links(page, site: str | None = None) -> list[dict]:
    """Collect offer links.

    A site-specific `offer_re` is the only reliable filter: generic "exclude nav"
    heuristics kept the account menu and dropped real offers. When a site has no
    pattern yet, fall back to excluding the known chrome paths.
    """
    pattern = SITES.get(site, {}).get("offer_re") if site else None
    return page.evaluate("""([pattern, bad]) => {
      const re = pattern ? new RegExp(pattern) : null;
      const badRe = new RegExp(bad, 'i');
      const out = [];
      document.querySelectorAll('a[href]').forEach((a) => {
        const h = a.getAttribute('href') || '';
        // Some boards wrap the offer card in an anchor with no text at all
        // (the title lives in an <img alt> or a sibling). Requiring text here
        // silently dropped 27 real offers.
        let t = (a.innerText || '').replace(/\\s+/g,' ').trim();
        if (!t) {
          const img = a.querySelector('img[alt]');
          const card = a.closest('article,li,div');
          t = (img && img.alt) || (card && card.innerText || '').replace(/\\s+/g,' ').trim().slice(0, 80) || '';
        }
        if (h.includes('#')) return;
        let abs;
        try { abs = new URL(h, location.origin).href; } catch (e) { return; }
        // Test the pattern against BOTH the raw href and the absolute URL:
        // some sites emit relative paths, others absolute ones.
        if (re ? (!re.test(h) && !re.test(abs)) : badRe.test(h)) return;
        if (out.some(x => x.href === abs)) return;
        out.push({href: abs, text: t.slice(0, 80)});
      });
      return out;
    }""", [pattern, "/fr-fr/candidat/|/recherche|/login|/connexion|/inscription|/register|/account|cgu|cgv|/aide|/help|/blog|/salaire"])


def shape(page) -> dict:
    return page.evaluate("""() => {
      const lbl = (e) => {
        if (e.id) { const q = document.querySelector('label[for="' + e.id + '"]');
                    if (q) return q.textContent.replace(/\\s+/g,' ').trim().slice(0,40); }
        const w = e.closest('label'); if (w) return w.textContent.replace(/\\s+/g,' ').trim().slice(0,40);
        const p = e.closest('div,td,li'); if (p) { const l = p.querySelector('label'); if (l) return l.textContent.trim().slice(0,40); }
        return e.getAttribute('aria-label') || e.getAttribute('placeholder');
      };
      const f = Array.from(document.querySelectorAll('input,textarea,select'))
        .filter(x => x.offsetWidth || x.offsetHeight)
        .filter(x => !['hidden','submit','button','image'].includes(x.type))
        .map(x => ({tag:x.tagName.toLowerCase(), n:x.name||null, id:x.id||null,
                    t:x.type||null, req:!!x.required, l:lbl(x),
                    opts: x.tagName==='SELECT' ? Array.from(x.options).slice(0,8).map(o=>o.text.trim()) : null}));
      return {url: location.href, host: location.hostname, title: document.title,
              n: f.length, fields: f.slice(0,25),
              body: (document.body.innerText||'').replace(/\\s+/g,' ').slice(0,180)};
    }""")


#: Field names that mean "this is a login form", not an application.
LOGIN_FIELDS = ("login", "username", "identifiant", "password", "motdepasse",
                "stayconnected", "rememberme")

#: Application-form signals: a CV/upload slot, or a candidate-scoped name.
APPLY_SIGNALS = ("candidate", "applicant", "cv", "resume", "curriculum",
                 "lettre", "motivation", "cover", "firstname", "lastname",
                 "prenom", "nom", "phone", "telephone", "email")


def _is_chrome(key: str) -> bool:
    """Is this field name part of the site's own chrome (search, csrf, ...)?

    Substring matching alone is WRONG for the one-letter search parameters
    (`q`, `l`, `k`): every key containing "l" then looked like chrome, and
    `email`/`first-name`/`last-name` were all discarded -- so LesJeudis' real
    direct-apply form was reported as "no form". Single letters must match the
    whole key, never a substring.
    """
    if key in ("q", "l", "k"):
        return True
    if len(key) <= 2:
        return key in ("q", "l", "k")
    if key.startswith("__bvid__"):
        return False
    return any(c in key for c in CHROME_FIELDS if len(c) > 2)


def has_form(s: dict) -> bool:
    """Is this an application form?

    Two false positives had to be ruled out explicitly, both seen in the wild:

    * a **login form** — `Login` + `Password` counts as two named fields and was
      accepted, so "Chargé d'Affaires" on apave-emplois looked like a success;
    * a **site search form** — `SearchWhat`/`SearchWhere` also counts as two.

    So a form must both avoid the login/chrome vocabulary AND carry at least one
    real application signal.
    """
    keys = []
    for f in s["fields"]:
        # `name`, `id` AND the visible label all count. Vue/Bootstrap forms ship
        # generated ids (`__BVID__185`) with no name at all; keying only on those
        # discarded Figaro Emploi's real application form.
        raw = (f.get("n") or f.get("id") or f.get("l") or "").lower()
        stable = f.get("n") or f.get("l") or f.get("id") or ""
        if raw:
            keys.append((raw, f))
        if stable and stable.lower() != raw:
            keys.append((stable.lower(), f))

    if not keys:
        return False
    if any(any(lf in k for lf in LOGIN_FIELDS) for k, _ in keys):
        return False

    real = [(k, f) for k, f in keys if not _is_chrome(k)]
    if len(real) < 2:
        return False
    return any(any(sig in k for sig in APPLY_SIGNALS) for k, _ in real)


def is_signup(url: str) -> bool:
    low = url.lower()
    return any(m in low for m in SIGNUP_MARKERS)


def follow(page, timeout_s=25):
    """Wait for the outcome of a click: new tab or same-tab navigation."""
    ctx = page.context
    before = {id(p) for p in ctx.pages}
    start = page.url
    for _ in range(int(timeout_s / 0.5)):
        page.wait_for_timeout(500)
        fresh = [p for p in ctx.pages if id(p) not in before]
        if fresh:
            t = fresh[-1]
            try:
                t.wait_for_load_state("domcontentloaded", timeout=12000)
            except Exception:
                pass
            t.wait_for_timeout(2500)
            return t, True
        if page.url != start:
            return page, False
    return page, False


def click_apply(page) -> bool:
    """Click the visible apply control, whatever its wording."""
    clicked = page.evaluate("""() => {
      const re = /(postuler|postulez|candidater|je postule|d[ée]poser (ma|une) candidature|easy apply|apply( now)?|bewerben|jetzt bewerben|continuer pour postuler)/i;
      for (const b of document.querySelectorAll('a,button,[role=button]')) {
        const t = (b.innerText || b.value || '').replace(/\\s+/g,' ').trim();
        if (!t || t.length > 55 || !re.test(t)) continue;
        if (!(b.offsetWidth || b.offsetHeight)) continue;
        b.click();
        return t;
      }
      return null;
    }""")
    return bool(clicked)


def main() -> int:
    if not SITE:
        log("sites: " + ", ".join(SITES))
        return 2
    cfg = SITES[SITE]
    RECON.mkdir(exist_ok=True)
    result = {"site": SITE, "term": TERM, "location": LOCATION,
              "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
        ctx = browser.contexts[0]
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        log(f"== {SITE} : {cfg['home']} ==")
        try:
            page.goto(cfg["home"], wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:
            log(f"  accueil injoignable: {type(exc).__name__}")
            result["error"] = "accueil injoignable"
            (RECON / f"{SITE}.json").write_text(json.dumps(result, ensure_ascii=False, indent=1))
            return 3
        page.wait_for_timeout(3500)
        wall = pass_challenge(page)
        if wall.startswith("mur persistant"):
            log("  mur anti-bot persistant — site abandonné")
            result["error"] = "mur anti-bot"
            (RECON / f"{SITE}.json").write_text(json.dumps(result, ensure_ascii=False, indent=1))
            return 6
        log(f"  anti-bot: {wall}")
        log(f"  cookies: {dismiss(page)}")
        log(f"  {page.title()[:70]}")

        log("\n== connexion ==")
        verdict = login(page, SITE)
        log(f"  {verdict}")
        result["login"] = verdict
        result["logged_in"] = verdict == "connecté"
        if verdict == "connecté":
            pair = creds_for(cfg["creds"])
            if pair:
                origin = page.evaluate("() => location.origin")
                saved = remember_credentials(page, origin, pair[0], pair[1])
                log(f"  identifiants confiés à Chrome: {saved}")
                result["credentials_saved"] = saved

        log("\n== recherche ==")
        if cfg.get("search_ui"):
            url = ui_search(page, cfg["search_ui"], TERM, LOCATION)
        else:
            url = cfg["search"].format(term=TERM.replace(" ", "+"),
                                       location=LOCATION.replace(" ", "+"))
        try:
            if not cfg.get("search_ui"):
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(4000)
            wall = pass_challenge(page)
            if wall.startswith("mur persistant"):
                log("  mur anti-bot persistant sur la recherche — abandon")
                result["error"] = "mur anti-bot (recherche)"
                (RECON / f"{SITE}.json").write_text(json.dumps(result, ensure_ascii=False, indent=1))
                return 6
            dismiss(page)
            log(f"  {page.url[:100]}")
        except Exception as exc:
            log(f"  recherche échouée: {type(exc).__name__}")
            result["error"] = "recherche échouée"
            (RECON / f"{SITE}.json").write_text(json.dumps(result, ensure_ascii=False, indent=1))
            return 4
        result["search_url"] = page.url
        result["sort"] = sort_by_date(page)

        links = offer_links(page, SITE)
        log(f"  {len(links)} liens candidats")
        result["links_found"] = len(links)

        reached, skipped = [], []
        for idx, link in enumerate(links[:MAX_OFFERS], 1):
            log(f"\n  -- {idx}. {link['text'][:52]} ==")
            trim_tabs(page, keep_url_prefixes=(SITE.split(".")[0], "hellowork"))
            try:
                page.goto(link["href"], wait_until="domcontentloaded", timeout=40000)
                page.wait_for_timeout(3000)
                dismiss(page)
            except Exception:
                skipped.append({"text": link["text"], "why": "page illisible"})
                continue

            if not click_apply(page):
                s = shape(page)
                if has_form(s):
                    log(f"     formulaire direct: {s['n']} champs")
                    reached.append({"offer": link, "kind": s["host"], "shape": s})
                else:
                    log("     aucun bouton de candidature")
                    skipped.append({"text": link["text"], "why": "aucun bouton"})
                continue

            # An application form may be loaded after the click; give it time
            # before deciding there is nothing there.
            try:
                target.wait_for_selector(
                    "[name*=candidate],[name*=application],[name*=firstName],"
                    "[name*=first_name],[name*=prenom],input[type=file],"
                    "form[action*=apply],input[autocomplete=given-name]",
                    timeout=12000)
            except Exception:
                pass
            target, new_tab = follow(page)
            log(f"     → {'onglet' if new_tab else 'même onglet'}: {target.url[:70]}")
            s = shape(target)
            # A multi-step widget (XING custom-apply, eFinancialCareers) mounts
            # its first step *after* the click; an immediate snapshot reads 0
            # fields and the offer is wrongly skipped as "pas de formulaire".
            if s["n"] == 0:
                for _ in range(3):
                    target.wait_for_timeout(2500)
                    s = shape(target)
                    if s["n"]:
                        break

            if is_signup(s["url"]):
                log("     → inscription requise")
                skipped.append({"text": link["text"], "why": "inscription"})
            elif not has_form(s):
                log(f"     → pas de formulaire ({s['n']} champs) {s['body'][:60]}")
                skipped.append({"text": link["text"], "why": "pas de formulaire"})
            else:
                log(f"     → FORMULAIRE sur {s['host']} : {s['n']} champs")
                for f in s["fields"][:12]:
                    log(f"         {(f['n'] or f['id'] or '?')[:26]:<26} {(f['t'] or '-')[:9]:<9} "
                        f"{'REQ' if f['req'] else '   '} {str(f['l'])[:30]}")
                reached.append({"offer": link, "kind": s["host"], "shape": s})

            if new_tab and target is not page:
                try:
                    target.close()
                except Exception:
                    pass
                try:
                    page.bring_to_front()
                except Exception:
                    pass

            if len(reached) >= WANT_FORMS:
                log("\n  objectif atteint")
                break

        result["reached"] = reached
        result["skipped"] = skipped
        result["forms_reached"] = len(reached)
        (RECON / f"{SITE}.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")

        log(f"\n== BILAN {SITE} ==")
        log(f"  connexion : {result['login']}")
        log(f"  formulaires atteints : {len(reached)}")
        for r in reached:
            log(f"    {r['kind']} — {r['offer']['text'][:45]}")
        log(f"  écartés : {[(x['text'][:24], x['why']) for x in skipped]}")
        log(f"  savoir : {RECON / (SITE + '.json')}")
        return 0 if len(reached) >= 2 else 5


if __name__ == "__main__":
    raise SystemExit(main())
