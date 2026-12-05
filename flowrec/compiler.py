"""Compiler: a trace becomes a declarative workflow.

The compiler's only job is to turn *what the human did* into *what another run
must do*. Three rules decide whether the output is a workflow or a transcript:

1. Never write the literal value. A filled field becomes `value: "{{var}}"` or a
   profile reference. A trace is proof an action happened; it is not payload.
2. Tier the selectors, best first, and say how fragile each step is.
3. Carry preconditions (which page, which overlay state) and postconditions
   (what the trace saw afterwards) as observations, labelled as observations.

What the compiler refuses to do: invent a step that was not observed, guess a
variable's value, or turn a failed click into a step.
"""
from __future__ import annotations

import json
import pathlib
import re
import sys

import yaml

from . import SCHEMA
from . import selectors as S
from . import trace as T

#: Events that are context, never steps. Kept in the trace, dropped here.
CONTEXT_KINDS = frozenset({
    "focus", "blur", "mousedown", "scroll", "selection",
    "net", "navigated", "navigated_within", "frame_navigated", "tab_opened",
    "tab_attached", "api_write", "submitted", "shot",
})

#: Field names that map to a variable automatically. The compiler does not know
#: the user's values, only which *slot* a field belongs to.
VAR_HINTS = (
    (re.compile(r"(?i)\b(e-?mail|courriel|mail)\b"), "email"),
    (re.compile(r"(?i)\b(first ?name|pr[ée]nom|vorname)\b"), "first_name"),
    (re.compile(r"(?i)\b(last ?name|nom de famille|surname|famille|cognome)\b"), "last_name"),
    (re.compile(r"(?i)\b(full ?name|nom complet|nom)\b"), "full_name"),
    (re.compile(r"(?i)\b(phone|t[ée]l[ée]phone|mobile|portable|tel)\b"), "phone"),
    (re.compile(r"(?i)\b(address|adresse|street|rue)\b"), "address"),
    (re.compile(r"(?i)\b(city|ville|ort|localit[ée])\b"), "city"),
    (re.compile(r"(?i)\b(zip|postal|npa|plz|code postal)\b"), "postal_code"),
    (re.compile(r"(?i)\b(birth|naissance|geburt)\b"), "birthdate"),
    (re.compile(r"(?i)\b(company|entreprise|soci[ée]t[ée]|firma)\b"), "company"),
    (re.compile(r"(?i)\b(search|recherche|keyword|mots?-cl[ée]s?|query)\b"), "search_term"),
    (re.compile(r"(?i)\b(subject|objet|betreff)\b"), "subject"),
    (re.compile(r"(?i)\b(message|commentaire|lettre|motivation|cover ?letter)\b"), "message"),
)

#: A login field is a human gate, not a fill. The runner stops and hands over.
LOGIN_RE = re.compile(
    r"(?i)(password|mot de passe|passwort|one[- ]?time|otp|2fa|mfa|"
    r"verification code|code de v[ée]rification)")
SUBMIT_RE = re.compile(r"(?i)(submit|envoyer|send|valider|absenden|confirm|"
                       r"best[äa]tigen|terminer|finaliser|save|enregistrer)")
DISMISS_RE = re.compile(r"(?i)(fermer|close|non merci|plus tard|not now|later|"
                        r"got it|j'ai compris|refuser|deny|decline|skip|ignorer|"
                        r"accepter|accept|allow|autoriser|ok)")
WAIT_KINDS = frozenset({"navigated", "navigated_within"})


def _text_blob(target: dict) -> str:
    return " ".join(str(target.get(k) or "") for k in
                    ("id", "name", "label", "aria", "placeholder", "title",
                     "autocomplete", "section"))


def var_name_for(target: dict) -> str | None:
    """Which variable slot a field fills, if any can be named without guessing."""
    blob = _text_blob(target)
    for pattern, name in VAR_HINTS:
        if pattern.search(blob):
            return name
    return None


def fallback_var(target: dict) -> str:
    """A distinct name for a field no hint recognised.

    Collapsing every unnamed field into a single `input` variable was worse than
    useless: two different fields then demanded the same value, and the second
    was silently filled with the first one's text. Each field gets its own slot,
    derived from its own identity.
    """
    for key in ("name", "id", "placeholder", "label", "aria"):
        value = target.get(key)
        if value:
            slug = re.sub(r"[^a-z0-9]+", "_", str(value).lower()).strip("_")
            if slug and len(slug) <= 40:
                return f"field_{slug}"
    # Nothing identifiable: fall back to the recorded hash, which is stable and
    # at least unique per element.
    digest = target.get("field_hash") or "x"
    return f"field_{digest}"


def classify(event: dict) -> str:
    """Map an observed gesture to a step verb. Closed vocabulary, no invention."""
    kind = event.get("kind")
    target = event.get("target") or {}
    blob = _text_blob(target)
    tag = (target.get("tag") or "").lower()
    typ = (target.get("type") or "").lower()

    if kind == "note":
        return "note"
    if kind == "key":
        return "press"
    if typ == "file":
        return "upload"
    # Password: a fill we record, but a human_must_do at replay. The compiler
    # emits `fill` and the runner refuses to type it, so the user sees *where*
    # the hand-over happens instead of a mysterious gap.
    if LOGIN_RE.search(blob) or typ == "password":
        return "fill"
    if tag == "select":
        return "select"
    # Only a real checkbox/radio is a check. A text input reports
    # `checked: false` in the DOM, so relying on `checked is not None` turned
    # every text field into a checkbox step.
    if typ in ("checkbox", "radio"):
        return "check"
    # A text input reports `checked: false` in the DOM, so `checked is not None`
    # is not a reliable test for a checkbox. Only the type is.
    if kind == "change" and target.get("checked") is not None \
            and typ in ("checkbox", "radio"):
        return "check"
    # A click on a checkbox/radio *is* the check gesture when no `change`
    # follows (custom widgets); it must never fall through to `fill`.
    if kind in ("click", "dblclick") and target.get("role") in ("checkbox", "switch"):
        return "check"
    if kind in ("input", "paste", "change"):
        return "fill"
    if kind in ("click", "dblclick"):
        if SUBMIT_RE.search(blob + " " + str(target.get("text") or "")):
            return "submit"
        if target.get("href"):
            return "open"
        if DISMISS_RE.search(str(target.get("text") or "") or blob):
            return "dismiss"
        return "click"
    if kind == "submit":
        return "submit"
    return "click"


def page_of(event: dict) -> str | None:
    for key in ("pre_state", "post_state"):
        state = event.get(key) or {}
        if state.get("url"):
            return state["url"]
    return event.get("url")


class Compiler:
    def __init__(self, session: pathlib.Path, *, name: str | None = None,
                 dedupe: bool = True):
        self.base = session
        self.name = name or session.name
        self.dedupe = dedupe
        self.events = T.read_jsonl(session / "events.jsonl")
        self.pages = T.read_jsonl(session / "pages.jsonl")
        self.notes = T.read_jsonl(session / "notes.jsonl")
        self.runs = T.read_jsonl(session / "runs.jsonl")
        self.dropped: list[dict] = []

    # ---- page state helpers

    def page_index(self) -> dict:
        """fingerprint + url -> snapshot, for preconditions."""
        out = {}
        for page in self.pages:
            if page.get("url"):
                out.setdefault(page["url"], page)
            if page.get("fingerprint"):
                out.setdefault(page["fingerprint"], page)
        return out

    def overlays_at(self, seq: int) -> list:
        best = None
        for page in self.pages:
            ps = page.get("seq") or 0
            if ps <= (seq or 0):
                if best is None or ps > (best.get("seq") or 0):
                    best = page
        return (best or {}).get("overlays") or []

    # ---- step building

    def build(self) -> dict:
        steps: list[dict] = []
        variables: dict[str, dict] = {}
        self._collect_notes()
        #: One step per (field, verb). A single field typed into and then
        #: blurred produces `input` *and* `change`; both describe the same
        #: action, and keeping both made the replay fill the same box twice.
        seen_fields: dict[tuple, int] = {}
        last_sig = None

        for event in sorted(self.events, key=lambda e: e.get("seq") or 0):
            kind = event.get("kind")
            if kind in CONTEXT_KINDS:
                continue

            step = self._step_from(event)
            if step is None:
                continue

            action = step["action"]
            field = self._field_key(step, event)

            if field and action in ("fill", "select", "check", "upload"):
                previous = seen_fields.get((field, action))
                if previous is not None:
                    # Keep the *last* observation: it carries the value the
                    # user actually ended up with, not an intermediate state.
                    steps[previous] = step
                    self.dropped.append({"seq": event.get("seq"),
                                         "reason": "meme_champ_remplace"})
                    continue
                seen_fields[(field, action)] = len(steps)

            sig = (action, field, step.get("value"))
            if self.dedupe and sig == last_sig:
                self.dropped.append({"seq": event.get("seq"),
                                     "reason": "doublon_adjacent"})
                continue
            last_sig = sig

            if step.get("value_var") and step["value_var"] not in variables:
                variables[step["value_var"]] = {
                    "description": self._var_description(step, event),
                    "required": True,
                    "example": None,
                }
            steps.append(step)

        return self._document(steps, variables)

    def _field_key(self, step: dict, event: dict) -> str | None:
        """Stable identity of the *field*, independent of the gesture.

        Two events on the same input are the same step even if they are an
        `input` and a `change`, or two `change`s with different values.
        """
        target = event.get("target") or {}
        for key in ("id", "name", "testid"):
            if target.get(key):
                return f"{key}:{target[key]}"
        cands = step.get("selectors") or []
        if cands:
            return f"{cands[0].get('kind')}:{cands[0].get('value')}"
        return None

    def _collect_notes(self) -> None:
        """Notes become anchors in the step list, not separate metadata.

        A note says *why*; a step without its why is a step the next person
        cannot safely change. Attaching each note to the next observed step
        keeps the ordering a reader needs.
        """
        self.notes_by_target: dict[str, list[dict]] = {}
        for note in self.notes:
            target = note.get("target") or {}
            key = target.get("field") or target.get("css") or "_page"
            self.notes_by_target.setdefault(key, []).append(note)

    def _step_from(self, event: dict) -> dict | None:
        kind = event.get("kind")
        target = event.get("target") or {}
        action = classify(event)

        if kind == "note":
            return {
                "action": "note",
                "text": event.get("text"),
                "mode": event.get("mode") or "step",
                "url": T.redact_url(event.get("url")),
            }

        if not target and kind not in ("key",):
            self.dropped.append({"seq": event.get("seq"),
                                 "reason": "sans_cible"})
            return None

        cands = S.candidate_from_target(target)
        if not cands:
            self.dropped.append({"seq": event.get("seq"),
                                 "reason": "sans_selecteur"})
            return None

        step: dict = {
            "action": action,
            "selectors": cands,
            "confidence": S.confidence(cands, bool(target.get("css_unique"))),
        }
        if action == "press" and event.get("key"):
            step["key"] = event["key"]
        if action == "note":
            return step

        # The value: never the literal. A variable slot if the field can be
        # named, `input` if it cannot (the runner will ask).
        if action in ("fill", "select", "check", "upload"):
            var = var_name_for(target)
            if action == "upload":
                step["value_var"] = "file_path"
                step["from"] = "cli"
            elif action == "check":
                # `checked` is only meaningful on a checkbox/radio. A *click* on
                # one carries no `checked` field at all, so infer the resulting
                # state instead of demoting the step to a fill: the gesture was
                # a check, and the following `change` confirms it.
                if event.get("checked") is None:
                    post = (event.get("post_state") or {}).get("aria") or {}
                    inferred = post.get("checked")
                    if inferred in ("true", True):
                        step["value"] = True
                    elif inferred in ("false", False):
                        step["value"] = False
                    else:
                        # No evidence: a click on a checkbox checks it.
                        step["value"] = True
                else:
                    # A checkbox is a boolean, not an input: never a variable.
                    step["value"] = bool(event.get("checked"))
            elif action == "select":
                # The chosen option is a literal from the site's own list, not
                # the user's data. Replaying it is exactly right.
                step["value"] = event.get("value")
                if event.get("options"):
                    opts = [o for o in event["options"] if o.get("selected")]
                    if opts:
                        step["label_at_capture"] = opts[0].get("text")
            elif action == "fill":
                # A textarea's value is masked to null on purpose (it is the
                # letter, or a comment). It still needs a variable to replay:
                # "unknown value" is not "no value".
                step["value_var"] = var or fallback_var(target)

        # Preconditions: which page, and what was on top of it.
        page = page_of(event) or (event.get("pre_state") or {}).get("url")
        if page:
            step["on"] = T.redact_url(page)
        overlays = (event.get("pre_state") or {}).get("overlays") or []
        if overlays:
            step["pre_overlays"] = [
                {"field": o.get("field"), "label": o.get("label")}
                for o in overlays[:3]]
        pre = event.get("pre_state") or {}
        if pre.get("dialog"):
            step["pre_dialog"] = {"field": pre["dialog"].get("field"),
                                  "label": pre["dialog"].get("label")}

        # Postconditions: observations, explicitly labelled as such.
        post = event.get("post_state") or {}
        expected: dict = {}
        if action == "submit":
            expected["submitted"] = True
        if pre.get("url") and post.get("url") and pre["url"] != post["url"]:
            expected["url_changed"] = True
        if action in ("fill",):
            expected["non_empty"] = True
        if action == "check":
            expected["checked"] = bool(step.get("value"))
        if expected:
            step["expect"] = expected

        # Warnings that must survive into the report.
        if not target.get("visible", True):
            step["note_visible"] = "cible masquée à l'enregistrement"
        if target.get("disabled"):
            step["note_disabled"] = "cible désactivée à l'enregistrement"
        weak = S.weakest(cands)
        if weak and S.is_structural(weak) and S.tier_of(weak) >= 6:
            step["fragile"] = True
        return step

    def _var_description(self, step: dict, event: dict) -> str:
        target = event.get("target") or {}
        label = target.get("label") or target.get("name") or target.get("id")
        if step.get("value_var") == "input":
            return f"valeur à fournir pour « {label or 'le champ'} »"
        if step.get("value_var") == "file_path":
            return "chemin du fichier à téléverser"
        return f"valeur de {step['value_var'].replace('_', ' ')}"

    def _document(self, steps: list[dict], variables: dict) -> dict:
        run = self.runs[0] if self.runs else {}
        urls = [p.get("url") for p in self.pages if p.get("url")
                and not str(p.get("url")).startswith("about:")]
        doc = {
            "schema": SCHEMA,
            "name": self.name,
            "description": self._describe(steps),
            "source": {
                "session": self.base.name,
                "runs": [r.get("run_id") for r in self.runs] or None,
                "recorded_at": run.get("started_at"),
                "recorder_version": run.get("recorder_version"),
            },
            "start_url": urls[0] if urls else None,
            "profile": {"mode": "persistent", "reuse": True},
            "variables": variables,
            "steps": steps,
            "stats": {
                "events_read": len(self.events),
                "steps": len(steps),
                "dropped": len(self.dropped),
                "fragile_steps": sum(1 for s in steps if s.get("fragile")),
                "human_gates": sum(1 for s in steps
                                   if s.get("action") == "human_gate"),
            },
        }
        return doc

    def _describe(self, steps: list[dict]) -> str:
        verbs: dict[str, int] = {}
        for step in steps:
            verbs[step["action"]] = verbs.get(step["action"], 0) + 1
        parts = ", ".join(f"{n}× {v}" for v, n in sorted(verbs.items(),
                                                         key=lambda kv: -kv[1]))
        return f"Enregistré depuis la session « {self.base.name} » — {parts}."


def compile_session(session: pathlib.Path, out: pathlib.Path | None = None,
                    name: str | None = None, dry_run: bool = False) -> tuple[dict, pathlib.Path]:
    """Compile one session. Returns (document, path_it_was_written_to)."""
    doc = Compiler(session, name=name).build()
    path = (out or T.workflows_dir()) / f"{doc['name']}.yml"
    if dry_run:
        return doc, path
    path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        f"# flowrec workflow — generated from traces/{session.name}\n"
        "# Generated, then yours: edit freely. The runner obeys this file,\n"
        "# not the trace, so a hand-fix survives the next compile.\n"
        "#\n"
        "# selectors are an ordered fallback list: first one that resolves to\n"
        "# exactly one element wins. `fragile: true` means the last resort is a\n"
        "# structural CSS path and the next redesign may break it.\n"
    )
    path.write_text(header + yaml.safe_dump(doc, allow_unicode=True,
                                            sort_keys=False, width=100),
                    encoding="utf-8")
    return doc, path
