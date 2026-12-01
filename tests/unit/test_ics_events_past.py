"""Unit tests for the past-event rule (pipeline row 10) in ``app.ics.events``.

The reference time is 2026-10-27 12:00 in Toronto, so the import window starts
at 2026-10-27 00:00 (naive, upload zone).

Validates: Requirements 2.6, 6.12, 6.13, 10.3, 10.5
"""

from datetime import datetime, timezone

from app.ics import SkipReason, normalize_events, read_calendar, resolve_upload_zone

REFERENCE = datetime(2026, 10, 27, 16, 0, tzinfo=timezone.utc)  # 12:00 EDT
WINDOW_START = datetime(2026, 10, 27, 0, 0)
TORONTO = resolve_upload_zone("America/Toronto")


def calendar(*events: str) -> str:
    return "\r\n".join(
        ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//FLOWLY tests//EN", *events,
         "END:VCALENDAR", ""]
    )


def vevent(*lines: str) -> str:
    return "\r\n".join(["BEGIN:VEVENT", *lines, "END:VEVENT"])


def floating(uid: str, start: str, end: str) -> str:
    return vevent(f"UID:{uid}", f"SUMMARY:{uid}", f"DTSTART:{start}", f"DTEND:{end}")


def parse(text: str, zone=TORONTO):
    return normalize_events(read_calendar(text.encode("utf-8")), zone, REFERENCE)


def past_items(result):
    return [s for s in result.skipped if s.reason is SkipReason.PAST_EVENT]


def test_event_ending_exactly_at_window_start_is_past():
    result = parse(calendar(floating("p", "20261026T230000", "20261027T000000")))
    assert result.records == ()
    (item,) = result.skipped
    assert item.reason is SkipReason.PAST_EVENT
    assert item.count == 1
    assert (item.uid, item.title, item.start) == (None, None, None)
    assert item.message == "1 event ended before 2026-10-27 00:00 and was not imported."


def test_event_ending_one_second_after_window_start_is_imported():
    result = parse(calendar(floating("n", "20261026T230000", "20261027T000001")))
    assert [r.uid for r in result.records] == ["n"]
    assert result.skipped == ()


def test_past_check_uses_the_converted_end():
    # 04:00Z on 2026-10-27 is 00:00 EDT in Toronto: exactly the window start.
    past = parse(calendar(vevent("UID:z", "DTSTART:20261027T030000Z",
                                 "DTEND:20261027T040000Z")))
    assert past.records == ()
    assert past_items(past)[0].count == 1
    # The same instant is 04:00 in UTC, after a UTC window start of 2026-10-27 00:00.
    current = parse(calendar(vevent("UID:z", "DTSTART:20261027T030000Z",
                                    "DTEND:20261027T040000Z")),
                    zone=resolve_upload_zone("UTC"))
    assert [r.uid for r in current.records] == ["z"]


def test_ongoing_event_is_imported():
    result = parse(calendar(floating("o", "20261026T090000", "20261028T090000")))
    (record,) = result.records
    assert (record.start, record.end) == (datetime(2026, 10, 26, 9, 0), datetime(2026, 10, 28, 9, 0))
    assert result.skipped == ()


def test_event_two_years_ahead_is_imported():
    result = parse(calendar(floating("f", "20281027T090000", "20281027T100000")))
    assert [r.start for r in result.records] == [datetime(2028, 10, 27, 9, 0)]
    assert result.skipped == ()


def test_many_past_events_are_one_entry_and_do_not_count_toward_limit():
    past = [floating(f"p{i}", "20250110T090000", "20250110T100000") for i in range(3_000)]
    current = [floating(f"c{i}", "20261110T090000", "20261110T100000") for i in range(10)]
    result = parse(calendar(*past, *current))
    assert [r.uid for r in result.records] == [f"c{i}" for i in range(10)]
    (item,) = result.skipped
    assert item.reason is SkipReason.PAST_EVENT
    assert item.count == 3_000
    assert item.message == "3,000 events ended before 2026-10-27 00:00 and were not imported."


def test_no_past_event_entry_when_none_are_past():
    result = parse(calendar(floating("c", "20261110T090000", "20261110T100000")))
    assert past_items(result) == []


def test_old_all_day_event_is_reported_as_all_day():
    result = parse(calendar(vevent("UID:a", "SUMMARY:Reading week", "DTSTART;VALUE=DATE:20200101")))
    (item,) = result.skipped
    assert item.reason is SkipReason.ALL_DAY
    assert item.uid == "a"


def test_old_fold_crossing_event_is_past_not_dst_overlap():
    # 01:30 in the 2025-11-02 Toronto fold resolves to 05:30Z; the end, 06:15Z,
    # is 01:15 EST locally. Both are long before the window, so row 10 wins.
    result = parse(calendar(vevent(
        "UID:fold", "DTSTART;TZID=America/Toronto:20251102T013000", "DTEND:20251102T061500Z",
    )))
    assert result.records == ()
    (item,) = result.skipped
    assert item.reason is SkipReason.PAST_EVENT
    assert item.count == 1


def test_past_event_entry_comes_last_among_parser_skips():
    result = parse(calendar(
        floating("p1", "20250110T090000", "20250110T100000"),
        vevent("SUMMARY:no uid", "DTSTART:20261110T090000", "DTEND:20261110T100000"),
        floating("p2", "20250111T090000", "20250111T100000"),
        vevent("UID:a", "DTSTART;VALUE=DATE:20261110"),
        floating("c", "20261110T090000", "20261110T100000"),
    ))
    assert [r.uid for r in result.records] == ["c"]
    assert [s.reason for s in result.skipped] == [
        SkipReason.MISSING_UID, SkipReason.ALL_DAY, SkipReason.PAST_EVENT,
    ]
    assert result.skipped[-1].count == 2
    assert all(s.count == 1 for s in result.skipped[:-1])
