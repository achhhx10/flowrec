"""Offline validation: does every selector actually resolve?

Load each saved sanitised DOM into a browser with networking aborted, then ask
the same resolver the runner uses whether each candidate resolves to exactly one
element. This is the cheapest correctness gate in the pipeline: it catches
invalid CSS, selectors that only worked because of live JS, and ambiguity,
without network access or a live session.

It proves *resolution*, not durability. A selector that resolves in a saved
snapshot is not a selector that survives a redesign — that is what
`fragile` and the drift detector are for.
"""
from __future__ import annotations

import json
import pathlib

RESOLVE_JS = (pathlib.Path(__file__).resolve().parent / "js" / "resolve.js").read_text(
    encoding="utf-8")


class DomChecker:
    """A single headless browser, reused across DOMs and steps."""

    def __init__(self, headless: bool = True):
        self.headless = headless
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None

    def __enter__(self):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.launch(headless=self.headless)
        except Exception:
            self._browser = self._pw.chromium.launch(
                headless=self.headless, channel="chrome")
        # Networking is aborted before anything can be loaded: a saved DOM must
        # never phone home, even by accident.
        self._context = self._browser.new_context(offline=True, java_script_enabled=True)
        self._context.route("**/*", lambda route: route.abort())
        self._page = self._context.new_page()
        return self

    def __exit__(self, *exc):
        for closer in (self._context, self._browser):
            try:
                closer.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            self._pw.stop()
        except Exception:  # noqa: BLE001
            pass

    def load(self, html_path: pathlib.Path) -> None:
        html = html_path.read_text(encoding="utf-8", errors="replace")
        self._page.set_content(html, wait_until="load")
        # The resolver is plain JS with no dependencies; injecting it after
        # set_content is enough because we only query, never interact.
        self._page.add_script_tag(content=RESOLVE_JS)

    def count(self, sel: dict) -> dict:
        try:
            raw = self._page.evaluate(
                "sel => window.__flowrec_count(sel)", sel)
            return json.loads(raw) if isinstance(raw, str) else {"n": 0,
                                                                 "reason": "sans_reponse"}
        except Exception as exc:  # noqa: BLE001
            return {"n": 0, "reason": f"erreur:{type(exc).__name__}"}


def validate_workflow(doc: dict, base: pathlib.Path,
                      checker: DomChecker | None = None) -> dict:
    """Annotate every step with offline validity, using the trace's own DOMs.

    Rules that matter:

    * **Any-DOM, not all-DOM.** A candidate is valid if it resolves in at least
      one snapshot of the page. Frame ids change on every reload, so demanding
      every snapshot would invalidate correct steps.
    * **Drop the step's bad candidates, keep the step.** One dead candidate
      must not discard a workflow whose other candidates work.
    * **Say which reason.** `absent`, `ambigu`, `css_invalide`, `dom_absent` are
      different problems with different fixes.
    """
    pages = [p for p in _read(base / "pages.jsonl") if p.get("html")]
    by_url: dict[str, list[str]] = {}
    for page in pages:
        url = page.get("url") or ""
        by_url.setdefault(url, []).append(page["html"])

    own = checker is None
    if own:
        checker = DomChecker().__enter__()
    try:
        results = []
        loaded: dict[str, bool] = {}
        for index, step in enumerate(doc.get("steps") or []):
            if step.get("action") in ("note", "press"):
                continue
            url = step.get("on") or doc.get("start_url") or ""
            candidates_html = by_url.get(url) or []
            if not candidates_html:
                results.append({"step": index, "action": step.get("action"),
                                "validity": "dom_absent",
                                "reason": "aucun DOM sauvegardé pour cette page"})
                continue

            verdicts = []
            for sel in step.get("selectors") or []:
                best = {"n": 0, "reason": "absent"}
                for html in candidates_html:
                    if html not in loaded:
                        try:
                            checker.load(base / html)
                            loaded[html] = True
                        except Exception as exc:  # noqa: BLE001
                            loaded[html] = False
                            best = {"n": 0, "reason": f"dom_illisible:{type(exc).__name__}"}
                            continue
                    got = checker.count(sel)
                    if got.get("n") == 1:
                        best = got
                        break
                    if got.get("n", 0) > 1 and best.get("n", 0) != 1:
                        best = got
                verdicts.append({**sel, "n": best.get("n"),
                                 "reason": best.get("reason"),
                                 "valid": best.get("n") == 1})

            valid = [v for v in verdicts if v["valid"]]
            entry = {
                "step": index, "action": step.get("action"),
                "validity": "ok" if valid else (
                    verdicts[-1]["reason"] if verdicts else "sans_selecteur"),
                "valid_candidates": len(valid),
                "total_candidates": len(verdicts),
                "best_tier": min((_tier(v) for v in valid), default=None),
                "html_used": candidates_html[:3],
            }
            if not valid:
                entry["candidates"] = [
                    {"kind": v.get("kind"), "value": v.get("value"),
                     "reason": v.get("reason")} for v in verdicts]
            results.append(entry)

        ok = sum(1 for r in results if r["validity"] == "ok")
        return {
            "checked": len(results),
            "ok": ok,
            "failed": len(results) - ok,
            "dom_count": len(pages),
            "steps": results,
        }
    finally:
        if own:
            checker.__exit__(None, None, None)


def _tier(sel: dict) -> int:
    from .selectors import tier_of
    return tier_of(sel)


def _read(path: pathlib.Path) -> list[dict]:
    from .trace import read_jsonl
    return read_jsonl(path)
