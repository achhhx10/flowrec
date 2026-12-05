"""Selector tiers — one definition, three consumers.

A step carries an ordered list of candidates. Each is a dict the resolver
understands:

    {"kind": "testid",      "value": "apply-submit"}
    {"kind": "id",          "value": "lastname"}
    {"kind": "name",        "value": "lastname"}
    {"kind": "label",       "value": "Nom", "tag": "input"}
    {"kind": "aria",        "value": "Envoyer"}
    {"kind": "placeholder", "value": "Votre nom"}
    {"kind": "text",        "value": "Envoyer", "tag": "button"}
    {"kind": "css",         "value": "div > form > input:nth-of-type(2)"}

The order *is* the fallback policy: the runner tries them in this order and
stops at the first that resolves to exactly one element. The tier number is
kept on the step so a report can say "this step is on tier 6 of 8, it will break
on the next redesign" without reading the selector.
"""
from __future__ import annotations

import re

#: Higher is more fragile. Used for reporting, never for ordering: the order in
#: the list is what the runner obeys.
TIER_SCORE = {
    "testid": 0, "id": 1, "name": 2, "label": 3, "aria": 3,
    "placeholder": 4, "text": 5, "css": 6,
}

STRUCTURAL_RE = re.compile(r"nth-of-type|>\s*div\s*>|^\s*div\b")


def tier_of(sel: dict) -> int:
    return TIER_SCORE.get(sel.get("kind") or "css", 9)


def is_structural(sel: dict) -> bool:
    if sel.get("kind") != "css":
        return False
    value = sel.get("value") or ""
    return bool(STRUCTURAL_RE.search(value)) or value.count(">") >= 2


def candidate_from_target(target: dict) -> list[dict]:
    """Build the tiered candidate list from a recorder target.

    Ordering principle: the most *intentional* identity wins. A testid exists
    because a developer meant it to be addressed. A structural CSS path exists
    only because nothing better did, so it goes last and is flagged.
    """
    out: list[dict] = []
    seen: set[tuple] = set()

    def add(kind: str, value, tag: str | None = None, unique: bool | None = None):
        if value is None or value == "":
            return
        if isinstance(value, str) and len(value) > 300:
            return
        # A generated id (`input_1243`, `:r1:`) identifies a mount, not a field.
        if kind == "id" and not re.match(r"^[A-Za-z][\w-]*$", str(value)):
            return
        if kind == "id" and re.search(r"\d{3,}", str(value)) and \
                not re.match(r"^[A-Za-z]+[_-]?\d{1,2}$", str(value)):
            return
        key = (kind, str(value), tag)
        if key in seen:
            return
        seen.add(key)
        sel = {"kind": kind, "value": str(value)}
        if tag:
            sel["tag"] = tag
        if unique is False:
            sel["unique_at_capture"] = False
        out.append(sel)

    tag = target.get("tag")
    add("testid", target.get("testid"), tag)
    add("id", target.get("id"), tag)
    add("name", target.get("name"), tag)
    add("label", target.get("label"), tag)
    if target.get("aria") and target.get("aria") != target.get("label"):
        add("aria", target.get("aria"), tag)
    add("placeholder", target.get("placeholder"), tag)
    if target.get("text") and len(str(target.get("text")).strip()) >= 2:
        add("text", target.get("text"), tag)
    add("css", target.get("css"), None, target.get("css_unique"))
    add("css", target.get("bare"), None, target.get("bare_unique"))
    return out


def describe(sel: dict) -> str:
    """Human form of one candidate, for reports and diffs."""
    kind = sel.get("kind")
    value = sel.get("value")
    if kind == "testid":
        return f"[data-testid={value!r}]"
    if kind == "id":
        return f"#{value}"
    if kind == "name":
        return f"[name={value!r}]"
    if kind == "label":
        return f"label:{value!r}"
    if kind == "aria":
        return f"aria-label:{value!r}"
    if kind == "placeholder":
        return f"placeholder:{value!r}"
    if kind == "text":
        return f"text:{value!r}"
    return str(value)


def describe_tiers(cands: list[dict]) -> str:
    return " → ".join(describe(c) for c in cands) if cands else "(aucun)"


def weakest(cands: list[dict]) -> dict | None:
    return max(cands, key=tier_of) if cands else None


def confidence(cands: list[dict], observed_unique: bool) -> float:
    """How much to trust this step, in [0, 1].

    A testid is near-certain. A structural path is a guess that happens to have
    worked once. The number exists so the user can be told "this workflow has 3
    fragile steps" instead of finding out at 3am.
    """
    if not cands:
        return 0.0
    best = min(tier_of(c) for c in cands)
    base = {0: 0.98, 1: 0.9, 2: 0.85, 3: 0.8, 4: 0.7, 5: 0.65}.get(best, 0.4)
    if not observed_unique:
        base -= 0.2
    if best >= 6:
        base = min(base, 0.45)
    return round(max(0.05, min(1.0, base)), 2)
