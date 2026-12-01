"""Property tests for the content-line reader (Design 4.2).

Feature: calendar-import, Property 1: Content-line round trip
Feature: calendar-import, Property 15: Robustness
Validates: Requirements 2.5, 2.10, 8.1

Property 1 generates calendars of events, serializes them with the helper
below (TEXT escaping, 75-octet folding on UTF-8 character boundaries, CRLF or
LF endings, optional BOM, ``VALARM`` and ``VTIMEZONE`` blocks that the reader
must drop), and checks that ``read_calendar`` gives back the same property
names, parameters and raw values, and that the decoded values (TEXT via
``unescape_text``, ``DTSTART`` via the DATE/DATE-TIME parser) equal the
generated ones. ``normalize_events`` does not exist yet, so the property stays
at the reader and value level.

Property 15 (reader half) feeds ``read_calendar`` arbitrary bytes, mutated
near-valid calendars, and line soups built from structural lines; each must
return a ``CalendarDocument`` or raise ``InvalidCalendarError``.
"""

from dataclasses import dataclass
from datetime import date, datetime

from hypothesis import given, settings, strategies as st

from app.ics.content import (
    CalendarDocument,
    ContentProperty,
    EventComponent,
    read_calendar,
)
from app.ics.types import InvalidCalendarError
from app.ics.values import DateTimeValue, parse_date_or_date_time, unescape_text

FOLD_OCTETS = 75

# ---------------------------------------------------------------------------
# Serializer helper
# ---------------------------------------------------------------------------


def escape_text(value: str) -> str:
    """Encode a TEXT value: ``\\`` -> ``\\\\``, ``;`` -> ``\\;``, ``,`` -> ``\\,``, newline -> ``\\n``."""
    return (
        value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
    )


def fold(line: str) -> list[str]:
    """Split one logical line into physical lines of at most 75 UTF-8 octets.

    Splits fall between characters, never inside a multi-byte one.
    Continuation lines begin with a single space, which counts toward the 75.
    """
    physical: list[str] = []
    current: list[str] = []
    size = 0
    for char in line:
        width = len(char.encode("utf-8"))
        if size + width > FOLD_OCTETS:
            physical.append("".join(current))
            current, size = [" "], 1
        current.append(char)
        size += width
    physical.append("".join(current))
    return physical


@dataclass(frozen=True)
class Param:
    name: str  # as written; the reader upper-cases it
    values: tuple[tuple[str, bool], ...]  # (value, quoted)

    def write(self) -> str:
        written = (f'"{value}"' if quoted else value for value, quoted in self.values)
        return f"{self.name}={','.join(written)}"

    def expected(self) -> tuple[str, tuple[str, ...]]:
        return self.name.upper(), tuple(value for value, _ in self.values)


@dataclass(frozen=True)
class Prop:
    name: str  # as written
    params: tuple[Param, ...]
    value: str  # raw value as written

    def write(self) -> str:
        params = "".join(f";{param.write()}" for param in self.params)
        return f"{self.name}{params}:{self.value}"

    def expected(self) -> ContentProperty:
        return ContentProperty(
            self.name.upper(), tuple(param.expected() for param in self.params), self.value
        )


@dataclass(frozen=True)
class GenEvent:
    uid: Prop
    uid_text: str
    dtstart: Prop
    start: date | datetime
    utc: bool
    tzid: str | None
    summary: Prop
    title: str
    extras: tuple[Prop, ...]
    alarm: tuple[Prop, ...] | None  # properties of a nested VALARM, or no VALARM

    def properties(self) -> tuple[Prop, ...]:
        return (self.uid, self.dtstart, self.summary, *self.extras)


@dataclass(frozen=True)
class GenCalendar:
    events: tuple[GenEvent, ...]
    split: int  # events before this index go in the first VCALENDAR, the rest in a second
    second_calendar: bool
    timezone_block: bool
    ending: str
    bom: bool
    trailing_ending: bool


def _format_start(start: date | datetime, utc: bool) -> str:
    if isinstance(start, datetime):
        text = (
            f"{start.year:04d}{start.month:02d}{start.day:02d}"
            f"T{start.hour:02d}{start.minute:02d}{start.second:02d}"
        )
        return text + ("Z" if utc else "")
    return f"{start.year:04d}{start.month:02d}{start.day:02d}"


def _event_lines(event: GenEvent) -> list[str]:
    lines = ["BEGIN:VEVENT", *(prop.write() for prop in event.properties())]
    if event.alarm is not None:
        lines += ["BEGIN:VALARM", *(prop.write() for prop in event.alarm), "END:VALARM"]
    lines.append("END:VEVENT")
    return lines


def serialize(calendar: GenCalendar) -> tuple[bytes, list[int]]:
    """Serialize ``calendar`` to ICS bytes.

    Returns the bytes and the physical line number of each ``BEGIN:VEVENT``.
    """
    if calendar.second_calendar:
        groups = [calendar.events[: calendar.split], calendar.events[calendar.split :]]
    else:
        groups = [calendar.events]

    logical: list[tuple[str, bool]] = []  # (line, is BEGIN:VEVENT)
    for index, group in enumerate(groups):
        logical += [("BEGIN:VCALENDAR", False), ("VERSION:2.0", False)]
        logical.append(("PRODID:-//Flowly tests//Property 1//EN", False))
        logical.append(("X-WR-TIMEZONE:Europe/Berlin", False))
        if calendar.timezone_block and index == 0:
            logical += [
                ("BEGIN:VTIMEZONE", False),
                ("TZID:Europe/Berlin", False),
                ("BEGIN:STANDARD", False),
                ("DTSTART:19701025T030000", False),
                ("TZOFFSETFROM:+0200", False),
                ("TZOFFSETTO:+0100", False),
                ("END:STANDARD", False),
                ("END:VTIMEZONE", False),
            ]
        for event in group:
            lines = _event_lines(event)
            logical.append((lines[0], True))
            logical += [(line, False) for line in lines[1:]]
        logical.append(("END:VCALENDAR", False))

    physical: list[str] = []
    begin_lines: list[int] = []
    for line, is_event_begin in logical:
        if is_event_begin:
            begin_lines.append(len(physical) + 1)
        physical.extend(fold(line))

    text = calendar.ending.join(physical) + (calendar.ending if calendar.trailing_ending else "")
    data = text.encode("utf-8")
    return (b"\xef\xbb\xbf" + data if calendar.bom else data), begin_lines


# ---------------------------------------------------------------------------
# Strategies
# ---------------------------------------------------------------------------

# Characters a value can hold on one line: anything but control characters and
# lone surrogates.
_LINE_CHARS = st.characters(exclude_categories=("Cs", "Cc"))
# TEXT values can also hold a newline (escaped as \n) and the escaped specials.
_TEXT_CHARS = st.one_of(_LINE_CHARS, st.sampled_from("\\;,\n:\"\t"))
_texts = st.text(alphabet=_TEXT_CHARS, max_size=150)

_UNQUOTED_CHARS = st.characters(exclude_categories=("Cs", "Cc"), exclude_characters='";:,')
_QUOTED_CHARS = st.characters(exclude_categories=("Cs", "Cc"), exclude_characters='"')

_names = st.from_regex(r"[A-Za-z0-9-]{1,15}", fullmatch=True)


def _cased(name: str) -> st.SearchStrategy[str]:
    return st.sampled_from([name.upper(), name.lower(), name.title()])


_param_values = st.one_of(
    st.tuples(st.text(alphabet=_UNQUOTED_CHARS, max_size=20), st.just(False)),
    st.tuples(st.text(alphabet=_QUOTED_CHARS, max_size=20), st.just(True)),
)
_params = st.builds(
    Param,
    name=_names,
    values=st.lists(_param_values, min_size=1, max_size=3).map(tuple),
)
_extras = st.builds(
    Prop,
    name=_names.map(lambda name: f"X-{name}"),
    params=st.lists(_params, max_size=3).map(tuple),
    value=st.text(alphabet=_LINE_CHARS, max_size=120),
)
_TZIDS = ("America/New_York", "Europe/Berlin", "UTC", "Eastern Standard Time", "W. Europe Standard Time")


@st.composite
def events(draw: st.DrawFn) -> GenEvent:
    uid_text = draw(st.text(alphabet=_TEXT_CHARS, min_size=1, max_size=60))
    uid = Prop(draw(_cased("UID")), (), escape_text(uid_text))

    title = draw(_texts)
    summary_params = tuple(draw(st.lists(_params, max_size=2)))
    summary = Prop(draw(_cased("SUMMARY")), summary_params, escape_text(title))

    tzid: str | None = None
    utc = False
    if draw(st.booleans()):
        start: date | datetime = draw(st.dates())
        params = (Param(draw(_cased("VALUE")), ((draw(_cased("DATE")), False),)),)
    else:
        start = draw(st.datetimes()).replace(microsecond=0)
        utc = draw(st.booleans())
        params = ()
        if not utc and draw(st.booleans()):
            tzid = draw(st.sampled_from(_TZIDS))
            params = (Param(draw(_cased("TZID")), ((tzid, draw(st.booleans())),)),)
    dtstart = Prop(draw(_cased("DTSTART")), params, _format_start(start, utc))

    extras = tuple(draw(st.lists(_extras, max_size=3)))
    alarm = None
    if draw(st.booleans()):
        alarm = (
            Prop("ACTION", (), "DISPLAY"),
            Prop("TRIGGER", (), "-PT15M"),
            *draw(st.lists(_extras, max_size=2)),
        )
    return GenEvent(uid, uid_text, dtstart, start, utc, tzid, summary, title, extras, alarm)


@st.composite
def calendars(draw: st.DrawFn) -> GenCalendar:
    generated = tuple(draw(st.lists(events(), max_size=5)))
    return GenCalendar(
        events=generated,
        split=draw(st.integers(0, len(generated))),
        second_calendar=draw(st.booleans()),
        timezone_block=draw(st.booleans()),
        ending=draw(st.sampled_from(["\r\n", "\n"])),
        bom=draw(st.booleans()),
        trailing_ending=draw(st.booleans()),
    )


# ---------------------------------------------------------------------------
# Property 1: Content-line round trip
# ---------------------------------------------------------------------------


@settings(max_examples=200, deadline=None)
@given(calendars())
def test_content_line_round_trip(calendar: GenCalendar) -> None:
    # Feature: calendar-import, Property 1: Content-line round trip
    data, begin_lines = serialize(calendar)

    # The helper itself must respect the folding rule.
    text = data.removeprefix(b"\xef\xbb\xbf").decode("utf-8")
    for physical in text.replace("\r\n", "\n").split("\n"):
        assert len(physical.encode("utf-8")) <= FOLD_OCTETS

    document = read_calendar(data)

    assert len(document.events) == len(calendar.events)
    for generated, component, line in zip(calendar.events, document.events, begin_lines):
        assert component.malformed is False
        assert component.line == line
        # Same names (upper-cased), parameters and raw values, in file order;
        # VALARM properties are not the event's.
        assert component.properties == tuple(prop.expected() for prop in generated.properties())

        assert unescape_text(component.get("summary").value) == generated.title
        assert unescape_text(component.get("UID").value) == generated.uid_text

        dtstart = component.get("DTSTART")
        assert dtstart.param("tzid") == generated.tzid
        decoded = parse_date_or_date_time(dtstart.value, dtstart.param("VALUE"))
        if isinstance(generated.start, datetime):
            assert decoded == DateTimeValue(wall=generated.start, utc=generated.utc)
        else:
            assert decoded == generated.start


# ---------------------------------------------------------------------------
# Property 15: Robustness (reader half)
# ---------------------------------------------------------------------------


def _assert_reads_or_rejects(data: bytes) -> None:
    """``read_calendar`` returns a document or raises ``InvalidCalendarError``; nothing else."""
    try:
        document = read_calendar(data)
    except InvalidCalendarError:
        return
    assert isinstance(document, CalendarDocument)
    for event in document.events:
        assert isinstance(event, EventComponent)
        assert all(isinstance(prop, ContentProperty) for prop in event.properties)


@settings(max_examples=300, deadline=None)
@given(st.binary(max_size=2048))
def test_robustness_arbitrary_bytes(data: bytes) -> None:
    # Feature: calendar-import, Property 15: Robustness
    _assert_reads_or_rejects(data)


_MUTATIONS = st.lists(
    st.tuples(
        st.sampled_from(["delete", "insert", "replace", "drop_line", "dup_line", "swap_lines"]),
        st.integers(0, 10**6),
        st.integers(0, 10**6),
        st.binary(min_size=1, max_size=8),
    ),
    min_size=1,
    max_size=6,
)


def _mutate(data: bytes, ops: list[tuple[str, int, int, bytes]]) -> bytes:
    for op, first, second, chunk in ops:
        if op in ("delete", "insert", "replace"):
            at = first % (len(data) + 1)
            if op == "delete":
                data = data[:at] + data[at + 1 + second % 16 :]
            elif op == "insert":
                data = data[:at] + chunk + data[at:]
            else:
                data = data[:at] + chunk + data[at + len(chunk) :]
            continue
        lines = data.split(b"\n")
        i, j = first % len(lines), second % len(lines)
        if op == "drop_line":
            del lines[i]
        elif op == "dup_line":
            lines.insert(j, lines[i])
        else:
            lines[i], lines[j] = lines[j], lines[i]
        data = b"\n".join(lines)
    return data


@settings(max_examples=300, deadline=None)
@given(calendars(), _MUTATIONS)
def test_robustness_mutated_calendars(
    calendar: GenCalendar, ops: list[tuple[str, int, int, bytes]]
) -> None:
    # Feature: calendar-import, Property 15: Robustness
    data, _ = serialize(calendar)
    _assert_reads_or_rejects(_mutate(data, ops))


_STRUCTURAL_LINES = st.sampled_from(
    [
        "BEGIN:VCALENDAR",
        "END:VCALENDAR",
        "BEGIN:VEVENT",
        "END:VEVENT",
        "BEGIN:VALARM",
        "END:VALARM",
        "BEGIN:VTIMEZONE",
        "END:VTIMEZONE",
        "BEGIN:X-NESTED",
        "END:X-NESTED",
        "begin:vevent",
        "END: VEVENT ",
        "BEGIN:",
        "END:",
        "BEGIN;X=1:VEVENT",
        "BEGIN:V EVENT",
        "SUMMARY:Lunch\\, then a walk",
        "DTSTART;TZID=\"Europe/Berlin\":20240101T090000",
        'X-P;A="q:;,",b:v',
        "no colon here",
        ";A=1:x",
        "NAME;=x:y",
        "NAME;A:x",
        'NAME;A="unterminated:x',
        " continuation",
        "\tcontinuation",
        "",
        ":x",
        "\ufeff",
    ]
)


@settings(max_examples=300, deadline=None)
@given(
    st.lists(st.one_of(_STRUCTURAL_LINES, st.text(max_size=30)), max_size=40),
    st.sampled_from(["\n", "\r\n", "\r"]),
)
def test_robustness_line_soup(lines: list[str], ending: str) -> None:
    # Feature: calendar-import, Property 15: Robustness
    data = ending.join(lines).encode("utf-8")
    _assert_reads_or_rejects(data)
