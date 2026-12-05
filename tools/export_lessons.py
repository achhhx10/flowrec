#!/usr/bin/env python3
"""Export a flowrec workflow as auto_job lesson packets.

`auto_job` does not replay a workflow file: it consumes **lesson packets**,
one JSON per (source, page_fingerprint, intent) under
`data/lessons/<source>/<fingerprint>/<intent>.json`. A packet is only useful if
its selector resolves to exactly one element in a saved DOM — `learn.py`
validates that offline with the network cut. So this exporter does the same
check itself and refuses to write anything it cannot prove.

What transfers, and what does not:

* **transfers** — the selector ladder (testid/name/label/placeholder/css) and
  the intent of each step. `auto_job` has no notion of a fallback list, so the
  most robust selector whose element actually exists in the saved DOM wins,
  with the rest recorded in `intent_evidence` as provenance.
* **does NOT transfer** — the literal values typed by the workflow (`Henri`).
  Packets carry a symbolic `value_source` (`profile.full_name`), never PII.
* **does NOT transfer** — page state, overlays, auth facts: `auto_job` derives
  those from its own recorder. Missing evidence is left null rather than
  invented.

Usage:
    python tools/export_lessons.py workflows/hellowork-candidature.yml \
        --source hellowork --session traces/parcours-hw \
        --out ~/Desktop/auto_job/data/lessons
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

import yaml

#: flowrec action -> auto_job intent. Only the ones with a real counterpart.
ACTION_TO_INTENT = {
    "open": "open_form",
    "click": "open_form",
    "fill": "fill_field",
    "select": "select_option",
    "check": "check_consent",
    "upload": "upload_cv",
    "dismiss": "dismiss_overlay",
    "goto": "open_offer",
}

#: A `click` on a field is *focus*, not an "open the form" action. Recording it
#: as open_form produced packets claiming `#Answer_Firstname_Funnel` opens a
#: form, which is false and would teach the engine the wrong thing. Focusing a
#: field before typing is subsumed by the fill itself, so such steps are
#: dropped rather than relabelled.
FIELD_TAGS = ("input", "textarea", "select")

#: auto_job's replay verb per intent (mirrors scripts/learn.py ACTION_TYPES).
INTENT_TO_TYPE = {
    "open_offer": "click", "open_form": "click", "fill_field": "fill",
    "select_option": "select", "check_consent": "check", "upload_cv": "upload",
    "write_letter": "fill", "submit": "click", "dismiss_overlay": "click",
    "login": "fill",
}

#: Field name/label -> symbolic value source. Never the literal value.
VALUE_SOURCES = (
    (re.compile(r"letter|motivation|message"), "letter.body"),
    (re.compile(r"email|e-mail|courriel"), "profile.email"),
    (re.compile(r"phone|tel|mobile|portable"), "profile.phone"),
    (re.compile(r"last|nom|surname"), "profile.last_name"),
    (re.compile(r"first|pr[eé]nom"), "profile.first_name"),
    (re.compile(r"name|nom"), "profile.full_name"),
    (re.compile(r"address|adresse"), "profile.address"),
    (re.compile(r"city|ville|\bort\b"), "profile.city"),
    (re.compile(r"zip|postal|\bnpa\b"), "profile.postal_code"),
)

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
HEX_RE = re.compile(r"\b[0-9a-f]{8,}\b", re.I)


def value_source_for(step: dict) -> str | None:
    hint = " ".join(str(step.get(k) or "") for k in
                    ("variable", "value_var", "name", "label", "field_label")).lower()
    for pattern, source in VALUE_SOURCES:
        if pattern.search(hint):
            return source
    return "input"


def fingerprint_of(url: str, selectors: list[str]) -> str:
    """Stable page identity: host + route template + selector signature.

    Mirrors learn.py's fingerprint (host + route + field signature) closely
    enough to be stable across runs of the same page: offers differ by uuid or
    hex ids, which are collapsed.
    """
    try:
        from urllib.parse import urlparse
        parsed = urlparse(url or "")
        host = parsed.netloc or "unknown"
        route = parsed.path or "/"
    except Exception:
        host, route = "unknown", "/"
    route = UUID_RE.sub("redacted", route)
    route = HEX_RE.sub("redacted", route)
    route = re.sub(r"/\d{4,}", "/redacted", route)
    sig = hashlib.sha256(("|".join(selectors)).encode()).hexdigest()[:8]
    slug = re.sub(r"[^a-z0-9]+", "-", (host + route).lower()).strip("-")[:70]
    return f"{slug}-{sig}"


def css_esc(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def selectors_to_css(selector: dict) -> list[str]:
    """Translate one flowrec selector into candidate CSS selectors.

    `auto_job` selects with CSS only, so kind matters. A `testid` returns
    several candidates because the same element is spelled `data-testid`,
    `data-test` or `data-cy` depending on the site, and HelloWork uses
    `data-cy` — emitting only `data-testid` silently fell through to a fragile
    structural path.
    """
    kind = (selector.get("kind") or "").lower()
    value = selector.get("value") or ""
    tag = selector.get("tag") or "*"
    if not value:
        return []
    esc = css_esc(value)
    if kind == "css":
        return [value]
    if kind == "id":
        return [f"#{esc}" if re.fullmatch(r"[\w-]+", value) else f'{tag}[id="{esc}"]']
    if kind == "name":
        return [f'{tag}[name="{esc}"]']
    if kind == "placeholder":
        return [f'{tag}[placeholder="{esc}"]']
    if kind == "aria":
        return [f'{tag}[aria-label="{esc}"]']
    if kind == "testid":
        return [f'{tag}[data-testid="{esc}"]',
                f'{tag}[data-test="{esc}"]',
                f'{tag}[data-cy="{esc}"]']
    if kind == "label":
        # No CSS label mapping; the ladder's css tier already covers this.
        return []
    return []


def selector_to_css(selector: dict) -> str | None:
    """First candidate only, for callers that want a single value."""
    cands = selectors_to_css(selector)
    return cands[0] if cands else None


class DomProber:
    """One browser, one page, reused for every probe.

    Launching a browser per selector was the whole cost: 33 saved DOMs times a
    selector ladder times three testid spellings is hundreds of launches, and
    the export timed out at 500 s. The page only ever changes content, so one
    browser for the whole run is both correct and ~100x faster.
    """

    def __init__(self):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.launch()
        except Exception:
            self._browser = self._pw.chromium.launch(channel="chrome")
        self._page = self._browser.new_page()
        self._loaded: str | None = None

    def count(self, dom_html: str, selector: str) -> int:
        try:
            if self._loaded != dom_html:
                self._page.set_content(dom_html, wait_until="domcontentloaded")
                self._loaded = dom_html
            return self._page.locator(selector).count()
        except Exception:
            return 0

    def close(self) -> None:
        try:
            self._browser.close()
        finally:
            self._pw.stop()


SECRET_ATTR = re.compile(r"type\s*=\s*[\"']?password|autocomplete\s*=\s*[\"'][^\"']*password", re.I)
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
#: Names/labels that mark a field as identity (PII) per auto_job's policy.
PII_NAME = re.compile(r"first.?name|last.?name|pr[eé]nom|\bnom\b|fullname|phone|t[eé]l|"
                      r"address|adresse|birth|naissance|surname|given.?name", re.I)
SECRET_NAME = re.compile(r"pass|pwd|otp|2fa|code", re.I)

#: Literal name parts to scrub from free text. Filled by --scrub, because a
#: greeting cannot be recognised structurally. Never written to any output.
KNOWN_NAME_TOKENS: list[str] = []


def redact_dom(html: str) -> str:
    """Apply auto_job's write-time redaction to a saved DOM.

    `docs/trace-schema.md` §2.6 is absolute: no secret and no PII may reach
    disk. auto_job's own DOMs contain none, and a packet pointing at a DOM full
    of `henri.chaktemer@gmail.com` would smuggle PII into the lesson store.
    Values become the same markers the pipeline already uses — `«secret:<len>»`,
    `«email:<len>»`, `«pii:<len>»` — so nothing downstream has to special-case
    exported data.

    Regex rewriting is deliberate here: no browser is needed, the Doms are
    static, and this must be cheap enough to run on every file.
    """
    def sub_attr(match: re.Match) -> str:
        attr, quote, value = match.group(1), match.group(2), match.group(3)
        if not value:
            return match.group(0)
        marker = "«pii" if PII_NAME.search(attr) else "«short"
        return f'{attr}={quote}{marker}:{len(value)}»{quote}'

    # value="..." on input/textarea/option, and selected <option> text.
    html = re.sub(r'(value)=(["\'])([^"\']*)\2', sub_attr, html)

    # Pre-filled text NODES leak too: HelloWork renders the account's name as
    # <span data-from-account-data-into-value="…">henri</span>, so redacting
    # attributes alone left "henri" and "chaktemer" in 33 files. Any node whose
    # marker attribute announces account data gets its text replaced.
    def sub_node(match: re.Match) -> str:
        open_tag, text, close_tag = match.group(1), match.group(2), match.group(3)
        if not text.strip():
            return match.group(0)
        return f"{open_tag}«pii:{len(text.strip())}»{close_tag}"

    html = re.sub(
        r"(<[^>]*data-from-account-data[^>]*>)([^<]+)(</[a-zA-Z]+>)",
        sub_node, html)
    # Any e-mail left anywhere (attributes, JSON payloads, labels).
    html = EMAIL_RE.sub(lambda m: f"«email:{len(m.group(0))}»", html)

    # Last resort: a greeting with the account's first name in free text, with
    # no marker attribute to hook onto ("henri, vos critères sont-ils à jour ?").
    # A capitalised word at the start of a sentence that matches the account
    # name cannot be detected generically, so the caller passes the known
    # tokens; this is the only place a literal name is needed.
    for token in KNOWN_NAME_TOKENS:
        if token:
            html = re.sub(rf"\b{re.escape(token)}\b", f"«pii:{len(token)}»", html, flags=re.I)
    return html


def probe(dom_html: str, selector: str) -> int:
    """One-off probe, kept for ad-hoc checks and tests."""
    p = DomProber()
    try:
        return p.count(dom_html, selector)
    finally:
        p.close()


def choose_selector(step: dict, doms: list[str], prober=None) -> tuple[str | None, int]:
    """Most robust ladder entry that resolves exactly once in a saved DOM."""
    candidates = []
    for sel in step.get("selectors") or []:
        for css in selectors_to_css(sel):
            candidates.append((sel.get("kind"), css))
    # Testid first, then name/id, then css: the same order the workflow uses.
    order = {"testid": 0, "id": 1, "name": 2, "aria": 3, "placeholder": 4, "css": 5}
    candidates.sort(key=lambda kv: order.get(kv[0], 9))
    count = prober.count if prober is not None else probe
    for kind, css in candidates:
        for html in doms:
            if count(html, css) == 1:
                return css, order.get(kind, 9)
    return None, 99


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("workflow")
    ap.add_argument("--source", required=True)
    ap.add_argument("--session", required=True, help="trace dir holding dom/*.html")
    ap.add_argument("--out", default=str(Path.home() / "Desktop/auto_job/data/lessons"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--scrub", action="append", default=[],
                    help="nom/prénom à effacer du texte libre (répétable) ; "
                         "jamais écrit dans la sortie")
    args = ap.parse_args()

    KNOWN_NAME_TOKENS.extend(t for t in args.scrub if t)
    doc = yaml.safe_load(Path(args.workflow).read_text()) or {}
    steps = doc.get("steps") or []
    session = Path(args.session)
    dom_files = sorted((session / "dom").glob("*.html"))
    if not dom_files:
        print(f"aucun DOM dans {session}/dom — rien ne peut être prouvé, on s'arrête")
        return 2
    doms = [f.read_text(errors="replace") for f in dom_files]
    print(f"{len(steps)} étapes · {len(dom_files)} DOM de référence")

    prober = DomProber()
    try:
        return _build(doc, steps, session, dom_files, doms, args, prober)
    finally:
        prober.close()


def _build(doc, steps, session, dom_files, doms, args, prober) -> int:
    url_by_step = [(s.get("on") or s.get("url") or doc.get("start_url") or "") for s in steps]
    packets: dict[tuple[str, str], dict] = {}
    written = skipped = 0

    for index, step in enumerate(steps):
        action = (step.get("action") or "").lower()
        intent = ACTION_TO_INTENT.get(action)
        if not intent:
            skipped += 1
            print(f"  {index+1}. {action:<8} ignoré (pas d'intention équivalente)")
            continue

        # A click that only focuses an input is not an action worth teaching:
        # `fill` already focuses. Emitting it as open_form was actively wrong.
        if action == "click":
            tags = {str(s.get("tag") or "").lower() for s in (step.get("selectors") or [])}
            if tags & set(FIELD_TAGS):
                skipped += 1
                print(f"  {index+1}. click sur champ → ignoré (simple prise de focus)")
                continue

        css, tier = choose_selector(step, doms, prober)
        url = url_by_step[index]
        if css is None:
            skipped += 1
            print(f"  {index+1}. {intent:<14} aucun sélecteur ne résout exactement 1 — écarté")
            continue

        fingerprint = fingerprint_of(url, [css])
        expected: dict = {}
        if intent in ("fill_field", "write_letter", "login"):
            expected = {"non_empty": True, "value_source": value_source_for(step)}
        elif intent in ("open_form", "open_offer", "submit", "dismiss_overlay"):
            expected = {"url_changed": True}

        entry = {
            "selector": css,
            "type": INTENT_TO_TYPE[intent],
            "valid": True,
            "reason": None,
            "expected": expected,
        }
        if expected.get("value_source"):
            entry["value_source"] = expected["value_source"]

        key = (fingerprint, intent)
        packet = {
            "schema_version": 1,
            "source": args.source,
            "page_fingerprint": fingerprint,
            "intent": intent,
            "intent_confidence": 0.9 if tier <= 2 else 0.7,
            "intent_evidence": [f"etape_flowrec_{index+1}", f"selecteur_{['testid','id','name','aria','placeholder','css'][min(tier,5)]}"],
            "action": entry,
            "actions": [entry],
            "negative_examples": [],
            "confidence": 1.0 if tier <= 2 else 0.8,
            "preconditions": {
                "material": [],
                "session": {"job_keys": [], "recorder_version": "flowrec-export",
                            "run_id": Path(args.workflow).stem, "run_kind": "flowrec"},
                "state": {"fieldset": None, "form": None, "overlays": [],
                          "title": None, "url": url},
            },
            "postconditions": {
                "expected": expected,
                "evidence": {"aria": {k: None for k in
                                      ("checked", "disabled", "expanded", "hidden",
                                       "invalid", "pressed", "required")},
                             "seq": None, "url": url},
                "field_present": css,
            },
            "provenance": {
                "notes": [f"converti depuis {Path(args.workflow).name}"],
                "recorder_version": "flowrec-export",
                "run_id": Path(args.workflow).stem,
                "seqs": [index + 1],
                "session": session.name,
            },
            "validity": {"dom": [f"dom/{p.name}" for p in dom_files],
                         "matches": 1, "offline": True},
        }
        # Two steps can share (page, intent) — keep the first, they are
        # equivalent by construction (same selector tier on the same page).
        packets.setdefault(key, packet)

    print(f"\npaquets: {len(packets)} · étapes écartées: {skipped}")
    if args.dry_run:
        for (fp, intent) in packets:
            print(f"  [dry] {fp}/{intent}.json")
        return 0

    out = Path(args.out).expanduser()
    # The DOM files must travel with the packets: validity is checked offline
    # against them, and a packet pointing at a missing DOM is rejected.
    dom_out = out / args.source / "_dom" / session.name
    dom_out.mkdir(parents=True, exist_ok=True)
    for f in dom_files:
        # Redaction is mandatory, not cosmetic: these DOMs were captured on a
        # form the workflow filled, so they hold real name/email values.
        (dom_out / f.name).write_text(redact_dom(f.read_text(errors="replace")))

    for (fingerprint, intent), packet in packets.items():
        # Point validity at the DOM copies that actually ship with the packets.
        packet["validity"]["dom"] = [str(Path("_dom") / session.name / f.name)
                                     for f in dom_files]
        target = out / args.source / fingerprint / f"{intent}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(packet, indent=2, ensure_ascii=False,
                                     sort_keys=True) + "\n")
        written += 1
        print(f"  écrit {target.relative_to(out)}")

    print(f"\n{written} paquet(s) écrits sous {out/args.source}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
