"""Minimal stdlib ``.env`` loader (no python-dotenv dependency).

``load_dotenv()`` searches, in priority order:

1. ``./.env`` in the current working directory,
2. ``.env`` in the repo root (parent of this package directory),
3. ``.env`` in this package directory (``bdg_predictor/``).

Every existing file is read in that order; earlier files win because
variables already present in ``os.environ`` are **never** overridden
(so real platform/shell variables always beat ``.env`` files, and a
key set from ``./.env`` beats the same key in the repo-root file).

Parsing supports ``KEY=VALUE``, ``export KEY=VALUE`` (any
whitespace after ``export``, including tabs), blank lines,
``#`` comments (full-line and trailing `` # ...`` on unquoted
values), and single/double-quoted values. Malformed lines are
ignored. Files are read as UTF-8 with BOM tolerance
(``utf-8-sig``) and ``errors="replace"`` so a stray invalid byte
cannot crash startup; values containing NUL are skipped (they can
never be set in ``os.environ``). A quoted value that does not close
on its own line is treated as a multi-line quote: the whole
assignment and every line up to the closing quote are discarded, so
lines inside a quoted value can never inject further assignments.
Values are never logged; only the count of keys set is.

Returns a dict ``{key: value}`` of the keys this call actually set.
"""
import logging
import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Union

logger = logging.getLogger(__name__)

_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_EXPORT_PREFIX_RE = re.compile(r"^export\s+")
_PACKAGE_DIR = Path(__file__).resolve().parent

# Escape sequences honoured inside double-quoted values.
_DOUBLE_QUOTE_ESCAPES = {
    "n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"', "'": "'",
}


def _candidate_paths() -> List[Path]:
    candidates = [
        Path.cwd() / ".env",
        _PACKAGE_DIR.parent / ".env",
        _PACKAGE_DIR / ".env",
    ]
    seen = set()
    unique = []
    for path in candidates:
        resolved = str(path)
        if resolved not in seen:
            seen.add(resolved)
            unique.append(path)
    return unique


def _closing_quote_index(text: str, quote: str, start: int = 0) -> int:
    """Index of the closing quote in ``text``, or -1.

    Inside double quotes a backslash escapes the next character, so
    ``\"`` does not close the value (``A="a\"b"`` is ``a"b``) and
    ``\\`` does not escape the quote after it; single quotes have
    no escapes. This is the one closing-quote rule shared by value
    parsing and multi-line detection, so the two can never disagree
    about where a quoted value ends.
    """
    index = start
    while index < len(text):
        char = text[index]
        if quote == '"' and char == "\\":
            index += 2
            continue
        if char == quote:
            return index
        index += 1
    return -1


def _split_assignment(line: str) -> Optional[tuple]:
    """``(key, raw_value)`` for an assignment line, else None.

    The one prefix/key rule shared by parsing and multi-line
    detection: BOM/whitespace is stripped, an ``export`` prefix
    followed by any whitespace (space, tab, ...) is removed, and
    the key must be a valid identifier. ``export=1`` is a variable
    named ``export``, not a prefix, because no whitespace follows.
    """
    stripped = line.strip().lstrip("\ufeff").strip()
    if not stripped or stripped.startswith("#"):
        return None
    stripped = _EXPORT_PREFIX_RE.sub("", stripped, count=1)
    key, sep, raw_value = stripped.partition("=")
    if not sep:
        return None
    key = key.strip()
    if not _KEY_RE.match(key):
        return None
    return key, raw_value


def _parse_value(raw: str) -> Optional[str]:
    """Parse the right-hand side of KEY=...; None means malformed."""
    raw = raw.strip()
    if not raw:
        return ""
    if raw[0] in ("'", '"'):
        quote = raw[0]
        end = _closing_quote_index(raw, quote, start=1)
        if end == -1:
            return None  # unterminated quote: ignore the line
        value = raw[1:end]
        rest = raw[end + 1:].strip()
        if rest and not rest.startswith("#"):
            return None  # junk after closing quote
        if quote == '"':
            value = re.sub(
                r"\\(.)",
                lambda m: _DOUBLE_QUOTE_ESCAPES.get(m.group(1), m.group(0)),
                value,
            )
        return value
    # Unquoted: a trailing comment must be preceded by whitespace so
    # values containing '#' (e.g. URL fragments) survive intact.
    value = re.split(r"\s+#", raw, maxsplit=1)[0].strip()
    return value


def _parse_line(line: str) -> Optional[tuple]:
    split = _split_assignment(line)
    if split is None:
        return None
    key, raw_value = split
    value = _parse_value(raw_value)
    if value is None or "\x00" in value:
        return None  # malformed, or NUL can never enter os.environ
    return key, value


def _unterminated_quote(line: str) -> Optional[str]:
    """Quote char if ``line`` opens a quoted value it never closes.

    Only a value that *starts* with a quote counts; a quote in the
    middle of an unquoted value (or in a comment) does not turn the
    following lines into a multi-line value. Uses the same
    assignment splitter and closing-quote rule as the parser, so
    e.g. ``export<TAB>A="a\\"b`` (escaped quote, still open) is
    recognised as multi-line and its inner lines cannot leak out
    as assignments.
    """
    split = _split_assignment(line)
    if split is None:
        return None
    _key, raw_value = split
    raw_value = raw_value.strip()
    if not raw_value or raw_value[0] not in ("'", '"'):
        return None
    quote = raw_value[0]
    if _closing_quote_index(raw_value, quote, start=1) == -1:
        return quote
    return None


def _iter_assignments(text: str):
    """Yield parsed (key, value) pairs, discarding multi-line quotes.

    When a line opens a quoted value without closing it, that line
    and every following line up to and including the line with the
    closing quote are dropped entirely: content inside a quoted
    value must never be parsed as assignments of its own. If the
    quote never closes, the rest of the file is inside the value
    and is dropped too.
    """
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        quote = _unterminated_quote(line)
        if quote is not None:
            while index < len(lines):
                closing_line = lines[index]
                index += 1
                if _closing_quote_index(closing_line, quote) != -1:
                    break
            continue
        parsed = _parse_line(line)
        if parsed is not None:
            yield parsed


def load_dotenv(path: Optional[Union[str, os.PathLike]] = None) -> Dict[str, str]:
    """Load ``.env`` file(s) into ``os.environ`` without overriding.

    With ``path`` given, only that file is read. Otherwise the search
    order documented in the module docstring is used. Missing files
    are silently skipped. Returns ``{key: value}`` for keys set.
    """
    paths = [Path(path)] if path is not None else _candidate_paths()
    applied: Dict[str, str] = {}
    for candidate in paths:
        try:
            text = candidate.read_text(encoding="utf-8-sig",
                                       errors="replace")
        except OSError:
            continue  # missing/unreadable: not an error
        for key, value in _iter_assignments(text):
            if key in os.environ:
                continue  # never override existing environment
            os.environ[key] = value
            applied[key] = value
    if applied:
        # Keys only in the return value; never log values (or keys,
        # which can hint at which secrets are configured).
        logger.debug("Loaded %d variable(s) from .env file(s)", len(applied))
    return applied
