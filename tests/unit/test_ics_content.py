"""Unit tests for the ICS content-line reader (``app/ics/content.py``).

Validates: Requirements 2.5, 2.10, 3.6, 8.8; Design 4.2
"""

import pytest

from app.ics import CalendarDocument, ContentProperty, InvalidCalendarError, read_calendar
from app.ics.content import parse_content_line


def _ics(*lines: str, eol: str = "\r\n") -> bytes:
    return (eol.join(lines) + eol).encode("utf-8")


def _calendar(*body: str, eol: str = "\r\n") -> bytes:
    return _ics("BEGIN:VCALENDAR", "VERSION:2.0", *body, "END:VCALENDAR", eol=eol)


EVENT = ("BEGIN:VEVENT", "UID:a@x", "SUMMARY:Lecture", "DTSTART:20261102T090000", "END:VEVENT")


def _issue(content: bytes) -> str:
    with pytest.raises(InvalidCalendarError) as info:
        read_calendar(content)
    return info.value.issue


# ---------------------------------------------------------------------------
# One example per InvalidCalendarError message
# ---------------------------------------------------------------------------


def test_invalid_utf8_is_rejected():
    assert _issue(b"BEGIN:VCALENDAR\r\nSUMMARY:\xff\xfe\r\nEND:VCALENDAR\r\n") == (
        "The file is not valid UTF-8 text."
    )


@pytest.mark.parametrize("content", [b"", b"   \r\n\t\n", b"\xef\xbb\xbf"])
def test_empty_file_is_rejected(content):
    assert _issue(content) == "The file is empty."


def test_continuation_on_first_line_is_rejected():
    issue = _issue(_ics(" BEGIN:VCALENDAR", "END:VCALENDAR"))
    assert "Line 1" in issue and "space or tab" in issue


def test_unmatched_end_names_the_open_component():
    content = _ics("BEGIN:VCALENDAR", "BEGIN:VEVENT", "UID:a", "END:VCALENDAR")
    assert _issue(content) == "BEGIN:VEVENT on line 2 has no matching END."


def test_missing_end_names_the_open_component():
    content = _ics("BEGIN:VCALENDAR", "VERSION:2.0", "BEGIN:VEVENT", "UID:a", "END:VEVENT")
    assert _issue(content) == "BEGIN:VCALENDAR on line 1 has no matching END."


def test_end_without_begin_is_rejected():
    content = _ics("BEGIN:VCALENDAR", "END:VCALENDAR", "END:VCALENDAR")
    assert _issue(content) == "END:VCALENDAR on line 3 has no matching BEGIN."


@pytest.mark.parametrize(
    "lines",
    [
        ("X-JUNK:1", "BEGIN:VCALENDAR", "END:VCALENDAR"),
        ("BEGIN:VCALENDAR", "END:VCALENDAR", "BEGIN:VEVENT", "END:VEVENT"),
        ("BEGIN:VCALENDAR", "END:VCALENDAR", "not a content line"),
    ],
)
def test_content_outside_vcalendar_is_rejected(lines):
    issue = _issue(_ics(*lines))
    assert issue.endswith("is outside a BEGIN:VCALENDAR \u2026 END:VCALENDAR block.")


@pytest.mark.parametrize(
    "content",
    [
        b"hello world\n",
        _ics("BEGIN:VEVENT", "UID:a", "END:VEVENT"),
    ],
)
def test_no_vcalendar_is_rejected(content):
    assert _issue(content) == "The file has no BEGIN:VCALENDAR \u2026 END:VCALENDAR block."


def _nested(depth: int) -> bytes:
    names = ["VCALENDAR"] + [f"X-LEVEL{i}" for i in range(2, depth + 1)]
    return _ics(*[f"BEGIN:{n}" for n in names], *[f"END:{n}" for n in reversed(names)])


def test_nesting_depth_nine_is_rejected():
    assert "nested more than 8 levels" in _issue(_nested(9))


def test_nesting_depth_eight_is_accepted():
    assert read_calendar(_nested(8)) == CalendarDocument(events=())


# ---------------------------------------------------------------------------
# Encoding, line endings, unfolding
# ---------------------------------------------------------------------------


def test_bom_prefixed_file_is_read():
    doc = read_calendar(b"\xef\xbb\xbf" + _calendar(*EVENT))
    assert len(doc.events) == 1
    assert doc.events[0].get("UID").value == "a@x"


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_lf_and_crlf_files_read_the_same(eol):
    doc = read_calendar(_calendar(*EVENT, eol=eol))
    assert doc == read_calendar(_calendar(*EVENT))
    assert doc.events[0].get("SUMMARY").value == "Lecture"


def test_mixed_line_endings():
    content = (
        b"BEGIN:VCALENDAR\nBEGIN:VEVENT\r\nUID:a@x\nSUMMARY:Lecture\r\n"
        b"END:VEVENT\nEND:VCALENDAR"
    )
    doc = read_calendar(content)
    assert [p.value for p in doc.events[0].properties] == ["a@x", "Lecture"]
    assert not doc.events[0].malformed


def test_folded_lines_are_unfolded():
    content = _calendar(
        "BEGIN:VEVENT", "UID:a@x", "SUMMARY:Intro to", "  Algorithms", "\tand Data", "END:VEVENT"
    )
    assert read_calendar(content).events[0].get("SUMMARY").value == "Intro to Algorithmsand Data"


def test_blank_lines_are_ignored():
    content = _ics("", "BEGIN:VCALENDAR", "", "BEGIN:VEVENT", "UID:a", "", "END:VEVENT", "END:VCALENDAR", "")
    doc = read_calendar(content)
    assert len(doc.events) == 1 and not doc.events[0].malformed


# ---------------------------------------------------------------------------
# Tokenizing
# ---------------------------------------------------------------------------


def test_names_upper_cased_and_params_parsed():
    token = parse_content_line('dtStart;tzid="America/Toronto";x-list=a,"b;c",:20261102T090000')
    assert token == ContentProperty(
        "DTSTART",
        (("TZID", ("America/Toronto",)), ("X-LIST", ("a", "b;c", ""))),
        "20261102T090000",
    )
    assert token.param("tzid") == "America/Toronto"
    assert token.param("VALUE") is None


def test_value_keeps_colons_and_case():
    token = parse_content_line("DESCRIPTION:See: Room 2 at 10:00")
    assert token.value == "See: Room 2 at 10:00"


@pytest.mark.parametrize(
    "line",
    ["no colon here", ":empty name", "BAD NAME:x", "DTSTART;TZID:x", 'X;A="un:closed', 'X;A="q"z:v', "X;A=b\"c:v"],
)
def test_bad_lines_do_not_tokenize(line):
    assert parse_content_line(line) is None


# ---------------------------------------------------------------------------
# Component tree
# ---------------------------------------------------------------------------


def test_bad_line_marks_only_its_event():
    content = _calendar(
        "BEGIN:VEVENT", "UID:a", "this line is bad", "END:VEVENT",
        "BEGIN:VEVENT", "UID:b", "END:VEVENT",
    )
    first, second = read_calendar(content).events
    assert first.malformed and not second.malformed


def test_bad_line_inside_valarm_marks_the_event():
    content = _calendar(
        "BEGIN:VEVENT", "UID:a", "BEGIN:VALARM", "garbage", "END:VALARM", "END:VEVENT"
    )
    assert read_calendar(content).events[0].malformed


def test_bad_line_inside_vtimezone_is_ignored():
    content = _calendar(
        "BEGIN:VTIMEZONE", "TZID:Custom", "garbage", "END:VTIMEZONE", "X-BAD LINE", *EVENT
    )
    doc = read_calendar(content)
    assert len(doc.events) == 1 and not doc.events[0].malformed


def test_other_components_are_dropped():
    content = _calendar(
        "BEGIN:VTODO", "UID:t", "SUMMARY:Todo", "END:VTODO",
        "BEGIN:VJOURNAL", "UID:j", "END:VJOURNAL",
        "BEGIN:VEVENT", "UID:a", "SUMMARY:Lecture",
        "BEGIN:VALARM", "ACTION:DISPLAY", "TRIGGER:-PT15M", "END:VALARM",
        "DTSTART:20261102T090000", "END:VEVENT",
    )
    (event,) = read_calendar(content).events
    assert [p.name for p in event.properties] == ["UID", "SUMMARY", "DTSTART"]
    assert event.line == 10


def test_events_from_multiple_calendars_in_file_order():
    content = _ics(
        "BEGIN:VCALENDAR", "BEGIN:VEVENT", "UID:1", "END:VEVENT", "END:VCALENDAR",
        "begin:vcalendar", "begin:vevent", "UID:2", "end:vevent",
        "BEGIN:VEVENT", "UID:3", "END:VEVENT", "end:vcalendar",
    )
    doc = read_calendar(content)
    assert [e.get("UID").value for e in doc.events] == ["1", "2", "3"]
    assert [e.line for e in doc.events] == [2, 7, 10]


def test_calendar_with_no_events_is_valid():
    assert read_calendar(_calendar("PRODID:-//x//y//EN")) == CalendarDocument(events=())
