"""Limit, robustness, determinism, and past-event property tests for ``app.ics``.

Feature: calendar-import, Property 14: Limits are enforced during expansion
Feature: calendar-import, Property 15: Robustness
Feature: calendar-import, Property 17: Determinism
Feature: calendar-import, Property 18: Past events are skipped and counted once
Validates: Requirements 2.6, 4.8, 6.12-6.14, 8.7, 10.5, 10.8, 12.4, 12.7

These four properties all exercise the normalizer half of the core: generate a
file (and sometimes arbitrary document inputs), run it through
``read_calendar`` and ``normalize_events``, and check a whole-file invariant.

The reference time is 2026-09-01 12:00Z. The import window in an
``America/Toronto`` upload runs from 2026-09-01 00:00 to 2027-02-28 00:00
(exclusive).

Property 14 drives the two file-wide limits with instrumented counters. A low
``max_records`` makes expansion stop at ``max_records + 1`` emitted records,
and a low ``max_examined_dates`` makes it stop within one period's worth of
the budget. The fixed example of 12 daily series over 180 days (2,160 records)
shows the default 2,000-record limit rejecting a real file.
"""

from datetime import datetime, timedelta, timezone

import pytest
from hypothesis import HealthCheck, example, given, settings, strategies as st

from app.ics import (
    ImportLimits,
    InvalidCalendarError,
    ParseResult,
    SkipReason,
    normalize_events,
    read_calendar,
)
from app.ics.content import CalendarDocument
from app.ics.events import _Context  # instrumentation only; pure helper
from app.ics.recurrence import ExpansionBudget
from app.ics.zones import get_zone, resolve_upload_zone, zone_keys

REFERENCE = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
WINDOW_START = datetime(2026, 9, 1, 0, 0)
WINDOW_END = datetime(2027, 2, 28, 0, 0)
TORONTO = resolve_upload_zone("America/Toronto")

ALL_KEYS = sorted(zone_keys())
_ZONES = (
    "America/New_York", "America/Toronto", "Europe/London", "Europe/Paris",
    "Australia/Sydney", "Pacific/Auckland", "America/Los_Angeles", "UTC",
)


# ---------------------------------------------------------------------------
# File building
# ---------------------------------------------------------------------------


def _calendar(*events: str) -> bytes:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//FLOWLY tests//EN", *events,
             "END:VCALENDAR", ""]
    return "\r\n".join(lines).encode("utf-8")


def _vevent(*lines: str) -> str:
    return "\r\n".join(["BEGIN:VEVENT", *lines, "END:VEVENT"])


def _stamp(value: datetime) -> str:
    return (f"{value.year:04d}{value.month:02d}{value.day:02d}"
            f"T{value.hour:02d}{value.minute:02d}{value.second:02d}")


def _escape(text: str) -> str:
    return (text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\n", "\\n"))


def _single(uid: str, start: datetime, end: datetime, tzid: str | None = None) -> str:
    tz = "" if tzid is None else f";TZID={tzid}"
    return _vevent(
        f"UID:{_escape(uid)}", f"SUMMARY:{_escape(uid)}",
        f"DTSTART{tz}:{_stamp(start)}", f"DTEND{tz}:{_stamp(end)}",
    )


def _parse(content: bytes, zone=TORONTO, limits: ImportLimits = ImportLimits()) -> ParseResult:
    return normalize_events(read_calendar(content), zone, REFERENCE, limits)


# ---------------------------------------------------------------------------
# Property 14: Limits are enforced during expansion
# ---------------------------------------------------------------------------
#
# To watch the counters, re-run the same normalization with an instrumented
# ``_Context`` whose ``emit`` records how many records were appended and whose
# budget is the same object the expander charges. The public ``normalize_events``
# builds its own context, so instrumentation mirrors the arguments it uses.


class _CountingContext(_Context):
    """A ``_Context`` that remembers the peak record count it ever reached."""

    def __post_init__(self):  # dataclass has no __post_init__; define a hook manually
        pass

    def emit(self, key, uid, title, start, end):  # type: ignore[override]
        try:
            super().emit(key, uid, title, start, end)
        finally:
            self.peak_records = max(getattr(self, "peak_records", 0), len(self.records))


def _instrumented(content: bytes, limits: ImportLimits):
    """Run the pipeline with instrumented counters, returning (error, records, examined).

    ``error`` is the ``InvalidCalendarError`` if one was raised, else ``None``.
    ``records`` is the peak number of emitted records; ``examined`` is the
    expander's final examined-date count.
    """
    from app.ics import events as events_mod
    from datetime import time as _time

    doc = read_calendar(content)
    window_start = datetime.combine(REFERENCE.astimezone(TORONTO).date(), _time.min)
    budget = ExpansionBudget(limit=limits.max_examined_dates)
    ctx = _CountingContext(
        upload=TORONTO,
        limits=limits,
        window_start=window_start,
        window_end=window_start + timedelta(days=limits.window_days),
        budget=budget,
    )
    ctx.peak_records = 0
    walk, overrides = events_mod._group(doc.events)
    error: InvalidCalendarError | None = None
    try:
        for event in walk:
            events_mod._process(ctx, event, overrides)
    except InvalidCalendarError as exc:
        error = exc
    return error, ctx.peak_records, budget.examined


@settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    series_count=st.integers(min_value=3, max_value=20),
    minute=st.integers(min_value=0, max_value=59),
)
@example(series_count=12, minute=0)  # 12 daily series over 180 days = 2,160 records
def test_record_limit_is_enforced_during_expansion(series_count, minute):
    # Feature: calendar-import, Property 14: Limits are enforced during expansion
    # Each daily series yields 180 occurrences in the window, so >= 3 series
    # (540) with a small ``max_records`` is always over the limit.
    limits = ImportLimits(max_records=500)
    events = []
    for i in range(series_count):
        start = datetime(2026, 9, 1, 9, minute) + timedelta(minutes=i)
        end = start + timedelta(minutes=30)
        events.append(_vevent(
            f"UID:series-{i}", "SUMMARY:Daily",
            f"DTSTART:{_stamp(start)}", f"DTEND:{_stamp(end)}",
            "RRULE:FREQ=DAILY",
        ))
    content = _calendar(*events)

    with pytest.raises(InvalidCalendarError):
        _parse(content, limits=limits)

    error, peak_records, _ = _instrumented(content, limits)
    assert error is not None
    # Expansion stops as soon as the limit is passed: never more than one record
    # beyond ``max_records`` is emitted (Design Property 14).
    assert peak_records <= limits.max_records + 1


def test_default_record_limit_rejects_twelve_daily_series():
    # Feature: calendar-import, Property 14: Limits are enforced during expansion
    # 12 daily series across the 180-day window produce 2,160 records, above the
    # default 2,000-record limit, so the whole file is rejected.
    events = []
    for i in range(12):
        start = datetime(2026, 9, 1, 8, 0) + timedelta(minutes=i)
        end = start + timedelta(minutes=30)
        events.append(_vevent(
            f"UID:daily-{i}", "SUMMARY:Daily",
            f"DTSTART:{_stamp(start)}", f"DTEND:{_stamp(end)}",
            "RRULE:FREQ=DAILY",
        ))
    content = _calendar(*events)

    with pytest.raises(InvalidCalendarError):
        _parse(content)

    error, peak_records, _ = _instrumented(content, ImportLimits())
    assert error is not None
    assert peak_records <= ImportLimits().max_records + 1


@settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    # Only impossible (month, day) combinations, so the rule never matches and
    # the scan runs until the budget stops it. February 30/31 never exist;
    # the 31st never exists in 30-day months (4, 6, 9, 11).
    combo=st.sampled_from([(2, 30), (2, 31), (4, 31), (6, 31), (9, 31), (11, 31)]),
    count=st.integers(min_value=2, max_value=50),
)
def test_examined_date_budget_is_enforced_during_expansion(combo, count):
    # Feature: calendar-import, Property 14: Limits are enforced during expansion
    # A daily rule whose BYMONTH/BYMONTHDAY can never match, with a COUNT that
    # can never be reached, forces the expander to scan forever; the
    # examined-date budget stops it (Requirement 12.7; Design Testing Strategy).
    bymonth, bymonthday = combo
    # A COUNT rule walks from DTSTART's period (1990) forward. Because the rule
    # never matches, COUNT is never reached, so the daily walk runs across the
    # whole span to the window end (~13,500 days). A budget below that span is
    # tripped well before the walk can finish, proving expansion is bounded.
    limits = ImportLimits(max_examined_dates=5_000)
    content = _calendar(_vevent(
        "UID:never", "SUMMARY:Never matches",
        "DTSTART:19900101T090000", "DTEND:19900101T093000",
        f"RRULE:FREQ=DAILY;BYMONTH={bymonth};BYMONTHDAY={bymonthday};COUNT={count}",
    ))

    with pytest.raises(InvalidCalendarError):
        _parse(content, limits=limits)

    error, _, examined = _instrumented(content, limits)
    assert error is not None
    # The budget stops expansion within one period's worth of its limit: a daily
    # period charges 1 + len(candidates); candidates here are at most a handful.
    assert examined <= limits.max_examined_dates + 32


# ---------------------------------------------------------------------------
# Property 15: Robustness (normalizer half)
# ---------------------------------------------------------------------------
#
# For any document read_calendar produced, normalize_events returns a
# ParseResult or raises InvalidCalendarError; no other exception escapes.


def _assert_normalizes_or_rejects(doc: CalendarDocument, zone) -> None:
    try:
        result = normalize_events(doc, zone, REFERENCE)
    except InvalidCalendarError:
        return
    assert isinstance(result, ParseResult)
    for record in result.records:
        assert record.end > record.start


_PROP_LINES = st.sampled_from([
    "UID:x@example.com",
    "UID:",
    "SUMMARY:Hello",
    "SUMMARY:",
    "DTSTART:20261015T090000",
    "DTSTART;VALUE=DATE:20261015",
    "DTSTART;TZID=America/Toronto:20261015T090000",
    "DTSTART;TZID=Nowhere/Nothing:20261015T090000",
    "DTSTART:not-a-date",
    "DTSTART:20261015T090000Z",
    "DTEND:20261015T100000",
    "DTEND:20261014T100000",
    "DURATION:PT1H",
    "DURATION:bogus",
    "STATUS:CANCELLED",
    "RRULE:FREQ=DAILY;COUNT=3",
    "RRULE:FREQ=SECONDLY",
    "RRULE:garbage",
    "RDATE:20261016T090000",
    "EXDATE:20261015T090000",
    "RECURRENCE-ID:20261015T090000",
])


@st.composite
def _documents(draw: st.DrawFn) -> bytes:
    """A calendar of a few events built from random property lines."""
    count = draw(st.integers(min_value=0, max_value=4))
    events = []
    for _ in range(count):
        lines = draw(st.lists(_PROP_LINES, min_size=0, max_size=6))
        events.append(_vevent(*lines))
    return _calendar(*events)


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(content=_documents(), zone_key=st.sampled_from(_ZONES))
def test_robustness_normalizer_never_raises_other_exceptions(content, zone_key):
    # Feature: calendar-import, Property 15: Robustness
    doc = read_calendar(content)
    _assert_normalizes_or_rejects(doc, get_zone(zone_key))


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(data=st.binary(max_size=2048), zone_key=st.sampled_from(_ZONES))
def test_robustness_arbitrary_bytes_through_full_pipeline(data, zone_key):
    # Feature: calendar-import, Property 15: Robustness
    try:
        doc = read_calendar(data)
    except InvalidCalendarError:
        return
    _assert_normalizes_or_rejects(doc, get_zone(zone_key))


# ---------------------------------------------------------------------------
# Property 17: Determinism
# ---------------------------------------------------------------------------


@st.composite
def _mixed_files(draw: st.DrawFn) -> bytes:
    """A file mixing non-recurring, zoned, floating, recurring, and past events."""
    events = []
    for i in range(draw(st.integers(min_value=1, max_value=5))):
        uid = f"ev-{i}-{draw(st.integers(0, 10 ** 6))}"
        floating = draw(st.booleans())
        tzid = None if floating else draw(st.sampled_from(_ZONES))
        # A spread of starts: some past, some inside the window.
        base = draw(st.sampled_from([
            datetime(2024, 1, 1), datetime(2026, 9, 2), datetime(2026, 11, 1),
            datetime(2027, 1, 15),
        ]))
        start = base + timedelta(minutes=draw(st.integers(0, 60 * 24 * 30)))
        end = start + timedelta(minutes=draw(st.integers(15, 180)))
        lines = [
            f"UID:{uid}", f"SUMMARY:{draw(st.sampled_from(['A', 'Class', 'Shift']))}",
        ]
        tz = "" if tzid is None else f";TZID={tzid}"
        lines.append(f"DTSTART{tz}:{_stamp(start)}")
        lines.append(f"DTEND{tz}:{_stamp(end)}")
        if draw(st.booleans()):
            lines.append(f"RRULE:FREQ=WEEKLY;COUNT={draw(st.integers(1, 8))}")
        events.append(_vevent(*lines))
    return _calendar(*events)


def _equal(a: ParseResult, b: ParseResult) -> bool:
    return a.records == b.records and a.skipped == b.skipped


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(content=_mixed_files(), zone_key=st.sampled_from(_ZONES))
def test_determinism_same_result_in_same_order(content, zone_key):
    # Feature: calendar-import, Property 17: Determinism
    zone = get_zone(zone_key)
    first = normalize_events(read_calendar(content), zone, REFERENCE)
    second = normalize_events(read_calendar(content), zone, REFERENCE)
    assert first.records == second.records
    assert first.skipped == second.skipped


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(data=st.binary(max_size=1024), zone_key=st.sampled_from(_ZONES))
def test_determinism_on_arbitrary_bytes(data, zone_key):
    # Feature: calendar-import, Property 17: Determinism
    zone = get_zone(zone_key)

    def run():
        try:
            return ("ok", normalize_events(read_calendar(data), zone, REFERENCE))
        except InvalidCalendarError as exc:
            return ("err", str(exc))

    first, second = run(), run()
    assert first[0] == second[0]
    if first[0] == "ok":
        assert _equal(first[1], second[1])
    else:
        assert first[1] == second[1]


# ---------------------------------------------------------------------------
# Property 18: Past events are skipped and counted once
# ---------------------------------------------------------------------------


@st.composite
def _single_events(draw: st.DrawFn):
    """A list of non-recurring events, each flagged as intended-past or current.

    Returns (events lines, number intended past). "Intended past" events end
    well before the window; "current" ones start inside it.
    """
    events = []
    past = 0
    for i in range(draw(st.integers(min_value=0, max_value=6))):
        uid = f"s-{i}"
        if draw(st.booleans()):
            start = datetime(2024, 1, 1) + timedelta(minutes=draw(st.integers(0, 10_000)))
            end = start + timedelta(minutes=draw(st.integers(15, 120)))
            past += 1
        else:
            start = datetime(2026, 9, 2) + timedelta(minutes=draw(st.integers(0, 60 * 24 * 60)))
            end = start + timedelta(minutes=draw(st.integers(15, 120)))
        events.append(_single(uid, start, end))
    return events, past


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(_single_events())
def test_past_events_skipped_and_counted_once(data):
    # Feature: calendar-import, Property 18: Past events are skipped and counted once
    events, _ = data
    result = _parse(_calendar(*events))

    # Every record from a non-recurring event ends strictly after the window start.
    for record in result.records:
        assert record.end > WINDOW_START

    past_items = [s for s in result.skipped if s.reason is SkipReason.PAST_EVENT]
    # At most one past_event aggregate.
    assert len(past_items) <= 1
    # The count equals the number of events that reached row 10 past the window:
    # i.e. every non-recurring event that produced neither a record nor another
    # skip. Recompute it from the result rather than the generator's intent,
    # since a "current" draw could still land in the past after conversion.
    non_past_skips = [s for s in result.skipped if s.reason is not SkipReason.PAST_EVENT]
    accounted = len(result.records) + len(non_past_skips)
    past_count = past_items[0].count if past_items else 0
    assert accounted + past_count == len(events)
    if past_count == 0:
        assert past_items == []


@settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    extra_past=st.integers(min_value=0, max_value=50),
    base=_single_events(),
)
def test_adding_past_events_changes_nothing_and_never_hits_limit(extra_past, base):
    # Feature: calendar-import, Property 18: Past events are skipped and counted once
    events, _ = base
    without = _parse(_calendar(*events))

    extras = [
        _single(f"extra-past-{i}",
                datetime(2023, 1, 1) + timedelta(minutes=i),
                datetime(2023, 1, 1) + timedelta(minutes=i + 30))
        for i in range(extra_past)
    ]
    with_extra = _parse(_calendar(*extras, *events))

    # The records are identical: past events add no records and never raise the
    # record limit, however many are added.
    assert with_extra.records == without.records

    past_before = [s for s in without.skipped if s.reason is SkipReason.PAST_EVENT]
    past_after = [s for s in with_extra.skipped if s.reason is SkipReason.PAST_EVENT]
    before_count = past_before[0].count if past_before else 0
    expected = before_count + extra_past
    # The past_event aggregate is present only when the count is above zero
    # (Property 18); there is never more than one.
    assert len(past_after) <= 1
    if expected == 0:
        assert past_after == []
    else:
        assert len(past_after) == 1
        assert past_after[0].count == expected


@settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    extra_past=st.integers(min_value=0, max_value=30),
    count=st.integers(min_value=1, max_value=8),
    zone_key=st.sampled_from(_ZONES),
)
def test_recurring_occurrences_unaffected_by_neighbouring_past_events(
    extra_past, count, zone_key
):
    # Feature: calendar-import, Property 18: Past events are skipped and counted once
    tz = zone_key
    series = _vevent(
        "UID:weekly", "SUMMARY:Weekly",
        f"DTSTART;TZID={tz}:20261001T090000",
        f"DTEND;TZID={tz}:20261001T100000",
        f"RRULE:FREQ=WEEKLY;COUNT={count}",
    )
    without = _parse(_calendar(series))

    extras = [
        _single(f"old-{i}",
                datetime(2022, 1, 1) + timedelta(minutes=i),
                datetime(2022, 1, 1) + timedelta(minutes=i + 30))
        for i in range(extra_past)
    ]
    with_extra = _parse(_calendar(*extras, series))

    assert with_extra.records == without.records
