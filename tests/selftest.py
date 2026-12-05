"""End-to-end selftest: record → compile → validate → replay → heal.

One real Chrome, one throwaway profile, one local HTTP server. Every assertion is
against files the pipeline actually produced — nothing is simulated.

    .venv/bin/python tests/selftest.py [--keep]

Exit code 0 means every check passed.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import threading
import time
import atexit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FIXTURE = ROOT / "tests" / "fixtures" / "control-page.html"
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    mark = "ok  " if ok else "FAIL"
    print(f"  [{mark}] {name}" + (f" — {detail}" if detail and not ok else ""))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Handler(BaseHTTPRequestHandler):
    """Serves the control page, and a confirmation page for the POST."""

    def log_message(self, *args):  # quiet
        pass

    def do_GET(self):
        body = FIXTURE.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        body = ("<!doctype html><html><head><title>Demande envoyée</title></head>"
                "<body><h1>Merci, votre demande a bien été transmise.</h1>"
                "<p>Nous revenons vers vous rapidement.</p></body></html>").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def start_server() -> tuple[ThreadingHTTPServer, int]:
    port = free_port()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, port


def wait_for(predicate, timeout: float, label: str) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.3)
    print(f"    (timeout en attendant {label})")
    return False


def kill_profile_chrome(profile: pathlib.Path | None = None) -> int:
    """Close every Chrome holding a selftest profile, without touching others.

    Matching on `--user-data-dir=<this test's profile>` is exact: a Chrome the
    user opened for their own browsing has a different profile path, so it can
    never be hit by this. Returns how many processes were signalled.
    """
    if profile is None:
        return 0
    try:
        found = subprocess.run(["pgrep", "-f", f"--user-data-dir={profile}"],
                               capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return 0
    pids = [p for p in found.stdout.split() if p.isdigit()]
    if not pids:
        return 0
    for sig in ("-TERM", "-KILL"):
        subprocess.run(["kill", sig, *pids], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.0)
        try:
            still = subprocess.run(["pgrep", "-f", f"--user-data-dir={profile}"],
                                   capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            break
        if not still.stdout.strip():
            break
    return len(pids)


def reap_stale_test_chrome() -> int:
    """Close Chrome left behind by an earlier, hard-killed test run.

    `atexit` covers a normal exit and a Ctrl-C, but not a SIGKILL — the test
    process dies and its browser survives holding a profile lock. Sweeping
    `tests/.selftest-*` profiles at startup makes such a leak self-correcting on
    the next run instead of accumulating.
    """
    tests_dir = ROOT / "tests"
    if not tests_dir.exists():
        return 0
    total = 0
    for stale in tests_dir.glob(".selftest-*"):
        if stale.is_dir():
            total += kill_profile_chrome(stale / "profile")
            shutil.rmtree(stale, ignore_errors=True)
    return total


def main(argv: list[str]) -> int:
    keep = "--keep" in argv
    reaped = reap_stale_test_chrome()
    if reaped:
        print(f"  (nettoyé {reaped} Chrome d'un run précédent interrompu)")
    httpd, port = start_server()
    url = f"http://127.0.0.1:{port}/"
    work = ROOT / "tests" / f".selftest-{os.getpid()}"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)

    profile = work / "profile"

    def cleanup() -> None:
        """Always runs: no test may leave a browser behind.

        Registered on atexit *and* called from the finally block, because a
        KeyboardInterrupt or an assertion can skip one path but not both.
        """
        kill_profile_chrome(profile)
        try:
            httpd.shutdown()
        except Exception:  # noqa: BLE001
            pass
        if not keep:
            shutil.rmtree(work, ignore_errors=True)

    atexit.register(cleanup)

    trace_root = work / "traces"
    env = dict(os.environ)
    env.update({
        "FLOWREC_TRACES": str(trace_root),
        "FLOWREC_WORKFLOWS": str(work / "workflows"),
        "FLOWREC_PROFILE": str(profile),
        "FLOWREC_PORT": str(free_port()),
        "FLOWREC_NO_NOTIFY": "1",
        "PYTHONPATH": str(ROOT),
    })

    def cli(*args: str, **kwargs) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "flowrec.cli", *args],
            env=env, cwd=str(ROOT), capture_output=True, text=True,
            timeout=kwargs.pop("timeout", 240))

    print("\n== 1. record ==")
    recorded = cli("record", "selftest", "--url", url, "--shots", "all")
    if recorded.returncode != 0:
        print(recorded.stdout[-2000:], recorded.stderr[-2000:])
        httpd.shutdown()
        return 1

    base = trace_root / "selftest"
    ok = wait_for(lambda: (base / "daemon.json").exists(), 20, "daemon.json")
    check("le démon écrit daemon.json", ok)

    # Drive the page exactly as a human would, in a separate browser attached
    # to the same CDP port.
    from playwright.sync_api import sync_playwright
    cdp_port = env["FLOWREC_PORT"]
    with sync_playwright() as pw:
        waited = 0
        browser = None
        while waited < 40 and browser is None:
            try:
                browser = pw.chromium.connect_over_cdp(
                    f"http://127.0.0.1:{cdp_port}")
            except Exception:  # noqa: BLE001
                time.sleep(0.5)
                waited += 1
        check("Chrome est joignable en CDP", browser is not None)
        if browser is None:
            httpd.shutdown()
            return 1

        ctx = browser.contexts[0]
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        if page.url != url:
            page.goto(url, wait_until="domcontentloaded")

        page.fill("#fullname", "Camille Dupont")
        page.fill("#email", "camille.dupont@example.org")
        page.fill("#phone", "+41 76 000 11 22")
        page.fill("#city", "Neuchâtel")
        page.select_option("#category", "technique")
        page.fill("#subject", "Demande de devis pour une pompe")
        page.fill("#message", "Bonjour, je souhaite obtenir un devis. La ligne "
                              "de motivation détaillée va ici et ne doit jamais "
                              "être écrite en clair dans la trace.")
        page.check("#consent")
        time.sleep(0.6)
        # A note, written the way the panel writes it (both carriers).
        page.evaluate("""() => {
            const payload = { text: "si le fichier joint dépasse 5 Mo, ne pas envoyer",
                              mode: "field", sel: "#attachment", ts: Date.now() };
            const root = document.documentElement;
            const items = JSON.parse(root.getAttribute('data-flowrec-notes') || '[]');
            items.push(payload);
            root.setAttribute('data-flowrec-notes', JSON.stringify(items));
            const stored = JSON.parse(sessionStorage.getItem('__flowrec_notes') || '[]');
            stored.push(payload);
            sessionStorage.setItem('__flowrec_notes', JSON.stringify(stored));
        }""")
        time.sleep(0.5)
        page.click("[data-testid='submit-request']")
        page.wait_for_load_state("domcontentloaded")
        time.sleep(0.8)
        browser.close()

    check("session .current écrite",
          (trace_root / ".current").read_text().strip() == "selftest")

    stopped = cli("stop", "selftest")
    check("arrêt propre", stopped.returncode == 0, stopped.stderr[-300:])

    from flowrec.trace import read_jsonl as T_read
    events = T_read(base / "events.jsonl")
    pages = T_read(base / "pages.jsonl")
    notes = T_read(base / "notes.jsonl")
    runs = T_read(base / "runs.jsonl")

    print("\n== 2. what the trace captured ==")
    kinds = {}
    for ev in events:
        kinds[ev.get("kind")] = kinds.get(ev.get("kind"), 0) + 1
    check("événements écrits", len(events) >= 15, f"{len(events)} événements")
    check("des clics enregistrés", kinds.get("click", 0) >= 1, str(kinds))
    check("des saisies enregistrées",
          kinds.get("input", 0) + kinds.get("change", 0) >= 5, str(kinds))
    check("un submit observé", kinds.get("submit", 0) >= 1 or
          kinds.get("navigated", 0) >= 1, str(kinds))
    check("instantanés de page", len(pages) >= 1, f"{len(pages)} pages")
    check("DOM sauvegardés", len(list((base / "dom").glob("*.html"))) >= 1)
    check("consigne écrite", any(n.get("text", "").startswith("si le fichier")
                                 for n in notes), f"{len(notes)} notes")
    check("runs.jsonl présent", len(runs) == 1 and runs[0].get("run_kind") == "manual_task")
    check("seq persisté", (base / "seq.txt").exists())
    check("pre_state sur les gestes",
          all("pre_state" in e for e in events
              if e.get("kind") in ("click", "input", "change")))

    print("\n== 3. redaction ==")
    blob = "\n".join(p.read_text(errors="replace") for p in base.glob("*.jsonl"))
    check("e-mail jamais en clair", "camille.dupont@example.org" not in blob)
    check("téléphone jamais en clair", "+41 76 000 11 22" not in blob)
    check("nom jamais en clair", "Camille Dupont" not in blob)
    # The letter body is a textarea: it must be stored as length+hash, never as
    # text. The short `subject` field is legitimately in clear, so the assertion
    # targets the sentence that only the textarea contained.
    check("texte libre jamais en clair",
          "ligne de motivation détaillée" not in blob
          and "devis. La ligne" not in blob)
    check("marqueur email posé", "«email:" in blob)
    check("marqueur pii posé", "«pii:" in blob)
    check("hash de valeur présent", '"value_hash"' in blob)

    print("\n== 4. compile ==")
    compiled = cli("compile", "selftest", "--name", "selftest")
    check("compile réussit", compiled.returncode == 0, compiled.stderr[-500:])
    wf_path = work / "workflows" / "selftest.yml"
    check("workflow écrit", wf_path.exists())
    import yaml
    doc = yaml.safe_load(wf_path.read_text()) or {}
    steps = doc.get("steps") or []
    check("des étapes", len(steps) >= 5, f"{len(steps)} étapes")
    check("aucune valeur littérale de PII dans le workflow",
          "Camille Dupont" not in wf_path.read_text()
          and "camille.dupont" not in wf_path.read_text())
    check("variables déclarées", bool(doc.get("variables")),
          str(list((doc.get("variables") or {}).keys())))
    check("sélecteurs en cascade",
          all(isinstance(s.get("selectors"), list) for s in steps
              if s.get("action") not in ("note",)))
    check("au moins un testid en tête de liste",
          any(s["selectors"][0]["kind"] == "testid" for s in steps
              if s.get("selectors")))
    check("confiance calculée",
          all(isinstance(s.get("confidence"), (int, float)) for s in steps
              if s.get("selectors")))

    print("\n== 5. validate offline ==")
    validated = cli("validate", str(wf_path))
    detail = validated.stdout.strip().splitlines()
    summary = next((l for l in reversed(detail) if "validés hors-ligne" in l), "")
    check("validation hors-ligne sans échec", validated.returncode == 0,
          (summary or validated.stdout[-400:]))

    print("\n== 6. replay ==")
    replayed = cli("run", str(wf_path), "--set", "full_name=Camille Dupont",
                   "--set", "email=camille.dupont@example.org",
                   "--set", "phone=+41 76 000 11 22",
                   "--set", "city=Neuchâtel",
                   "--set", "subject=Demande de devis pour une pompe",
                   "--set", "message=Bonjour, je souhaite obtenir un devis.",
                   "--non-interactive", "--headless",
                   "--out", str(work / "run1"))
    run_report = json.loads((work / "run1" / "report.json").read_text()) \
        if (work / "run1" / "report.json").exists() else {}
    statuses = [s.get("status") for s in run_report.get("steps") or []]
    check("le rejeu s'exécute", replayed.returncode == 0,
          f"{replayed.stdout[-800:]}{replayed.stderr[-500:]}")
    check("toutes les étapes passent", statuses and all(
        s in ("ok", "healed", "note") for s in statuses), str(statuses))
    check("envoi prouvé", any(
        (s.get("evidence") or {}).get("accepted")
        for s in run_report.get("steps") or []),
        str([s.get("evidence") for s in run_report.get("steps") or []
             if s.get("evidence")]))

    print("\n== 7. drift + heal ==")
    # Break the strongest tier on purpose: rename the testid. The runner must
    # fall through to #id and, with --heal, rewrite the file.
    drifted = work / "workflows" / "drift.yml"
    doc2 = yaml.safe_load(wf_path.read_text())
    for step in doc2["steps"]:
        for sel in step.get("selectors") or []:
            if sel.get("kind") == "testid":
                sel["value"] = "renamed-testid-that-does-not-exist"
    drifted.write_text(yaml.safe_dump(doc2, allow_unicode=True, sort_keys=False))
    healed = cli("run", str(drifted), "--set", "full_name=Camille Dupont",
                 "--set", "email=camille.dupont@example.org",
                 "--set", "phone=+41 76 000 11 22",
                 "--set", "city=Neuchâtel",
                 "--set", "subject=Demande de devis",
                 "--set", "message=Bonjour.",
                 "--non-interactive", "--headless", "--heal",
                 "--out", str(work / "run2"))
    report2 = json.loads((work / "run2" / "report.json").read_text()) \
        if (work / "run2" / "report.json").exists() else {}
    check("le rejeu survit à la dérive", healed.returncode == 0,
          f"{healed.stdout[-700:]}{healed.stderr[-400:]}")
    check("dérive détectée et guérie", bool(report2.get("healed")),
          str(report2.get("healed")))
    after = yaml.safe_load(drifted.read_text())
    promoted = [s for s in after["steps"]
                if any(c.get("kind") == "testid" for c in (s.get("selectors") or []))]
    check("le workflow réécrit place le candidat gagnant en tête",
          all((s["selectors"][0].get("kind") != "testid") for s in promoted),
          str([s["selectors"][0] for s in promoted][:3]))

    print("\n== 8. absent step stops the run ==")
    broken = work / "workflows" / "broken.yml"
    doc3 = yaml.safe_load(wf_path.read_text())
    for step in doc3["steps"]:
        if step.get("selectors"):
            step["selectors"] = [{"kind": "id", "value": "does-not-exist-at-all"}]
            break
    broken.write_text(yaml.safe_dump(doc3, allow_unicode=True, sort_keys=False))
    failed = cli("run", str(broken), "--set", "full_name=X", "--set", "email=x",
                 "--set", "phone=x", "--set", "city=x", "--set", "subject=x",
                 "--set", "message=x", "--non-interactive", "--headless",
                 "--out", str(work / "run3"))
    report3 = json.loads((work / "run3" / "report.json").read_text()) \
        if (work / "run3" / "report.json").exists() else {}
    check("l'étape absente arrête le run", failed.returncode != 0)
    check("le rapport dit pourquoi",
          (report3.get("failure") or {}).get("reason") == "selecteur_introuvable",
          str(report3.get("failure")))
    check("le run n'est pas marqué réussi", report3.get("status") == "failed")

    print("\n" + "=" * 66)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"  {passed}/{total} vérifications passées")
    for name, ok, detail in RESULTS:
        if not ok:
            print(f"  FAIL {name}" + (f" — {detail}" if detail else ""))
    print("=" * 66)

    # Order matters: close the browsers first, then assert nothing is left,
    # then delete the artefacts. Checking before closing would fail every run.
    closed = kill_profile_chrome(profile)
    left = subprocess.run(["pgrep", "-f", f"--user-data-dir={profile}"],
                          capture_output=True, text=True)
    check("aucun Chrome laissé ouvert", not left.stdout.strip(),
          f"pids: {left.stdout.split()}")

    if keep:
        print(f"  artefacts conservés : {work}")
    httpd.shutdown()
    if not keep:
        shutil.rmtree(work, ignore_errors=True)
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
