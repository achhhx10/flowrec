"""Trace format: paths, redaction, and append-only JSONL.

A trace is evidence, not a scratchpad. Every file here is written once and
never rewritten. Any field added later must be nullable, because old lines
still have to read.

Redaction happens at *write* time, in the recorder, not here. This module holds
the policy so there is exactly one definition of what may never land on disk.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import time

#: Headers that would let someone replay a session. Never written, anywhere.
SECRET_HEADERS = frozenset({
    "cookie", "set-cookie", "authorization", "proxy-authorization",
    "x-csrf-token", "x-xsrf-token", "api-key", "x-api-key",
    "x-auth-token", "token", "x-source-jwt",
})

#: URL query parameters whose *value* is a session artefact. The name is kept
#: (it is useful evidence); only the value is replaced. An explicit list beats a
#: length heuristic: a legitimate record id is long too.
SECRET_PARAMS = frozenset({
    "sessionid", "session_id", "jsessionid", "phpsessid", "sid",
    "cookie", "token", "access_token", "id_token", "refresh_token",
    "api_key", "apikey", "secret", "auth", "authorization",
    "_s.crb", "csrf", "xsrf", "_csrf", "state", "code",
})

SECRET_FIELD_RE = re.compile(
    r"(?i)(?:pass(?:word|wd)?|pwd|otp|one[-_]?time|2fa|mfa|secret|token|pin)")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"(?<!\w)\+?\d[\d\s().-]{7,}\d(?!\w)")
PII_LABEL_RE = re.compile(
    r"(?i)\b(nom|pr[ée]nom|name|vorname|famille|cognome|phone|t[ée]l[ée]phone|"
    r"adresse|address|street|rue|birth|naissance|geburt|iban|compte)\b")

#: Path segments that look like bearer tokens.
TOKEN_PATH_RE = re.compile(r"/[A-Za-z0-9_-]{32,}(?=/|$)")

MAX_VALUE_CHARS = 300

_MARKER_RE = re.compile(r"^«[a-z]+(?::\d+)?»$")


def is_marker(value) -> bool:
    """True when the value is a redaction marker, not data.

    A reader that learns «secret:12» learned the right thing (the field was
    filled, length 12); a reader that treats it as a value learned a lie.
    """
    return isinstance(value, str) and bool(_MARKER_RE.match(value))


def redact_url(url: str | None) -> str | None:
    """Strip session values from a URL, keeping names and shape."""
    if not isinstance(url, str) or not url:
        return url
    out = url
    if "?" in out:
        base, _, query = out.partition("?")
        frag = ""
        if "#" in query:
            query, _, frag = query.partition("#")
        pairs = []
        for pair in query.split("&"):
            if not pair:
                continue
            name, sep, value = pair.partition("=")
            if sep and value and name.lower() in SECRET_PARAMS:
                pairs.append(f"{name}=«redacted»")
            else:
                pairs.append(pair)
        out = base + ("?" + "&".join(pairs) if pairs else "")
        if frag:
            out += "#" + frag
    out = TOKEN_PATH_RE.sub("/«redacted»", out)
    return out


def redact_value(value, target: dict | None = None) -> tuple:
    """Return (value_to_write, length, hash) under the masking policy.

    A trace must prove that a field was filled without storing what was typed
    into it, because the value is either a secret or the user's personal data.
    """
    if value is None:
        return None, None, None
    text = value if isinstance(value, str) else str(value)
    length = len(text)
    digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:8]
    target = target or {}

    blob = " ".join(str(target.get(k) or "") for k in
                    ("id", "name", "type", "label", "placeholder", "autocomplete"))
    tag = (target.get("tag") or "").lower()

    if SECRET_FIELD_RE.search(blob):
        return f"«secret:{length}»", length, digest
    if (target.get("type") == "email" or EMAIL_RE.search(text)
            or re.search(r"(?i)\b(email|courriel|mail|login|identifiant)\b", blob)):
        return f"«email:{length}»", length, digest
    if PII_LABEL_RE.search(blob) or PHONE_RE.search(text):
        return f"«pii:{length}»", length, digest
    if tag in ("textarea",) or target.get("contenteditable"):
        # A cover letter, a comment, a note. The text is never the point; that
        # it was typed is.
        return None, length, digest
    if length > MAX_VALUE_CHARS:
        return None, length, digest
    return text, length, digest


def redact_text(text: str | None) -> str | None:
    """Free-text scrub for network bodies and titles."""
    if not isinstance(text, str) or not text:
        return text
    out = EMAIL_RE.sub(lambda m: f"«email:{len(m.group(0))}»", text)
    out = PHONE_RE.sub(lambda m: f"«pii:{len(m.group(0))}»", out)
    return out


# --------------------------------------------------------------------- paths

DEFAULT_ROOT = pathlib.Path(__file__).resolve().parent.parent


def root() -> pathlib.Path:
    return pathlib.Path(os.getenv("FLOWREC_ROOT") or DEFAULT_ROOT)


def traces_dir() -> pathlib.Path:
    return pathlib.Path(os.getenv("FLOWREC_TRACES") or (root() / "traces"))


def workflows_dir() -> pathlib.Path:
    return pathlib.Path(os.getenv("FLOWREC_WORKFLOWS") or (root() / "workflows"))


def session_dir(name: str | None = None) -> pathlib.Path:
    name = name or os.getenv("FLOWREC_SESSION") or "default"
    return traces_dir() / name


def ensure_dirs(base: pathlib.Path) -> None:
    for sub in ("shots", "dom", "out"):
        (base / sub).mkdir(parents=True, exist_ok=True)


# ------------------------------------------------------------------ jsonl io

def append_jsonl(path: pathlib.Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def read_jsonl(path: pathlib.Path) -> list[dict]:
    """Read a JSONL file, skipping an unparseable trailing line.

    A daemon killed mid-write leaves a half line. Dropping it is correct;
    failing the whole trace is not.
    """
    out: list[dict] = []
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def seq_file(base: pathlib.Path) -> pathlib.Path:
    return base / "seq.txt"


def load_seq(base: pathlib.Path) -> int:
    """Persisted counter, never the line count of one file.

    Counting lines collides the moment a second file also consumes a seq.
    """
    try:
        return max(0, int(seq_file(base).read_text(encoding="utf-8").strip()))
    except (OSError, ValueError):
        best = 0
        for path in base.glob("*.jsonl"):
            for rec in read_jsonl(path):
                n = rec.get("seq")
                if isinstance(n, int):
                    best = max(best, n)
        return best


def save_seq(base: pathlib.Path, n: int) -> None:
    seq_file(base).write_text(str(n), encoding="utf-8")


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def new_run_id() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + f"-{os.urandom(2).hex()}"


def file_hash(path: pathlib.Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    except OSError:
        return "unknown"
