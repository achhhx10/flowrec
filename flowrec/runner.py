"""Runner: execute a declarative workflow against a live site.

Stop conditions come first, because they define what "done" means:

* A step whose every candidate fails **halts the run** at that step and reports
  which step, which selectors were tried, and what was on screen. Silent
  skipping is worse than failing: it produces a half-done job the user believes
  was finished.
* Login, OTP/2FA, CAPTCHA and payment are **hand-back points**, not steps. The
  runner pauses, foregrounds the window, and waits for the human.
* A submission must be **proven**, not assumed. A 2xx is not evidence.

Self-healing: when a step succeeds on a *weaker* tier than the workflow's best,
the runner records that the stronger candidates failed. `--heal` writes the
candidate order back into the workflow file, so the drift is fixed once instead
of being paid on every run.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import time

import yaml

from . import selectors as S
from . import trace as T
from .variables import MissingVariable, Variables

RESOLVE_JS = (pathlib.Path(__file__).resolve().parent / "js" / "resolve.js").read_text(
    encoding="utf-8")

CONFIRM_URL_RE = re.compile(
    r"(?i)(confirm|merci|thank|success|succ[eè]s|sent|envoy|re[cç]u|"
    r"accus[eé]|complete|termin|fertig|bewerbung.{0,20}erhalten)")
CONFIRM_TEXT_RE = re.compile(
    r"(?i)(merci (?:de|pour) votre (?:candidature|envoi|message)|"
    r"we (?:have )?received your|successfully (?:submitted|sent)|"
    r"candidature (?:envoy[eé]e|transmise)|message envoy[eé]|"
    r"ihre bewerbung ist|votre demande a bien [eé]t[ée]|"
    r"formulaire (?:envoy[eé]|transmis))")


class StepFailed(Exception):
    """The run stops here. Anything else would be a lie about what happened."""

    def __init__(self, index: int, step: dict, reason: str, detail: str = ""):
        super().__init__(f"étape {index + 1} ({step.get('action')}): {reason}")
        self.index = index
        self.step = step
        self.reason = reason
        self.detail = detail


class HumanGate(Exception):
    """Pause and give the window back to the human."""

    def __init__(self, index: int, step: dict, message: str):
        super().__init__(message)
        self.index = index
        self.step = step
        self.message = message


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")


class Runner:
    def __init__(self, doc: dict, workflow_path: pathlib.Path, *,
                 headless: bool = False, heal: bool = False,
                 keep_open: bool = False, shots_dir: pathlib.Path | None = None,
                 timeout: int = 20000):
        self.doc = doc
        self.path = workflow_path
        self.headless = headless
        self.heal = heal
        self.keep_open = keep_open
        self.timeout = timeout
        self.shots = shots_dir
        self.report: dict = {
            "workflow": doc.get("name"), "started_at": T.now_iso(),
            "steps": [], "status": "pending", "healed": [],
        }
        self.drift: list[dict] = []

    # ---- main loop

    def run(self, variables: Variables) -> dict:
        from playwright.sync_api import sync_playwright

        profile = _profile_path(self.doc)
        steps = self.doc.get("steps") or []
        self.report["profile_mode"] = _profile_mode(self.doc)

        with sync_playwright() as pw:
            # Prefer attaching to a Chrome that is ALREADY running on the CDP
            # port. Launching a fresh browser per run destroys session cookies
            # and re-shows every consent banner: the login had to be redone on
            # every replay, which is exactly what this pipeline must avoid.
            # A long-lived Chrome, with one tab, is the correct model.
            port = int(os.getenv("FLOWREC_PORT") or 9333)
            context = None
            page = None
            attached = False
            try:
                browser = pw.chromium.connect_over_cdp(
                    f"http://127.0.0.1:{port}", timeout=8000)
                attached = True
                context = browser.contexts[0]
                page = context.pages[0] if context.pages else context.new_page()
                self.report["profile_mode"] = "attach"
            except Exception:
                attached = False

            if not attached:
                context = pw.chromium.launch_persistent_context(
                    profile,
                    headless=self.headless,
                    channel="chrome",
                    locale=self.doc.get("locale") or "fr-FR",
                    viewport={"width": 1366, "height": 900},
                    args=["--disable-blink-features=AutomationControlled"],
                    no_viewport=False,
                )
            try:
                context.add_init_script(
                    "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")
                if page is None:
                    page = context.pages[0] if context.pages else context.new_page()
                page.set_default_timeout(self.timeout)

                start = self.doc.get("start_url")
                if start:
                    page.goto(start, wait_until="domcontentloaded")

                ok = self._execute(page, steps, variables)
                self.report["status"] = "ok" if ok else "failed"
            except StepFailed as exc:
                self.report["status"] = "failed"
                self.report["stopped_at"] = exc.index
                self.report["failure"] = {"reason": exc.reason,
                                          "detail": exc.detail}
                self._screenshot(page, f"fail-{exc.index + 1:02d}")
            except HumanGate as gate:
                self.report["status"] = "handed_back"
                self.report["stopped_at"] = gate.index
                self.report["failure"] = {"reason": "human_gate",
                                          "detail": gate.message}
                self._screenshot(page, f"gate-{gate.index + 1:02d}")
            finally:
                self.report["ended_at"] = T.now_iso()
                self.report["duration_s"] = round(
                    time.time() - _start_epoch(self.report), 1)
                if attached:
                    # Attached to the user's long-lived Chrome: never close it.
                    # Closing would drop the session cookies this run depends on
                    # and force a fresh login plus a fresh consent banner next
                    # time. We only leave the tab where the run ended.
                    self.report["browser_left_open"] = True
                elif not self.keep_open:
                    # `context.close()` is the only correct way: it flushes the
                    # profile and exits the process. Killing the PID instead
                    # leaves a "profile corruption" lock that breaks the next
                    # run — the exact failure this pipeline hit in testing.
                    try:
                        context.close()
                    except Exception:  # noqa: BLE001
                        pass
                else:
                    self.report["status"] = (self.report["status"]
                                             if self.report["status"] != "pending"
                                             else "kept_open")

        if self.heal and self.drift:
            self._write_heal()
        if self.shots:
            self.shots.mkdir(parents=True, exist_ok=True)
        return self.report

    def _execute(self, page, steps: list[dict], variables: Variables) -> bool:
        for index, step in enumerate(steps):
            action = (step.get("action") or "").lower()
            entry = {"step": index + 1, "action": action,
                     "status": "pending"}
            self.report["steps"].append(entry)

            if action == "note":
                entry["status"] = "note"
                entry["text"] = step.get("text")
                continue

            if action == "human_gate":
                entry["status"] = "handed_back"
                self._screenshot(page, f"gate-{index + 1:02d}")
                raise HumanGate(index, step,
                                step.get("reason") or
                                "action humaine requise (connexion, code, captcha)")

            try:
                # A consent banner may appear on any page, not just the first.
                # Accept or refuse it before acting, so it can never block a
                # step: an unhandled CMP overlay intercepts every click and the
                # run fails on a timeout that says nothing about the real cause.
                # Once per URL is enough — re-scanning every step costs seconds
                # and cannot help, the banner is already gone.
                if page.url != getattr(self, "_consent_url", None):
                    self._clear_consent_all(page)
                    self._consent_url = page.url
                entry["status"] = self._apply(page, step, variables, index)
            except MissingVariable as exc:
                entry["status"] = "missing_variable"
                raise StepFailed(index, step, "variable_absente",
                                 f"aucune valeur pour {exc}") from exc
            except _GateWanted as gate:
                entry["status"] = "handed_back"
                self._screenshot(page, f"gate-{index + 1:02d}")
                raise HumanGate(index, step, gate.message) from gate
            except StepFailed:
                entry["status"] = "failed"
                raise
            except Exception as exc:  # noqa: BLE001
                entry["status"] = "failed"
                self._screenshot(page, f"fail-{index + 1:02d}")
                raise StepFailed(index, step, f"exception:{type(exc).__name__}",
                                 str(exc)[:400]) from exc

            if entry["status"] in ("ok", "healed", "skipped_absent"):
                self._screenshot(page, f"step-{index + 1:02d}")
        return True

    # ---- one step

    def _clear_consent(self, page) -> str | None:
        """Dismiss a cookie/consent banner, accepting or refusing it.

        Deliberately never *needed* for correctness of the recorded flow — it is
        hygiene. Buttons live in the main document, in a `srcdoc` iframe
        (appconsent), or behind an open shadow root (Usercentrics); all three
        must be searched, and once dismissed the overlay must be gone or every
        later click retries until it times out.

        Refusing is preferred over accepting: it leaves less state behind and
        is what the user asked for ("accepte ou refuse, c'est simple").
        """
        refuse = ("refuser", "continuer sans accepter", "tout refuser",
                  "reject all", "decline", "refuse", "ablehnen", "non merci",
                  "reject")
        accept = ("tout accepter", "accepter", "accept all", "accept",
                  "alle akzeptieren", "j'accepte", "ok pour moi", "got it")
        try:
            return page.evaluate(
                """([refuse, accept]) => {
                  const norm = s => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                  const roots = [document];
                  document.querySelectorAll('*').forEach(e => {
                    if (e.shadowRoot) roots.push(e.shadowRoot);
                  });
                  const hit = list => {
                    for (const root of roots) {
                      for (const el of root.querySelectorAll('button,a,[role=button]')) {
                        if (!(el.offsetWidth || el.offsetHeight)) continue;
                        const t = norm(el.innerText);
                        if (t && list.includes(t)) { el.click(); return t; }
                      }
                    }
                    return null;
                  };
                  return hit(refuse) || hit(accept);
                }""",
                [list(refuse), list(accept)],
            )
        except Exception:
            return None

    def _clear_consent_all(self, page) -> str | None:
        """Consent dismissal that also covers iframe-hosted CMPs."""
        hit = self._clear_consent(page)
        if hit:
            page.wait_for_timeout(1200)
            return hit
        refuse = ("refuser", "continuer sans accepter", "tout refuser",
                  "reject all", "decline", "non merci")
        accept = ("tout accepter", "accepter", "accept all", "alle akzeptieren",
                  "j'accepte", "ok pour moi")
        for frame in page.frames:
            if frame is page.main_frame:
                continue
            try:
                got = frame.evaluate(
                    """([refuse, accept]) => {
                      const norm = s => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                      for (const list of [refuse, accept]) {
                        for (const el of document.querySelectorAll('button,a,[role=button]')) {
                          const t = norm(el.innerText);
                          if (t && list.includes(t)) { el.click(); return t; }
                        }
                      }
                      return null;
                    }""",
                    [list(refuse), list(accept)],
                )
                if got:
                    page.wait_for_timeout(1200)
                    return got
            except Exception:
                continue
        return None

    def _apply(self, page, step: dict, variables: Variables, index: int) -> str:
        action = (step.get("action") or "").lower()

        # A human gate can be declared by hand in the workflow file; the
        # compiler also emits it for a password field.
        if action == "pause":
            raise _GateWanted(step.get("message")
                              or "pause demandée par le workflow")

        if action == "wait_for":
            selector = step.get("for") or step.get("selector")
            if selector:
                page.wait_for_selector(selector, timeout=step.get("timeout", 30000))
            else:
                page.wait_for_load_state("networkidle", timeout=30000)
            return "ok"

        if action == "goto":
            url = self._interpolate(step.get("url") or "", variables)
            if not url:
                raise StepFailed(index, step, "url_absente")
            page.goto(url, wait_until="domcontentloaded")
            return "ok"

        handle, tier = self._resolve(page, step, index)
        if handle is None:
            # `optional: true` is the only legal way not to have a target.
            if step.get("optional"):
                return "skipped_absent"
            raise StepFailed(index, step, "selecteur_introuvable",
                             self._drift_detail(step))

        if action == "click":
            handle.click(timeout=self.timeout)
        elif action == "open":
            # The compiler emits `open` for a click that navigates. Clicking is
            # the faithful replay of what was recorded: `goto` would skip the
            # click that a site may need (redirects, auth, client-side routing).
            #
            # Offer links are frequently *covered* by a sibling overlay (the
            # title text sits in a <p> above the anchor), so the actionability
            # check times out even though the element is visible. Three tiers,
            # in order of fidelity: real click, forced click, follow the href.
            before = page.url
            clicked = False
            try:
                handle.click(timeout=self.timeout)
                clicked = True
            except Exception:
                try:
                    handle.click(timeout=5000, force=True)
                    clicked = True
                except Exception:
                    clicked = False
            if clicked:
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=15000)
                except Exception:
                    pass
            if page.url == before:
                href = step.get("href") or step.get("url")
                if not href:
                    try:
                        href = handle.get_attribute("href")
                    except Exception:
                        href = None
                if href:
                    # hrefs are frequently relative ("/fr-fr/emplois/123.html");
                    # page.goto needs an absolute URL.
                    href = self._interpolate(str(href), variables)
                    if href.startswith("#"):
                        # A fragment ("#postuler") is an in-page anchor, not a
                        # destination: scroll to it and let the site's own JS
                        # open the form. Navigating to a bare fragment is a
                        # protocol error.
                        try:
                            handle.scroll_into_view_if_needed(timeout=5000)
                        except Exception:
                            pass
                        try:
                            page.evaluate(
                                "h => { const el = document.getElementById(h);"
                                " if (el) el.scrollIntoView({block: 'start'}); }",
                                href.lstrip("#"),
                            )
                        except Exception:
                            pass
                        page.wait_for_timeout(2500)
                    elif href.startswith("//"):
                        href = f"{page.url.split(':')[0]}:{href}"
                        page.goto(href, wait_until="domcontentloaded")
                    elif href.startswith("/"):
                        origin = "/".join(page.url.split("/")[:3])
                        page.goto(origin + href, wait_until="domcontentloaded")
                    elif href.startswith("http"):
                        page.goto(href, wait_until="domcontentloaded")
                    else:
                        origin = "/".join(page.url.split("/")[:3])
                        page.goto(f"{origin}/{href.lstrip('/')}",
                                  wait_until="domcontentloaded")
                else:
                    raise StepFailed(index, step, "open_sans_navigation")
        elif action in ("submit", "dblclick"):
            handle.click(timeout=self.timeout,
                         click_count=2 if action == "dblclick" else 1)
        elif action == "fill":
            value = self._value(step, variables)
            self._set_value(handle, str(value or ""))
        elif action == "select":
            value = self._value(step, variables)
            if step.get("label_at_capture") and value in (None, ""):
                value = step["label_at_capture"]
            try:
                handle.select_option(value=str(value))
            except Exception:
                # Fall back to matching the visible label: ATS forms often have
                # opaque option values behind readable text.
                handle.select_option(label=str(value))
        elif action == "check":
            want = step.get("value")
            if want is None:
                want = True
            if want:
                handle.check(timeout=self.timeout)
            else:
                handle.uncheck(timeout=self.timeout)
        elif action == "press":
            key = step.get("key") or "Enter"
            try:
                handle.press(key)
            except Exception:
                page.keyboard.press(key)
        elif action == "upload":
            path = self._value(step, variables)
            if not path:
                raise StepFailed(index, step, "fichier_absent",
                                 "aucune valeur pour file_path")
            handle.set_input_files(str(path), timeout=self.timeout)
        elif action == "hover":
            handle.hover(timeout=self.timeout)
        elif action == "dismiss":
            handle.click(timeout=self.timeout)
        else:
            raise StepFailed(index, step, f"action_inconnue:{action}")

        self._post(page, step, index)
        return "healed" if tier > 0 else "ok"

    def _value(self, step: dict, variables: Variables):
        key = step.get("value_var")
        if key:
            ask = (step.get("prompt") or
                   (self.doc.get("variables") or {}).get(key, {}).get("description"))
            return variables.resolve(key, ask=ask)
        return step.get("value")

    def _set_value(self, handle, text: str) -> None:
        """Fill a field so React/Vue controlled inputs actually see the value.

        `Locator.fill()` writes the DOM value and fires `input`, but a framework
        with its own state (React on jobup.ch, jobs.ch and Auth0) keeps its
        internal state empty. The field then *looks* filled, and the site
        rejects it with a message like "please enter an email address" — the
        most confusing failure this pipeline has produced.

        The fix is to go through the native prototype setter, which bypasses the
        framework's patched setter, then dispatch the events it listens for.
        Falls back to `fill()` for elements that have no value descriptor (a
        contenteditable becomes a keyboard interaction).
        """
        try:
            handle.evaluate("""(node, value) => {
              const isTextarea = node.tagName === 'TEXTAREA';
              const proto = isTextarea
                ? window.HTMLTextAreaElement.prototype
                : window.HTMLInputElement.prototype;
              const desc = Object.getOwnPropertyDescriptor(proto, 'value');
              if (!desc || !desc.set) { node.textContent = value; return; }
              node.focus();
              desc.set.call(node, '');
              node.dispatchEvent(new Event('input', { bubbles: true }));
              desc.set.call(node, value);
              node.dispatchEvent(new Event('input', { bubbles: true }));
              node.dispatchEvent(new Event('change', { bubbles: true }));
              node.blur();
            }""", text)
        except Exception:
            handle.fill(text, timeout=self.timeout)

    def _interpolate(self, text: str, variables: Variables) -> str:
        def sub(match):
            key = match.group(1).strip()
            return str(variables.resolve(key, ask=key) or "")
        return re.sub(r"\{\{\s*([\w.]+)\s*\}\}", sub, text or "")

    # ---- resolution

    def _resolve(self, page, step: dict, index: int):
        """Try each candidate in order; return (handle, tier_index).

        A tier is only accepted when it resolves to exactly one visible-or-not
        element. Two matches is not "close enough" — clicking the wrong one on a
        form is worse than stopping.
        """
        candidates = step.get("selectors") or []
        if not candidates:
            return None, 0

        for tier, sel in enumerate(candidates):
            result = self._mark(page, sel)
            if result.get("n") != 1:
                continue
            handle = page.locator(f"[data-flowrec-hit='{result['token']}']").first
            try:
                handle.wait_for(state="attached", timeout=3000)
            except Exception:  # noqa: BLE001
                continue
            if tier > 0:
                # A weaker tier won: remember which stronger ones died.
                self.drift.append({
                    "step": index + 1,
                    "action": step.get("action"),
                    "won_tier": tier,
                    "failed": [{"kind": c.get("kind"), "value": c.get("value")}
                               for c in candidates[:tier]],
                })
            return handle, tier
        return None, 0

    def _mark(self, page, sel: dict) -> dict:
        try:
            page.add_script_tag(content=RESOLVE_JS)
        except Exception:  # noqa: BLE001
            # Re-adding on every step is wasteful but harmless; if it fails the
            # resolver was already installed.
            pass
        try:
            raw = page.evaluate("sel => window.__flowrec_mark(sel)", sel)
        except Exception as exc:  # noqa: BLE001
            return {"n": 0, "reason": f"erreur:{type(exc).__name__}"}
        if isinstance(raw, str):
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return {"n": 0, "reason": "reponse_illisible"}
        return raw or {"n": 0, "reason": "sans_reponse"}

    def _drift_detail(self, step: dict) -> str:
        return ("aucun candidat ne résout à un élément unique — "
                f"essayés: {S.describe_tiers(step.get('selectors') or [])}")

    # ---- postconditions and evidence

    def _post(self, page, step: dict, index: int) -> None:
        expect = step.get("expect") or {}
        if not expect:
            return
        if expect.get("url_changed"):
            try:
                page.wait_for_load_state("domcontentloaded", timeout=15000)
            except Exception:  # noqa: BLE001
                pass
        if expect.get("submitted"):
            evidence = self._prove_submission(page)
            self.report["steps"][-1]["evidence"] = evidence
            if not evidence.get("accepted"):
                raise StepFailed(index, step, "envoi_non_prouve",
                                 evidence.get("detail") or "aucune preuve")

    def _prove_submission(self, page) -> dict:
        """A 2xx is not a submission. Require positive evidence, once."""
        try:
            url = page.url
        except Exception:  # noqa: BLE001
            url = ""
        if url and CONFIRM_URL_RE.search(url):
            return {"accepted": True, "kind": "url",
                    "value": T.redact_url(url)}
        try:
            body = page.inner_text("body", timeout=5000) or ""
        except Exception:  # noqa: BLE001
            body = ""
        match = CONFIRM_TEXT_RE.search(body)
        if match:
            return {"accepted": True, "kind": "text",
                    "value": match.group(0)[:180]}
        self._screenshot(page, "submit-unproven")
        return {"accepted": False, "kind": "none",
                "detail": "page inchangée, aucun texte de confirmation observé"}

    # ---- artefacts

    def _screenshot(self, page, name: str) -> None:
        if not self.shots:
            return
        try:
            self.shots.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(self.shots / f"{name}.png"),
                            full_page=True, timeout=15000)
        except Exception:  # noqa: BLE001
            pass

    def _write_heal(self) -> None:
        """Rewrite candidate order so the tier that worked is tried first.

        Drift is a fact about the site, not about this run: fixing it once in
        the file is the whole point of compiling to a declarative document.
        """
        steps = self.doc.get("steps") or []
        for drift in self.drift:
            idx = drift["step"] - 1
            if not (0 <= idx < len(steps)):
                continue
            step = steps[idx]
            cands = step.get("selectors") or []
            won = drift["won_tier"]
            if won >= len(cands):
                continue
            # Promote the winner, keep the losers below as future fallbacks.
            reordered = [cands[won]] + [c for i, c in enumerate(cands) if i != won]
            step["selectors"] = reordered
            self.report["healed"].append({
                "step": drift["step"], "action": drift["action"],
                "promoted": cands[won].get("kind"),
                "demoted": [c.get("kind") for c in cands[:won]],
            })
        if self.report["healed"]:
            self.doc["steps"] = steps
            self.doc.setdefault("healing", []).append({
                "at": T.now_iso(), "changes": len(self.report["healed"]),
            })
            header = ("# flowrec workflow — healed by a replay run\n"
                      "# A stronger candidate failed and a weaker one worked,\n"
                      "# so the working one was promoted. See report.healed.\n")
            self.path.write_text(
                header + yaml.safe_dump(self.doc, allow_unicode=True,
                                        sort_keys=False, width=100),
                encoding="utf-8")


class _GateWanted(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _profile_mode(doc: dict) -> str:
    return str((doc.get("profile") or {}).get("mode") or "persistent")


def _profile_path(doc: dict) -> str:
    import os
    mode = _profile_mode(doc)
    if mode == "clean":
        import tempfile
        return tempfile.mkdtemp(prefix="flowrec-clean-")
    profile = (doc.get("profile") or {}).get("path")
    if not profile:
        profile = os.getenv("FLOWREC_PROFILE") or str(
            pathlib.Path.home() / "flowrec-chrome")
    return str(pathlib.Path(profile).expanduser())


def _start_epoch(report: dict) -> float:
    started = report.get("_t0")
    return started if isinstance(started, float) else time.time()


def load_workflow(path: pathlib.Path) -> dict:
    doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(doc, dict):
        raise SystemExit(f"{path} ne contient pas un workflow")
    if not (doc.get("steps") or []):
        raise SystemExit(f"{path} n'a aucune étape")
    return doc
