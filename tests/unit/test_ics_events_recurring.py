"""Unit tests for the recurring branch of ``app.ics.events`` (Design 4.5, 5.4).

The reference time is 2026-09-01 12:00 UTC, so in an ``America/Toronto`` upload
the import window runs from 2026-09-01 00:00 to 2027-02-28 00:00 (exclusive).
Toronto falls back on 2026-11-01. 2026-10-19 is a Monday.

Validates: Requirements 3.3, 4.3, 5.3, 5.4, 6.1-6.11, 6.14, 7.2
"""

from datetime import datetime, timedelta, timezone

from app.ics import SkipReason, normalize_events, read_calendar, resolve_upload_zone

REFERENCE = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
TORONTO = resolve_upload_zone("America/Toronto")
UTC = resolve_upload_zone("UTC")
TOKYO = resolve_upload_zone("Asia/Tokyo")


def calendar(*events: str, header: tuple[str, ...] = ()) -> str:
    return "\r\n".join(
        ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//FLOWLY tests//EN", *header, *events,
         "END:VCALENDAR", ""]
    )


def vevent(*lines: str) -> str:
    return "\r\n".join(["BEGIN:VEVENT", *lines, "END:VEVENT"])


def parse(text: str, zone=TORONTO, reference: datetime = REFERENCE):
    return normalize_events(read_calendar(text.encode("utf-8")), zone, reference)


# A weekly Monday class at 09:00 Toronto time, four weeks across the fall-back.
WEEKLY_CLASS = (
    "UID:class@example.com",
    "SUMMARY:CS 101",
    "DTSTART;TZID=America/Toronto:20261019T090000",
    "DTEND;TZID=America/Toronto:20261019T100000",
    "RRULE:FREQ=WEEKLY;COUNT=4",
)
CLASS_KEYS = [
    "R|20261019T130000Z|class@example.com",
    "R|20261026T130000Z|class@example.com",
    "R|20261102T140000Z|class@example.com",
    "R|20261109T140000Z|class@example.com",
]


def override(*lines: str) -> str:
    return vevent("UID:class@example.com", *lines)


# ---------------------------------------------------------------------------
# Expansion and keys
# ---------------------------------------------------------------------------


def test_weekly_class_keeps_local_time_across_dst_change():
    result = parse(calendar(vevent(*WEEKLY_CLASS)))
    assert result.skipped == ()
    assert [r.import_key for r in result.records] == CLASS_KEYS
    assert [r.start for r in result.records] == [
        datetime(2026, 10, 19, 9, 0), datetime(2026, 10, 26, 9, 0),
        datetime(2026, 11, 2, 9, 0), datetime(2026, 11, 9, 9, 0),
    ]
    assert all(r.end - r.start == timedelta(hours=1) for r in result.records)
    assert {r.title for r in result.records} == {"CS 101"}


def test_weekly_class_moves_by_an_hour_in_a_utc_upload():
    result = parse(calendar(vevent(*WEEKLY_CLASS)), zone=UTC)
    # Keys never depend on the upload zone (Requirement 5.4).
    assert [r.import_key for r in result.records] == CLASS_KEYS
    assert [r.start for r in result.records] == [
        datetime(2026, 10, 19, 13, 0), datetime(2026, 10, 26, 13, 0),
        datetime(2026, 11, 2, 14, 0), datetime(2026, 11, 9, 14, 0),
    ]


def test_old_series_without_count_yields_only_window_occurrences():
    # Weekly since 2015, no end: only the window's 25 Mondays are imported.
    result = parse(calendar(vevent(
        "UID:old", "DTSTART;TZID=America/Toronto:20150105T090000",
        "DTEND;TZID=America/Toronto:20150105T100000", "RRULE:FREQ=WEEKLY;BYDAY=MO",
    )))
    starts = [r.start for r in result.records]
    assert len(starts) == 25
    assert starts[0] == datetime(2026, 9, 7, 9, 0)
    assert starts[-1] == datetime(2027, 2, 22, 9, 0)
    assert all(datetime(2026, 9, 1) <= s < datetime(2027, 2, 28) for s in starts)


def test_duration_series_and_exdate():
    result = parse(calendar(vevent(
        "UID:d", "DTSTART;TZID=America/Toronto:20261019T090000", "DURATION:PT90M",
        "RRULE:FREQ=DAILY;COUNT=3",
        "EXDATE;TZID=America/Toronto:20261020T090000",
    )))
    assert [(r.start, r.end) for r in result.records] == [
        (datetime(2026, 10, 19, 9, 0), datetime(2026, 10, 19, 10, 30)),
        (datetime(2026, 10, 21, 9, 0), datetime(2026, 10, 21, 10, 30)),
    ]


def test_floating_series_keeps_floating_keys():
    lines = (
        "UID:float", "DTSTART:20261019T090000", "DTEND:20261019T100000",
        "RRULE:FREQ=WEEKLY;COUNT=2",
    )
    toronto = parse(calendar(vevent(*lines)))
    tokyo = parse(calendar(vevent(*lines)), zone=TOKYO)
    assert [r.import_key for r in toronto.records] == [
        "R|20261019T090000|float", "R|20261026T090000|float",
    ]
    assert toronto.records == tokyo.records
    assert [r.start for r in toronto.records] == [
        datetime(2026, 10, 19, 9, 0), datetime(2026, 10, 26, 9, 0),
    ]


# ---------------------------------------------------------------------------
# Overrides
# ---------------------------------------------------------------------------


def test_override_moves_one_occurrence_and_keeps_its_key():
    result = parse(calendar(
        vevent(*WEEKLY_CLASS),
        override("RECURRENCE-ID;TZID=America/Toronto:20261026T090000",
                 "SUMMARY:CS 101 (moved)",
                 "DTSTART;TZID=America/Toronto:20261027T140000",
                 "DTEND;TZID=America/Toronto:20261027T153000"),
    ))
    assert result.skipped == ()
    assert [r.import_key for r in result.records] == CLASS_KEYS
    moved = result.records[1]
    assert (moved.title, moved.start, moved.end) == (
        "CS 101 (moved)", datetime(2026, 10, 27, 14, 0), datetime(2026, 10, 27, 15, 30),
    )


def test_override_written_in_utc_matches_the_zoned_occurrence():
    result = parse(calendar(
        vevent(*WEEKLY_CLASS),
        override("RECURRENCE-ID:20261102T140000Z", "SUMMARY:Guest lecture",
                 "DTSTART:20261102T140000Z", "DTEND:20261102T160000Z"),
    ))
    assert [r.import_key for r in result.records] == CLASS_KEYS
    assert result.records[2].title == "Guest lecture"
    assert result.records[2].end == datetime(2026, 11, 2, 11, 0)


def test_cancelled_override_drops_the_occurrence():
    result = parse(calendar(
        vevent(*WEEKLY_CLASS),
        override("RECURRENCE-ID;TZID=America/Toronto:20261102T090000", "STATUS:CANCELLED",
                 "SUMMARY:CS 101",
                 "DTSTART;TZID=America/Toronto:20261102T090000",
                 "DTEND;TZID=America/Toronto:20261102T100000"),
    ))
    assert [r.import_key for r in result.records] == [CLASS_KEYS[0], CLASS_KEYS[1], CLASS_KEYS[3]]
    (skip,) = result.skipped
    assert skip.reason is SkipReason.CANCELLED
    assert (skip.uid, skip.start) == ("class@example.com", datetime(2026, 11, 2, 9, 0))


def test_thisandfuture_override_is_skipped_and_series_imports_unmodified():
    plain = parse(calendar(vevent(*WEEKLY_CLASS)))
    result = parse(calendar(
        vevent(*WEEKLY_CLASS),
        override("RECURRENCE-ID;RANGE=THISANDFUTURE;TZID=America/Toronto:20261026T090000",
                 "SUMMARY:Moved for the rest of term",
                 "DTSTART;TZID=America/Toronto:20261026T110000",
                 "DTEND;TZID=America/Toronto:20261026T120000"),
    ))
    assert result.records == plain.records
    (skip,) = result.skipped
    assert skip.reason is SkipReason.UNSUPPORTED_RECURRENCE
    assert skip.start == datetime(2026, 10, 26, 9, 0)


def test_unmatched_override_imports_after_its_series():
    result = parse(calendar(
        vevent(*WEEKLY_CLASS),
        # 2026-10-28 is a Wednesday, so no occurrence has this original start.
        override("RECURRENCE-ID;TZID=America/Toronto:20261028T090000", "SUMMARY:Extra",
                 "DTSTART;TZID=America/Toronto:20261028T090000",
                 "DTEND;TZID=America/Toronto:20261028T100000"),
    ))
    assert [r.import_key for r in result.records] == [
        *CLASS_KEYS, "R|20261028T130000Z|class@example.com",
    ]
    assert result.records[-1].title == "Extra"


def test_orphan_override_imports_at_its_own_position():
    result = parse(calendar(
        vevent("UID:a", "DTSTART:20261001T090000", "DTEND:20261001T100000"),
        vevent("UID:orphan", "RECURRENCE-ID;TZID=America/Toronto:20261005T090000",
               "SUMMARY:Lab", "DTSTART;TZID=America/Toronto:20261006T090000",
               "DTEND;TZID=America/Toronto:20261006T110000"),
        vevent("UID:b", "DTSTART:20261002T090000", "DTEND:20261002T100000"),
    ))
    assert result.skipped == ()
    assert [r.import_key for r in result.records] == [
        "S|a", "R|20261005T130000Z|orphan", "S|b",
    ]
    lab = result.records[1]
    assert (lab.title, lab.start, lab.end) == (
        "Lab", datetime(2026, 10, 6, 9, 0), datetime(2026, 10, 6, 11, 0),
    )


def test_out_of_window_override_is_dropped_silently():
    result = parse(calendar(
        vevent(*WEEKLY_CLASS),
        override("RECURRENCE-ID;TZID=America/Toronto:20250106T090000", "STATUS:CANCELLED",
                 "DTSTART;TZID=America/Toronto:20250106T090000",
                 "DTEND;TZID=America/Toronto:20250106T100000"),
    ))
    assert [r.import_key for r in result.records] == CLASS_KEYS
    assert result.skipped == ()


def test_all_day_override_is_skipped():
    result = parse(calendar(
        vevent(*WEEKLY_CLASS),
        override("RECURRENCE-ID;TZID=America/Toronto:20261019T090000",
                 "DTSTART;VALUE=DATE:20261019"),
    ))
    assert [r.import_key for r in result.records] == CLASS_KEYS[1:]
    (skip,) = result.skipped
    assert skip.reason is SkipReason.ALL_DAY


# ---------------------------------------------------------------------------
# Series-level outcomes
# ---------------------------------------------------------------------------


def test_series_before_the_window_is_outside_window():
    result = parse(calendar(vevent(
        "UID:spring", "SUMMARY:Spring term", "DTSTART;TZID=America/Toronto:20260105T090000",
        "DTEND;TZID=America/Toronto:20260105T100000",
        "RRULE:FREQ=WEEKLY;UNTIL=20260427T130000Z",
    )))
    assert result.records == ()
    (skip,) = result.skipped
    assert skip.reason is SkipReason.OUTSIDE_WINDOW
    assert (skip.uid, skip.title, skip.count) == ("spring", "Spring term", 1)
    # Recurring series never use the past-event rule (Requirement 6.14).
    assert all(s.reason is not SkipReason.PAST_EVENT for s in result.skipped)


def test_more_than_one_rrule_is_unsupported():
    result = parse(calendar(vevent(
        *WEEKLY_CLASS, "RRULE:FREQ=DAILY;COUNT=2",
    )))
    assert result.records == ()
    (skip,) = result.skipped
    assert skip.reason is SkipReason.UNSUPPORTED_RECURRENCE


def test_unsupported_and_malformed_rules():
    result = parse(calendar(
        vevent("UID:pos", "DTSTART:20261019T090000", "DTEND:20261019T100000",
               "RRULE:FREQ=MONTHLY;BYDAY=MO;BYSETPOS=1"),
        vevent("UID:hourly", "DTSTART:20261019T090000", "DTEND:20261019T100000",
               "RRULE:FREQ=HOURLY"),
        vevent("UID:bad", "DTSTART:20261019T090000", "DTEND:20261019T100000",
               "RRULE:FREQ=WEEKLY;COUNT=2;UNTIL=20261101T000000"),
        vevent("UID:period", "DTSTART:20261019T090000", "DTEND:20261019T100000",
               "RRULE:FREQ=WEEKLY;COUNT=2", "RDATE;VALUE=PERIOD:20261020T090000/PT1H"),
    ))
    assert result.records == ()
    assert [(s.uid, s.reason) for s in result.skipped] == [
        ("pos", SkipReason.UNSUPPORTED_RECURRENCE),
        ("hourly", SkipReason.UNSUPPORTED_RECURRENCE),
        ("bad", SkipReason.MALFORMED_EVENT),
        ("period", SkipReason.UNSUPPORTED_RECURRENCE),
    ]


def test_rdate_without_rrule_is_one_unsupported_entry_and_drops_its_overrides():
    result = parse(calendar(
        vevent("UID:extra", "SUMMARY:Extra sessions",
               "DTSTART;TZID=America/Toronto:20261019T090000",
               "DTEND;TZID=America/Toronto:20261019T100000",
               "RDATE;TZID=America/Toronto:20261021T090000,20261023T090000"),
        vevent("UID:extra", "RECURRENCE-ID;TZID=America/Toronto:20261021T090000",
               "DTSTART;TZID=America/Toronto:20261021T110000",
               "DTEND;TZID=America/Toronto:20261021T120000"),
        # Earlier checks still decide the reason.
        vevent("UID:gone", "STATUS:CANCELLED", "DTSTART:20261019T090000",
               "DTEND:20261019T100000", "RDATE:20261021T090000"),
        vevent("UID:day", "DTSTART;VALUE=DATE:20261019", "RDATE;VALUE=DATE:20261021"),
        vevent("UID:zone", "DTSTART;TZID=Mars/Olympus:20261019T090000",
               "DTEND;TZID=Mars/Olympus:20261019T100000", "RDATE:20261021T090000"),
    ))
    assert result.records == ()
    assert [(s.uid, s.reason) for s in result.skipped] == [
        ("extra", SkipReason.UNSUPPORTED_RECURRENCE),
        ("gone", SkipReason.CANCELLED),
        ("day", SkipReason.ALL_DAY),
        ("zone", SkipReason.UNKNOWN_TIMEZONE),
    ]
    assert result.skipped[0].message == (
        "The event has RDATE without an RRULE, which is not supported."
    )
    assert result.skipped[0].title == "Extra sessions"


def test_cancelled_and_all_day_series_are_one_entry():
    result = parse(calendar(
        vevent(*WEEKLY_CLASS, "STATUS:CANCELLED"),
        override("RECURRENCE-ID;TZID=America/Toronto:20261026T090000",
                 "DTSTART;TZID=America/Toronto:20261026T090000",
                 "DTEND;TZID=America/Toronto:20261026T100000"),
        vevent("UID:holiday", "DTSTART;VALUE=DATE:20261012", "RRULE:FREQ=YEARLY"),
    ))
    assert result.records == ()
    assert [(s.uid, s.reason) for s in result.skipped] == [
        ("class@example.com", SkipReason.CANCELLED),
        ("holiday", SkipReason.ALL_DAY),
    ]


def test_series_then_single_events_keep_file_order():
    result = parse(calendar(
        vevent("UID:first", "DTSTART:20261001T090000", "DTEND:20261001T100000"),
        vevent(*WEEKLY_CLASS),
        vevent("UID:last", "DTSTART:20260915T090000", "DTEND:20260915T100000"),
    ))
    assert [r.import_key for r in result.records] == ["S|first", *CLASS_KEYS, "S|last"]


# ---------------------------------------------------------------------------
# Exporter-style fixtures
# ---------------------------------------------------------------------------

GOOGLE_STYLE = "\r\n".join([
    "BEGIN:VCALENDAR",
    "PRODID:-//Google Inc//Google Calendar 70.9054//EN",
    "VERSION:2.0",
    "CALSCALE:GREGORIAN",
    "METHOD:PUBLISH",
    "X-WR-CALNAME:School",
    "X-WR-TIMEZONE:America/Toronto",
    "BEGIN:VTIMEZONE",
    "TZID:America/Toronto",
    "X-LIC-LOCATION:America/Toronto",
    "BEGIN:DAYLIGHT",
    "TZOFFSETFROM:-0500",
    "TZOFFSETTO:-0400",
    "TZNAME:EDT",
    "DTSTART:19700308T020000",
    "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU",
    "END:DAYLIGHT",
    "BEGIN:STANDARD",
    "TZOFFSETFROM:-0400",
    "TZOFFSETTO:-0500",
    "TZNAME:EST",
    "DTSTART:19701101T020000",
    "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU",
    "END:STANDARD",
    "END:VTIMEZONE",
    "BEGIN:VEVENT",
    "DTSTART;TZID=America/Toronto:20260908T140000",
    "DTEND;TZID=America/Toronto:20260908T153000",
    "RRULE:FREQ=WEEKLY;WKST=SU;UNTIL=20260929T035959Z;BYDAY=TU,TH",
    "EXDATE;TZID=America/Toronto:20260917T140000",
    "DTSTAMP:20260820T120000Z",
    "UID:7kq2m1abc@google.com",
    "CREATED:20260801T120000Z",
    "LAST-MODIFIED:20260815T120000Z",
    "SEQUENCE:1",
    "STATUS:CONFIRMED",
    "SUMMARY:MATH 135 Lecture",
    "TRANSP:OPAQUE",
    "BEGIN:VALARM",
    "ACTION:DISPLAY",
    "DESCRIPTION:This is an event reminder",
    "TRIGGER:-P0DT0H10M0S",
    "END:VALARM",
    "END:VEVENT",
    "BEGIN:VEVENT",
    "DTSTART;TZID=America/Toronto:20260922T160000",
    "DTEND;TZID=America/Toronto:20260922T173000",
    "DTSTAMP:20260820T120000Z",
    "UID:7kq2m1abc@google.com",
    "RECURRENCE-ID;TZID=America/Toronto:20260922T140000",
    "SEQUENCE:2",
    "STATUS:CONFIRMED",
    "SUMMARY:MATH 135 Lecture (room change)",
    "END:VEVENT",
    "END:VCALENDAR",
    "",
])


def test_google_style_fixture():
    result = parse(GOOGLE_STYLE)
    assert result.skipped == ()
    uid = "7kq2m1abc@google.com"
    # Tue/Thu from 2026-09-08 until 2026-09-28 23:59:59 Toronto, minus 2026-09-17.
    assert [(r.import_key, r.title, r.start, r.end) for r in result.records] == [
        (f"R|20260908T180000Z|{uid}", "MATH 135 Lecture",
         datetime(2026, 9, 8, 14, 0), datetime(2026, 9, 8, 15, 30)),
        (f"R|20260910T180000Z|{uid}", "MATH 135 Lecture",
         datetime(2026, 9, 10, 14, 0), datetime(2026, 9, 10, 15, 30)),
        (f"R|20260915T180000Z|{uid}", "MATH 135 Lecture",
         datetime(2026, 9, 15, 14, 0), datetime(2026, 9, 15, 15, 30)),
        (f"R|20260922T180000Z|{uid}", "MATH 135 Lecture (room change)",
         datetime(2026, 9, 22, 16, 0), datetime(2026, 9, 22, 17, 30)),
        (f"R|20260924T180000Z|{uid}", "MATH 135 Lecture",
         datetime(2026, 9, 24, 14, 0), datetime(2026, 9, 24, 15, 30)),
    ]


OUTLOOK_STYLE = "\r\n".join([
    "BEGIN:VCALENDAR",
    "PRODID:-//Microsoft Corporation//Outlook 16.0 MIMEDIR//EN",
    "VERSION:2.0",
    "METHOD:PUBLISH",
    "X-MS-OLK-FORCEINSPECTOROPEN:TRUE",
    # Deliberately wrong offsets: VTIMEZONE must be ignored in favor of IANA rules.
    "BEGIN:VTIMEZONE",
    "TZID:Eastern Standard Time",
    "BEGIN:STANDARD",
    "DTSTART:16011104T020000",
    "TZOFFSETFROM:+0900",
    "TZOFFSETTO:+0900",
    "END:STANDARD",
    "END:VTIMEZONE",
    "BEGIN:VEVENT",
    "CLASS:PUBLIC",
    "CREATED:20260801T120000Z",
    'DTSTART;TZID="Eastern Standard Time":20261026T180000',
    'DTEND;TZID="Eastern Standard Time":20261026T220000',
    "RRULE:FREQ=WEEKLY;COUNT=4;BYDAY=MO,WE;WKST=SU",
    'EXDATE;TZID="Eastern Standard Time":20261028T180000',
    "DTSTAMP:20260820T120000Z",
    "LOCATION:Campus Bookstore",
    "PRIORITY:5",
    "SEQUENCE:0",
    "SUMMARY;LANGUAGE=en-us:Bookstore shift",
    "TRANSP:OPAQUE",
    "UID:040000008200E00074C5B7101A82E00800000000A0B1C2D3E4F5",
    "X-MICROSOFT-CDO-BUSYSTATUS:BUSY",
    "END:VEVENT",
    "END:VCALENDAR",
    "",
])


def test_outlook_style_fixture():
    uid = "040000008200E00074C5B7101A82E00800000000A0B1C2D3E4F5"
    toronto = parse(OUTLOOK_STYLE)
    assert toronto.skipped == ()
    # Mon 10-26, Wed 10-28 (excluded), Mon 11-02, Wed 11-04: COUNT includes the exclusion.
    assert [(r.import_key, r.start, r.end) for r in toronto.records] == [
        (f"R|20261026T220000Z|{uid}", datetime(2026, 10, 26, 18, 0), datetime(2026, 10, 26, 22, 0)),
        (f"R|20261102T230000Z|{uid}", datetime(2026, 11, 2, 18, 0), datetime(2026, 11, 2, 22, 0)),
        (f"R|20261104T230000Z|{uid}", datetime(2026, 11, 4, 18, 0), datetime(2026, 11, 4, 22, 0)),
    ]
    assert {r.title for r in toronto.records} == {"Bookstore shift"}

    utc = parse(OUTLOOK_STYLE, zone=UTC)
    assert [r.import_key for r in utc.records] == [r.import_key for r in toronto.records]
    assert [r.start for r in utc.records] == [
        datetime(2026, 10, 26, 22, 0), datetime(2026, 11, 2, 23, 0), datetime(2026, 11, 4, 23, 0),
    ]
