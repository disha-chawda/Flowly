"""Content-line reader for the ICS core (Design 4.2).

``read_calendar`` turns the raw bytes of an upload into a ``CalendarDocument``
holding the file's ``VEVENT`` components in file order, or raises
``InvalidCalendarError`` when the file as a whole cannot be used
(Requirement 2.5).

Steps:

1. Strip one leading UTF-8 BOM and decode strictly as UTF-8.
2. Reject an empty or whitespace-only file.
3. Normalize CRLF to LF, split into physical lines, and unfold continuation
   lines (a leading space or tab continues the previous line; RFC 5545 3.1,
   Requirement 2.10).
4. Tokenize each logical line as ``NAME *(";" PARAM) ":" VALUE``. A line that
   does not match becomes a ``BadLine``.
5. Build the component tree from ``BEGIN``/``END`` lines. Only ``VEVENT``
   components directly inside a ``VCALENDAR`` are kept; ``VTIMEZONE``,
   ``VTODO``, ``VALARM`` and every other component are dropped
   (Requirements 3.6, 8.8). A ``BadLine`` anywhere inside a kept ``VEVENT``
   (including its ``VALARM``s) marks that event malformed; elsewhere it is
   ignored.

Standard library only (Requirement 12.1).
"""

import re
from dataclasses import dataclass, field
from typing import NamedTuple

from app.ics.types import InvalidCalendarError

MAX_NESTING = 8

_BOM = b"\xef\xbb\xbf"

# Property and parameter names: iana-token / x-name (RFC 5545 3.1), ASCII only.
_NAME_RE = re.compile(r"[A-Za-z0-9-]+")
# Quoted parameter value: no DQUOTE inside.
_QUOTED_RE = re.compile(r'"([^"]*)"')
# Unquoted parameter value: no ``;``, ``:``, ``,`` or DQUOTE.
_UNQUOTED_RE = re.compile(r'[^";:,]*')

_CALENDAR = "VCALENDAR"
_EVENT = "VEVENT"
_BLOCK = "BEGIN:VCALENDAR \u2026 END:VCALENDAR block"


# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------


class ContentProperty(NamedTuple):
    """One property of an event as ``(name, params, raw_value)``.

    ``name`` and parameter names are upper-case. ``params`` keeps the file's
    order; each parameter has one or more values, with surrounding quotes
    removed from quoted values. ``value`` is the raw text after the first
    unquoted ``:``, not yet unescaped or parsed.
    """

    name: str
    params: tuple[tuple[str, tuple[str, ...]], ...]
    value: str

    def param(self, name: str) -> str | None:
        """Return the first value of parameter ``name`` (case-insensitive), or ``None``."""
        wanted = name.upper()
        for param_name, values in self.params:
            if param_name == wanted:
                return values[0]
        return None


@dataclass(frozen=True)
class EventComponent:
    """One ``VEVENT``: its own properties in file order (not those of nested
    ``VALARM``s), whether a bad line was found inside it, and the line number
    of its ``BEGIN:VEVENT``."""

    properties: tuple[ContentProperty, ...]
    malformed: bool
    line: int

    def get_all(self, name: str) -> tuple[ContentProperty, ...]:
        """Every property named ``name`` (case-insensitive), in file order."""
        wanted = name.upper()
        return tuple(p for p in self.properties if p.name == wanted)

    def get(self, name: str) -> ContentProperty | None:
        """The first property named ``name`` (case-insensitive), or ``None``."""
        found = self.get_all(name)
        return found[0] if found else None


@dataclass(frozen=True)
class CalendarDocument:
    """The ``VEVENT`` components of every ``VCALENDAR`` in the file, in file order."""

    events: tuple[EventComponent, ...]


@dataclass(frozen=True)
class BadLine:
    """A logical line that does not match the content-line grammar."""

    line: int
    text: str


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def read_calendar(content: bytes) -> CalendarDocument:
    """Read ICS bytes into a ``CalendarDocument`` or raise ``InvalidCalendarError``."""
    text = _decode(content)
    if not text.strip():
        raise InvalidCalendarError("The file is empty.")
    lines = _unfold(text)
    tokens = [(number, _tokenize(number, line)) for number, line in lines if line != ""]
    if not any(_component_of(token, "BEGIN") == _CALENDAR for _, token in tokens):
        raise InvalidCalendarError(f"The file has no {_BLOCK}.")
    return _build(tokens)


def parse_content_line(text: str) -> ContentProperty | None:
    """Tokenize one unfolded line, or return ``None`` if it is not a valid content line."""
    match = _NAME_RE.match(text)
    if match is None:
        return None
    name = match.group().upper()
    pos = match.end()
    params: list[tuple[str, tuple[str, ...]]] = []
    while pos < len(text) and text[pos] == ";":
        param_match = _NAME_RE.match(text, pos + 1)
        if param_match is None:
            return None
        param_name = param_match.group().upper()
        pos = param_match.end()
        if pos >= len(text) or text[pos] != "=":
            return None
        values: list[str] = []
        while True:
            pos += 1  # skip "=" or ","
            quoted = _QUOTED_RE.match(text, pos)
            if quoted is not None:
                values.append(quoted.group(1))
                pos = quoted.end()
            else:
                unquoted = _UNQUOTED_RE.match(text, pos)
                values.append(unquoted.group())
                pos = unquoted.end()
            if pos < len(text) and text[pos] == ",":
                continue
            break
        params.append((param_name, tuple(values)))
    if pos >= len(text) or text[pos] != ":":
        return None
    return ContentProperty(name, tuple(params), text[pos + 1 :])


def _decode(content: bytes) -> str:
    if content.startswith(_BOM):
        content = content[len(_BOM) :]
    try:
        return content.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise InvalidCalendarError("The file is not valid UTF-8 text.") from None


def _unfold(text: str) -> list[tuple[int, str]]:
    """Return ``(first physical line number, logical line)`` pairs."""
    logical: list[tuple[int, list[str]]] = []
    for number, physical in enumerate(text.replace("\r\n", "\n").split("\n"), start=1):
        if physical[:1] in (" ", "\t"):
            if not logical:
                raise InvalidCalendarError(
                    f"Line {number} starts with a space or tab, so it continues a "
                    "previous line, but there is no line before it."
                )
            logical[-1][1].append(physical[1:])
        else:
            logical.append((number, [physical]))
    return [(number, "".join(parts)) for number, parts in logical]


def _tokenize(number: int, text: str) -> ContentProperty | BadLine:
    token = parse_content_line(text)
    if token is None:
        return BadLine(number, text)
    if token.name in ("BEGIN", "END") and _NAME_RE.fullmatch(token.value.strip()) is None:
        return BadLine(number, text)
    return token


def _component_of(token: ContentProperty | BadLine, kind: str) -> str | None:
    """The upper-cased component name if ``token`` is a ``kind`` (BEGIN/END) line."""
    if isinstance(token, ContentProperty) and token.name == kind:
        return token.value.strip().upper()
    return None


@dataclass
class _EventBuilder:
    line: int
    depth: int
    properties: list[ContentProperty] = field(default_factory=list)
    malformed: bool = False

    def build(self) -> EventComponent:
        return EventComponent(tuple(self.properties), self.malformed, self.line)


def _build(tokens: list[tuple[int, ContentProperty | BadLine]]) -> CalendarDocument:
    events: list[EventComponent] = []
    stack: list[tuple[str, int]] = []  # open components: (name, BEGIN line)
    event: _EventBuilder | None = None

    for number, token in tokens:
        begin = _component_of(token, "BEGIN")
        end = _component_of(token, "END")

        if not stack:
            if begin == _CALENDAR:
                stack.append((begin, number))
                continue
            if end is not None:
                raise InvalidCalendarError(f"END:{end} on line {number} has no matching BEGIN.")
            raise InvalidCalendarError(f"Line {number} is outside a {_BLOCK}.")

        if isinstance(token, BadLine):
            if event is not None:
                event.malformed = True
            continue

        if begin is not None:
            if len(stack) >= MAX_NESTING:
                raise InvalidCalendarError(
                    f"Components are nested more than {MAX_NESTING} levels deep "
                    f"(BEGIN:{begin} on line {number})."
                )
            stack.append((begin, number))
            # Keep only VEVENTs directly inside a VCALENDAR.
            if event is None and begin == _EVENT and len(stack) == 2:
                event = _EventBuilder(line=number, depth=len(stack))
            continue

        if end is not None:
            open_name, open_line = stack[-1]
            if end != open_name:
                raise InvalidCalendarError(
                    f"BEGIN:{open_name} on line {open_line} has no matching END."
                )
            if event is not None and len(stack) == event.depth:
                events.append(event.build())
                event = None
            stack.pop()
            continue

        if event is not None and len(stack) == event.depth:
            event.properties.append(token)

    if stack:
        open_name, open_line = stack[-1]
        raise InvalidCalendarError(f"BEGIN:{open_name} on line {open_line} has no matching END.")
    return CalendarDocument(tuple(events))
