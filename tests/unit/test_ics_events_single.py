"""Unit tests for the non-recurring event pipeline in ``app.ics.events``.

The reference time is 2026-01-15, so every test event (March 2026 or later) is
ongoing or in the future relative to the import window.

Validates: Requirements 2.6, 3.1-3.6, 3.10-3.13, 4.5, 4.7, 5.3, 5.11, 5.12,
7.1, 8.1-8.7, 8.9, 10.3
"""

from datetime import datetime, timezone

import pytest

from app.ics import (
    ImportLimits,
    InvalidCalendarError,
    SkipReason,
    normalize_events,
    read_calendar,
    resolve_upload_zone,
)
from app.schemas.commitment import _validate_title

REFERENCE = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
TORONTO = resolve_upload_zone("America/Toronto")
UTC = resolve_upload_zone("UTC")


def calendar(*events: str, header: tuple[str, ...] = ()) -> str:
    return "\r\n".join(
        ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//FLOWLY tests//EN", *header, *events,
         "END:VCALENDAR", ""]
    )


def vevent(*lines: str) -> str:
    return "\r\n".join(["BEGIN:VEVENT", *lines, "END:VEVENT"])


def parse(text: str, zone=TORONTO, limits: ImportLimits = ImportLimits()):
    return normalize_events(read_calendar(text.encode("utf-8")), zone, REFERENCE, limits)


def only_skip(result):
    assert result.records == ()
    assert len(result.skipped) == 1
    return result.skipped[0]


# ---------------------------------------------------------------------------
# Successful conversion
# ---------------------------------------------------------------------------


def test_utc_event_is_converted_to_upload_zone():
    result = parse(calendar(vevent(
        "UID:u1", "SUMMARY:CS 101", "DTSTART:20260310T140000Z", "DTEND:20260310T150000Z",
    )))
    assert result.skipped == ()
    (record,) = result.records
    assert record.import_key == "S|u1"
    assert record.uid == "u1"
    assert record.title == "CS 101"
    # 2026-03-10 is after the 2026-03-08 spring-forward, so Toronto is UTC-4.
    assert record.start == datetime(2026, 3, 10, 10, 0)
    assert record.end == datetime(2026, 3, 10, 11, 0)
    assert record.start.tzinfo is None and record.end.tzinfo is None


def test_tzid_event_is_converted_to_upload_zone():
    result = parse(calendar(vevent(
        "UID:u1", "DTSTART;TZID=America/Vancouver:20260210T090000",
        "DTEND;TZID=America/Vancouver:20260210T100000",
    )))
    (record,) = result.records
    assert (record.start, record.end) == (datetime(2026, 2, 10, 12, 0), datetime(2026, 2, 10, 13, 0))


def test_windows_tzid_is_mapped():
    result = parse(calendar(vevent(
        "UID:u1", 'DTSTART;TZID="Eastern Standard Time":20260210T090000',
        "DTEND;TZID=Eastern Standard Time:20260210T100000",
    )), zone=UTC)
    (record,) = result.records
    assert (record.start, record.end) == (datetime(2026, 2, 10, 14, 0), datetime(2026, 2, 10, 15, 0))


@pytest.mark.parametrize("zone_name", ["America/Toronto", "Asia/Tokyo", "UTC"])
def test_floating_times_are_kept_as_written(zone_name):
    result = parse(calendar(vevent(
        "UID:u1", "DTSTART:20260310T090000", "DTEND:20260310T103000",
    )), zone=resolve_upload_zone(zone_name))
    (record,) = result.records
    assert (record.start, record.end) == (datetime(2026, 3, 10, 9, 0), datetime(2026, 3, 10, 10, 30))


def test_dtstart_and_dtend_in_different_zones_are_converted_separately():
    result = parse(calendar(vevent(
        "UID:u1", "DTSTART;TZID=America/Toronto:20260310T090000",
        # London is still on GMT on 2026-03-10: 15:00Z, which is 11:00 in Toronto.
        "DTEND;TZID=Europe/London:20260310T150000",
    )))
    (record,) = result.records
    assert (record.start, record.end) == (datetime(2026, 3, 10, 9, 0), datetime(2026, 3, 10, 11, 0))


def test_duration_days_are_nominal_across_dst_change():
    # Toronto springs forward on 2026-03-08: P1D keeps the wall clock, so it lasts 23 hours.
    text = calendar(vevent(
        "UID:u1", "DTSTART;TZID=America/Toronto:20260307T090000", "DURATION:P1D",
    ))
    (local,) = parse(text).records
    assert (local.start, local.end) == (datetime(2026, 3, 7, 9, 0), datetime(2026, 3, 8, 9, 0))
    (utc,) = parse(text, zone=UTC).records
    assert (utc.start, utc.end) == (datetime(2026, 3, 7, 14, 0), datetime(2026, 3, 8, 13, 0))


def test_duration_hours_are_exact_across_dst_change():
    (record,) = parse(calendar(vevent(
        "UID:u1", "DTSTART;TZID=America/Toronto:20260307T090000", "DURATION:PT24H",
    ))).records
    assert record.end == datetime(2026, 3, 8, 10, 0)


def test_x_wr_timezone_and_vtimezone_change_nothing():
    events = (
        vevent("UID:float", "DTSTART:20260310T090000", "DTEND:20260310T100000"),
        vevent("UID:zoned", "DTSTART;TZID=America/Toronto:20260310T090000",
               "DTEND;TZID=America/Toronto:20260310T100000"),
    )
    bogus_vtimezone = (
        "X-WR-TIMEZONE:Asia/Tokyo",
        "BEGIN:VTIMEZONE", "TZID:America/Toronto",
        "BEGIN:STANDARD", "DTSTART:19700101T000000", "TZOFFSETFROM:+0900",
        "TZOFFSETTO:+0900", "END:STANDARD",
        "END:VTIMEZONE",
    )
    plain = parse(calendar(*events))
    decorated = parse(calendar(*events, header=bogus_vtimezone))
    assert decorated == plain
    assert [r.start for r in plain.records] == [datetime(2026, 3, 10, 9, 0)] * 2


# ---------------------------------------------------------------------------
# Titles
# ---------------------------------------------------------------------------


def test_title_escapes_are_decoded_and_trimmed():
    (record,) = parse(calendar(vevent(
        "UID:u1", r"SUMMARY:  CS 101\, Lecture\; Room 2\\B  ",
        "DTSTART:20260310T090000", "DTEND:20260310T100000",
    ))).records
    assert record.title == "CS 101, Lecture; Room 2\\B"


@pytest.mark.parametrize("summary", [None, "SUMMARY:", "SUMMARY:   "])
def test_missing_or_blank_summary_is_untitled(summary):
    lines = ["UID:u1", "DTSTART:20260310T090000", "DTEND:20260310T100000"]
    if summary is not None:
        lines.append(summary)
    (record,) = parse(calendar(vevent(*lines))).records
    assert record.title == "Untitled event"


def test_long_title_is_cut_to_200_and_trimmed():
    title = "a" * 199 + " " + "b" * 50  # 250 characters; character 200 is a space
    (record,) = parse(calendar(vevent(
        "UID:u1", f"SUMMARY:{title}", "DTSTART:20260310T090000", "DTEND:20260310T100000",
    ))).records
    assert record.title == "a" * 199
    assert _validate_title(record.title) == record.title


# ---------------------------------------------------------------------------
# One example per skip reason
# ---------------------------------------------------------------------------


def test_bad_line_makes_event_malformed():
    skip = only_skip(parse(calendar(vevent(
        "UID:u1", "SUMMARY:Broken", "THIS LINE HAS NO COLON",
        "DTSTART:20260310T090000", "DTEND:20260310T100000",
    ))))
    assert skip.reason is SkipReason.MALFORMED_EVENT
    assert (skip.uid, skip.title, skip.start) == ("u1", "Broken", None)


@pytest.mark.parametrize("lines", [
    ("DTSTART:2026-03-10T09:00", "DTEND:20260310T100000"),
    ("DTSTART:20260310T090000", "DTEND:20260310T100000Z"),  # floating start, zoned end
    ("DTSTART:20260310T090000", "DTEND;VALUE=DATE:20260311"),
    ("DTSTART:20260310T090000", "DURATION:P"),
    ("DTSTART:20260310T090000", "DTEND:20260310T100000", "DURATION:PT1H"),
])
def test_unreadable_values_are_malformed(lines):
    skip = only_skip(parse(calendar(vevent("UID:u1", *lines))))
    assert skip.reason is SkipReason.MALFORMED_EVENT


def test_missing_uid():
    skip = only_skip(parse(calendar(vevent(
        "SUMMARY:No id", "DTSTART:20260310T090000", "DTEND:20260310T100000",
    ))))
    assert skip.reason is SkipReason.MISSING_UID
    assert (skip.uid, skip.title) == (None, "No id")


def test_cancelled():
    skip = only_skip(parse(calendar(vevent(
        "UID:u1", "STATUS:CANCELLED", "DTSTART:20260310T090000", "DTEND:20260310T100000",
    ))))
    assert skip.reason is SkipReason.CANCELLED
    assert skip.uid == "u1"


def test_missing_start():
    skip = only_skip(parse(calendar(vevent("UID:u1", "DTEND:20260310T100000"))))
    assert skip.reason is SkipReason.MISSING_START


@pytest.mark.parametrize("dtstart", ["DTSTART;VALUE=DATE:20260310", "DTSTART:20260310"])
def test_all_day(dtstart):
    skip = only_skip(parse(calendar(vevent("UID:u1", "SUMMARY:Reading week", dtstart))))
    assert skip.reason is SkipReason.ALL_DAY
    assert skip.message == "All-day events are not imported."


@pytest.mark.parametrize("tzid", [
    '"(UTC-05:00) Eastern Time (US & Canada)"',
    "/mozilla.org/20050126_1/America/New_York",
])
def test_unknown_timezone(tzid):
    skip = only_skip(parse(calendar(vevent(
        "UID:u1", f"DTSTART;TZID={tzid}:20260310T090000",
        f"DTEND;TZID={tzid}:20260310T100000",
    ))))
    assert skip.reason is SkipReason.UNKNOWN_TIMEZONE
    assert tzid.strip('"') in skip.message


@pytest.mark.parametrize("end_lines", [
    (),  # no DTEND or DURATION: zero length
    ("DTEND:20260310T090000",),
    ("DTEND:20260310T080000",),
    ("DURATION:-PT1H",),
])
def test_invalid_interval(end_lines):
    skip = only_skip(parse(calendar(vevent("UID:u1", "DTSTART:20260310T090000", *end_lines))))
    assert skip.reason is SkipReason.INVALID_INTERVAL


def test_invalid_interval_compares_instants_for_zoned_times():
    # 10:00 in Vancouver (18:00Z) is after 12:00 in Toronto (17:00Z), so the end
    # is before the start even though its wall time is later.
    skip = only_skip(parse(calendar(vevent(
        "UID:u1", "DTSTART;TZID=America/Vancouver:20260310T100000",
        "DTEND;TZID=America/Toronto:20260310T120000",
    ))))
    assert skip.reason is SkipReason.INVALID_INTERVAL


def test_fold_crossing_event_is_dst_overlap():
    # 01:30 in the 2026-11-01 Toronto fold resolves to the first (EDT) instant,
    # 05:30Z. The end, 06:15Z, is later as an instant but is 01:15 EST locally.
    skip = only_skip(parse(calendar(vevent(
        "UID:u1", "SUMMARY:Night shift", "DTSTART;TZID=America/Toronto:20261101T013000",
        "DTEND:20261101T061500Z",
    ))))
    assert skip.reason is SkipReason.DST_OVERLAP
    assert (skip.uid, skip.title, skip.start) == ("u1", "Night shift", datetime(2026, 11, 1, 1, 30))


def test_duplicate_uid_keeps_first():
    result = parse(calendar(
        vevent("UID:u1", "SUMMARY:First", "DTSTART:20260310T090000", "DTEND:20260310T100000"),
        vevent("UID:u1", "SUMMARY:Second", "DTSTART:20260311T090000", "DTEND:20260311T100000"),
    ))
    (record,) = result.records
    assert record.title == "First"
    (skip,) = result.skipped
    assert skip.reason is SkipReason.DUPLICATE
    assert (skip.title, skip.start) == ("Second", datetime(2026, 3, 11, 9, 0))


def test_skips_do_not_stop_the_import_and_keep_file_order():
    result = parse(calendar(
        vevent("SUMMARY:no uid", "DTSTART:20260310T090000", "DTEND:20260310T100000"),
        vevent("UID:a", "DTSTART:20260310T090000", "DTEND:20260310T100000"),
        vevent("UID:b", "DTSTART;VALUE=DATE:20260310"),
        vevent("UID:c", "DTSTART:20260312T090000", "DTEND:20260312T100000"),
    ))
    assert [r.uid for r in result.records] == ["a", "c"]
    assert [s.reason for s in result.skipped] == [SkipReason.MISSING_UID, SkipReason.ALL_DAY]
    assert all(s.count == 1 for s in result.skipped)


# ---------------------------------------------------------------------------
# Record limit and reference time
# ---------------------------------------------------------------------------


def _events(count: int, prefix: str = "e") -> list[str]:
    return [
        vevent(f"UID:{prefix}{i}", "DTSTART:20260310T090000", "DTEND:20260310T100000")
        for i in range(count)
    ]


def test_record_limit_is_enforced():
    limits = ImportLimits(max_records=3)
    assert len(parse(calendar(*_events(3)), limits=limits).records) == 3
    with pytest.raises(InvalidCalendarError):
        parse(calendar(*_events(4)), limits=limits)


def test_duplicates_and_skips_do_not_count_toward_the_limit():
    limits = ImportLimits(max_records=3)
    text = calendar(*_events(3), *_events(2), vevent("UID:x", "DTSTART;VALUE=DATE:20260310"))
    result = parse(text, limits=limits)
    assert len(result.records) == 3
    assert len(result.skipped) == 3


def test_default_limit_message_states_2000():
    with pytest.raises(InvalidCalendarError) as caught:
        parse(calendar(*_events(2_001)))
    assert "2,000" in caught.value.issue
    assert len(parse(calendar(*_events(2_000))).records) == 2_000


def test_naive_reference_is_rejected():
    doc = read_calendar(calendar(*_events(1)).encode())
    with pytest.raises(ValueError):
        normalize_events(doc, TORONTO, datetime(2026, 1, 15, 12, 0))
