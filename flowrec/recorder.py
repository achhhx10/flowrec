"""flowrec recorder daemon.

Launches a dedicated Chrome on a persistent profile, attaches over CDP, injects
the passive recorder into an isolated world, and streams the trace to disk.

Design rules that are not negotiable:

* Listeners live in an isolated CDP world: page JS cannot see or enumerate them.
* Nothing calls preventDefault: the site behaves exactly as if we were not here.
* State is captured around the action, not the action alone. A click without the
  page state it started from is not replayable.
* Values are redacted at write time, never at read time.
* The seq counter is persisted, because pages.jsonl consumes it too.

Run it through the `flowrec` launcher, not directly.
"""
from __future__ import annotations

import json
import os
import pathlib
import signal
import subprocess
import sys
import time
import urllib.request
import atexit

from . import SCHEMA, __version__
from . import trace as T

JS_DIR = pathlib.Path(__file__).resolve().parent / "js"
RECORDER_JS = (JS_DIR / "recorder.js").read_text(encoding="utf-8")
ANNOTATE_JS = (JS_DIR / "annotate.js").read_text(encoding="utf-8")

CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
)

MUTANT_KINDS = frozenset({"click", "dblclick", "input", "change", "paste", "submit", "key"})
KEEP_NET_TYPES = frozenset({"Document", "XHR", "Fetch"})

TRACKING_HOSTS = (
    "google-analytics.com", "googletagmanager.com", "doubleclick.net",
    "hotjar.com", "segment.io", "clarity.ms", "bat.bing.com", "adroll.com",
    "facebook.net", "linkedin.com/li", "cdn.segment.com", "recombee.com",
    "sentry.io", "newrelic.com", "intercom.io", "optimizely.com",
)


def log(msg: str, base: pathlib.Path) -> None:
    stamp = time.strftime("%H:%M:%S")
    line = f"[{stamp}] {msg}\n"
    try:
        with (base / "recorder.log").open("a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass
    sys.stdout.write(line)
    sys.stdout.flush()


def find_chrome() -> str:
    env = os.getenv("FLOWREC_CHROME")
    if env and pathlib.Path(env).exists():
        return env
    for path in CHROME_CANDIDATES:
        if pathlib.Path(path).exists():
            return path
    raise SystemExit(
        "Chrome introuvable. Définissez FLOWREC_CHROME=/chemin/vers/Chrome")


def is_tracking(url: str | None) -> bool:
    if not url:
        return False
    low = url.lower()
    return any(host in low for host in TRACKING_HOSTS)


def sanitize_html(html: str) -> str:
    """Strip what would execute or leak, keep the structure selectors need.

    Scripts are removed because a saved DOM must never run again. Inline
    handlers are removed for the same reason. `style` is kept: a selector that
    resolves in the trace must be able to resolve in the snapshot, and
    visibility-dependent markup sometimes depends on it.
    """
    import re
    out = re.sub(r"(?is)<script\b[^>]*>.*?</script>", "", html)
    out = re.sub(r"(?is)<noscript\b[^>]*>.*?</noscript>", "", out)
    out = re.sub(r'(?i)\son[a-z]+\s*=\s*"[^"]*"', "", out)
    out = re.sub(r"(?i)\son[a-z]+\s*=\s*'[^']*'", "", out)
    out = re.sub(r"(?i)\snonce\s*=\s*\"[^\"]*\"", "", out)
    return out


def page_fingerprint(state: dict, fields: list[dict]) -> str:
    """Host + route skeleton + field signature.

    Query *values* are excluded because they carry both the record id and the
    session token; the title is excluded because notification counters drift.
    """
    import hashlib
    import re
    url = T.redact_url(state.get("url") or "") or ""
    parsed = re.sub(r"\?.*$", "", url)
    parsed = re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                    "<uuid>", parsed, flags=re.I)
    parsed = re.sub(r"\b[0-9a-f]{16,}\b", "<hex>", parsed, flags=re.I)
    parsed = re.sub(r"/\d+(?=/|$)", "/<n>", parsed)
    sig = "|".join(sorted(f.get("field") or f.get("sel") or "" for f in fields))
    raw = f"{parsed}|{state.get('h1') or ''}|{sig}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def raise_notification(title: str, message: str) -> None:
    if sys.platform != "darwin" or os.getenv("FLOWREC_NO_NOTIFY") == "1":
        return
    try:
        subprocess.run(
            ["osascript", "-e",
             f'display notification "{message}" with title "{title}"'],
            check=False, timeout=5,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------- daemon

class Recorder:
    def __init__(self, base: pathlib.Path, port: int, profile: str,
                 run_kind: str, workflow: str | None, shots: str):
        self.base = base
        self.port = port
        self.profile = profile
        self.run_kind = run_kind
        self.workflow = workflow
        self.shots = shots
        self.seq = T.load_seq(base)
        self.start_seq = self.seq + 1
        self.stopping = False
        self.chrome: subprocess.Popen | None = None
        self._chrome_closed = False
        self.run_id: str | None = None
        self.contexts: dict[int, dict] = {}   # page id -> page bookkeeping
        self.last_mutant: int | None = None
        self.last_snap: dict = {}
        self.pending_batch: list[dict] = []

    # ---- lifecycle

    def launch_chrome(self, url: str) -> None:
        chrome = find_chrome()
        args = [
            chrome,
            f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self.profile}",
            "--no-first-run", "--no-default-browser-check",
            "--disable-blink-features=AutomationControlled",
            "--restore-last-session=false",
            url,
        ]
        self.chrome = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
        # A browser this process started must never outlive it. Without this,
        # every test run and every crash leaves a Chrome holding a profile
        # lock, and the next launch fails with "profile corruption".
        atexit.register(self.close_chrome)
        deadline = time.time() + 40
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{self.port}/json/version", timeout=1) as r:
                    info = json.loads(r.read().decode("utf-8"))
                log(f"Chrome {info.get('Browser')} sur CDP {self.port}", self.base)
                return
            except Exception:  # noqa: BLE001
                time.sleep(0.4)
        self.close_chrome()
        raise SystemExit(f"Chrome n'expose pas CDP sur {self.port}")

    def close_chrome(self) -> None:
        """Terminate the browser we started, and only that one.

        `quit` over the CDP websocket is the only reliable way: Chrome ignores
        SIGTERM for a profile it considers in use, and AppleScript would take
        the user's personal windows with it. Falls back to the process group.
        """
        if self._chrome_closed:
            return
        self._chrome_closed = True
        proc = self.chrome
        if proc is None:
            return
        try:
            self._cdp_quit()
        except Exception:  # noqa: BLE001
            pass
        try:
            proc.wait(timeout=5)
            return
        except Exception:  # noqa: BLE001
            pass
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                proc.send_signal(sig)
                proc.wait(timeout=4)
                return
            except Exception:  # noqa: BLE001
                continue
        # Last resort: any process still holding this exact profile.
        try:
            subprocess.run(["pkill", "-9", "-f", f"--user-data-dir={self.profile}"],
                           check=False, timeout=5,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:  # noqa: BLE001
            pass

    def _cdp_quit(self) -> None:
        """Ask Chrome to close itself through the protocol."""
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.port}/json/version", timeout=2) as r:
                ws = json.loads(r.read().decode("utf-8")).get("webSocketDebuggerUrl")
        except Exception:  # noqa: BLE001
            return
        if not ws:
            return
        try:
            import base64
            import socket
            import struct
            import urllib.parse as up

            parsed = up.urlparse(ws)
            host, port = parsed.hostname, parsed.port or 80
            key = base64.b64encode(os.urandom(16)).decode()
            sock = socket.create_connection((host, port), timeout=4)
            sock.sendall(
                (f"GET {parsed.path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
                 f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
                 f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
                 ).encode())
            sock.recv(4096)
            payload = json.dumps({"id": 1, "method": "Browser.close"}).encode()
            header = bytes([0x81])
            length = len(payload)
            if length < 126:
                header += bytes([0x80 | length])
            elif length < 65536:
                header += bytes([0x80 | 126]) + struct.pack(">H", length)
            else:
                header += bytes([0x80 | 127]) + struct.pack(">Q", length)
            mask = os.urandom(4)
            masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            sock.sendall(header + mask + masked)
            time.sleep(0.4)
            sock.close()
            log("Chrome fermé par CDP", self.base)
        except Exception:  # noqa: BLE001
            pass

    def write_daemon(self, **extra) -> None:
        payload = {
            "pid": os.getpid(), "session": self.base.name,
            "cdp": f"http://127.0.0.1:{self.port}",
            "seq": self.seq, "shots": self.shots,
            "workflow": self.workflow, "run_kind": self.run_kind,
            "updated": time.time(), "state": "recording",
        }
        payload.update(extra)
        try:
            (self.base / "daemon.json").write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def write_run(self) -> str:
        run_id = T.new_run_id()
        rec = {
            "schema_version": SCHEMA,
            "session_id": self.base.name,
            "run_id": run_id,
            "run_kind": self.run_kind,
            "workflow": self.workflow,
            "app_version": __version__,
            "recorder_version": T.file_hash(pathlib.Path(__file__)),
            "chrome_version": self.chrome_version(),
            "profile_id": self.profile_id(),
            "redaction": "strict",
            "started_at": T.now_iso(),
            "start_seq": self.start_seq,
        }
        T.append_jsonl(self.base / "runs.jsonl", rec)
        return run_id

    def chrome_version(self) -> str | None:
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.port}/json/version", timeout=2) as r:
                product = json.loads(r.read().decode("utf-8")).get("Browser", "")
            return product.split("/", 1)[-1] if "/" in product else product or None
        except Exception:  # noqa: BLE001
            return None

    def profile_id(self) -> str:
        if not self.profile:
            return "unknown"
        import hashlib
        path = str(pathlib.Path(self.profile).expanduser().resolve())
        return hashlib.sha256(path.encode("utf-8")).hexdigest()[:12]

    def next_seq(self) -> int:
        self.seq += 1
        T.save_seq(self.base, self.seq)
        return self.seq

    def stop(self, reason: str) -> None:
        self.stopping = True
        self.write_daemon(state="stopped", reason=reason, seq=self.seq)
        log(f"arrêt ({reason}) — seq {self.seq}", self.base)

    # ---- attachment

    def attach(self, pw) -> None:
        browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{self.port}")
        context = browser.contexts[0]
        log(f"{len(context.pages)} onglet(s) au démarrage", self.base)

        context.on("page", lambda page: self.instrument(page))
        for page in context.pages:
            self.instrument(page)
        self.context = context

    def ensure_world(self, info: dict) -> int | None:
        """Create/refresh the isolated world for a page's *current* document.

        `Runtime.executionContextCreated` only fires for contexts created after
        `Runtime.enable`, and our world is created on demand, so the daemon never
        receives an event for it. Re-creating it after every navigation is what
        keeps the drain loop alive; binding it is also treated as best-effort,
        because on a freshly navigated document the context can still be
        attached to the outgoing document.
        """
        cdp = info.get("cdp")
        if not cdp:
            return None
        try:
            frame_id = info.get("main_frame")
            if not frame_id:
                frame_id = cdp.send(
                    "Page.getFrameTree")["frameTree"]["frame"]["id"]
                info["main_frame"] = frame_id
            world = cdp.send("Page.createIsolatedWorld",
                             {"frameId": frame_id, "worldName": "flowrec"})
            ctx = world.get("executionContextId")
            if not ctx:
                return None
            # Confirm the context answers before trusting it: a context bound to
            # a document being torn down accepts the create but fails the eval.
            probe = cdp.send("Runtime.evaluate", {
                "expression": "typeof window.__flowrec_drain",
                "contextId": ctx, "returnByValue": True})
            if (probe.get("result") or {}).get("value") != "function":
                # The document-script is injected per navigation; this call
                # covers the document live right now.
                for script in (RECORDER_JS,):
                    cdp.send("Runtime.evaluate", {
                        "expression": script, "contextId": ctx})
                probe = cdp.send("Runtime.evaluate", {
                    "expression": "typeof window.__flowrec_drain",
                    "contextId": ctx, "returnByValue": True})
                if (probe.get("result") or {}).get("value") != "function":
                    return None
            try:
                cdp.send("Runtime.evaluate", {
                    "expression": ANNOTATE_JS, "contextId": ctx})
            except Exception:  # noqa: BLE001
                pass
            info["worlds"][ctx] = {"frame": frame_id, "main": True}
            return ctx
        except Exception as exc:  # noqa: BLE001
            log(f"monde isolé indisponible: {type(exc).__name__}", self.base)
            return None

    def instrument(self, page) -> None:
        """Wire one page: isolated world, script injection, network, drain."""
        try:
            cdp = page.context.new_cdp_session(page)
        except Exception as exc:  # noqa: BLE001
            log(f"CDP indisponible sur un onglet: {type(exc).__name__}", self.base)
            return

        key = id(page)
        if key in self.contexts:
            return
        info = {
            "page": page, "cdp": cdp, "worlds": {}, "url": page.url,
            "tab": f"t{len(self.contexts) + 1}", "net": {}, "seen": set(),
            "mutants_since_snap": 0,
        }
        self.contexts[key] = info

        try:
            cdp.send("Page.enable")
            cdp.send("Runtime.enable")
            cdp.send("Network.enable")
        except Exception as exc:  # noqa: BLE001
            log(f"enable échoué: {type(exc).__name__}: {exc}", self.base)
            return

        # Recorder: isolated world, re-posed on every new document.
        try:
            cdp.send("Page.addScriptToEvaluateOnNewDocument",
                     {"source": RECORDER_JS, "worldName": "flowrec"})
        except Exception as exc:  # noqa: BLE001
            log(f"injection recorder échouée: {type(exc).__name__}", self.base)

        # Annotation panel: main world, because it must receive the keyboard.
        try:
            cdp.send("Page.addScriptToEvaluateOnNewDocument", {"source": ANNOTATE_JS})
        except Exception as exc:  # noqa: BLE001
            log(f"injection panneau échouée: {type(exc).__name__}", self.base)

        def on_ctx(ev):
            """An isolated world is created per document; register it to drain.

            Only worlds named `flowrec` are ours. `isDefault` worlds are the
            page's own and must never be touched: injecting there would make the
            recorder visible to the site.
            """
            name = ev.get("name")
            ctx = ev.get("executionContextId")
            aux = ev.get("auxData") or {}
            if name != "flowrec" or not ctx or aux.get("isDefault"):
                return
            fid = aux.get("frameId")
            info["worlds"][ctx] = {"frame": fid,
                                   "main": fid == info.get("main_frame")}

        def on_frame_nav(ev):
            frame = ev.get("frame") or {}
            if frame.get("parentId"):
                return
            # Drain before recording the navigation: a click that merely
            # submitted a form lives in the *previous* document's queue, and
            # this callback runs before that document is discarded.
            self.drain(info)
            info["url"] = frame.get("url")
            info["worlds"].clear()
            # Do NOT create the world here. `frameNavigated` fires before the new
            # document's script context is usable, so a context created now can
            # bind to the dying document. The main loop retries until one
            # answers — that is what makes this reliable instead of lucky.
            info["needs_world"] = True
            self.emit({"kind": "navigated", "url": T.redact_url(frame.get("url")),
                       "title": (frame.get("name") or None)}, info=info, snapshot=False)

        def on_req(ev):
            req = ev.get("request") or {}
            if (ev.get("type") or "") not in KEEP_NET_TYPES:
                return
            info["net"][ev.get("requestId")] = {
                "method": req.get("method"), "url": req.get("url"),
                "type": ev.get("type"), "t0": time.time(),
                "post_len": len(req.get("postData") or ""),
            }

        def on_resp(ev):
            resp = ev.get("response") or {}
            rec = info["net"].pop(ev.get("requestId"), None)
            if not rec:
                return
            self.emit({
                "kind": "net", "method": rec["method"],
                "url": T.redact_url(resp.get("url") or rec["url"]),
                "status": resp.get("status"), "type": rec["type"],
                "mime": resp.get("mimeType"),
                "post_len": rec["post_len"] or None,
                "tracking": is_tracking(resp.get("url") or rec["url"]),
                "ms": int((time.time() - rec["t0"]) * 1000),
            }, info=info, snapshot=False)

        cdp.on("Runtime.executionContextCreated",
               lambda p: on_ctx(p.get("context") or {}))
        cdp.on("Page.frameNavigated", on_frame_nav)
        cdp.on("Network.requestWillBeSent", on_req)
        cdp.on("Network.responseReceived", on_resp)

        # The current document predates the listener; create its world now.
        # The world is created and the script evaled *into that context id* —
        # `Runtime.evaluate` without a contextId lands in the page's own world,
        # which would put the recorder where the site can see it and leave the
        # registered world empty (drain returns nothing).
        try:
            tree = cdp.send("Page.getFrameTree")
            info["main_frame"] = tree["frameTree"]["frame"]["id"]
        except Exception as exc:  # noqa: BLE001
            log(f"frame racine illisible: {type(exc).__name__}", self.base)
        self.ensure_world(info)

        # The annotation panel must live in the main world: it has to receive
        # the keyboard, and an isolated world's input events do not reach the
        # page's own key handlers.
        try:
            cdp.send("Runtime.evaluate", {"expression": ANNOTATE_JS,
                                          "returnByValue": False})
        except Exception as exc:  # noqa: BLE001
            log(f"panneau non posé: {type(exc).__name__}", self.base)

        log(f"enregistreur posé sur {info['tab']} ({page.url[:70]})", self.base)
        self.snapshot(info, reason="tab-open")

    # ---- writing

    def emit(self, rec: dict, info: dict, snapshot: bool = True,
             raw_target: dict | None = None) -> None:
        rec = dict(rec)
        rec["seq"] = self.next_seq()
        rec["t"] = round(time.time(), 3)
        rec["tab"] = info.get("tab")
        if info.get("main_frame"):
            rec.setdefault("frame_kind", "main")

        # Redact any value the recorder observed, then note the redaction.
        # `value` is *transformed*, never dropped: the compiler needs the chosen
        # <select> option (a literal from the site's own list) and the masked
        # marker for everything else. Popping it erased both.
        if "value" in rec:
            val = rec.pop("value")
            masked, length, digest = T.redact_value(val, raw_target or
                                                    (rec.get("target") or {}))
            if masked is not None:
                rec["value"] = masked
            if length is not None:
                rec["value_len"] = length
            if digest:
                rec["value_hash"] = digest
        if rec.get("url"):
            rec["url"] = T.redact_url(rec["url"])

        T.append_jsonl(self.base / "events.jsonl", rec)

        kind = rec.get("kind")
        if kind in MUTANT_KINDS:
            self.last_mutant = rec["seq"]
            info["mutants_since_snap"] = info.get("mutants_since_snap", 0) + 1
        if kind == "note":
            T.append_jsonl(self.base / "notes.jsonl", rec)
        if snapshot and kind in MUTANT_KINDS:
            self.pending_batch.append(rec)

    def snapshot(self, info: dict, reason: str = "page") -> None:
        """Structured page state, plus the sanitised DOM for offline checks.

        Wrapped so a failure here cannot kill the recorder: losing one snapshot
        is a gap in the trace, losing the daemon loses the whole session.
        """
        try:
            self._snapshot(info, reason)
        except Exception as exc:  # noqa: BLE001
            import traceback
            log(f"instantané échoué ({reason}): {type(exc).__name__}: {exc}",
                self.base)
            try:
                (self.base / "snapshot-errors.log").open("a", encoding="utf-8").write(
                    f"--- {T.now_iso()} {reason}\n{traceback.format_exc()}\n")
            except OSError:
                pass

    def _snapshot(self, info: dict, reason: str = "page") -> None:
        cdp, page = info.get("cdp"), info.get("page")
        if not cdp:
            return
        state = self.eval_json(cdp, info, "window.__flowrec_state()")
        if not isinstance(state, dict) or not state.get("url"):
            return
        state["url"] = T.redact_url(state.get("url"))

        fields = self.eval_json(cdp, info, """(() => {
          const out = [];
          const nodes = document.querySelectorAll(
            'input,select,textarea,button,[contenteditable=""],[contenteditable="true"],[role="combobox"],[role="textbox"]');
          for (let i = 0; i < nodes.length && out.length < 300; i += 1) {
            const d = window.__flowrec_describe(nodes[i]);
            if (!d) continue;
            const el = nodes[i];
            // `css` is the recorder's own field name for the primary selector;
            // `field` is what pages.jsonl calls it. Reading the wrong one
            // silently produced a list of empty selectors.
            out.push({
              sel: d.css, tag: d.tag, type: d.type, name: d.name, role: d.role,
              label: d.label, required: d.required, visible: d.visible,
              disabled: d.disabled, readonly: d.readonly, checked: d.checked,
              value_len: d.value_len,
              value: (el.tagName === 'SELECT' || el.type === 'checkbox' || el.type === 'radio')
                     ? (el.type === 'select-one' ? el.value : (el.checked ? 'checked' : 'unchecked'))
                     : null,
              options: el.tagName === 'SELECT'
                ? Array.from(el.options).slice(0, 100).map(o => o.value) : null,
            });
          }
          return out;
        })()""")
        if not isinstance(fields, list):
            fields = []

        h1 = self.eval_json(cdp, info,
                            "(() => { const h = document.querySelector('h1');"
                            " return h ? h.textContent.trim().slice(0,200) : null; })()")
        overlays = state.get("overlays") or []
        cy = self.eval_json(cdp, info, """(() => {
          const out = [];
          const nodes = document.querySelectorAll(
            '[data-testid],[data-cy],[data-test],[data-qa]');
          for (let i = 0; i < nodes.length && out.length < 400; i += 1) {
            const n = nodes[i];
            const attr = ['data-testid','data-cy','data-test','data-qa']
              .find(a => n.getAttribute(a));
            if (!attr) continue;
            const txt = (n.innerText || '').replace(/\\s+/g,' ').trim();
            out.push({ name: n.getAttribute(attr), attr,
                       tag: n.tagName.toLowerCase(), role: n.getAttribute('role'),
                       index: i, text: txt.slice(0, 300), text_len: txt.length });
          }
          return out;
        })()""")

        fp = page_fingerprint({**state, "h1": h1}, fields)
        sig = (state.get("url"), h1, len(fields), tuple(
            f.get("sel") for f in fields), tuple(
            (o.get("field"), o.get("label")) for o in overlays))
        if self.last_snap.get(id(info)) == sig and reason == "page":
            return  # same page state: one snapshot is enough
        self.last_snap[id(info)] = sig

        html_name = self.capture_html(cdp, info, self.seq)

        rec = {
            "seq": self.next_seq(), "trigger_seq": self.last_mutant,
            "t": round(time.time(), 3), "tab": info.get("tab"),
            "reason": reason, "url": state["url"],
            "title": T.redact_text(state.get("title")),
            "h1": h1, "ready": state.get("ready"),
            "text_len": state.get("text_len"), "scrollY": state.get("scrollY"),
            "fingerprint": fp, "fields": fields,
            "data_cy": cy if isinstance(cy, list) else [],
            "overlays": overlays, "active": state.get("active"),
            "form": state.get("form"), "dialog": state.get("dialog"),
            "aria": state.get("aria"),
        }
        if html_name:
            rec["html"] = html_name
        T.append_jsonl(self.base / "pages.jsonl", rec)

    def capture_html(self, cdp, info: dict, seq: int) -> str | None:
        try:
            res = cdp.send("Runtime.evaluate", {
                "expression": "document.documentElement.outerHTML",
                "returnByValue": True})
            html = (res.get("result") or {}).get("value")
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(html, str) or not html:
            return None
        clean = sanitize_html(html)
        if len(clean.encode("utf-8")) > 3 * 1024 * 1024:
            return None
        name = f"dom/{info.get('tab')}-{seq}.html"
        try:
            (self.base / name).write_text(clean, encoding="utf-8")
        except OSError:
            return None
        return name

    def eval_json(self, cdp, info: dict, expr: str):
        """Evaluate in the page's recorder world, by value.

        Functions like `__flowrec_state()` return a JSON *string* (they must, to
        survive the world boundary intact). Parsing it here is what makes the
        caller's `isinstance(..., dict)` check meaningful — without it every
        snapshot silently bailed out and the trace had no pages at all.
        """
        world = None
        for ctx, meta in info.get("worlds", {}).items():
            if meta.get("main"):
                world = ctx
                break
        if world is None:
            return None
        try:
            res = cdp.send("Runtime.evaluate", {
                "expression": expr, "contextId": world,
                "returnByValue": True, "awaitPromise": True})
        except Exception:  # noqa: BLE001
            return None
        if res.get("exceptionDetails"):
            return None
        raw = (res.get("result") or {}).get("value")
        if isinstance(raw, str):
            stripped = raw.strip()
            if stripped[:1] in ("{", "["):
                try:
                    return json.loads(stripped)
                except json.JSONDecodeError:
                    return raw
        return raw

    def drain(self, info: dict) -> None:
        """Pull queued events out of every recorder world in this page.

        Runs often and cheaply, because a form submit navigates away within
        milliseconds: anything still in the page's queue when the document
        unloads is lost. The recorder mirrors its queue into sessionStorage for
        exactly this case, and a note written just before a submit is only ever
        found on the next page.
        """
        for ctx, meta in list(info.get("worlds", {}).items()):
            try:
                res = info["cdp"].send("Runtime.evaluate", {
                    "expression": "window.__flowrec_drain()",
                    "contextId": ctx, "returnByValue": True})
            except Exception:  # noqa: BLE001
                info["worlds"].pop(ctx, None)
                continue
            raw = (res.get("result") or {}).get("value")
            if not isinstance(raw, str) or raw in ("", "[]"):
                continue
            try:
                events = json.loads(raw)
            except json.JSONDecodeError:
                continue
            for ev in events:
                self.handle_page_event(ev, info)

    def handle_page_event(self, ev: dict, info: dict) -> None:
        kind = ev.get("kind")
        target = ev.get("target") or {}

        # Re-delivery is expected and harmless: sessionStorage keeps the events
        # so a destroyed world cannot lose them, which means the daemon sees the
        # same id more than once. Deduplicating here is what makes that safe.
        ev_id = ev.get("id")
        if ev_id:
            seen = info.setdefault("seen_ids", set())
            if ev_id in seen:
                return
            seen.add(ev_id)
            if len(seen) > 20000:
                info["seen_ids"] = set(list(seen)[-10000:])

        if kind == "note":
            # Notes are re-delivered from sessionStorage by design; the daemon
            # keys them on their timestamp instead of the random event id,
            # because a note has no id (it is written by the main world).
            ts = ev.get("ts")
            note_seen = info.setdefault("seen_notes", set())
            if ts and ts in note_seen:
                return
            if ts:
                note_seen.add(ts)
            self.emit({"kind": "note", "mode": ev.get("mode") or "step",
                       "text": ev.get("text"),
                       "target": target, "url": T.redact_url(
                           (ev.get("pre_state") or {}).get("url") or ev.get("url")),
                       "title": T.redact_text(
                           (ev.get("pre_state") or {}).get("title"))},
                      info=info, snapshot=False)
            self.shot(info, f"note-{self.seq:03d}")
            return

        if kind == "shot_request":
            self.shot(info, f"manual-{self.seq:03d}")
            return

        if kind in ("focus", "blur", "scroll", "selection", "mousedown"):
            # Context, not steps: kept because they explain ordering, and they
            # cost one short line each.
            rec = {"kind": kind, "target": target or None}
            for k in ("y", "text", "len", "value"):
                if k in ev:
                    rec[k] = ev[k]
            self.emit(rec, info=info, snapshot=False)
            return

        rec = {"kind": kind}
        for k in ("target", "mods", "x", "y", "key", "input_type", "checked",
                  "options", "pre_state", "post_state", "files", "value"):
            if k in ev:
                rec[k] = ev[k]
        self.emit(rec, info=info, snapshot=True, raw_target=target)

        if kind in ("click", "change", "submit", "key"):
            self.shot(info, f"step-{self.seq:03d}")

    def shot(self, info: dict, name: str) -> None:
        """Full-page screenshot, honouring the policy knob."""
        if self.shots == "off":
            return
        if self.shots == "smart" and name.startswith("step-"):
            # In smart mode only transitions and submissions are kept; a shot
            # per keystroke is volume without signal.
            return
        page = info.get("page")
        if not page:
            return
        try:
            path = self.base / "shots" / f"{name}-full.png"
            page.screenshot(path=str(path), full_page=True, timeout=15000)
            T.append_jsonl(self.base / "steps.jsonl", {
                "seq": self.seq, "t": round(time.time(), 3),
                "tab": info.get("tab"), "shot": str(
                    path.relative_to(self.base)), "kind": "shot",
            })
        except Exception as exc:  # noqa: BLE001
            log(f"capture échouée ({name}): {type(exc).__name__}", self.base)

    # ---- loop

    def run(self, url: str) -> int:
        from playwright.sync_api import sync_playwright

        T.ensure_dirs(self.base)
        self.launch_chrome(url)
        run_id = self.write_run()
        log(f"session {self.base} · run {run_id} · seq {self.seq}", self.base)
        self.write_daemon()

        def on_term(signum, frame):  # noqa: ARG001
            self.stop(f"signal {signum}")

        signal.signal(signal.SIGTERM, on_term)
        signal.signal(signal.SIGINT, on_term)

        raise_notification("flowrec", f"Enregistrement actif — {self.base.name}")

        try:
            with sync_playwright() as pw:
                self.attach(pw)
                last_snap = time.time()
                while not self.stopping:
                    time.sleep(0.25)
                    for info in list(self.contexts.values()):
                        # A world that failed to attach after a navigation is
                        # retried here, not once in the event handler: the new
                        # document needs a moment before its context is usable.
                        if info.get("needs_world") or not info.get("worlds"):
                            info["needs_world"] = False
                            ctx = self.ensure_world(info)
                            if ctx:
                                self.snapshot(info, reason="page")
                        self.drain(info)
                    # A settled page deserves a snapshot even without a click
                    # (SPA route changes emit no click).
                    if time.time() - last_snap > 4.0:
                        last_snap = time.time()
                        for info in list(self.contexts.values()):
                            self.snapshot(info, reason="idle")
                    self.write_daemon()

                for info in list(self.contexts.values()):
                    self.drain(info)
                    self.snapshot(info, reason="final")
        finally:
            # Whatever happened above — stop, signal, exception — the browser
            # this process opened is closed before we exit.
            self.close_chrome()
        self.write_daemon(state="stopped", reason="arrêt propre", seq=self.seq)
        return 0


def main(argv: list[str] | None = None) -> int:
    """Entry point used by the launcher: all configuration through env vars."""
    base = T.session_dir(os.getenv("FLOWREC_SESSION") or "default")
    recorder = Recorder(
        base=base,
        port=int(os.getenv("FLOWREC_PORT") or "9333"),
        profile=os.getenv("FLOWREC_PROFILE") or str(pathlib.Path.home() / "flowrec-chrome"),
        run_kind=os.getenv("FLOWREC_RUN_KIND") or "manual_task",
        workflow=os.getenv("FLOWREC_WORKFLOW") or None,
        shots=os.getenv("FLOWREC_SHOTS") or "smart",
    )
    return recorder.run(os.getenv("FLOWREC_URL") or "about:blank")


if __name__ == "__main__":
    raise SystemExit(main())
