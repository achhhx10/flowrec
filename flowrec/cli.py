"""flowrec command line.

    flowrec record <session> [--url URL] [--workflow NAME] [--shots smart|all|off]
    flowrec stop                                   stop the daemon, keep Chrome
    flowrec status [session]
    flowrec compile <session> [--out DIR] [--name NAME] [--dry-run]
    flowrec validate <workflow.yml>
    flowrec run <workflow.yml> [--vars FILE] [--set k=v] [--headless] [--heal]
    flowrec runs [session]
    flowrec notes <session>

Conventions that matter:

* `record` never navigates for you beyond the URL you name. You drive the
  browser; it watches.
* `compile` never writes a literal value into the workflow: inputs become
  variables.
* `run` never silently skips a failed step.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import signal
import subprocess
import sys
import time
import urllib.request

from . import SCHEMA, __version__
from . import trace as T


# ------------------------------------------------------------------ utilities

def _session(name: str | None) -> str:
    return name or os.getenv("FLOWREC_SESSION") or _current_session() or "default"


def _current_session() -> str | None:
    path = T.traces_dir() / ".current"
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _set_current(name: str) -> None:
    T.traces_dir().mkdir(parents=True, exist_ok=True)
    (T.traces_dir() / ".current").write_text(name, encoding="utf-8")


def _check_name(name: str) -> str:
    import re
    if not re.match(r"^[A-Za-z0-9._-]+$", name):
        raise SystemExit(f"nom de session invalide: {name!r} "
                         "(autorisé: A-Z a-z 0-9 . _ -)")
    return name


def _daemon(base: pathlib.Path) -> dict:
    try:
        return json.loads((base / "daemon.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _alive(base: pathlib.Path) -> bool:
    info = _daemon(base)
    pid = info.get("pid")
    if not isinstance(pid, int):
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _port_free(port: int) -> bool:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.4)
        return sock.connect_ex(("127.0.0.1", port)) != 0


def _cdp_version(port: int) -> str | None:
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/json/version", timeout=2) as resp:
            return json.loads(resp.read().decode("utf-8")).get("Browser")
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------- record

def cmd_record(args) -> int:
    name = _check_name(_session(args.session))
    base = T.session_dir(name)
    T.ensure_dirs(base)

    if _alive(base) and not args.force:
        print(f"[flowrec] une session enregistre déjà : {name} "
              f"(pid {_daemon(base).get('pid')})", file=sys.stderr)
        print("[flowrec] --force pour l'arrêter et repartir", file=sys.stderr)
        return 3

    port = args.port or int(os.getenv("FLOWREC_PORT") or 9333)
    profile = str(pathlib.Path(
        args.profile or os.getenv("FLOWREC_PROFILE")
        or (pathlib.Path.home() / "flowrec-chrome")).expanduser())

    env = dict(os.environ)
    env.update({
        "FLOWREC_SESSION": name,
        "FLOWREC_PORT": str(port),
        "FLOWREC_PROFILE": profile,
        "FLOWREC_URL": args.url or "about:blank",
        "FLOWREC_SHOTS": args.shots,
        "FLOWREC_RUN_KIND": "manual_task",
        "FLOWREC_WORKFLOW": args.workflow or "",
        "FLOWREC_ROOT": str(T.root()),
    })

    log_path = base / "recorder.stdout.log"
    with log_path.open("a", encoding="utf-8") as out:
        proc = subprocess.Popen(
            [sys.executable, "-m", "flowrec.recorder"],
            env=env, cwd=str(T.root()),
            stdout=out, stderr=subprocess.STDOUT,
            start_new_session=True)

    _set_current(name)
    deadline = time.time() + 45
    ready = False
    while time.time() < deadline:
        if _cdp_version(port):
            info = _daemon(base)
            if info.get("state") == "recording":
                ready = True
                break
        if proc.poll() is not None:
            break
        time.sleep(0.5)

    if not ready:
        print(f"[flowrec] démarrage incomplet — voir {log_path}", file=sys.stderr)
        try:
            print(log_path.read_text(encoding="utf-8")[-1500:], file=sys.stderr)
        except OSError:
            pass
        return 1

    print(f"[flowrec] enregistrement actif — session {name}")
    print(f"[flowrec] trace   : {base}")
    print(f"[flowrec] profil  : {profile}")
    print(f"[flowrec] Chrome  : {_cdp_version(port)} (CDP {port})")
    print("[flowrec] Alt+N note sur le champ · Alt+E note d'étape · Alt+S capture")
    print(f"[flowrec] pour arrêter : flowrec stop {name}")
    return 0


def cmd_stop(args) -> int:
    name = _check_name(_session(args.session))
    base = T.session_dir(name)
    info = _daemon(base)
    pid = info.get("pid")
    if not isinstance(pid, int):
        print(f"[flowrec] aucune session active pour {name}")
        return 0
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    deadline = time.time() + 15
    while time.time() < deadline and _alive(base):
        time.sleep(0.3)
    if _alive(base):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    # The daemon closes its own browser on the way out. This is the safety net
    # for a daemon that was killed too hard to run its cleanup: find whatever
    # still holds the CDP port it used and close that, never a personal window.
    if not args.keep_chrome:
        _close_chrome_by_port(int(os.getenv("FLOWREC_PORT") or 9333))
    print(f"[flowrec] enregistrement arrêté ({name}) — "
          f"{_count(base / 'events.jsonl')} événements, "
          f"seq {T.load_seq(base)}")
    return 0


def _close_chrome_by_port(port: int) -> None:
    """Kill only the Chromium holding this CDP port.

    Matching on the port is exact and narrow: it can never reach a Chrome the
    user opened. A stale daemon used to leave these behind once per crash.
    """
    try:
        found = subprocess.run(
            ["pgrep", "-f", f"--remote-debugging-port={port}"],
            capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return
    pids = [p for p in found.stdout.split() if p.isdigit()]
    if not pids:
        return
    for sig in ("-TERM", "-KILL"):
        subprocess.run(["kill", sig, *pids], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 6
        while time.time() < deadline:
            if not _port_used(port):
                return
            time.sleep(0.3)


def _port_used(port: int) -> bool:
    return _cdp_version(port) is not None


def cmd_status(args) -> int:
    name = _check_name(_session(args.session))
    base = T.session_dir(name)
    info = _daemon(base)
    live = _alive(base)
    print(f"session : {name}")
    print(f"trace   : {base}")
    print(f"état    : {'ENREGISTRE' if live else info.get('state', 'inconnu')}")
    print(f"seq     : {T.load_seq(base)}")
    print(f"événements : {_count(base / 'events.jsonl')}")
    print(f"pages      : {_count(base / 'pages.jsonl')}")
    print(f"notes      : {_count(base / 'notes.jsonl')}")
    dom = base / "dom"
    print(f"DOM sauvegardés : {len(list(dom.glob('*.html'))) if dom.exists() else 0}")
    if info.get("updated"):
        age = int(time.time() - float(info["updated"]))
        print(f"dernier battement : il y a {age}s")
    if not live and info.get("state") != "stopped":
        print("⚠  démon inactif : rien n'est enregistré", file=sys.stderr)
        return 1
    return 0


def _count(path: pathlib.Path) -> int:
    try:
        return sum(1 for line in path.open(encoding="utf-8") if line.strip())
    except OSError:
        return 0


# -------------------------------------------------------------------- compile

def cmd_compile(args) -> int:
    from .compiler import compile_session

    name = _check_name(_session(args.session))
    base = T.session_dir(name)
    if not (base / "events.jsonl").exists():
        raise SystemExit(f"aucune trace dans {base}")

    out = pathlib.Path(args.out) if args.out else T.workflows_dir()
    doc, path = compile_session(base, out=out, name=args.name or name,
                                dry_run=args.dry_run)
    if args.dry_run:
        print(json.dumps(doc, ensure_ascii=False, indent=1)[:6000])
        return 0

    stats = doc["stats"]
    print(f"[flowrec] workflow écrit : {path}")
    print(f"[flowrec] {stats['steps']} étapes · {stats['dropped']} ignorées · "
          f"{stats['fragile_steps']} fragiles · {stats['human_gates']} portes humaines")
    variables = list((doc.get("variables") or {}).keys())
    if variables:
        print(f"[flowrec] variables à fournir : {', '.join(variables)}")
    if args.validate:
        return _validate_path(path)
    return 0


def cmd_validate(args) -> int:
    return _validate_path(pathlib.Path(args.workflow))


def _validate_path(path: pathlib.Path) -> int:
    import yaml as _yaml
    from .validate import validate_workflow
    doc = _yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    session = ((doc.get("source") or {}).get("session")
               or path.stem)
    base = T.session_dir(session)
    result = validate_workflow(doc, base)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    print(f"[flowrec] validés hors-ligne : {result['ok']}/{result['checked']}")
    return 0 if result["failed"] == 0 else 1


# ------------------------------------------------------------------------ run

def cmd_run(args) -> int:
    import yaml as _yaml
    from .runner import Runner, load_workflow
    from .variables import (Variables, load_overrides,
                            workflow_vars_file, MissingVariable)

    path = pathlib.Path(args.workflow)
    if not path.exists():
        raise SystemExit(f"workflow introuvable : {path}")
    doc = load_workflow(path)

    files = []
    if workflow_vars_file(path).exists():
        files.append(workflow_vars_file(path))
    if args.vars:
        files.append(pathlib.Path(args.vars))
    if os.getenv("FLOWREC_VARS"):
        files.append(pathlib.Path(os.environ["FLOWREC_VARS"]))

    variables = Variables(
        doc, files=files, overrides=load_overrides(args.set),
        interactive=not args.non_interactive,
        persistent=not args.no_remember)

    missing = variables.missing()
    if missing and args.non_interactive:
        raise SystemExit("variables manquantes : " + ", ".join(missing))

    out_dir = pathlib.Path(args.out) if args.out else (
        T.root() / "runs" / f"{doc.get('name', path.stem)}-{time.strftime('%Y%m%dT%H%M%S')}")
    out_dir.mkdir(parents=True, exist_ok=True)

    runner = Runner(doc, path, headless=args.headless, heal=args.heal,
                    keep_open=args.keep_open, shots_dir=out_dir / "shots")
    runner.report["_t0"] = time.time()
    report = runner.run(variables)
    report["variables_origin"] = variables.report()

    (out_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")

    print(json.dumps({k: report.get(k) for k in
                      ("workflow", "status", "duration_s", "stopped_at",
                       "failure", "healed")}, ensure_ascii=False, indent=1))
    print(f"[flowrec] rapport : {out_dir / 'report.json'}")
    return 0 if report["status"] == "ok" else 1


# ---------------------------------------------------------------------- misc

def cmd_runs(args) -> int:
    name = _check_name(_session(args.session))
    base = T.session_dir(name)
    for run in T.read_jsonl(base / "runs.jsonl"):
        print(f"{run.get('run_id')}  {run.get('run_kind')}  "
              f"seq {run.get('start_seq')}  {run.get('started_at')}")
    return 0


def cmd_notes(args) -> int:
    name = _check_name(_session(args.session))
    base = T.session_dir(name)
    for note in T.read_jsonl(base / "notes.jsonl"):
        target = note.get("target") or {}
        where = target.get("field") or target.get("label") or "—"
        print(f"[{note.get('mode')}] {where} :: {note.get('text')}")
    return 0


def cmd_sessions(args) -> int:
    root = T.traces_dir()
    if not root.exists():
        return 0
    current = _current_session()
    for path in sorted(p for p in root.iterdir() if p.is_dir()):
        mark = "*" if path.name == current else " "
        print(f"{mark} {path.name:<24} seq {T.load_seq(path):<6} "
              f"events {_count(path / 'events.jsonl')}")
    return 0


# ---------------------------------------------------------------------- entry

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="flowrec",
        description="Enregistrer un parcours, le compiler en workflow, le rejouer.")
    parser.add_argument("--version", action="version",
                        version=f"flowrec {__version__} (schema {SCHEMA})")
    sub = parser.add_subparsers(dest="cmd", required=True)

    rec = sub.add_parser("record", help="lancer Chrome + l'enregistreur")
    rec.add_argument("session", nargs="?")
    rec.add_argument("--url", default=None)
    rec.add_argument("--workflow", default=None,
                     help="nom du workflow visé (métadonnée)")
    rec.add_argument("--shots", default=os.getenv("FLOWREC_SHOTS") or "smart",
                     choices=["smart", "all", "off"])
    rec.add_argument("--port", type=int, default=None)
    rec.add_argument("--profile", default=None)
    rec.add_argument("--force", action="store_true")
    rec.set_defaults(func=cmd_record)

    stop = sub.add_parser("stop", help="arrêter l'enregistreur")
    stop.add_argument("session", nargs="?")
    stop.add_argument("--keep-chrome", action="store_true")
    stop.set_defaults(func=cmd_stop)

    status = sub.add_parser("status", help="état d'une session")
    status.add_argument("session", nargs="?")
    status.set_defaults(func=cmd_status)

    comp = sub.add_parser("compile", help="trace → workflow déclaratif")
    comp.add_argument("session", nargs="?")
    comp.add_argument("--out", default=None)
    comp.add_argument("--name", default=None)
    comp.add_argument("--dry-run", action="store_true")
    comp.add_argument("--validate", action="store_true")
    comp.set_defaults(func=cmd_compile)

    val = sub.add_parser("validate", help="vérifier les sélecteurs hors-ligne")
    val.add_argument("workflow")
    val.set_defaults(func=cmd_validate)

    run = sub.add_parser("run", help="rejouer un workflow")
    run.add_argument("workflow")
    run.add_argument("--vars", default=None)
    run.add_argument("--set", action="append", default=[])
    run.add_argument("--headless", action="store_true")
    run.add_argument("--heal", action="store_true",
                     help="réécrire l'ordre des sélecteurs qui ont dérivé")
    run.add_argument("--keep-open", action="store_true")
    run.add_argument("--non-interactive", action="store_true")
    run.add_argument("--no-remember", action="store_true")
    run.add_argument("--out", default=None)
    run.set_defaults(func=cmd_run)

    runs = sub.add_parser("runs", help="lister les runs d'une session")
    runs.add_argument("session", nargs="?")
    runs.set_defaults(func=cmd_runs)

    notes = sub.add_parser("notes", help="lister les consignes")
    notes.add_argument("session", nargs="?")
    notes.set_defaults(func=cmd_notes)

    sessions = sub.add_parser("sessions", help="lister les traces")
    sessions.set_defaults(func=cmd_sessions)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
