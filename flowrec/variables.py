"""Per-run inputs: a variables file, prompts, or both.

Precedence, highest first:

    --set key=value        explicit, one run, wins over everything
    --vars file.yml        this run's file
    workflows/<name>.vars.yml   the workflow's own file, if present
    $FLOWREC_VARS          a file named in the environment
    stored answers         ~/.flowrec/answers.yml, written when you choose to
    prompt                 last resort, interactive only

The order is deliberate: an explicit flag beats a file, a file beats a prompt,
and a prompt beats failing. Nothing here invents a value.
"""
from __future__ import annotations

import json
import os
import pathlib
import sys

import yaml


def answers_path() -> pathlib.Path:
    return pathlib.Path(os.getenv("FLOWREC_ANSWERS")
                        or (pathlib.Path.home() / ".flowrec" / "answers.yml"))


class MissingVariable(Exception):
    pass


class Variables:
    def __init__(self, doc: dict, *, files: list[pathlib.Path] | None = None,
                 overrides: dict | None = None, interactive: bool = True,
                 persistent: bool = True):
        self.required = list((doc.get("variables") or {}).keys())
        self.spec = doc.get("variables") or {}
        self.values: dict[str, object] = {}
        self.origin: dict[str, str] = {}
        self.interactive = interactive and sys.stdin.isatty()
        self.persistent = persistent

        if persistent:
            self._load(answers_path(), "stored")
        for path in files or []:
            self._load(path, str(path))
        for key, value in (overrides or {}).items():
            self.values[key] = value
            self.origin[key] = "--set"

    # ---- loading

    def _load(self, path: pathlib.Path, origin: str) -> None:
        if not path.exists():
            return
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            return
        if not isinstance(data, dict):
            return
        # A variables file may nest under `variables:` or be flat.
        if isinstance(data.get("variables"), dict):
            data = data["variables"]
        for key, value in data.items():
            if isinstance(value, (dict, list)):
                continue
            self.values[str(key)] = value
            self.origin[str(key)] = origin

    # ---- resolution

    def resolve(self, key: str | None, *, ask: str | None = None,
                default=None):
        if not key:
            return default
        if key in self.values and self.values[key] not in (None, ""):
            return self.values[key]
        if not self.interactive:
            raise MissingVariable(key)
        return self._prompt(key, ask)

    def _prompt(self, key: str, ask: str | None) -> object:
        spec = self.spec.get(key) or {}
        desc = ask or spec.get("description") or key
        hint = " (obligatoire)" if spec.get("required", True) else ""
        try:
            answer = input(f"  {desc}{hint} : ").strip()
        except EOFError as exc:
            raise MissingVariable(key) from exc
        if not answer and spec.get("required", True):
            raise MissingVariable(key)
        if answer:
            self.values[key] = answer
            self.origin[key] = "prompt"
            if self.persistent and _confirm("  Mémoriser cette valeur ? [o/N] "):
                self._remember(key, answer)
        return answer

    def _remember(self, key: str, value: object) -> None:
        path = answers_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        data: dict = {}
        if path.exists():
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except yaml.YAMLError:
                data = {}
        if not isinstance(data, dict):
            data = {}
        data[key] = value
        path.write_text(yaml.safe_dump(data, allow_unicode=True,
                                       sort_keys=True), encoding="utf-8")
        try:
            path.chmod(0o600)   # answers can contain personal data
        except OSError:
            pass

    def missing(self) -> list[str]:
        return [k for k in self.required
                if self.values.get(k) in (None, "")]

    def as_dict(self) -> dict:
        return dict(self.values)

    def report(self) -> dict:
        """Which value came from where — never the value itself.

        A run report is shareable; the inputs are not.
        """
        return {k: self.origin.get(k, "absent") for k in self.required}


def _confirm(prompt: str) -> bool:
    try:
        return input(prompt).strip().lower() in ("o", "oui", "y", "yes")
    except EOFError:
        return False


def load_overrides(pairs: list[str] | None) -> dict:
    out = {}
    for pair in pairs or []:
        if "=" not in pair:
            raise SystemExit(f"--set attend key=value, reçu {pair!r}")
        key, _, value = pair.partition("=")
        out[key.strip()] = value
    return out


def workflow_vars_file(workflow: pathlib.Path) -> pathlib.Path:
    """`workflows/foo.yml` → `workflows/foo.vars.yml`."""
    return workflow.with_suffix(".vars.yml")


def load_json(path: pathlib.Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
